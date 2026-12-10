"""Legacy modeling and analysis on odd saved-range states, in a seeded tmp workdir.

Shapes: r = rows of the synthetic QCM-I file.
"""

import dataclasses
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pytest

from main import Input
from src import Exceptions, modeling
from src.frozen_workdir import STATS_FILE_HEADERS, seed_output_files
from tests.harness.capture import Capture
from tests.harness.legacy import _build_input, _drive, _recording
from tests.harness.scenarios import SCENARIOS
from tests.harness.workdir import chdir, seed_workdir

RF_FILE = 'clean_all_stats_rf.csv'
DIS_FILE = 'clean_all_stats_dis.csv'
MODELING_DIR = Path('qcmd-plots/modeling')
NO_RANGES_MSG = 'No saved ranges'
SOURCE = 'synthetic.csv'  # data_source column of the made-up rows
OVERTONE_NAMES = {1: 'fundamental', 3: '3rd', 5: '5th', 7: '7th', 9: '9th', 11: '11th', 13: '13th'}

N_ROWS = 20  # rows of the synthetic QCM-I file
TIME_STEP_S = 10.0
BASELINE_END_S = 50  # baseline is the first rows of the run
EMPTY_OV = 11  # overtone with no data in the synthetic file
SYNTH_FILE = 'synthetic_qcmi.csv'

# (stats state, labels the models should output). a list is rows to write, a str is a file state.
# each row group is (range_name, overtones)
STATS_CASES = {
    'two_selections': ([('a', (3, 5, 7)), ('b', (3, 9))], ['a', 'b']),
    'blank_name_rows': ([('a', (3, 5, 7)), ('', (3, 9))], ['a']),
    'missing_file': ('missing', None),
    'zero_byte_file': ('empty', None),
    'header_only_file': ('header_only', None),
}


def _stat_rows(kind: str, groups: list[tuple[str, tuple[int, ...]]]) -> str:
    """Body lines of a stats csv, one row per overtone of each group, made-up numbers."""
    suffix = 'freq' if kind == 'rf' else 'dis'
    lines = []
    for label, overtones in groups:
        for n in overtones:
            avg, std = -100.0 * n, 1.5
            lines.append(
                f'{OVERTONE_NAMES[n]}_{suffix},{avg},{std},{avg},{label},10.0,20.0,{SOURCE}'
            )
    return ''.join(f'{line}\n' for line in lines)


def _write_stats(root: Path, state: list | str) -> None:
    """Put the clean rf and dis stats files into the state a case asks for."""
    seed_output_files(root)
    for fn, kind in ((RF_FILE, 'rf'), (DIS_FILE, 'dis')):
        path = root / 'selected_ranges' / fn
        if state == 'missing':
            path.unlink()
        elif state == 'empty':
            path.write_bytes(b'')
        elif state != 'header_only':
            path.write_text(STATS_FILE_HEADERS[fn] + '\n' + _stat_rows(kind, state))


def _base_scenario():
    """Scenario G02 is the QCM-I theoretical one, the tests start from its seeding."""
    return next(s for s in SCENARIOS if s.name == 'G02')


@pytest.fixture(autouse=True)
def _close_figures():
    yield
    plt.close('all')


@pytest.mark.parametrize('case', list(STATS_CASES))
def test_models_handle_saved_ranges(case: str, tmp_path: Path) -> None:
    """Sauerbrey and averages run per label, and raise a clear error when no range exists."""
    state, labels = STATS_CASES[case]
    seed_workdir(_base_scenario(), tmp_path)
    cap = Capture()

    with _recording(_base_scenario(), cap, tmp_path, 'models'), chdir(tmp_path):
        _write_stats(tmp_path, state)
        if labels is None:
            for run in (lambda: modeling.sauerbrey(True), modeling.avgs_analysis):
                with pytest.raises(ValueError, match=NO_RANGES_MSG):
                    run()
            return

        modeling.sauerbrey(True)
        modeling.avgs_analysis()
        for prefix in ('Sauerbrey_fit_range_', 'Avg_Df_range_', 'Avg_Dd_range_'):
            made = sorted(p.name.split('.')[0] for p in MODELING_DIR.glob(f'{prefix}*'))
            assert made == sorted(f'{prefix}{label}' for label in labels)
        out = pd.read_csv('selected_ranges/sauerbrey_output.csv')
        assert sorted(out['range_name'].unique()) == sorted(labels)
        for label, overtones in state:
            if label:
                got = sorted(out.loc[out['range_name'] == label, 'overtone'])
                assert got == sorted(overtones)


def _write_synthetic_qcmi(path: Path) -> None:
    """QCM-I style csv with all overtones filled except EMPTY_OV, which is blank in every row."""
    r = np.arange(N_ROWS)
    data = {'Channel A QCM Time [sec]': TIME_STEP_S * r}
    for n in OVERTONE_NAMES:
        if n == 1:
            f_col = 'Channel A Fundamental Frequency [Hz]'
            d_col = 'Channel A Fundamental Dissipation [ ]'
        else:
            f_col = f'Channel A {n}. Overtone [Hz]'
            d_col = f'Channel A {n}. Dissipation  [ ]'
        data[f_col] = n * 5e6 - 2.0 * n * r  # (r,)
        data[d_col] = 1e-6 * n + 1e-8 * r  # (r,)
        if n == EMPTY_OV:
            data[f_col] = np.full(N_ROWS, np.nan)  # (r,)
            data[d_col] = np.full(N_ROWS, np.nan)  # (r,)
    pd.DataFrame(data).to_csv(path, index=False)


def test_analysis_stops_on_empty_overtone(tmp_path: Path) -> None:
    """An empty selected overtone gives one popup and AnalysisAbortedException, no IndexError."""
    scn = dataclasses.replace(
        _base_scenario(),
        raw_channels=(),
        raw_plots=False,
        clean_channels=('3rd_freq', '3rd_dis', '11th_freq', '11th_dis'),
        rel_t0=0,
        rel_tf=BASELINE_END_S,
        interactive_fmt=None,
        ranges=(),
        models=(),
    )
    seed_workdir(scn, tmp_path)
    synth = tmp_path / SYNTH_FILE
    _write_synthetic_qcmi(synth)

    inp = _build_input(Input, scn)
    inp.file = str(synth)
    cap = Capture()
    with _recording(scn, cap, tmp_path, 'run') as ev, chdir(tmp_path):
        _drive(scn, inp, ev)
        ev.flush()

    errors = [e for e in cap.events if e['kind'] == 'error']
    raised = [e['type'] for e in cap.events if e['kind'] == 'exception']
    assert len(errors) == 1
    assert '11th' in errors[0]['text']
    assert raised == [Exceptions.AnalysisAbortedException.__name__]
