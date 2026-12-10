"""Scenario matrix for the golden parity suite.

Times in RangeSpec are seconds. Clean ranges count from the shifted zero (baseline start), raw
ranges from the raw Time column.
"""

from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GOLDEN_ROOT = REPO / 'tests' / 'golden'
GOLDEN_VERSION = 'v1'
# a version listed here stores every blob itself, with no ref into earlier versions
SELF_CONTAINED_VERSIONS: frozenset[str] = frozenset()

FREQS = (
    'fundamental_freq',
    '3rd_freq',
    '5th_freq',
    '7th_freq',
    '9th_freq',
    '11th_freq',
    '13th_freq',
)
DISS = (
    'fundamental_dis',
    '3rd_dis',
    '5th_dis',
    '7th_dis',
    '9th_dis',
    '11th_dis',
    '13th_dis',
)
ALL = FREQS + DISS
ALL5 = ('sauerbrey', 'averages', 'thin_film_liquid', 'thin_film_air', 'crystal_thickness')
OFFSET_MODES = ('default', 'qsense_sample')
TIME_DIVISORS = {'s': 1, 'min': 60, 'hr': 3600}  # time_scale name -> seconds per unit

QCMI = 'sample_generations/qcmi-bsa-after/QSM-I-BSA_1mgpml.csv'
QSENSE = 'sample_generations/qsense-bsa-after'
QSENSE_XLSX = f'{QSENSE}/BSA.1mgml-1.280723-unprotected.xlsx'
QSENSE_FORMATTED = f'{QSENSE}/Formatted-BSA.1mgml-1.280723-unprotected.csv'
QSENSE_QSD = f'{QSENSE}/BSA.1mgml-1.280723_QSD.qsd'
QSD_REFORMATTED = 'raw_data/Formatted-BSA.1mgml-1.280723_QSD.csv'


@dataclass(frozen=True)
class RangeSpec:
    """One scripted interactive range."""

    name: str  # 'first', 'mid', or 'late'
    start_s: float  # seconds
    stop_s: float  # seconds
    fmt: str  # 'clean' or 'raw'


@dataclass(frozen=True)
class Scenario:
    """One headless run: inputs, options, scripted ranges, and the models to call."""

    name: str
    source: str  # 'QCM-i' or 'Qsense'
    input_file: str  # repo-relative path the analysis opens
    use_theoretical: bool  # theoretical vs offset-file frequencies
    rel_t0: int  # baseline start, raw seconds
    rel_tf: int  # baseline end, raw seconds
    raw_channels: tuple[str, ...]  # selected raw channels
    raw_plots: bool  # make the raw figures
    clean_channels: tuple[str, ...]
    normalize: bool
    plot_dD_v_dF: bool
    multiaxis: bool
    temperature: bool
    derivatives: bool
    export_derivatives: bool
    plot_overrides: dict[str, object]  # keys of plot_opts/default_opts.json
    offsets: str  # 'default' or 'qsense_sample'
    interactive_fmt: str | None  # 'clean', 'raw', or None
    interactive_overtone: int
    ranges: tuple[RangeSpec, ...]
    models: tuple[str, ...]
    pre_format: str | None  # repo path formatted while seeding, or None
    guards: tuple[str, ...]  # bug and ruling ids this scenario guards


# baseline (rel_t0, rel_tf) in raw seconds per input, from the span probe
BASE_QCMI = (94, 448)
BASE_QSENSE = (180, 900)
BASE_QSD = (180, 901)

# clean ranges in shifted seconds, raw ranges in raw seconds, from the span probe
CLEAN_QCMI = {'first': (0, 217), 'mid': (1953, 2170), 'late': (3906, 4123)}
RAW_QCMI = {'mid': (1999, 2220)}
CLEAN_QSENSE = {'first': (0, 441), 'mid': (3971, 4412), 'late': (7941, 8383)}
CLEAN_QSD = {'first': (0, 441), 'mid': (3970, 4411), 'late': (7941, 8382)}

SUBSAMPLE_PLOT = {'points_plotted_index': 10}
QSENSE_OFFSET_PLOT = {'points_plotted_index': 10, 'time_scale': 'min'}
# multi-axis frequency bounds are int-parsed strings
G04_PLOT = {'frequency_lower_bound': '-300', 'frequency_upper_bound': '10'}


def _ranges(table: dict[str, tuple[int, int]], names: tuple[str, ...], fmt: str) -> tuple:
    """RangeSpecs for the named entries of a probe table."""
    return tuple(RangeSpec(n, float(table[n][0]), float(table[n][1]), fmt) for n in names)


SCENARIOS: list[Scenario] = [
    Scenario(
        name='G01',
        source='QCM-i',
        input_file=QCMI,
        use_theoretical=True,
        rel_t0=BASE_QCMI[0],
        rel_tf=BASE_QCMI[1],
        raw_channels=ALL,
        raw_plots=True,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=True,
        multiaxis=True,
        temperature=True,
        derivatives=True,
        export_derivatives=False,
        plot_overrides={'time_scale': 's'},
        offsets='default',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QCMI, ('first', 'mid', 'late'), 'clean'),
        models=ALL5,
        pre_format=None,
        guards=('B01', 'B02', 'B11', 'B12', 'B14', 'B17', 'R11', 'R12', 'R15', 'B51'),
    ),
    Scenario(
        name='G02',
        source='QCM-i',
        input_file=QCMI,
        use_theoretical=False,
        rel_t0=BASE_QCMI[0],
        rel_tf=BASE_QCMI[1],
        raw_channels=ALL,
        raw_plots=False,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=False,
        multiaxis=False,
        temperature=False,
        derivatives=False,
        export_derivatives=False,
        plot_overrides={'time_scale': 's'},
        offsets='default',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QCMI, ('mid', 'late'), 'clean'),
        models=ALL5,
        pre_format=None,
        guards=('R7', 'R12', 'B51'),
    ),
    Scenario(
        name='G03',
        source='QCM-i',
        input_file=QCMI,
        use_theoretical=True,
        rel_t0=BASE_QCMI[0],
        rel_tf=BASE_QCMI[1],
        raw_channels=(),
        raw_plots=False,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=False,
        multiaxis=False,
        temperature=True,
        derivatives=True,
        export_derivatives=True,
        plot_overrides={'time_scale': 'hr'},
        offsets='default',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QCMI, ('mid',), 'clean'),
        models=('sauerbrey',),
        pre_format=None,
        guards=('B07', 'R11', 'R15', 'B51'),
    ),
    Scenario(
        name='G04',
        source='QCM-i',
        input_file=QCMI,
        use_theoretical=True,
        rel_t0=BASE_QCMI[0],
        rel_tf=BASE_QCMI[1],
        raw_channels=ALL,
        raw_plots=True,
        clean_channels=FREQS + ('3rd_dis', '5th_dis'),
        normalize=True,
        plot_dD_v_dF=False,
        multiaxis=True,
        temperature=False,
        derivatives=False,
        export_derivatives=False,
        plot_overrides={'time_scale': 's', **G04_PLOT},
        offsets='default',
        interactive_fmt='raw',
        interactive_overtone=3,
        ranges=_ranges(RAW_QCMI, ('mid',), 'raw'),
        models=(),
        pre_format=None,
        guards=('B06', 'B08', 'B14', 'B15', 'B51'),
    ),
    Scenario(
        name='G05',
        source='Qsense',
        input_file=QSENSE_XLSX,
        use_theoretical=False,
        rel_t0=BASE_QSENSE[0],
        rel_tf=BASE_QSENSE[1],
        raw_channels=ALL,
        raw_plots=False,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=False,
        multiaxis=False,
        temperature=True,
        derivatives=True,
        export_derivatives=False,
        plot_overrides=QSENSE_OFFSET_PLOT,
        offsets='qsense_sample',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QSENSE, ('first', 'mid', 'late'), 'clean'),
        models=ALL5,
        pre_format=None,
        guards=('B07', 'B17', 'R11', 'B51'),
    ),
    Scenario(
        name='G06',
        source='Qsense',
        input_file=QSENSE_XLSX,
        use_theoretical=True,
        rel_t0=BASE_QSENSE[0],
        rel_tf=BASE_QSENSE[1],
        raw_channels=ALL,
        raw_plots=False,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=False,
        multiaxis=False,
        temperature=False,
        derivatives=False,
        export_derivatives=False,
        plot_overrides={'time_scale': 's', **SUBSAMPLE_PLOT},
        offsets='default',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QSENSE, ('mid', 'late'), 'clean'),
        models=ALL5,
        pre_format=None,
        guards=('R3', 'R5', 'R12', 'B51'),
    ),
    Scenario(
        name='G07',
        source='Qsense',
        input_file=QSENSE_FORMATTED,
        use_theoretical=False,
        rel_t0=BASE_QSENSE[0],
        rel_tf=BASE_QSENSE[1],
        raw_channels=(),
        raw_plots=False,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=False,
        multiaxis=False,
        temperature=False,
        derivatives=False,
        export_derivatives=False,
        plot_overrides={'time_scale': 's', **SUBSAMPLE_PLOT},
        offsets='qsense_sample',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QSENSE, ('mid',), 'clean'),
        models=('sauerbrey', 'thin_film_liquid'),
        pre_format=None,
        guards=('B20', 'B51'),
    ),
    Scenario(
        name='G08',
        source='Qsense',
        input_file=QSENSE_QSD,
        use_theoretical=True,
        rel_t0=BASE_QSD[0],
        rel_tf=BASE_QSD[1],
        raw_channels=ALL,
        raw_plots=False,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=False,
        multiaxis=False,
        temperature=False,
        derivatives=False,
        export_derivatives=False,
        plot_overrides={'time_scale': 's', **SUBSAMPLE_PLOT},
        offsets='default',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QSD, ('mid', 'late'), 'clean'),
        models=ALL5,
        pre_format=None,
        guards=('R13', 'B09', 'R12', 'B51'),
    ),
    Scenario(
        name='G09',
        source='Qsense',
        input_file=QSD_REFORMATTED,
        use_theoretical=True,
        rel_t0=BASE_QSD[0],
        rel_tf=BASE_QSD[1],
        raw_channels=(),
        raw_plots=False,
        clean_channels=ALL,
        normalize=False,
        plot_dD_v_dF=False,
        multiaxis=False,
        temperature=False,
        derivatives=False,
        export_derivatives=False,
        plot_overrides={'time_scale': 's', **SUBSAMPLE_PLOT},
        offsets='default',
        interactive_fmt='clean',
        interactive_overtone=3,
        ranges=_ranges(CLEAN_QSD, ('mid',), 'clean'),
        models=('sauerbrey', 'thin_film_liquid'),
        pre_format=QSENSE_QSD,
        guards=('B09', 'R5', 'B51'),
    ),
]
