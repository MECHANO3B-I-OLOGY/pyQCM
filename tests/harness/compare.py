"""Golden manifests, exact and toleranced comparison, diff rows, and the parity gates.

A version dir (tests/golden/v<N>) and a run dir share one layout, <dir>/<scenario>/<relpath>. A
figure is <relpath>.npz plus <relpath>.json, a CSV is <relpath> or <relpath>.gz, and the event log
is events.json. Rule and waiver keys glob case-sensitively on <scenario>/<relpath>:<key>.

Shapes below: n = cells in one array, r = data rows of a CSV, m = points of a collection.
"""

import contextlib
import csv
import gzip
import hashlib
import importlib.metadata
import io
import json
import math
import os
import platform
import re
import sys
import tempfile
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from pathlib import Path

import numpy as np

from tests.harness.scenarios import SCENARIOS, TIME_DIVISORS

# installed versions that must match the golden's created_with for exact mode
KEYED_PACKAGES = ('numpy', 'pandas', 'scipy', 'matplotlib', 'openpyxl', 'xlrd')
EXPECT_EXACT_ENV = 'PYQCM_EXPECT_EXACT'
MANIFEST_NAME = 'manifest.json'
EVENTS_NAME = 'events.json'

STAGES = ('format', 'figures', 'derivatives', 'offsets', 'stats', 'interactive', 'models', 'events')

# first match wins, so the specific qcmd-plots paths sit above the catch for figures
_STAGE_BY_PATH = (
    ('raw_data/*.csv', 'format'),
    ('qcmd-plots/modeling/*', 'models'),
    ('qcmd-plots/*_derivatives.csv', 'derivatives'),
    ('qcmd-plots/*', 'figures'),
    ('offset_data/*', 'offsets'),
    ('selected_ranges/auto_offsets.csv', 'offsets'),
    ('selected_ranges/*_all_stats_*', 'stats'),
    ('selected_ranges/*_output.csv', 'models'),
    ('interactive/*', 'interactive'),
    (EVENTS_NAME, 'events'),
)

# event stage -> harness stage, model:<name> events go to models. seeding formats a pre_format
# input, so its popups and warnings count as format
_EVENT_STAGES = {
    'seed': 'format',
    'format': 'format',
    'analysis': 'figures',
    'derivatives': 'derivatives',
    'interactive': 'interactive',
}

# quantity -> (atol, rtol). derivative atol is per second, times the scenario's time divisor
TOLERANCES: dict[str, tuple[float, float]] = {
    'freq': (5e-8, 1e-9),
    'freq_derivative': (5e-8, 1e-9),
    'dis_derivative': (5e-9, 1e-9),
    'dis_abs': (5e-15, 1e-9),
    'dis_plot': (5e-9, 1e-9),
    'time': (1e-9, 1e-9),
    'crystal_thickness': (0.0, 1e-7),
    'other': (1e-12, 1e-9),
}
DERIVATIVE_QUANTITIES = ('freq_derivative', 'dis_derivative')

# quantity -> (lo, hi) for the golden median |value| of a key, decades wide. outside it the
# units likely changed (1e6 dis scaling, a time divisor), so the compare raises
MAGNITUDES: dict[str, tuple[float, float]] = {
    'freq': (1e-6, 1e9),
    'freq_derivative': (1e-9, 1e7),
    'dis_derivative': (1e-9, 1e7),
    'dis_abs': (1e-18, 1e-2),
    'dis_plot': (1e-3, 1e8),
    'time': (1e-6, 1e7),
    'crystal_thickness': (1e-3, 1e9),
    'other': (1e-12, 1e6),
}

# autoscaled limits carry the noise of their data plus margins
LIMIT_ATOL_FACTOR = 10

# floats inside figure meta (marker sizes, dpi) in toleranced mode
META_QUANTITY = 'other'

# first match wins. figure arrays match as <scenario>/<relpath>:a<i>.<x|y>, CSV cells as
# <scenario>/<relpath>:<column>. no catch-all, an unmatched key raises.
# FORCED marks keys with no 2.6 quantity, mapped to the closest one for the owner to rule on
QUANTITY_RULES: list[tuple[str, str]] = [
    # interactive zoom axes, a0 freq and a1 dis. the raw frame never gets the 1e6 dis scaling
    ('*/interactive/*:a*.x', 'time'),
    ('*/interactive/*:a0.y', 'freq'),
    ('*/interactive/raw_*:a1.y', 'dis_abs'),
    ('*/interactive/*:a1.y', 'dis_plot'),
    # modeling figures, x is n or n^2 except thin film in liquid, where it is n * mean df
    ('*/qcmd-plots/modeling/crystal_thickness.*:a0.x', 'other'),
    ('*/qcmd-plots/modeling/crystal_thickness.*:a0.y', 'crystal_thickness'),
    ('*/qcmd-plots/modeling/thin_film_liquid_*:a0.x', 'freq'),
    ('*/qcmd-plots/modeling/*:a0.x', 'other'),
    ('*/qcmd-plots/modeling/Avg_Df_range_*:a0.y', 'freq'),
    ('*/qcmd-plots/modeling/Avg_Dd_range_*:a0.y', 'dis_abs'),
    ('*/qcmd-plots/modeling/Sauerbrey_fit_range_*:a0.y', 'freq'),
    ('*/qcmd-plots/modeling/thin_film_air_FREQ_*:a0.y', 'freq'),
    # FORCED: Sauerbrey mass is C * df / n, bandwidth shift is dD * f_n / 2 in Hz
    ('*/qcmd-plots/modeling/Sauerbrey_avgs_range_*:a0.y', 'freq'),
    ('*/qcmd-plots/modeling/thin_film_air_GAMMA_*:a0.y', 'freq'),
    ('*/qcmd-plots/modeling/thin_film_liquid_*:a0.y', 'freq'),
    # analysis figures, a1 of the multi-axis plot is the dis twin
    ('*/qcmd-plots/disp_V_freq_plot.*:a0.x', 'freq'),
    ('*/qcmd-plots/disp_V_freq_plot.*:a0.y', 'dis_plot'),
    ('*/qcmd-plots/freq_dis_V_time.*:a1.x', 'time'),
    ('*/qcmd-plots/*:a0.x', 'time'),
    ('*/qcmd-plots/derivative_deltaf_plot.*:a0.y', 'freq_derivative'),
    ('*/qcmd-plots/derivative_deltad_plot.*:a0.y', 'dis_derivative'),
    ('*/qcmd-plots/frequency_plot.*:a0.y', 'freq'),
    ('*/qcmd-plots/smoothed_deltaf_plot.*:a0.y', 'freq'),
    ('*/qcmd-plots/freq_dis_V_time.*:a0.y', 'freq'),
    ('*/qcmd-plots/RAW-resonant-freq-plot.*:a0.y', 'freq'),
    ('*/qcmd-plots/dissipation_plot.*:a0.y', 'dis_plot'),
    ('*/qcmd-plots/smoothed_deltad_plot.*:a0.y', 'dis_plot'),
    ('*/qcmd-plots/freq_dis_V_time.*:a1.y', 'dis_plot'),
    ('*/qcmd-plots/RAW-dissipation-plot.*:a0.y', 'dis_abs'),
    ('*/qcmd-plots/temp_vs_time_plot.*:a0.y', 'other'),
    # CSV columns
    ('*.csv:*Time*', 'time'),
    # every formatter writes absolute D, qsense theo and qsd inputs included
    ('*/raw_data/*.csv:*freq*', 'freq'),
    ('*/raw_data/*.csv:*dis*', 'dis_abs'),
    ('*/raw_data/*.csv:Temp', 'other'),
    # offsets are baseline means of the absolute raw columns
    ('*/offset_data/*.csv:*_freq', 'freq'),
    ('*/offset_data/*.csv:*_dis', 'dis_abs'),
    ('*/qcmd-plots/*_derivatives.csv:*_freq_derivative', 'freq_derivative'),
    ('*/qcmd-plots/*_derivatives.csv:*_dis_derivative', 'dis_derivative'),
    ('*/qcmd-plots/*_derivatives.csv:*_freq_smoothed', 'freq'),
    ('*/qcmd-plots/*_derivatives.csv:*_dis_smoothed', 'dis_plot'),
    # range stats divide the plotted dis back by 1e6
    ('*/selected_ranges/*_all_stats_*.csv:x_lower', 'time'),
    ('*/selected_ranges/*_all_stats_*.csv:x_upper', 'time'),
    ('*/selected_ranges/*_all_stats_rf.csv:Dfreq_*', 'freq'),
    ('*/selected_ranges/*_all_stats_dis.csv:Ddis_*', 'dis_abs'),
    ('*/selected_ranges/crystal_thickness_output.csv:overtone', 'other'),
    ('*/selected_ranges/crystal_thickness_output.csv:offset_vals', 'freq'),
    ('*/selected_ranges/crystal_thickness_output.csv:offset_vals_FIT', 'crystal_thickness'),
    ('*/selected_ranges/crystal_thickness_output.csv:crystal_thickness(mm)', 'crystal_thickness'),
    ('*/selected_ranges/sauerbrey_output.csv:overtone', 'other'),
    ('*/selected_ranges/sauerbrey_output.csv:avg_Df', 'freq'),
    ('*/selected_ranges/sauerbrey_output.csv:avg_Df_err', 'freq'),
    ('*/selected_ranges/sauerbrey_output.csv:avg_Df_FIT', 'other'),
    # FORCED: mass and its error are C * df / n, C is a constant or comes from f0
    ('*/selected_ranges/sauerbrey_output.csv:avg_Dm', 'freq'),
    ('*/selected_ranges/sauerbrey_output.csv:avg_Dm_err', 'freq'),
    ('*/selected_ranges/sauerbrey_output.csv:C', 'other'),
    ('*/selected_ranges/thin_film_air_output.csv:sq_overtones', 'other'),
    ('*/selected_ranges/thin_film_air_output.csv:delta_freqs_norm', 'freq'),
    ('*/selected_ranges/thin_film_air_output.csv:*_fit', 'other'),
    ('*/selected_ranges/thin_film_liquid_output.csv:n[*]Df', 'freq'),
    ('*/selected_ranges/thin_film_liquid_output.csv:bandwidth_shift_FIT', 'other'),
    # FORCED: bandwidth shift is dD * f_n / 2 in Hz
    ('*/selected_ranges/thin_film_air_output.csv:delta_gamma_norm', 'freq'),
    ('*/selected_ranges/thin_film_liquid_output.csv:bandwidth_shift', 'freq'),
]

_G06_RAW = 'G06/raw_data/Formatted-BSA.1mgml-1.280723-unprotected.csv'
_G08_QSD = 'G08/raw_data/Formatted-BSA.1mgml-1.280723_QSD.csv'
_OVERTONES = ('fundamental', '3rd', '5th', '7th', '9th', '11th', '13th')
_DIS_STATS = ('Ddis_average', 'Ddis_std_dev', 'Ddis_median')

_G06_DEVS = ('DEV-14',)
# the dis units change plus the row count or time-zero shift of the same runs
_G08_G09_DEVS = ('DEV-05', 'DEV-18')

# (ref version, new version) -> (exact key, ref quantity, new quantity, DEV IDs) for keys whose
# units changed on purpose. only diff_versions reads it, each side is checked in its own units
UNIT_CHANGES: dict[tuple[str, str], list[tuple[str, str, str, tuple[str, ...]]]] = {
    ('v0', 'v1'): [
        *[
            (f'G06/qcmd-plots/modeling/Avg_Dd_range_{r}.png:{a}', 'dis_plot', 'dis_abs', _G06_DEVS)
            for r in ('mid', 'late')
            for a in ('a0.c0.segs', 'a0.l0.y', 'a0.l1.y')
        ],
        *[(f'{_G06_RAW}:{n}_dis', 'dis_plot', 'dis_abs', _G06_DEVS) for n in _OVERTONES],
        *[
            (f'G06/selected_ranges/clean_all_stats_dis.csv:{c}', 'dis_plot', 'dis_abs', _G06_DEVS)
            for c in _DIS_STATS
        ],
        *[(f'{_G08_QSD}:{n}_dis', 'dis_plot', 'dis_abs', _G08_G09_DEVS) for n in _OVERTONES],
        *[
            (
                f'G09/selected_ranges/clean_all_stats_dis.csv:{c}',
                'dis_plot',
                'dis_abs',
                _G08_G09_DEVS,
            )
            for c in _DIS_STATS
        ],
    ],
}
# diff statuses a unit change may carry. nan, shape, or dtype on a listed key stays visible
_UNIT_STATUSES = ('changed',)

# CSV columns written at a fixed printed precision (%.8E model outputs, stats x bounds). a cell
# there also passes within 1 unit of its golden last printed digit
PRINTED_PRECISION_RULES = (
    '*/selected_ranges/*_output.csv:*',
    '*/selected_ranges/*_all_stats_*.csv:x_*',
)

# runtime canary scales one golden value by this, far above every rtol
CANARY_FACTOR = 1 + 1e-6

# tree_fingerprint covers these, the optional ones only when present
_FINGERPRINT_PATHS = ('src', 'main.py', 'tests/harness')
_FINGERPRINT_OPTIONAL = ('pyqcm',)

# figure array names from capture.figure_payload, seglen is an int count and never gets here
_FIG_KEY = re.compile(r'^(a\d+)\.(?:[lc]\d+\.)?(x|y|xlim|ylim|offsets|segs)$')
_NUM_TEXT = re.compile(r'[+-]?\d*(\.\d*)?(?:[eE]([+-]?\d+))?')

_WAIVER_FIELDS = {'keys', 'removed', 'added'}
_SCENARIO_BY_NAME = {s.name: s for s in SCENARIOS}


@dataclass
class Golden:
    """One loaded golden version.

    The manifest holds version, created_with, git_head, impl, scenarios, and artifacts, which maps
    '<scenario>/<relpath>' to {stage, kind, sha256, ref}. kind is figure, csv, or events. ref is
    None or '<version>/<scenario>/<relpath>' of an identical blob under root, stored once.
    """

    root: Path  # dir holding every v<N>
    version: str
    manifest: dict


@dataclass
class DiffRow:
    """One changed key, or one added or removed artifact."""

    scenario: str
    relpath: str
    key: str | None  # array name, CSV column, meta/<path>, header, rows, text, events, or None
    status: (
        str  # changed, units, nan, shape, dtype, header, text, meta, events, kind, added, removed
    )
    cells_changed: int = 0
    cells_total: int = 0
    max_abs: float = 0.0
    max_rel: float = 0.0
    sign: int = 0  # sign of the summed delta over changed cells
    quantity: str | None = None
    printed: bool = False  # printed-precision column, keep out of per-quantity tolerance maxima
    waiver: str | None = None  # DEV ID that covers this row

    @property
    def anchor(self) -> str:
        base = f'{self.scenario}/{self.relpath}'
        return base if self.key is None else f'{base}:{self.key}'


@dataclass
class Report:
    """Result of comparing one scenario run against its golden."""

    scenario: str
    version: str
    exact: bool
    stages: list[str]
    expected: dict[str, str]  # golden relpath -> kind, compared stages only
    files_compared: int
    arrays_compared: int
    stage_counts: dict[str, int]
    rows: list[DiffRow]
    stale: list[str]  # waiver entries that matched nothing
    canary: dict[str, str]  # array, csv -> '' when the perturbed copy was caught, else why not


def stage_of(relpath: str) -> str:
    """Harness stage of an artifact path.

    Args:
        relpath: artifact path relative to the scenario dir, forward slashes.

    Returns:
        One of STAGES.

    Raises:
        ValueError: if no path rule matches.
    """
    for pattern, stage in _STAGE_BY_PATH:
        if fnmatchcase(relpath, pattern):
            return stage
    raise ValueError(f'no stage rule matches artifact path {relpath!r}')


def env_versions() -> dict[str, str]:
    """Installed versions as a manifest's created_with.

    Only KEYED_PACKAGES and platform decide exact mode. python, cpu, and blas are recorded for
    diagnosis, since a different BLAS kernel or SIMD path can move ulps on the same versions.
    """
    out = {name: importlib.metadata.version(name) for name in KEYED_PACKAGES}
    out['python'] = platform.python_version()
    out['platform'] = sys.platform
    out['cpu'] = f'{platform.machine()} {platform.processor()}'.strip()
    out['blas'] = _blas_info()
    return out


def _blas_info() -> str:
    """BLAS and SIMD numpy was built for, as one line of text."""
    try:
        cfg = np.show_config(mode='dicts')  # numpy >= 1.26
    except TypeError:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            np.show_config()
        return ' '.join(buf.getvalue().split())

    blas = cfg['Build Dependencies']['blas']
    simd = cfg['SIMD Extensions']
    return f'{blas["name"]} {blas.get("version", "")} simd found {simd.get("found", [])}'


def git_head(repo: Path) -> str:
    """Commit hash HEAD points at, read from .git files so git never runs.

    Args:
        repo: repo root holding the .git dir.

    Returns:
        The commit hash, from a detached HEAD, a loose ref, or packed-refs.

    Raises:
        RuntimeError: if repo/.git is not a dir or HEAD's ref cannot be resolved.
    """
    git_dir = Path(repo) / '.git'
    if not git_dir.is_dir():
        raise RuntimeError(f'{git_dir} is not a directory, cannot read HEAD')

    head = (git_dir / 'HEAD').read_text(encoding='utf-8').strip()
    if not head.startswith('ref: '):
        return head

    ref = head.removeprefix('ref: ')
    loose = git_dir / ref
    if loose.is_file():
        return loose.read_text(encoding='utf-8').strip()
    packed = git_dir / 'packed-refs'
    if packed.is_file():
        for line in packed.read_text(encoding='utf-8').splitlines():
            if line.endswith(f' {ref}'):
                return line.split()[0]
    raise RuntimeError(f'cannot resolve {head!r} from {git_dir}')


def tree_fingerprint(repo: Path) -> str:
    """sha256 over the relpaths and bytes of the code a parity result depends on.

    Covers src/, main.py, tests/harness/, and pyqcm/ when present. __pycache__ is skipped, so
    running the code does not change the fingerprint. Uncommitted edits do change it.

    Args:
        repo: repo root.

    Returns:
        Hex digest.

    Raises:
        FileNotFoundError: if src/, main.py, or tests/harness/ is missing.
    """
    repo = Path(repo)
    files = []
    for name in (*_FINGERPRINT_PATHS, *_FINGERPRINT_OPTIONAL):
        p = repo / name
        if not p.exists():
            if name in _FINGERPRINT_OPTIONAL:
                continue
            raise FileNotFoundError(f'{p} is missing, cannot fingerprint the tree')
        if p.is_file():
            files.append(p)
            continue
        files += [f for f in p.rglob('*') if f.is_file() and '__pycache__' not in f.parts]

    h = hashlib.sha256()
    for f in sorted(files, key=lambda f: f.relative_to(repo).as_posix()):
        data = f.read_bytes()
        h.update(f'{f.relative_to(repo).as_posix()}\0{len(data)}\0'.encode())
        h.update(data)
    return h.hexdigest()


def exact_mode(manifest: dict) -> bool:
    """Whether this env matches the golden's packages and platform, so exact compare applies.

    PYQCM_EXPECT_EXACT=1 requires exact mode and 0 forces toleranced. Unset follows the env. CI sets
    0 because hosted runners pick their own OpenBLAS kernel, which moves the last bits.

    Args:
        manifest: golden manifest with a created_with dict.

    Returns:
        True for exact mode, False for toleranced.

    Raises:
        AssertionError: if PYQCM_EXPECT_EXACT=1 and the env differs from the golden.
        ValueError: if PYQCM_EXPECT_EXACT is set to anything but 0 or 1.
    """
    want = manifest['created_with']
    have = env_versions()
    keys = (*KEYED_PACKAGES, 'platform')
    off = {k: (want[k], have[k]) for k in keys if want[k] != have[k]}

    flag = os.environ.get(EXPECT_EXACT_ENV)
    if flag not in (None, '0', '1'):
        raise ValueError(f'{EXPECT_EXACT_ENV} must be 0 or 1, got {flag!r}')
    if flag == '1' and off:
        msg = f'{EXPECT_EXACT_ENV}=1 but the env differs from the golden (golden, installed): {off}'
        raise AssertionError(msg)
    if flag == '0':
        return False
    return not off


def load_version(golden_root: Path, version: str, scenario_names: list[str]) -> Golden:
    """Load a golden version, check its scenario list, and check every blob's sha256.

    Args:
        golden_root: dir holding every v<N>, normally tests/golden.
        version: version dir name, like 'v0'.
        scenario_names: names of every scenario in the matrix.

    Returns:
        The loaded golden.

    Raises:
        AssertionError: if the version dir is missing, its scenarios differ from scenario_names,
            or a blob's content does not match its manifest sha256.
        ValueError: if the manifest names another version.
    """
    golden_root = Path(golden_root)
    vdir = golden_root / version
    if not vdir.is_dir():
        raise AssertionError(f'golden version dir {vdir} does not exist')

    manifest = json.loads((vdir / MANIFEST_NAME).read_text(encoding='utf-8'))
    if manifest['version'] != version:
        raise ValueError(f'manifest in {vdir} says version {manifest["version"]!r}')
    if sorted(manifest['scenarios']) != sorted(scenario_names):
        msg = f'golden {version} scenarios {manifest["scenarios"]} != matrix {scenario_names}'
        raise AssertionError(msg)

    golden = Golden(golden_root, version, manifest)
    bad = []
    for key, entry in sorted(manifest['artifacts'].items()):
        scenario, _, relpath = key.partition('/')
        if artifact_sha256(_base(golden, scenario, relpath), entry['kind']) != entry['sha256']:
            bad.append(key)
    if bad:
        raise AssertionError(
            f'golden {version} blobs that differ from their manifest sha256: {bad}'
        )
    return golden


def artifact_sha256(base: Path, kind: str) -> str:
    """sha256 of an artifact's normalized content, as stored in the manifest.

    Args:
        base: artifact path without the .npz, .json, or .gz storage suffix.
        kind: figure, csv, or events.

    Returns:
        Hex digest.

    Raises:
        ValueError: if kind is unknown.
    """
    h = hashlib.sha256()
    if kind == 'csv':
        h.update(_read_text(_csv_path(base)).encode('utf-8'))
    elif kind == 'events':
        h.update(_read_text(Path(base)).encode('utf-8'))
    elif kind == 'figure':
        arrays, _ = _read_figure(base)
        for name in sorted(arrays):
            a = arrays[name]
            h.update(f'{name}|{a.dtype.str}|{a.shape}|'.encode())
            h.update(np.ascontiguousarray(a).tobytes())
        h.update(_read_text(Path(f'{base}.json')).encode('utf-8'))
    else:
        raise ValueError(f'unknown artifact kind {kind!r}')
    return h.hexdigest()


def compare_run(
    run_dir: Path,
    golden: Golden,
    scenario: str,
    stages: set[str],
    waivers: dict[str, dict[str, list[str]]],
) -> Report:
    """Compare one scenario of a run dir against the golden, in exact or toleranced mode.

    Args:
        run_dir: dir with one <scenario>/ subdir per captured scenario.
        golden: loaded golden version.
        scenario: scenario name.
        stages: implemented stages, only their artifacts and events are compared.
        waivers: DEV ID -> {keys, removed, added}, the waivers.json content.

    Returns:
        Report with counts, diff rows (waived ones tagged), stale waivers, and canary results.

    Raises:
        ValueError: on an unknown stage, a bad waiver, a numeric key with no quantity rule, or a
            golden key whose magnitude is outside its quantity's range.
    """
    stages = set(stages)
    unknown = stages - set(STAGES)
    if unknown:
        raise ValueError(f'unknown stages {sorted(unknown)}, expected some of {STAGES}')

    exact = exact_mode(golden.manifest)
    run_dir = Path(run_dir)
    want, rows, arrays, counts = _compare_scenario(golden, run_dir, scenario, stages, exact, {})

    every = _artifacts(golden, scenario).keys() | _artifacts(run_dir, scenario).keys()
    in_scope = {f'{scenario}/{r}' for r in every if stage_of(r) in stages}
    every = {f'{scenario}/{r}' for r in every}
    stale = _apply_waivers(rows, waivers, scenario, every, in_scope)

    return Report(
        scenario=scenario,
        version=golden.version,
        exact=exact,
        stages=sorted(stages),
        expected=want,
        files_compared=sum(counts.values()),
        arrays_compared=arrays,
        stage_counts=counts,
        rows=rows,
        stale=stale,
        canary=_canary(golden, scenario, exact),
    )


def assert_gate(report: Report) -> None:
    """Fail unless the counts, canary, waivers, and every non-waived key pass.

    Waived rows are printed with their DEV ID, sign, and max deltas.

    Args:
        report: output of compare_run.

    Raises:
        AssertionError: listing every problem found.
    """
    problems = []
    if report.files_compared == 0:
        problems.append('0 files compared')
    if 'figure' in report.expected.values() and report.arrays_compared == 0:
        problems.append('0 arrays compared but the golden has figures')
    for stage in sorted({stage_of(r) for r in report.expected}):
        if report.stage_counts[stage] == 0:
            problems.append(f'stage {stage} compared 0 artifacts')
    for name, why in sorted(report.canary.items()):
        if why:
            problems.append(f'{name} canary: {why}')
    if set(report.canary) != {'array', 'csv'}:
        problems.append(f'canary ran for {sorted(report.canary)}, expected array and csv')
    problems += [f'stale waiver {s}' for s in report.stale]

    for row in report.rows:
        if row.waiver is not None:
            print(f'waived {row.waiver}: {_fmt_row(row)}')
    problems += [f'mismatch {_fmt_row(r)}' for r in report.rows if r.waiver is None]

    if problems:
        mode = 'exact' if report.exact else 'toleranced'
        head = f'{report.scenario} vs golden {report.version} ({mode}), {len(problems)} problems'
        raise AssertionError('\n'.join([head, *problems]))


def diff_versions(ref: Golden | Path, new: Golden | Path) -> list[DiffRow]:
    """Exact diff of every scenario, stage, and key between two versions or run dirs.

    Args:
        ref: golden version or run dir to diff against.
        new: golden version or run dir to diff.

    Returns:
        One row per changed key or added or removed artifact, numeric rows tagged with quantity
        and with printed set for printed-precision columns. A UNIT_CHANGES key of this version
        pair gets status units and its DEV ID in waiver.

    Raises:
        ValueError: if a numeric key has no quantity rule, its ref magnitude is out of range, or
            a UNIT_CHANGES entry of this version pair matches no changed key.
    """
    units = _unit_changes(ref, new)
    rows = []
    for scenario in sorted(set(_scenarios(ref)) | set(_scenarios(new))):
        _, scn_rows, _, _ = _compare_scenario(ref, new, scenario, set(STAGES), True, units)
        rows += scn_rows

    for row in rows:
        if row.anchor in units and row.status in _UNIT_STATUSES:
            row.status = 'units'
            row.waiver = units[row.anchor][2]
    hit = {r.anchor for r in rows if r.status == 'units'}
    missing = sorted(units.keys() - hit)
    if missing:
        raise ValueError(f'UNIT_CHANGES entries match no changed key in the diff: {missing}')
    return rows


def _unit_changes(ref: Golden | Path, new: Golden | Path) -> dict[str, tuple[str, str, str]]:
    """key -> (ref quantity, new quantity, comma-joined DEV IDs) for a diff of two golden versions.

    Limit keys are refused, since limits skip the magnitude check both sides need.
    """
    if not (isinstance(ref, Golden) and isinstance(new, Golden)):
        return {}
    out = {}
    for key, old_q, new_q, devs in UNIT_CHANGES.get((ref.version, new.version), []):
        if key in out:
            raise ValueError(f'UNIT_CHANGES lists {key!r} twice for {ref.version} to {new.version}')
        if key.endswith('lim'):
            raise ValueError(f'UNIT_CHANGES key {key!r} is an axis limit, which is never checked')
        if not devs:
            raise ValueError(f'UNIT_CHANGES key {key!r} cites no DEV ID, got {devs!r}')
        out[key] = (old_q, new_q, ','.join(devs))
    return out


def write_diff_report(rows: list[DiffRow], path: Path) -> None:
    """Write diff rows to <path>.md (one anchor per row) and <path>.json.

    Args:
        rows: output of diff_versions or Report.rows.
        path: output path without suffix.
    """
    rows = sorted(rows, key=lambda r: r.anchor)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    payload = [{'anchor': r.anchor, **asdict(r)} for r in rows]
    Path(f'{path}.json').write_text(json.dumps(payload, indent=1), encoding='utf-8')

    lines = [
        f'{len(rows)} changed rows',
        '',
        '| anchor | status | changed / total | max abs | max rel | sign | quantity | printed '
        '| waiver |',
        '|---|---|---|---|---|---|---|---|---|',
    ]
    for r in rows:
        anchor = r.anchor.replace('|', '\\|')
        lines.append(
            f'| <a id="{anchor}"></a>{anchor} | {r.status} | {r.cells_changed} / {r.cells_total} '
            f'| {r.max_abs:.3e} | {r.max_rel:.3e} | {r.sign:+d} | {r.quantity or ""} '
            f'| {"yes" if r.printed else ""} | {r.waiver or ""} |'
        )
    Path(f'{path}.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _fmt_row(row: DiffRow) -> str:
    """One line per diff row for gate messages."""
    return (
        f'{row.anchor} {row.status} {row.cells_changed}/{row.cells_total} sign {row.sign:+d} '
        f'max_abs {row.max_abs:.3e} max_rel {row.max_rel:.3e} quantity {row.quantity}'
    )


def _scenarios(src: Golden | Path) -> list[str]:
    """Scenario names of a golden version or the subdirs of a run dir."""
    if isinstance(src, Golden):
        return list(src.manifest['scenarios'])
    return sorted(p.name for p in Path(src).iterdir() if p.is_dir())


def _artifacts(src: Golden | Path, scenario: str) -> dict[str, str]:
    """relpath -> kind for one scenario of a golden version or a run dir."""
    if isinstance(src, Golden):
        prefix = f'{scenario}/'
        arts = src.manifest['artifacts']
        return {k[len(prefix) :]: e['kind'] for k, e in arts.items() if k.startswith(prefix)}
    return scan_artifacts(Path(src) / scenario)


def _base(src: Golden | Path, scenario: str, relpath: str) -> Path:
    """Storage path of an artifact without its suffix, following a golden ref."""
    if isinstance(src, Golden):
        ref = src.manifest['artifacts'][f'{scenario}/{relpath}']['ref']
        return src.root / (ref or f'{src.version}/{scenario}/{relpath}')
    return Path(src) / scenario / relpath


def scan_artifacts(scn_dir: Path) -> dict[str, str]:
    """List the artifacts of one captured scenario dir from its files.

    Args:
        scn_dir: <run or version dir>/<scenario>. A missing dir gives no artifacts.

    Returns:
        relpath -> kind (figure, csv, or events), relpath without the .npz or .gz suffix.

    Raises:
        ValueError: on a file that is no known artifact, or one artifact stored twice.
    """
    out = {}
    if not scn_dir.is_dir():
        return out

    for p in sorted(scn_dir.rglob('*')):
        if not p.is_file():
            continue
        rel = p.relative_to(scn_dir).as_posix()
        if rel == EVENTS_NAME:
            art, kind = rel, 'events'
        elif rel.endswith('.npz'):
            art, kind = rel.removesuffix('.npz'), 'figure'
        elif rel.endswith('.csv'):
            art, kind = rel, 'csv'
        elif rel.endswith('.csv.gz'):
            art, kind = rel.removesuffix('.gz'), 'csv'
        elif rel.endswith('.json') and (scn_dir / f'{rel.removesuffix(".json")}.npz').is_file():
            continue  # figure meta, read with its npz
        else:
            raise ValueError(f'unknown artifact file {p}')
        if art in out:
            raise ValueError(f'artifact {art!r} stored twice in {scn_dir}')
        out[art] = kind
    return out


def blob_files(base: Path, kind: str) -> list[Path]:
    """The stored files of one artifact that exist on disk.

    Args:
        base: artifact path without the .npz, .json, or .gz storage suffix.
        kind: figure, csv, or events.

    Returns:
        Existing files: .npz and .json for a figure, the plain or .gz file for a CSV, the file
        itself for events.

    Raises:
        ValueError: if kind is unknown.
    """
    if kind == 'figure':
        names = [Path(f'{base}.npz'), Path(f'{base}.json')]
    elif kind == 'csv':
        names = [Path(base), Path(f'{base}.gz')]
    elif kind == 'events':
        names = [Path(base)]
    else:
        raise ValueError(f'unknown artifact kind {kind!r}')
    return [p for p in names if p.is_file()]


def _read_text(path: Path) -> str:
    """utf-8 text of a plain or gzipped file, CRLF turned into LF."""
    raw = path.read_bytes()
    if path.suffix == '.gz':
        raw = gzip.decompress(raw)
    return raw.decode('utf-8').replace('\r\n', '\n')


def _csv_path(base: Path) -> Path:
    """The one stored file of a CSV artifact, plain or gzipped."""
    gz = Path(f'{base}.gz')
    if base.is_file() == gz.is_file():
        raise FileNotFoundError(f'need exactly one of {base} and {gz}')
    return base if base.is_file() else gz


def _read_figure(base: Path) -> tuple[dict[str, np.ndarray], dict]:
    """Arrays and meta of a dumped figure."""
    with np.load(f'{base}.npz', allow_pickle=False) as z:
        arrays = {k: z[k] for k in z.files}
    meta = json.loads(_read_text(Path(f'{base}.json')))
    return arrays, meta


def _compare_scenario(
    ref_src: Golden | Path,
    new_src: Golden | Path,
    scenario: str,
    stages: set[str],
    exact: bool,
    units: dict[str, tuple[str, str, str]],
) -> tuple[dict[str, str], list[DiffRow], int, dict[str, int]]:
    """Expected artifacts, diff rows, arrays compared, and artifacts compared per stage.

    units maps a key to (ref quantity, new quantity, DEV ID), see _unit_changes.
    """
    want = {r: k for r, k in _artifacts(ref_src, scenario).items() if stage_of(r) in stages}
    got = {r: k for r, k in _artifacts(new_src, scenario).items() if stage_of(r) in stages}
    rows = [DiffRow(scenario, r, None, 'removed') for r in sorted(want.keys() - got.keys())]
    rows += [DiffRow(scenario, r, None, 'added') for r in sorted(got.keys() - want.keys())]

    counts = dict.fromkeys(sorted(stages), 0)
    arrays = 0
    for relpath in sorted(want.keys() & got.keys()):
        if want[relpath] != got[relpath]:
            rows.append(DiffRow(scenario, relpath, None, 'kind'))
            continue
        ref_base = _base(ref_src, scenario, relpath)
        new_base = _base(new_src, scenario, relpath)
        art_rows, n_arrays = _compare_artifact(
            scenario, relpath, want[relpath], ref_base, new_base, stages, exact, units
        )
        rows += art_rows
        arrays += n_arrays
        counts[stage_of(relpath)] += 1
    return want, rows, arrays, counts


def _compare_artifact(
    scenario: str,
    relpath: str,
    kind: str,
    ref_base: Path,
    new_base: Path,
    stages: set[str],
    exact: bool,
    units: dict[str, tuple[str, str, str]],
) -> tuple[list[DiffRow], int]:
    """Diff rows of one artifact both sides have, plus the number of arrays compared."""
    if kind == 'csv':
        ref_text = _read_text(_csv_path(ref_base))
        new_text = _read_text(_csv_path(new_base))
        return _compare_csv(scenario, relpath, ref_text, new_text, exact, units), 0
    if kind == 'events':
        ref_ev = json.loads(_read_text(ref_base))
        new_ev = json.loads(_read_text(new_base))
        return _compare_events(scenario, relpath, ref_ev, new_ev, stages), 0
    if kind != 'figure':
        raise ValueError(f'unknown artifact kind {kind!r} for {scenario}/{relpath}')

    ref_arrays, ref_meta = _read_figure(ref_base)
    new_arrays, new_meta = _read_figure(new_base)
    rows = []
    for name in sorted(ref_arrays.keys() ^ new_arrays.keys()):
        status = 'removed' if name in ref_arrays else 'added'
        rows.append(DiffRow(scenario, relpath, name, status))

    common = sorted(ref_arrays.keys() & new_arrays.keys())
    for name in common:
        row = _compare_array(
            scenario, relpath, name, ref_arrays[name], new_arrays[name], exact, units
        )
        if row is not None:
            rows.append(row)

    tol = None if exact else TOLERANCES[META_QUANTITY]
    for p in _meta_diffs(ref_meta, new_meta, 'meta', tol):
        rows.append(DiffRow(scenario, relpath, p, 'meta'))
    return rows, len(common)


def _compare_array(
    scenario: str,
    relpath: str,
    name: str,
    ref: np.ndarray,
    new: np.ndarray,
    exact: bool,
    units: dict[str, tuple[str, str, str]],
) -> DiffRow | None:
    """Diff row of one figure array, or None when it matches."""
    row = DiffRow(scenario, relpath, name, 'changed', cells_total=int(ref.size))
    tol = None
    if ref.dtype.kind == 'f':
        # looked up in exact mode too, so an unmapped key or a unit drift raises in pinned runs
        row.quantity, tol, qs = _array_rule(scenario, relpath, name)
        if not name.endswith('lim'):
            key = f'{scenario}/{relpath}:{name}'
            change = units.get(key)
            listed = change is not None
            _check_array_magnitude(key, ref, _ref_quantities(key, qs, change), listed)
            if listed:
                _check_array_magnitude(f'{key} (new)', new, qs, listed)
    if ref.shape != new.shape:
        row.status = 'shape'
        return row
    if exact and ref.dtype != new.dtype:
        row.status = 'dtype'
        return row
    if ref.dtype.kind != 'f' or new.dtype.kind != 'f':
        # int arrays like seglen compare exactly in both modes
        row.cells_changed = int(np.count_nonzero(ref != new))
        return row if row.cells_changed else None

    a = ref.astype(np.float64)  # same shape as ref
    b = new.astype(np.float64)  # same shape as ref
    bad = _bad_cells(a, b, None if exact else tol)
    if not bad.any():
        return None

    if (np.isnan(a) != np.isnan(b)).any():
        row.status = 'nan'
    row.cells_changed, row.max_abs, row.max_rel, row.sign = _stats(a, b, bad)
    return row


def _array_rule(scenario: str, relpath: str, name: str) -> tuple[str, tuple, tuple[str, ...]]:
    """Label, (atol, rtol), and quantities of a figure array, per column for (m, 2) arrays."""
    m = _FIG_KEY.match(name)
    if m is None:
        raise ValueError(f'unknown figure array name {name!r} in {scenario}/{relpath}')

    ax, part = m.groups()
    base = f'{scenario}/{relpath}:{ax}'
    if part in ('x', 'y'):
        q, label, tol = _rule(f'{base}.{part}')
        return label, tol, (q,)
    if part in ('xlim', 'ylim'):
        q, label, (atol, rtol) = _rule(f'{base}.{part[0]}')
        return f'{label} limits', (atol * LIMIT_ATOL_FACTOR, rtol), (q,)

    # offsets and segs hold x then y columns
    qx, label_x, (atol_x, rtol_x) = _rule(f'{base}.x')
    qy, label_y, (atol_y, rtol_y) = _rule(f'{base}.y')
    atol = np.array([atol_x, atol_y])  # (2,)
    rtol = np.array([rtol_x, rtol_y])  # (2,)
    return f'{label_x}/{label_y}', (atol, rtol), (qx, qy)


def _column_rule(scenario: str, relpath: str, key: str) -> tuple[str, tuple[float, float], str]:
    """Label, (atol, rtol), and quantity of a CSV column."""
    q, label, tol = _rule(f'{scenario}/{relpath}:{key}')
    return label, tol, q


def _rule(key: str) -> tuple[str, str, tuple[float, float]]:
    """Quantity, label, and (atol, rtol) of a key. Derivative atol scales with the time unit."""
    q = _quantity(key)
    tol = TOLERANCES[q]
    if q not in DERIVATIVE_QUANTITIES:
        return q, q, tol

    scale = _time_scale(key.split('/')[0])
    return q, f'{q}_{scale}', (tol[0] * TIME_DIVISORS[scale], tol[1])


def _time_scale(scenario: str) -> str:
    """time_scale plot option of a matrix scenario."""
    if scenario not in _SCENARIO_BY_NAME:
        raise ValueError(f'derivative key of {scenario!r}, which is not in SCENARIOS')
    return _SCENARIO_BY_NAME[scenario].plot_overrides['time_scale']


def _quantity(key: str) -> str:
    """Quantity of a <scenario>/<relpath>:<key> by the first matching QUANTITY_RULES glob."""
    for pattern, quantity in QUANTITY_RULES:
        if fnmatchcase(key, pattern):
            return quantity
    raise ValueError(f'no QUANTITY_RULES glob matches {key!r}')


def _check_array_magnitude(key: str, a: np.ndarray, qs: tuple[str, ...], listed: bool) -> None:
    """Magnitude check of an array, per column when it holds x then y.

    listed is a UNIT_CHANGES key, where empty or zero-median data raises instead of passing.
    """
    check = _check_listed_magnitude if listed else _check_magnitude
    if len(qs) == 1:
        check(key, qs[0], a)
        return
    cols = a.reshape(-1, len(qs))  # (m, 2)
    for j, q in enumerate(qs):
        check(f'{key}[:, {j}]', q, cols[:, j])


def _ref_quantities(
    key: str, qs: tuple[str, ...], change: tuple[str, str, str] | None
) -> tuple[str, ...]:
    """Ref-side quantities of a key, the listed old quantity in place of the new one."""
    if change is None:
        return qs
    old_q, new_q, _ = change
    if new_q not in qs:
        raise ValueError(f'UNIT_CHANGES gives {key!r} new quantity {new_q!r}, the rules give {qs}')
    return tuple(old_q if q == new_q else q for q in qs)


def _check_listed_magnitude(key: str, q: str, values: np.ndarray) -> None:
    """Magnitude check of a unit-change column that has to run, so empty or zero median raises."""
    v = np.abs(values[np.isfinite(values)])  # (k,)
    if not v.size or np.median(v) == 0:
        raise ValueError(f'UNIT_CHANGES column {key} has no nonzero values to check, got {v.size}')
    _check_magnitude(key, q, values)


def _column_floats(rows: list[list[str]], j: int) -> np.ndarray:
    """Cells of CSV column j below the header that parse as float."""
    nums = [_to_float(_cell(r, j)) for r in rows[1:]]
    return np.array([x for x in nums if x is not None], np.float64)  # (k,)


def _check_magnitude(key: str, q: str, values: np.ndarray) -> None:
    """Raise when the golden median |value| is outside MAGNITUDES[q]. All-zero data is skipped."""
    v = np.abs(values[np.isfinite(values)])  # (k,)
    if not v.size:
        return
    med = float(np.median(v))
    if med == 0:
        return

    lo, hi = MAGNITUDES[q]
    if not lo <= med <= hi:
        msg = (
            f'{key}: golden median |value| {med:.3g} is outside the {q} range [{lo:g}, {hi:g}], '
            'so its units likely changed. Fix the QUANTITY_RULES entry for it'
        )
        raise ValueError(msg)


def _bad_cells(a: np.ndarray, b: np.ndarray, tol: tuple | None) -> np.ndarray:
    """Mask of cells that differ, NaN equals NaN. tol None is exact, else atol + rtol * |a|."""
    with np.errstate(invalid='ignore'):
        same = (a == b) | (np.isnan(a) & np.isnan(b))  # same shape as a
        if tol is None:
            return ~same
        atol, rtol = tol
        close = np.abs(b - a) <= atol + rtol * np.abs(a)  # same shape as a
    return ~(same | close)


def _stats(a: np.ndarray, b: np.ndarray, bad: np.ndarray) -> tuple[int, float, float, int]:
    """Changed count, max abs and rel delta over finite cells, and sign of the changed delta sum."""
    with np.errstate(invalid='ignore'):
        d = b - a  # same shape as a
    fin = np.isfinite(d)
    ad = np.abs(np.where(fin, d, 0.0))  # same shape as a
    nz = fin & (a != 0)
    rel = np.where(nz, ad / np.where(nz, np.abs(a), 1.0), 0.0)  # same shape as a
    sign = int(np.sign(np.where(bad & fin, d, 0.0).sum()))
    return int(bad.sum()), float(ad.max(initial=0.0)), float(rel.max(initial=0.0)), sign


def _meta_diffs(ref: object, new: object, path: str, tol: tuple | None) -> list[str]:
    """Paths of the meta leaves that differ. Strings always exact, floats use tol when given."""
    if isinstance(ref, dict) and isinstance(new, dict):
        out = []
        for k in sorted(ref.keys() | new.keys()):
            if k not in ref or k not in new:
                out.append(f'{path}/{k}')
                continue
            out += _meta_diffs(ref[k], new[k], f'{path}/{k}', tol)
        return out
    if isinstance(ref, list) and isinstance(new, list):
        if len(ref) != len(new):
            return [path]
        out = []
        for i, (r, n) in enumerate(zip(ref, new)):
            out += _meta_diffs(r, n, f'{path}/{i}', tol)
        return out
    if type(ref) is float and type(new) is float:
        if math.isnan(ref) and math.isnan(new):
            return []
        if tol is not None and abs(new - ref) <= tol[0] + tol[1] * abs(ref):
            return []
    return [] if ref == new else [path]


def _compare_csv(
    scenario: str,
    relpath: str,
    ref_text: str,
    new_text: str,
    exact: bool,
    units: dict[str, tuple[str, str, str]],
) -> list[DiffRow]:
    """Diff rows of one CSV, one per changed column plus any shape rows."""
    ref_rows = list(csv.reader(io.StringIO(ref_text)))
    ref_head = ref_rows[0] if ref_rows else []
    keys = _column_keys(ref_head)
    new_rows = list(csv.reader(io.StringIO(new_text)))
    new_head = new_rows[0] if new_rows else []
    new_keys = _column_keys(new_head)

    # looked up in exact mode too, so an unmapped numeric column or a unit drift raises.
    # runs before every early return, so a header or row-count change never skips it
    rules = {}
    checked = []  # listed unit-change columns checked on both sides
    for j, key in enumerate(keys):
        full = f'{scenario}/{relpath}:{key}'
        change = units.get(full)
        nums = _column_floats(ref_rows, j)  # (k,)
        if not nums.size and change is None:
            continue
        rules[key] = _column_rule(scenario, relpath, key)
        ref_q = _ref_quantities(full, (rules[key][2],), change)[0]
        if change is None:
            _check_magnitude(full, ref_q, nums)
            continue

        if key not in new_keys:
            raise ValueError(f'UNIT_CHANGES column {full!r} is missing from the new side')
        _check_listed_magnitude(f'{full} (ref)', ref_q, nums)
        new_nums = _column_floats(new_rows, new_keys.index(key))  # (k,)
        _check_listed_magnitude(f'{full} (new)', rules[key][2], new_nums)
        checked.append(key)
    if exact and ref_text == new_text:
        return []

    if ref_head != new_head:
        return [DiffRow(scenario, relpath, 'header', 'header')]
    if len(ref_rows) != len(new_rows):
        n = max(len(ref_rows) - 1, 0)
        # listed columns still get a row, diff_versions turns it into a units row
        listed = [DiffRow(scenario, relpath, k, 'changed', cells_total=n) for k in checked]
        for row in listed:
            row.quantity = rules[row.key][0]
        return [DiffRow(scenario, relpath, 'rows', 'shape', cells_total=n), *listed]

    rows = []
    # a row that gains or loses trailing fields never shows in the per-column cells
    uneven = sum(len(x) != len(y) for x, y in zip(ref_rows, new_rows))
    if uneven:
        rows.append(
            DiffRow(scenario, relpath, 'fields', 'shape', uneven, cells_total=len(ref_rows))
        )

    for j, key in enumerate(keys):
        ref_cells = [_cell(r, j) for r in ref_rows[1:]]
        new_cells = [_cell(r, j) for r in new_rows[1:]]
        printed = _is_printed(f'{scenario}/{relpath}:{key}')
        tol = None
        if not exact and key in rules:
            atol, rtol = rules[key][1]
            if printed:
                ulp = np.array([_printed_unit(s) for s in ref_cells])  # (r,)
                atol = np.maximum(atol, ulp)  # (r,)
            tol = (atol, rtol)
        row = _compare_column(scenario, relpath, key, ref_cells, new_cells, tol)
        if row is None:
            continue
        row.quantity = rules[key][0] if key in rules else None
        row.printed = printed
        rows.append(row)

    if exact and not rows:
        # every cell matches, so quoting or spacing differs
        rows.append(DiffRow(scenario, relpath, 'text', 'text'))
    return rows


def _compare_column(
    scenario: str,
    relpath: str,
    key: str,
    ref_cells: list[str],
    new_cells: list[str],
    tol: tuple | None,
) -> DiffRow | None:
    """Diff row of one CSV column, or None. With tol, float pairs pass within it (atol per row)."""
    ref_num = [_to_float(s) for s in ref_cells]
    new_num = [_to_float(s) for s in new_cells]
    pairs = list(zip(ref_num, new_num))
    both = np.array([x is not None and y is not None for x, y in pairs], bool)  # (r,)
    a = np.array([x if ok else 0.0 for x, ok in zip(ref_num, both)], np.float64)  # (r,)
    b = np.array([y if ok else 0.0 for y, ok in zip(new_num, both)], np.float64)  # (r,)
    bad = np.array([x != y for x, y in zip(ref_cells, new_cells)], bool)  # (r,)

    if tol is not None and both.any():
        atol, rtol = tol
        atol = np.broadcast_to(atol, a.shape)[both]  # (k,)
        bad[both] = _bad_cells(a[both], b[both], (atol, rtol))
    if not bad.any():
        return None

    row = DiffRow(scenario, relpath, key, 'changed', cells_total=len(ref_cells))
    row.cells_changed, row.max_abs, row.max_rel, row.sign = _stats(a, b, bad)
    return row


def _is_printed(key: str) -> bool:
    """Whether a CSV column key is written at a fixed printed precision."""
    return any(fnmatchcase(key, g) for g in PRINTED_PRECISION_RULES)


def _printed_unit(s: str) -> float:
    """One unit in the last printed digit of a cell, 0 for ints, bare zeros, and non-numbers."""
    m = _NUM_TEXT.fullmatch(s.strip())
    if m is None or not s.strip():
        return 0.0

    frac, exp = m.groups()
    if frac is None and exp is None:
        return 0.0  # an int like an overtone number
    if exp is None and float(s) == 0:
        return 0.0  # '0.0' is a shortest repr, not a printed precision
    return 10.0 ** (int(exp or 0) - (len(frac) - 1 if frac else 0))


def _column_keys(head: list[str]) -> list[str]:
    """Column names as row keys, col<j> for a blank name and <name>#<j> for a repeat."""
    seen = set()
    out = []
    for j, name in enumerate(head):
        key = name or f'col{j}'
        if key in seen:
            key = f'{key}#{j}'
        seen.add(key)
        out.append(key)
    return out


def _cell(row: list[str], j: int) -> str:
    """Cell j of a parsed row, empty for a short ragged row."""
    return row[j] if j < len(row) else ''


def _to_float(s: str) -> float | None:
    """Cell as a float, None when it does not parse."""
    try:
        return float(s)
    except ValueError:
        return None


def _write_rows(rows: list[list[str]]) -> str:
    """CSV text of parsed rows with LF line ends."""
    buf = io.StringIO()
    csv.writer(buf, lineterminator='\n').writerows(rows)
    return buf.getvalue()


def _event_stage(stage: str) -> str:
    """Harness stage of an event stage."""
    if stage.startswith('model:'):
        return 'models'
    if stage not in _EVENT_STAGES:
        raise ValueError(f'unknown event stage {stage!r}')
    return _EVENT_STAGES[stage]


def _compare_events(
    scenario: str, relpath: str, ref: list[dict], new: list[dict], stages: set[str]
) -> list[DiffRow]:
    """One row if the (stage, kind, type) lists differ over the compared stages. Text is skipped."""
    # only exception events carry a type
    r = [(e['stage'], e['kind'], e.get('type')) for e in ref if _event_stage(e['stage']) in stages]
    n = [(e['stage'], e['kind'], e.get('type')) for e in new if _event_stage(e['stage']) in stages]
    if r == n:
        return []
    changed = sum(x != y for x, y in zip(r, n)) + abs(len(r) - len(n))
    return [
        DiffRow(scenario, relpath, 'events', 'events', cells_changed=changed, cells_total=len(r))
    ]


def _canary(golden: Golden, scenario: str, exact: bool) -> dict[str, str]:
    """Perturb one golden array element and one golden CSV cell, '' where the compare catches it.

    The perturbed copies are written as a run dir and go through _compare_scenario, so a break
    anywhere on the real path (scan, _base, _compare_artifact, or a leaf compare) fails here.
    """
    arts = _artifacts(golden, scenario)
    mode = 'exact' if exact else 'toleranced'
    figures = sorted(r for r, k in arts.items() if k == 'figure')
    csvs = sorted(r for r, k in arts.items() if k == 'csv')
    out = {}

    with tempfile.TemporaryDirectory(prefix='qcm-canary-') as tmp:
        run = Path(tmp)
        targets = {}

        hit = _canary_array(golden, scenario, figures, exact)
        if hit is None:
            out['array'] = f'no value in {scenario} figures {figures} fails {mode} mode perturbed'
        else:
            relpath, arrays, meta_text = hit
            base = run / scenario / relpath
            base.parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(f'{base}.npz', **arrays)
            Path(f'{base}.json').write_text(meta_text, encoding='utf-8')
            targets['array'] = relpath

        hit = _canary_csv(golden, scenario, csvs, exact)
        if hit is None:
            out['csv'] = f'no cell in {scenario} CSVs {csvs} fails {mode} mode perturbed'
        else:
            relpath, text = hit
            base = run / scenario / relpath
            base.parent.mkdir(parents=True, exist_ok=True)
            base.write_text(text, encoding='utf-8')
            targets['csv'] = relpath

        if targets:
            stages = {stage_of(r) for r in targets.values()}
            _, rows, _, _ = _compare_scenario(golden, run, scenario, stages, exact, {})
            seen = {r.relpath for r in rows if r.status not in ('added', 'removed')}
            for name, relpath in targets.items():
                caught = relpath in seen
                out[name] = '' if caught else f'perturbed {scenario}/{relpath} compared equal'
    return out


def _canary_hits(v: np.ndarray, tol: tuple | None) -> np.ndarray:
    """Mask of values whose CANARY_FACTOR step fails the mode, tol None being exact."""
    with np.errstate(invalid='ignore'):
        ok = np.isfinite(v) & (v != 0)  # same shape as v
        if tol is None:
            return ok
        atol, rtol = tol
        step = np.abs(v) * (CANARY_FACTOR - 1)  # same shape as v
        return ok & (step > atol + rtol * np.abs(v))


def _canary_array(
    golden: Golden, scenario: str, figures: list[str], exact: bool
) -> tuple[str, dict[str, np.ndarray], str] | None:
    """First golden figure with an element the canary step can fail, as (relpath, arrays, meta).

    The returned arrays are the figure's own with that one element perturbed.
    """
    for relpath in figures:
        base = _base(golden, scenario, relpath)
        arrays, _ = _read_figure(base)
        for name in sorted(arrays):
            a = arrays[name]
            if a.dtype.kind != 'f':
                continue
            tol = None if exact else _array_rule(scenario, relpath, name)[1]
            hits = np.flatnonzero(_canary_hits(a.astype(np.float64), tol))  # (k,)
            if not hits.size:
                continue
            idx = np.unravel_index(int(hits[0]), a.shape)
            pert = a.copy()  # same shape as a
            pert[idx] = a[idx] * CANARY_FACTOR
            meta_text = _read_text(Path(f'{base}.json'))
            return relpath, {**arrays, name: pert}, meta_text
    return None


def _canary_csv(
    golden: Golden, scenario: str, csvs: list[str], exact: bool
) -> tuple[str, str] | None:
    """First golden CSV cell the canary step can fail, as (relpath, CSV text with it perturbed)."""
    for relpath in csvs:
        text = _read_text(_csv_path(_base(golden, scenario, relpath)))
        rows = list(csv.reader(io.StringIO(text)))
        if not rows:
            continue
        keys = _column_keys(rows[0])
        for i, row in enumerate(rows[1:], start=1):
            for j, cell in enumerate(row[: len(keys)]):
                x = _to_float(cell)
                if x is None:
                    continue
                tol = None
                if not exact:
                    atol, rtol = _column_rule(scenario, relpath, keys[j])[1]
                    if _is_printed(f'{scenario}/{relpath}:{keys[j]}'):
                        atol = max(atol, _printed_unit(cell))
                    tol = (atol, rtol)
                if not _canary_hits(np.array([x]), tol)[0]:
                    continue
                pert = [list(r) for r in rows]
                pert[i][j] = repr(x * CANARY_FACTOR)
                return relpath, _write_rows(pert)
    return None


def _apply_waivers(
    rows: list[DiffRow],
    waivers: dict[str, dict[str, list[str]]],
    scenario: str,
    every: set[str],
    in_scope: set[str],
) -> list[str]:
    """Tag the rows a waiver covers and return stale waiver entries for this scenario.

    every and in_scope hold '<scenario>/<relpath>' of all artifacts and of the compared stages.
    An entry for a stage not compared yet is skipped, one naming no artifact at all is stale.
    """
    stale = []
    for dev, entry in sorted(waivers.items()):
        if set(entry) != _WAIVER_FIELDS:
            raise ValueError(f'waiver {dev} needs exactly {sorted(_WAIVER_FIELDS)}, got {entry}')

        for pattern in entry['keys']:
            art_glob, sep, _ = pattern.partition(':')
            if not sep:
                raise ValueError(f'waiver {dev} key {pattern!r} has no :<key> part')
            if not fnmatchcase(scenario, art_glob.split('/')[0]):
                continue
            if not any(fnmatchcase(a, art_glob) for a in every):
                stale.append(f'{dev} key {pattern} names no artifact')
                continue
            if not any(fnmatchcase(a, art_glob) for a in in_scope):
                continue
            hits = [r for r in rows if r.key is not None and fnmatchcase(r.anchor, pattern)]
            if not hits:
                stale.append(f'{dev} key {pattern} matches no differing key')
            for r in hits:
                r.waiver = r.waiver or dev

        for status in ('removed', 'added'):
            for name in entry[status]:
                if name.split('/')[0] != scenario:
                    continue
                if name not in every:
                    stale.append(f'{dev} {status} {name} names no artifact')
                    continue
                if name not in in_scope:
                    continue
                hits = [
                    r for r in rows if r.status == status and r.key is None and r.anchor == name
                ]
                if not hits:
                    stale.append(f'{dev} {status} {name} is not {status}')
                for r in hits:
                    r.waiver = r.waiver or dev
    return stale
