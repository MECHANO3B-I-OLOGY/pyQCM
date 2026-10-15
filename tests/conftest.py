"""Test session setup: headless backend before any legacy import, and the parity marker file."""

import json
from datetime import datetime, timezone

import pytest

from tests.harness.backend import force_agg
from tests.harness.compare import git_head, tree_fingerprint
from tests.harness.scenarios import GOLDEN_VERSION, REPO

# legacy modules ask for TkAgg at import time, so this has to run before any of them load
force_agg()

PARITY_MARKER = REPO / '.claude' / 'refactor' / 'parity_ok.json'
GOLDEN_MARK = 'golden'

# nodeid -> True while every phase of that golden test passed
_golden_ok: dict[str, bool] = {}
_golden_impls: set[str] = set()
_golden_exact: list[bool] = []


def _drop_marker() -> None:
    PARITY_MARKER.unlink(missing_ok=True)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Remove a stale marker as soon as a session collects any golden test."""
    if any(GOLDEN_MARK in item.keywords for item in items):
        _drop_marker()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Track the outcome of every golden test, a skip or an xfail counts as not passed."""
    if GOLDEN_MARK not in report.keywords:
        return
    if report.when != 'call' and report.passed:
        return

    ok = report.passed and not hasattr(report, 'wasxfail')
    _golden_ok[report.nodeid] = _golden_ok.get(report.nodeid, True) and ok
    if not ok:
        _drop_marker()

    props = dict(report.user_properties)
    if 'impl' in props:
        _golden_impls.add(props['impl'])
    if 'exact' in props:
        _golden_exact.append(props['exact'])


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Write the parity marker when a session ran golden tests and all of them passed."""
    if not _golden_ok:
        return
    if not all(_golden_ok.values()) or exitstatus != 0:
        _drop_marker()
        return

    marker = {
        'head': git_head(REPO),
        'tree_fingerprint': tree_fingerprint(REPO),
        'utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'golden_version': GOLDEN_VERSION,
        'impls': sorted(_golden_impls),
        'golden_tests_passed': len(_golden_ok),
        'exact_mode': bool(_golden_exact) and all(_golden_exact),
    }
    PARITY_MARKER.parent.mkdir(parents=True, exist_ok=True)
    PARITY_MARKER.write_text(json.dumps(marker, indent=1, sort_keys=True), encoding='utf-8')
