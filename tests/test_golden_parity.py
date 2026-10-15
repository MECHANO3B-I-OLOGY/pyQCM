"""Parity of each implementation against the golden version, one test per scenario and impl."""

import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.harness.capture import Capture, write_capture
from tests.harness.compare import (
    MANIFEST_NAME,
    STAGES,
    assert_gate,
    compare_run,
    exact_mode,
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

# stats and model stages fail on Linux in the v0 legacy code, so every scenario is expected to fail
_LINUX_V0_XFAIL = sys.platform.startswith('linux') and GOLDEN_VERSION == 'v0'


# v0 scenarios whose stats or models hit the linear-fit bug in a toleranced env, G03 does not
_B51_SCENARIOS = {'G01', 'G02', 'G04', 'G05', 'G06', 'G07', 'G08', 'G09'}


def _toleranced_env() -> bool:
    """Whether the installed env falls to toleranced mode against the golden, False if no golden."""
    path = GOLDEN_ROOT / GOLDEN_VERSION / MANIFEST_NAME
    if not path.is_file():
        return False
    try:
        return not exact_mode(json.loads(path.read_text(encoding='utf-8')))
    except AssertionError:
        # PYQCM_EXPECT_EXACT=1 on a mismatched env, the test itself reports that
        return False


def _params() -> list:
    out = []
    b51 = GOLDEN_VERSION == 'v0' and _toleranced_env()
    for scn in SCENARIOS:
        for impl in IMPLS:
            marks = []
            if _LINUX_V0_XFAIL and impl == 'legacy' and (scn.ranges or scn.models):
                reason = 'legacy stats path fails on Linux in v0'
                marks.append(pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason))
            if b51 and impl == 'legacy' and scn.name in _B51_SCENARIOS:
                reason = 'B51 linear-fit bug differs across numpy versions in v0'
                marks.append(pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason))
            out.append(pytest.param(scn, impl, id=f'{scn.name}-{impl}', marks=marks))
    return out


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
