"""Temp workdir seeding and chdir for the legacy and pyqcm drivers.

The software reads and writes plot_opts, offset_data, raw_data, selected_ranges, and qcmd-plots
relative to the cwd, so each scenario gets its own directory.
"""

import json
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tests.harness.scenarios import OFFSET_MODES, REPO, Scenario

OFFSET_FILE = 'COPY-PASTE_OFFSET_VALUES_HERE.csv'
OFFSET_DIR = 'offset_data'
PLOT_OPTS_DIR = 'plot_opts'
DEFAULT_OPTS = 'default_opts.json'
CUSTOM_OPTS = 'plot_customizations.json'
QSENSE_SAMPLE_OFFSETS = Path('sample_generations/qsense-bsa-after/sample_offset_values.csv')
EMPTY_DIRS = ('raw_data', 'selected_ranges', 'qcmd-plots/modeling')


@contextmanager
def chdir(path: Path) -> Iterator[Path]:
    """Change the cwd for the block and always restore it."""
    prev = Path.cwd()
    os.chdir(path)
    try:
        yield Path(path)
    finally:
        os.chdir(prev)


def seed_offsets(root: Path, offsets: str) -> None:
    """Copy the tracked offset_data files into root, swapping in the sample offsets if asked.

    Args:
        root: workdir that gets an offset_data folder.
        offsets: 'default' or 'qsense_sample'.

    Raises:
        ValueError: if offsets is not one of OFFSET_MODES.
    """
    if offsets not in OFFSET_MODES:
        msg = f'offsets must be one of {OFFSET_MODES}, got {offsets!r}'
        raise ValueError(msg)

    dest = root / OFFSET_DIR
    shutil.copytree(REPO / OFFSET_DIR, dest, dirs_exist_ok=True)
    if offsets == 'qsense_sample':
        shutil.copyfile(REPO / QSENSE_SAMPLE_OFFSETS, dest / OFFSET_FILE)


def seed_workdir(scn: Scenario, root: Path) -> Path:
    """Build the workdir for a scenario under root and return it.

    Args:
        scn: scenario to seed.
        root: directory to fill, created if missing and must hold no earlier seed.

    Returns:
        root, with offset_data, plot_opts, empty output folders, and the input file in place.

    Raises:
        FileNotFoundError: if a repo input file the scenario names is missing.
        ValueError: if plot_overrides names a key that default_opts.json lacks.
    """
    root.mkdir(parents=True, exist_ok=True)
    seed_offsets(root, scn.offsets)
    _seed_plot_opts(scn, root)
    for rel in EMPTY_DIRS:
        (root / rel).mkdir(parents=True, exist_ok=True)

    if scn.pre_format is None:
        _copy_repo_file(scn.input_file, root)
        return root

    _copy_repo_file(scn.pre_format, root)
    _pre_format(scn, root)
    return root


def _seed_plot_opts(scn: Scenario, root: Path) -> None:
    """Write default_opts.json and plot_customizations.json (defaults plus overrides)."""
    src = REPO / PLOT_OPTS_DIR / DEFAULT_OPTS
    opts = json.loads(src.read_text(encoding='utf-8'))
    unknown = sorted(set(scn.plot_overrides) - set(opts))
    if unknown:
        msg = f'plot_overrides keys {unknown} not in {DEFAULT_OPTS}'
        raise ValueError(msg)

    opts.update(scn.plot_overrides)
    dest = root / PLOT_OPTS_DIR
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest / DEFAULT_OPTS)
    (dest / CUSTOM_OPTS).write_text(json.dumps(opts, indent=4), encoding='utf-8')


def _copy_repo_file(rel: str, root: Path) -> None:
    """Copy a repo-relative file to the same relative path under root."""
    src = REPO / rel
    if not src.is_file():
        msg = f'scenario input not found: {src}'
        raise FileNotFoundError(msg)

    dest = root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


def _pre_format(scn: Scenario, root: Path) -> None:
    """Run the legacy formatter on pre_format so its Formatted csv counts as an input."""
    # imported late so conftest can force Agg before any src import
    from src.format_file import format_raw_data

    with chdir(root):
        format_raw_data(scn.source, scn.pre_format, int(scn.use_theoretical))
