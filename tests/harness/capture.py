"""Capture of one harness run: saved figures as arrays plus meta, new or changed CSVs, and events.

Shapes below: n = points in a line, k = offsets in a collection, s = segments in a LineCollection,
m = points over all segments of one LineCollection stacked.
"""

import gzip
import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import matplotlib as mpl
import numpy as np
from matplotlib.axes import Axes
from matplotlib.collections import LineCollection
from matplotlib.colors import to_hex
from matplotlib.figure import Figure

from tests.harness.compare import EVENTS_NAME
from tests.harness.scenarios import REPO

# CSVs at or above this size get stored gzipped
GZIP_MIN_BYTES = 256 * 1024

# marks our wrapper so a second install fails instead of stacking two hooks
_HOOK_FLAG = '_harness_capture_hook'


@dataclass
class Capture:
    """Everything one scenario run produced, keyed by path relative to the workdir."""

    # relpath -> (arrays, meta) as figure_payload returns them
    figures: dict[str, tuple[dict[str, np.ndarray], dict]] = field(default_factory=dict)
    csvs: dict[str, bytes] = field(default_factory=dict)  # relpath -> verbatim bytes
    events: list[dict] = field(default_factory=list)  # popups, warnings, and exceptions in order


def _float_array(values: object) -> np.ndarray:
    """float64 copy with masked entries turned into nan."""
    return np.ma.asarray(values, dtype=np.float64).filled(np.nan)


def figure_payload(fig: Figure) -> tuple[dict[str, np.ndarray], dict]:
    """Pull the plotted numbers and the styling out of a figure.

    Args:
        fig: figure to read, in any state after drawing calls.

    Returns:
        arrays keyed `a{i}.l{j}.x` style (see plan 2.3), and a JSON-safe meta dict.
    """
    arrays = {}
    axes_meta = []
    for i, ax in enumerate(fig.axes):
        for j, line in enumerate(ax.get_lines()):
            arrays[f'a{i}.l{j}.x'] = _float_array(line.get_xdata())  # (n,)
            arrays[f'a{i}.l{j}.y'] = _float_array(line.get_ydata())  # (n,)

        for k, coll in enumerate(ax.collections):
            arrays[f'a{i}.c{k}.offsets'] = _float_array(coll.get_offsets()).reshape(-1, 2)  # (k, 2)
            if not isinstance(coll, LineCollection):
                continue
            segs = [_float_array(s).reshape(-1, 2) for s in coll.get_segments()]
            stacked = np.concatenate(segs) if segs else np.empty((0, 2))  # (m, 2)
            arrays[f'a{i}.c{k}.segs'] = stacked
            arrays[f'a{i}.c{k}.seglen'] = np.array([len(s) for s in segs], dtype=np.int64)  # (s,)

        arrays[f'a{i}.xlim'] = np.array(ax.get_xlim(), dtype=np.float64)  # (2,)
        arrays[f'a{i}.ylim'] = np.array(ax.get_ylim(), dtype=np.float64)  # (2,)
        axes_meta.append(_axes_meta(ax))

    meta = {
        'axes': axes_meta,
        'fig_legends': [[t.get_text() for t in leg.get_texts()] for leg in fig.legends],
        'suptitle': fig.get_suptitle(),
    }
    return arrays, meta


def _axes_meta(ax: Axes) -> dict:
    """Labels, scales, per-line style, and artist counts of one axes."""
    legend = ax.get_legend()
    lines = [
        {
            'label': line.get_label(),
            'marker': str(line.get_marker()),
            'linestyle': line.get_linestyle(),
            'color': to_hex(line.get_color(), keep_alpha=True),
            'markerfacecolor': to_hex(line.get_markerfacecolor(), keep_alpha=True),
            'markeredgecolor': to_hex(line.get_markeredgecolor(), keep_alpha=True),
            'markersize': float(line.get_markersize()),
        }
        for line in ax.get_lines()
    ]
    collections = [
        {
            'type': type(coll).__name__,
            'edgecolors': [to_hex(c, keep_alpha=True) for c in coll.get_edgecolor()],
        }
        for coll in ax.collections
    ]
    return {
        'title': ax.get_title(),
        'xlabel': ax.get_xlabel(),
        'ylabel': ax.get_ylabel(),
        'xscale': ax.get_xscale(),
        'yscale': ax.get_yscale(),
        'legend': None if legend is None else [t.get_text() for t in legend.get_texts()],
        'texts': [t.get_text() for t in ax.texts],
        'lines': lines,
        'collections': collections,
        'containers': [type(c).__name__ for c in ax.containers],
        'counts': {
            'lines': len(ax.lines),
            'collections': len(ax.collections),
            'patches': len(ax.patches),
            'images': len(ax.images),
            'texts': len(ax.texts),
            'containers': len(ax.containers),
        },
    }


def dump_figure(fig: Figure, relpath: str, cap: Capture) -> None:
    """Store the payload of fig under relpath. A later dump of the same path replaces it.

    Args:
        fig: figure to read.
        relpath: posix path relative to the workdir, as the figure was saved.
        cap: capture to write into.
    """
    cap.figures[relpath] = figure_payload(fig)


def _saved_relpath(fname: object, fmt_kwarg: str | None) -> str:
    """Workdir-relative posix path of a savefig target, with the suffix matplotlib would add."""
    if not isinstance(fname, (str, os.PathLike)):
        raise TypeError(f'savefig hook only handles file paths, got {type(fname).__name__}')

    path = Path(fname)
    # same rule as print_figure: no format kwarg and no suffix means rc format gets appended
    if fmt_kwarg is None and not path.suffix:
        path = path.with_name(f'{path.name}.{mpl.rcParams["savefig.format"]}')
    cwd = Path.cwd().resolve()
    full = (path if path.is_absolute() else cwd / path).resolve()
    if not full.is_relative_to(cwd):
        raise ValueError(f'figure saved outside the workdir {cwd}: {full}')
    return full.relative_to(cwd).as_posix()


def install_savefig_hook(cap: Capture) -> Callable[[], None]:
    """Wrap Figure.savefig so each save also dumps the figure into cap.

    Paths are taken relative to the cwd at save time, so call this inside the workdir chdir.
    pyplot savefig goes through Figure.savefig, so both get caught.

    Args:
        cap: capture that receives every saved figure.

    Returns:
        uninstall fn that puts the original savefig back. Call it in a finally.

    Raises:
        RuntimeError: if a capture hook is already installed.
    """
    original = Figure.savefig
    if getattr(original, _HOOK_FLAG, False):
        raise RuntimeError(f'savefig capture hook already installed: {original!r}')

    def savefig(self: Figure, fname: object, *args: object, **kwargs: object) -> None:
        original(self, fname, *args, **kwargs)
        fmt = kwargs.get('format')
        relpath = _saved_relpath(fname, fmt)
        dpi = kwargs.get('dpi') or mpl.rcParams['savefig.dpi']
        dump_figure(self, relpath, cap)
        cap.figures[relpath][1]['savefig'] = {
            'format': fmt or Path(relpath).suffix.lstrip('.'),
            'dpi': float(self.dpi if dpi == 'figure' else dpi),
        }

    setattr(savefig, _HOOK_FLAG, True)
    Figure.savefig = savefig

    def uninstall() -> None:
        Figure.savefig = original

    return uninstall


def add_event(cap: Capture, event: dict, workdir: Path) -> None:
    """Append an event with absolute workdir and repo paths in its text swapped for placeholders.

    Args:
        cap: capture to append to.
        event: dict with at least 'stage' and 'kind'. String values get the path swap.
        workdir: workdir of this run, replaced by <WORKDIR>.

    Raises:
        ValueError: if event lacks 'stage' or 'kind'.
    """
    missing = {'stage', 'kind'} - event.keys()
    if missing:
        raise ValueError(f'event needs stage and kind, missing {sorted(missing)}: {event}')

    swaps = _path_forms(workdir, '<WORKDIR>') + _path_forms(REPO, '<REPO>')
    # longest first so a workdir inside the repo gets its own placeholder
    swaps.sort(key=lambda pair: len(pair[0]), reverse=True)
    clean = {}
    for key, value in event.items():
        if isinstance(value, str):
            for old, new in swaps:
                value = value.replace(old, new)
        clean[key] = value
    cap.events.append(clean)


def _path_forms(path: Path, placeholder: str) -> list[tuple[str, str]]:
    """Spellings of path that can show up in messages: native, posix, and repr-escaped."""
    forms = set()
    for p in {Path(path), Path(path).resolve()}:
        forms |= {str(p), p.as_posix(), str(p).replace('\\', '\\\\')}
    return [(f, placeholder) for f in forms]


def snapshot(root: Path) -> dict[str, str]:
    """sha256 of every file under root, keyed by posix path relative to root."""
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f'snapshot root is not a directory: {root}')
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob('*'))
        if p.is_file()
    }


def collect_csvs(root: Path, before: dict[str, str], cap: Capture) -> None:
    """Copy into cap every CSV under root that is new or changed since the before snapshot.

    Args:
        root: workdir of the run.
        before: snapshot(root) taken right after seeding.
        cap: capture that gets relpath -> verbatim bytes.

    Raises:
        ValueError: if before is empty, since a seeded workdir always holds files.
    """
    if not before:
        raise ValueError(f'empty before-snapshot for {root}, seeding or snapshot went wrong')

    for relpath, digest in snapshot(root).items():
        if not relpath.lower().endswith('.csv') or before.get(relpath) == digest:
            continue
        cap.csvs[relpath] = (Path(root) / relpath).read_bytes()


def write_capture(cap: Capture, out: Path) -> None:
    """Write cap in the golden blob layout (no manifest) under out, one dir per scenario.

    Figures go to `<relpath>.npz` plus `<relpath>.json`, CSVs to `<relpath>` or `<relpath>.gz`
    from GZIP_MIN_BYTES up, and events to EVENTS_NAME.

    Args:
        cap: capture of one scenario run.
        out: scenario dir to create, must be missing or empty.

    Raises:
        FileExistsError: if out already holds anything, so a golden never gets overwritten.
    """
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f'capture output dir is not empty: {out}')

    for relpath, (arrays, meta) in cap.figures.items():
        base = out / relpath
        base.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(f'{base}.npz', **{k: arrays[k] for k in sorted(arrays)})
        Path(f'{base}.json').write_text(json.dumps(meta, sort_keys=True, indent=1), 'utf-8')

    for relpath, data in cap.csvs.items():
        dest = out / relpath
        dest.parent.mkdir(parents=True, exist_ok=True)
        if len(data) < GZIP_MIN_BYTES:
            dest.write_bytes(data)
        else:
            Path(f'{dest}.gz').write_bytes(gzip.compress(data, mtime=0))

    out.mkdir(parents=True, exist_ok=True)
    events = json.dumps(cap.events, sort_keys=True, indent=1)
    (out / EVENTS_NAME).write_text(events, 'utf-8')
