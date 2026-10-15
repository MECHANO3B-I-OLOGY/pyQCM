"""Headless driver for the legacy app: main.Input plus src.* called the way the GUI calls them.

Popups, src RuntimeWarnings, and caught exceptions land in the capture as stage-tagged events.
The interactive plot is swapped for a scripted version that walks the scenario's RangeSpecs.
"""

import os
import warnings
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from unittest import mock

import matplotlib
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tests.harness.backend import assert_agg, force_agg
from tests.harness.capture import (
    Capture,
    add_event,
    collect_csvs,
    figure_payload,
    install_savefig_hook,
    snapshot,
)
from tests.harness.scenarios import REPO, TIME_DIVISORS, Scenario
from tests.harness.workdir import chdir, seed_workdir

# GUI order of the modeling buttons, models always run in this order
MODEL_ORDER = ('sauerbrey', 'averages', 'thin_film_liquid', 'thin_film_air', 'crystal_thickness')

# (is_relative_time, will_calculate_offset) after the source radio in a fresh session.
# the Qsense branch never sets the offset flag, so it keeps the Input default of False
SOURCE_RADIOS = {'QCM-i': (True, True), 'Qsense': (True, False)}

MODELING_DIR = Path('qcmd-plots/modeling')

# only warnings raised from these trees become events, library noise is dropped
_WARN_ROOTS = tuple(os.path.normcase(str(REPO / d)) + os.sep for d in ('src', 'pyqcm'))


@dataclass
class _Events:
    """Stage-tagged event log of one run, flushing caught warnings before each new event."""

    cap: Capture
    workdir: Path
    caught: list[warnings.WarningMessage]
    stage: str

    def set_stage(self, stage: str) -> None:
        self.flush()
        self.stage = stage

    def flush(self) -> None:
        for w in self.caught:
            path = os.path.normcase(os.path.abspath(w.filename))
            if issubclass(w.category, RuntimeWarning) and path.startswith(_WARN_ROOTS):
                self._emit('warning', text=str(w.message))
        self.caught.clear()

    def record(self, kind: str, **extra: str) -> None:
        # flush first so a warning raised before this event also lands before it
        self.flush()
        self._emit(kind, **extra)

    def popup(self, kind: str) -> Callable[..., None]:
        """Stand-in for error_popup or warning_popup that records instead of opening Tk."""

        def recorder(msg: object = None) -> None:
            self.record(kind, text=str(msg))

        return recorder

    def attempt(self, fn: Callable[..., object], *args: object) -> bool:
        """Call fn, record any exception it raises, and say whether it finished."""
        try:
            fn(*args)
        except Exception as exc:
            # repr, not str, since the legacy exception __str__ opens a popup
            self.record('exception', type=type(exc).__name__, text=repr(exc))
            return False
        return True

    def _emit(self, kind: str, **extra: str) -> None:
        add_event(self.cap, {'stage': self.stage, 'kind': kind, **extra}, self.workdir)


def run_legacy(scn: Scenario, root: Path) -> Capture:
    """Seed root for scn, run the legacy pipeline headless inside it, and capture the outputs.

    Order as the GUI does it: format, analysis (with the scripted interactive ranges), the
    derivative export if flagged, then the models in MODEL_ORDER. A model or derivative export
    exception is recorded and the run goes on. A format or analysis exception ends the run.

    Args:
        scn: scenario to run.
        root: workdir to seed, missing or empty.

    Returns:
        saved figures, interactive zoom dumps, new or changed CSVs, and the event log.

    Raises:
        ValueError: if scn names an unknown model, channel, or interactive fmt.
        RuntimeError: if the matplotlib backend is not Agg before or after the run.
    """
    unknown = sorted(set(scn.models) - set(MODEL_ORDER))
    if unknown:
        raise ValueError(f'{scn.name}: unknown models {unknown}, expected some of {MODEL_ORDER}')

    force_agg()
    assert_agg()
    # late import so the Agg guard is in place before src asks for TkAgg
    import main

    root = Path(root).resolve()
    cap = Capture()
    inp = _build_input(main.Input, scn)
    # the user's matplotlibrc would make the first run differ from later ones
    _reset_pyplot()
    try:
        before = _seed(scn, cap, root)
        with _recording(scn, cap, root, 'format') as ev, ExitStack() as stack:
            # the savefig hook takes paths relative to the cwd, so it goes in after the chdir
            stack.enter_context(chdir(root))
            stack.callback(install_savefig_hook(cap))
            _drive(scn, inp, ev)
            ev.flush()
            collect_csvs(root, before, cap)
    finally:
        _reset_pyplot()

    assert_agg()
    return cap


def _seed(scn: Scenario, cap: Capture, root: Path) -> dict[str, str]:
    """Seed root under its own 'seed' recording and return the snapshot taken right after."""
    # pre_format output is an input, so its events stay apart from the run's.
    # it still runs patched, since a real popup would hang a headless run
    with _recording(scn, cap, root, 'seed') as ev:
        seed_workdir(scn, root)
        ev.flush()
    return snapshot(root)


@contextmanager
def _recording(scn: Scenario, cap: Capture, root: Path, stage: str) -> Iterator[_Events]:
    """Patch both popups and analyze.interactive_plot, and catch warnings, all undone on exit."""
    import src.Exceptions as legacy_exceptions
    from src import analyze

    with ExitStack() as stack:
        caught = stack.enter_context(warnings.catch_warnings(record=True))
        warnings.simplefilter('always')
        ev = _Events(cap, root, caught, stage)
        for name, kind in (('error_popup', 'error'), ('warning_popup', 'warning')):
            stack.enter_context(mock.patch.object(legacy_exceptions, name, ev.popup(kind)))
        scripted = _scripted_interactive(scn, ev, analyze)
        stack.enter_context(mock.patch.object(analyze, 'interactive_plot', scripted))
        yield ev


def _build_input(input_cls: type, scn: Scenario) -> object:
    """Fresh main.Input filled the way the GUI widgets would fill it for scn."""
    inp = input_cls()
    inp.file = scn.input_file
    inp.is_qsd = Path(scn.input_file).suffix == '.qsd'
    inp.file_src_type = scn.source
    inp.is_relative_time, inp.will_calculate_offset = SOURCE_RADIOS[scn.source]
    # IntVar value of the theoretical/offset radio
    inp.will_use_theoretical_vals = int(scn.use_theoretical)
    # Spinbox strings
    inp.rel_t0, inp.rel_tf = str(int(scn.rel_t0)), str(int(scn.rel_tf))

    inp.will_plot_raw_data = scn.raw_plots
    inp.will_plot_clean_data = bool(scn.clean_channels)
    for fmt, channels in (('raw', scn.raw_channels), ('clean', scn.clean_channels)):
        bad = sorted(set(channels) - set(inp.which_plot[fmt]))
        if bad:
            raise ValueError(f'{scn.name}: unknown {fmt} channels {bad}')
        for ch in channels:
            inp.which_plot[fmt][ch] = True

    inp.will_normalize_F = scn.normalize
    inp.will_plot_dD_v_dF = scn.plot_dD_v_dF
    inp.will_plot_dF_dD_together = scn.multiaxis
    inp.will_plot_temp_v_time = scn.temperature
    inp.will_plot_derivatives = scn.derivatives

    inp.enable_interactive_plot = scn.interactive_fmt is not None
    if scn.interactive_fmt is not None:
        if scn.interactive_fmt not in inp.interactive_plot_data_fmt:
            raise ValueError(f'{scn.name}: unknown interactive_fmt {scn.interactive_fmt!r}')
        inp.interactive_plot_data_fmt[scn.interactive_fmt] = True
    ov = scn.interactive_overtone
    inp.interactive_plot_overtone = {'raw': ov, 'clean': ov}
    return inp


def _drive(scn: Scenario, inp: object, ev: _Events) -> None:
    """Format, analyse, export derivatives, and model, each step as its GUI button calls it."""
    from src import analyze, modeling
    from src.format_file import format_raw_data

    ev.set_stage('format')
    MODELING_DIR.mkdir(parents=True, exist_ok=True)
    fmt_args = (inp.file_src_type, inp.file, inp.will_use_theoretical_vals)
    if not ev.attempt(format_raw_data, *fmt_args):
        return

    ev.set_stage('analysis')
    if not ev.attempt(analyze.analyze_data, inp):
        return

    if scn.export_derivatives:
        ev.set_stage('derivatives')
        ev.attempt(analyze.export_derivative_csvs, inp, 'qcmd-plots')

    theo = inp.will_use_theoretical_vals
    clean, raw = inp.which_plot['clean'], inp.which_plot['raw']
    # same args as the ModelingWindow.call_* methods, crystal reads the raw selection
    calls = {
        'sauerbrey': (modeling.sauerbrey, theo),
        'averages': (modeling.avgs_analysis,),
        'thin_film_liquid': (modeling.thin_film_liquid_analysis, clean, theo, inp.latex_installed),
        'thin_film_air': (modeling.thin_film_air_analysis, clean, theo, inp.latex_installed),
        'crystal_thickness': (modeling.crystal_thickness, raw, theo),
    }
    for name in MODEL_ORDER:
        if name not in scn.models:
            continue
        ev.set_stage(f'model:{name}')
        ev.attempt(*calls[name])


def _scripted_interactive(scn: Scenario, ev: _Events, analyze: ModuleType) -> Callable[..., None]:
    """Build the stand-in for analyze.interactive_plot that replays scn.ranges."""

    def scripted_interactive_plot(
        input: object, selected_df: object, x_time: tuple, time_col: str, data_fmt: str
    ) -> None:
        ev.set_stage('interactive')
        plot_customs = analyze.get_plot_preferences()
        scale = plot_customs['time_scale']
        if scale not in TIME_DIVISORS:
            raise ValueError(f'unknown time_scale {scale!r}, expected one of {list(TIME_DIVISORS)}')

        overtone = input.interactive_plot_overtone[data_fmt]
        fig, _, _, ax1z, ax2z, y_rf, y_dis = analyze.generate_interactive_plot(
            overtone, scale, selected_df, time_col, data_fmt == 'raw'
        )
        # same pick as the legacy interactive_plot, first enabled fmt
        which_fmt = [f for f, on in input.interactive_plot_data_fmt.items() if on][0]
        formatted_fn = analyze.Analysis(input.file).formatted_fn

        for spec in scn.ranges:
            if spec.fmt != which_fmt:
                continue
            input.which_range_selecting[which_fmt] = spec.name
            div = TIME_DIVISORS[scale]
            xmin, xmax = spec.start_s / div, spec.stop_s / div
            imin, imax = analyze.update_interactive_plot(
                [], fig, ax1z, ax2z, plot_customs, xmin, xmax, x_time, y_rf, y_dis, scale
            )
            chans, sel = input.which_plot[data_fmt].items(), input.which_range_selecting
            analyze.interactive_plot_analysis(
                formatted_fn, selected_df, sel, imin, imax, chans, which_fmt
            )
            relpath = f'interactive/{which_fmt}_{spec.name}'
            ev.cap.figures[relpath] = _axes_payload(fig, (ax1z, ax2z))

        ev.set_stage('analysis')

    return scripted_interactive_plot


def _axes_payload(fig: Figure, keep: tuple[Axes, ...]) -> tuple[dict[str, np.ndarray], dict]:
    """figure_payload of fig cut down to the keep axes, renumbered a0, a1, ... in keep order."""
    arrays, meta = figure_payload(fig)
    idx = [fig.axes.index(ax) for ax in keep]
    out = {}
    for new, old in enumerate(idx):
        prefix = f'a{old}.'
        for key, arr in arrays.items():
            if key.startswith(prefix):
                out[f'a{new}.{key[len(prefix) :]}'] = arr
    return out, {**meta, 'axes': [meta['axes'][i] for i in idx]}


def _reset_pyplot() -> None:
    """Close every figure and go back to matplotlib's built-in rc, the backend stays put."""
    plt.close('all')
    matplotlib.rcdefaults()
