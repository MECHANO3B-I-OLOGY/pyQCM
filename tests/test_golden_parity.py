"""Parity of each implementation against the golden version, one test per scenario and impl."""

from collections.abc import Callable
from pathlib import Path

import pytest

from tests.harness.capture import Capture, write_capture
from tests.harness.compare import (
    STAGES,
    assert_gate,
    compare_run,
    load_version,
)
from tests.harness.legacy import run_legacy
from tests.harness.scenarios import GOLDEN_ROOT, GOLDEN_VERSION, SCENARIOS, Scenario

# impl -> (runner, stages it implements). pyqcm joins when its driver lands
IMPLS: dict[str, tuple[Callable[[Scenario, Path], Capture], set[str]]] = {
    'legacy': (run_legacy, set(STAGES)),
}

# waivers.json joins when the first port fix lands, legacy against its own golden has none
WAIVERS: dict[str, dict[str, list[str]]] = {}


def _params() -> list:
    return [pytest.param(scn, impl, id=f'{scn.name}-{impl}') for scn in SCENARIOS for impl in IMPLS]


@pytest.mark.golden
@pytest.mark.parametrize(('scn', 'impl'), _params())
def test_parity_matches_golden(scn: Scenario, impl: str, tmp_path: Path, record_property) -> None:
    """Run the scenario with impl and gate the capture against the golden version."""
    # missing version dir or scenario list mismatch fails here, before any run
    golden = load_version(GOLDEN_ROOT, GOLDEN_VERSION, [s.name for s in SCENARIOS])
    runner, stages = IMPLS[impl]

    cap = runner(scn, tmp_path / 'work')
    write_capture(cap, tmp_path / 'run' / scn.name)
    report = compare_run(tmp_path / 'run', golden, scn.name, stages, WAIVERS)

    record_property('impl', impl)
    record_property('exact', report.exact)
    assert_gate(report)
