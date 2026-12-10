"""Self-tests of the golden comparator and its gates, on tiny synthetic goldens in tmp_path.

Shapes: n = points of the synthetic figure line, r = data rows of the synthetic CSV.
"""

import json
from pathlib import Path

import numpy as np
import pytest

from tests.harness import compare
from tests.harness.capture import Capture, write_capture
from tests.harness.compare import (
    EXPECT_EXACT_ENV,
    STAGES,
    Golden,
    Report,
    artifact_sha256,
    assert_gate,
    compare_run,
    env_versions,
    exact_mode,
    load_version,
    stage_of,
)
from tests.harness.scenarios import SCENARIOS

SCN = 'S1'
VERSION = 'v0'
N_POINTS = 50  # points on the synthetic line
FIG = 'qcmd-plots/frequency_plot.png'  # matches the freq and time quantity rules
CSV = 'raw_data/data.csv'  # columns match the time, freq, and dis rules
EXTRA_CSV = 'raw_data/extra.csv'
PERTURB = 1 + 1e-6
CHANGED_CELL = ('15000001.37', '15000001.38')

# synthetic version pair for UNIT_CHANGES, dis_1 goes from 1e-6 plot units to absolute D
UNIT_PAIR = ('va', 'vb')
UNIT_SLIP = 1e6
LISTED = (f'{SCN}/{CSV}:dis_1', 'dis_plot', 'dis_abs', ('DEV-1', 'DEV-2'))
BOGUS = (f'{SCN}/{CSV}:nope', 'dis_plot', 'dis_abs', ('DEV-1',))
LIMIT = (f'{SCN}/{FIG}:a0.ylim', 'dis_plot', 'dis_abs', ('DEV-1',))

# fix-pass ids whose golden effect the plan lists, each needs a scenario that guards it.
# B46 is left out, its effect is the Linux strict xfail flip and not a golden row
EFFECT_IDS = (
    'B01',
    'B02',
    'B07',
    'B08',
    'B09',
    'B11',
    'B12',
    'B17',
    'B51',
    'R3',
    'R11',
    'R12',
    'R13',
)


@pytest.fixture(autouse=True)
def _no_exact_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without PYQCM_EXPECT_EXACT, so a CI value cannot leak in."""
    monkeypatch.delenv(EXPECT_EXACT_ENV, raising=False)


def _csv_bytes() -> bytes:
    rows = ['Time,freq_1,dis_1']
    rows += [f'{i},{15000000 + i}.37,{1 + i / 10}e-4' for i in range(1, 6)]
    return ('\n'.join(rows) + '\n').encode()


def _capture(extra_csv: bool = False) -> Capture:
    """One figure, one CSV (plus an optional second), and an empty event log."""
    x = np.linspace(1.0, 100.0, N_POINTS)  # (n,)
    arrays = {
        'a0.l0.x': x,
        'a0.l0.y': -2.5 * x,  # (n,)
        'a0.xlim': np.array([0.0, 101.0]),  # (2,)
        'a0.ylim': np.array([-260.0, 0.0]),  # (2,)
    }
    meta = {'axes': [{'title': 'freq'}]}
    csvs = {CSV: _csv_bytes()}
    if extra_csv:
        csvs[EXTRA_CSV] = _csv_bytes()
    return Capture(figures={FIG: (arrays, meta)}, csvs=csvs, events=[])


def _perturbed_array() -> Capture:
    cap = _capture()
    cap.figures[FIG][0]['a0.l0.y'][10] *= PERTURB
    return cap


def _changed_csv() -> Capture:
    cap = _capture()
    old, new = CHANGED_CELL
    cap.csvs[CSV] = cap.csvs[CSV].replace(old.encode(), new.encode())
    return cap


def _scaled_csv(cols: set[str]) -> Capture:
    """The base capture with the named CSV columns times UNIT_SLIP."""
    cap = _capture()
    lines = cap.csvs[CSV].decode().splitlines()
    head = lines[0].split(',')
    rows = [head]
    for line in lines[1:]:
        cells = line.split(',')
        rows.append([repr(float(c) * UNIT_SLIP) if h in cols else c for h, c in zip(head, cells)])
    cap.csvs[CSV] = ('\n'.join(','.join(r) for r in rows) + '\n').encode()
    return cap


def _write_golden(root: Path, cap: Capture, exact: bool, version: str = VERSION) -> None:
    """Write cap as a golden version of scenario S1 with a manifest that load_version accepts."""
    created = env_versions()
    if not exact:
        created['numpy'] = '0.0.0'

    vdir = root / version
    write_capture(cap, vdir / SCN)
    arts = {}
    for relpath in cap.figures:
        arts[relpath] = 'figure'
    for relpath in cap.csvs:
        arts[relpath] = 'csv'
    arts[compare.EVENTS_NAME] = 'events'

    manifest = {
        'version': version,
        'created_with': created,
        'scenarios': [SCN],
        'artifacts': {
            f'{SCN}/{relpath}': {
                'stage': stage_of(relpath),
                'kind': kind,
                'sha256': artifact_sha256(vdir / SCN / relpath, kind),
                'ref': None,
            }
            for relpath, kind in arts.items()
        },
    }
    (vdir / compare.MANIFEST_NAME).write_text(json.dumps(manifest), encoding='utf-8')


def _setup(
    tmp_path: Path, run_cap: Capture, golden_cap: Capture | None = None, exact: bool = True
) -> tuple[Golden, Path]:
    """Golden v0 from golden_cap and a run dir from run_cap, both under tmp_path."""
    _write_golden(tmp_path / 'golden', golden_cap or _capture(), exact)
    write_capture(run_cap, tmp_path / 'run' / SCN)
    golden = load_version(tmp_path / 'golden', VERSION, [SCN])
    return golden, tmp_path / 'run'


def _report(golden: Golden, run: Path, waivers: dict | None = None) -> Report:
    return compare_run(run, golden, SCN, set(STAGES), waivers or {})


@pytest.mark.parametrize('exact', [True, False])
def test_gate_identical_run_passes_with_counts(tmp_path: Path, exact: bool) -> None:
    golden, run = _setup(tmp_path, _capture(), exact=exact)
    report = _report(golden, run)

    assert_gate(report)
    assert report.exact is exact
    assert report.files_compared > 0
    assert report.arrays_compared > 0


@pytest.mark.parametrize('exact', [True, False])
def test_gate_array_off_by_1e6_fails(tmp_path: Path, exact: bool) -> None:
    golden, run = _setup(tmp_path, _perturbed_array(), exact=exact)

    with pytest.raises(AssertionError, match='frequency_plot.png:a0.l0.y'):
        assert_gate(_report(golden, run))


def test_gate_csv_digit_change_fails_exact(tmp_path: Path) -> None:
    golden, run = _setup(tmp_path, _changed_csv())
    report = _report(golden, run)

    assert report.exact
    with pytest.raises(AssertionError, match='raw_data/data.csv:freq_1'):
        assert_gate(report)


def test_gate_always_equal_comparator_fails_through_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden, run = _setup(tmp_path, _perturbed_array())
    monkeypatch.setattr(compare, '_compare_array', lambda *args, **kwargs: None)
    monkeypatch.setattr(compare, '_compare_csv', lambda *args, **kwargs: [])
    report = _report(golden, run)

    assert not report.rows  # the broken comparator hid the real difference
    with pytest.raises(AssertionError, match='canary'):
        assert_gate(report)


def test_gate_always_equal_artifact_compare_fails_through_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden, run = _setup(tmp_path, _perturbed_array())
    monkeypatch.setattr(compare, '_compare_artifact', lambda *args, **kwargs: ([], 1))
    report = _report(golden, run)

    assert not report.rows  # the broken comparator hid the real difference
    with pytest.raises(AssertionError, match='canary'):
        assert_gate(report)


def test_gate_loader_with_no_artifacts_fails_count_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    golden, run = _setup(tmp_path, _capture())
    monkeypatch.setattr(compare, '_artifacts', lambda src, scenario: {})

    with pytest.raises(AssertionError, match='0 files compared'):
        assert_gate(_report(golden, run))


def test_gate_stale_waiver_fails(tmp_path: Path) -> None:
    golden, run = _setup(tmp_path, _capture())
    waivers = {'DEV-1': {'keys': [f'{SCN}/{FIG}:a0.l0.y'], 'removed': [], 'added': []}}

    with pytest.raises(AssertionError, match='stale waiver'):
        assert_gate(_report(golden, run, waivers))


@pytest.mark.parametrize('status', ['removed', 'added'])
def test_gate_removed_or_added_artifact_fails_unless_waived(tmp_path: Path, status: str) -> None:
    has_extra = status == 'removed'
    golden, run = _setup(
        tmp_path, _capture(extra_csv=not has_extra), golden_cap=_capture(extra_csv=has_extra)
    )

    with pytest.raises(AssertionError, match=status):
        assert_gate(_report(golden, run))

    waiver = {'keys': [], 'removed': [], 'added': [], status: [f'{SCN}/{EXTRA_CSV}']}
    assert_gate(_report(golden, run, {'DEV-1': waiver}))


@pytest.mark.parametrize('key', ['numpy', 'platform'])
def test_exact_mode_flips_when_a_version_differs(key: str) -> None:
    manifest = {'created_with': env_versions()}
    assert exact_mode(manifest)

    manifest['created_with'][key] = 'other'
    assert not exact_mode(manifest)


def test_exact_mode_expect_flag_fails_on_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EXPECT_EXACT_ENV, '1')
    assert exact_mode({'created_with': env_versions()})

    off = {'created_with': {**env_versions(), 'numpy': 'other'}}
    with pytest.raises(AssertionError, match=EXPECT_EXACT_ENV):
        exact_mode(off)

    # 0 forces toleranced even when the env matches
    monkeypatch.setenv(EXPECT_EXACT_ENV, '0')
    assert not exact_mode({'created_with': env_versions()})


@pytest.mark.parametrize('exact', [True, False])
def test_quantity_key_without_rule_raises(tmp_path: Path, exact: bool) -> None:
    x = np.linspace(1.0, 100.0, N_POINTS)  # (n,)
    arrays = {'a0.l0.x': x, 'a0.l0.y': 2.0 * x}
    cap = Capture(figures={'qcmd-plots/mystery_plot.png': (arrays, {})}, csvs={}, events=[])
    golden, run = _setup(tmp_path, cap, golden_cap=cap, exact=exact)

    with pytest.raises(ValueError, match='QUANTITY_RULES'):
        _report(golden, run)


@pytest.mark.parametrize(
    ('entries', 'ref_cols', 'new_cols', 'error'),
    [
        ([LISTED], {'dis_1'}, set(), None),
        ([], {'dis_1'}, set(), 'dis_abs range'),
        ([LISTED, BOGUS], {'dis_1'}, set(), 'match no changed key'),
        ([LISTED, LISTED], {'dis_1'}, set(), 'twice'),
        ([LISTED], {'dis_1', 'freq_1'}, set(), 'freq range'),
        ([LISTED], {'dis_1'}, {'dis_1'}, r'dis_1 \(new\)'),
        ([LISTED, LIMIT], {'dis_1'}, set(), 'axis limit'),
    ],
    ids=['passes', 'dropped', 'bogus', 'duplicate', 'unlisted_ref', 'listed_new', 'limit'],
)
def test_unit_changes_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entries: list,
    ref_cols: set[str],
    new_cols: set[str],
    error: str | None,
) -> None:
    """A listed unit change gives a units row with its DEV IDs, and every break raises."""
    root = tmp_path / 'golden'
    _write_golden(root, _scaled_csv(ref_cols), True, UNIT_PAIR[0])
    _write_golden(root, _scaled_csv(new_cols), True, UNIT_PAIR[1])
    ref = load_version(root, UNIT_PAIR[0], [SCN])
    new = load_version(root, UNIT_PAIR[1], [SCN])
    monkeypatch.setitem(compare.UNIT_CHANGES, UNIT_PAIR, entries)

    if error is not None:
        with pytest.raises(ValueError, match=error):
            compare.diff_versions(ref, new)
        return

    rows = compare.diff_versions(ref, new)
    assert [(r.anchor, r.status, r.waiver) for r in rows] == [(LISTED[0], 'units', 'DEV-1,DEV-2')]


def test_scenarios_cover_guards() -> None:
    guarded = {g for scn in SCENARIOS for g in scn.guards}
    missing = [i for i in EFFECT_IDS if i not in guarded]
    assert not missing, f'no scenario guards {missing}'
