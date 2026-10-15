"""Golden CLI: capture a version or a run dir, diff two of them, and verify determinism.

A golden version is tests/golden/v<N>/ with manifest.json plus one dir per scenario. A run dir is
the same layout with no manifest. Shapes: none, this module only moves files and prints.
"""

import argparse
import json
import re
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path

# run by path, so the repo root (for tests.* and the legacy main) is not on sys.path yet
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tests.harness import compare  # noqa: E402
from tests.harness.backend import force_agg  # noqa: E402
from tests.harness.capture import Capture, write_capture  # noqa: E402
from tests.harness.legacy import run_legacy  # noqa: E402
from tests.harness.scenarios import (  # noqa: E402
    GOLDEN_ROOT,
    GOLDEN_VERSION,
    REPO,
    SCENARIOS,
    SELF_CONTAINED_VERSIONS,
    Scenario,
)

STAGING_PREFIX = '.staging-'
IMPLS = ('legacy', 'pyqcm')
VERSION_RE = re.compile(r'^v(\d+)$')

# every scenario needs at least this many CSVs and figures before a capture is accepted
MIN_CSVS = 1
MIN_FIGURES = 1

Runner = Callable[[Scenario, Path], Capture]


def _load_runner(impl: str) -> Runner:
    """Driver fn of an impl, with Agg forced first.

    Raises:
        RuntimeError: for pyqcm while tests/harness/pyqcm_driver.py does not exist.
        ValueError: for an unknown impl.
    """
    force_agg()
    if impl == 'legacy':
        return run_legacy
    if impl != 'pyqcm':
        raise ValueError(f'unknown impl {impl!r}, expected one of {IMPLS}')

    # late import, the module only exists from the pyqcm port on
    try:
        from tests.harness.pyqcm_driver import run_pyqcm
    except ModuleNotFoundError as exc:
        if exc.name != 'tests.harness.pyqcm_driver':
            raise
        raise RuntimeError(
            '--impl pyqcm needs tests/harness/pyqcm_driver.py, not written yet'
        ) from exc
    return run_pyqcm


def _pick_scenarios(names: list[str] | None) -> list[Scenario]:
    """Matrix scenarios named in names, or all of them when names is None.

    Raises:
        ValueError: on an unknown or repeated name.
    """
    if names is None:
        return list(SCENARIOS)

    known = {s.name: s for s in SCENARIOS}
    unknown = sorted(set(names) - known.keys())
    if unknown or len(set(names)) != len(names):
        raise ValueError(f'bad --scenario {names}, unknown {unknown}, matrix is {sorted(known)}')
    return [known[n] for n in names]


def _summary(scn: Scenario, cap: Capture) -> list[str]:
    """Count line of one scenario plus one line per exception event."""
    kinds = Counter(e['kind'] for e in cap.events)
    head = (
        f'{scn.name}: {len(cap.figures)} figures, {len(cap.csvs)} csvs, '
        f'{len(cap.events)} events ({dict(sorted(kinds.items()))})'
    )
    lines = [head]
    for e in cap.events:
        if e['kind'] == 'exception':
            lines.append(f'  exception in {e["stage"]}: {e["type"]}: {e["text"]}')
    return lines


def _check_capture(scn: Scenario, cap: Capture) -> None:
    """Raise unless the capture holds enough CSVs and figures to be a usable golden."""
    if len(cap.csvs) < MIN_CSVS or len(cap.figures) < MIN_FIGURES:
        msg = f'{scn.name} captured {len(cap.csvs)} csvs and {len(cap.figures)} figures'
        raise RuntimeError(f'{msg}, need at least {MIN_CSVS} and {MIN_FIGURES}')


def _capture_all(scns: list[Scenario], impl: str, out: Path) -> None:
    """Run every scenario in its own temp workdir, check it, and write it to out/<name>."""
    runner = _load_runner(impl)
    for scn in scns:
        with tempfile.TemporaryDirectory(
            prefix=f'qcm-{scn.name}-', ignore_cleanup_errors=True
        ) as w:
            cap = runner(scn, Path(w))
        print('\n'.join(_summary(scn, cap)))
        _check_capture(scn, cap)
        write_capture(cap, out / scn.name)


def _earlier_manifests(golden_root: Path, version: str) -> list[tuple[str, dict]]:
    """(name, manifest) of each version below this one, newest first."""
    this = int(VERSION_RE.fullmatch(version).group(1))
    found = []
    for p in golden_root.iterdir():
        m = VERSION_RE.fullmatch(p.name)
        if p.is_dir() and m and int(m.group(1)) < this:
            found.append(
                (
                    int(m.group(1)),
                    p.name,
                    json.loads((p / compare.MANIFEST_NAME).read_text('utf-8')),
                )
            )
    return [(name, man) for _, name, man in sorted(found, reverse=True)]


def _build_manifest(
    stage_dir: Path,
    golden_root: Path,
    version: str,
    impl: str,
    scns: list[Scenario],
    self_contained: bool,
) -> dict:
    """Manifest of a staged capture, dropping blobs that match an earlier version (set as ref)."""
    earlier = [] if self_contained else _earlier_manifests(golden_root, version)
    artifacts = {}
    for scn in scns:
        for relpath, kind in sorted(compare.scan_artifacts(stage_dir / scn.name).items()):
            key = f'{scn.name}/{relpath}'
            base = stage_dir / scn.name / relpath
            sha = compare.artifact_sha256(base, kind)
            ref = None
            for prev, man in earlier:
                old = man['artifacts'].get(key)
                if old and old['kind'] == kind and old['sha256'] == sha:
                    ref = old['ref'] or f'{prev}/{key}'
                    break
            if ref is not None:
                for p in compare.blob_files(base, kind):
                    p.unlink()
            artifacts[key] = {
                'stage': compare.stage_of(relpath),
                'kind': kind,
                'sha256': sha,
                'ref': ref,
            }

    return {
        'version': version,
        'created_with': compare.env_versions(),
        'git_head': compare.git_head(REPO),
        'impl': impl,
        'scenarios': [s.name for s in scns],
        'artifacts': artifacts,
    }


def _check_staged(manifest: dict, stage_dir: Path, golden_root: Path, self_contained: bool) -> None:
    """Raise unless the staged version would load: scenario list, a blob per artifact, refs.

    Own blobs are looked up in stage_dir, refs under golden_root. A self-contained version
    may not hold a ref.
    """
    want = sorted(s.name for s in SCENARIOS)
    if sorted(manifest['scenarios']) != want:
        raise RuntimeError(f'staged scenarios {manifest["scenarios"]} != matrix {want}')
    if not manifest['artifacts']:
        raise RuntimeError(f'staged {manifest["version"]} lists 0 artifacts')

    for key, entry in manifest['artifacts'].items():
        ref = entry['ref']
        if self_contained and ref is not None:
            raise RuntimeError(f'{manifest["version"]} is self-contained but {key} has ref {ref!r}')
        base = golden_root / ref if ref else stage_dir / key
        if not compare.blob_files(base, entry['kind']):
            raise RuntimeError(f'{key} has no stored blob at {base}')


def _publish(stage_dir: Path, golden_root: Path, manifest: dict, self_contained: bool) -> None:
    """Write the manifest, check the staged version, and only then rename it into place."""
    _check_staged(manifest, stage_dir, golden_root, self_contained)
    (stage_dir / compare.MANIFEST_NAME).write_text(json.dumps(manifest, indent=1), encoding='utf-8')
    stage_dir.rename(golden_root / manifest['version'])


def _discard_staging(stage_dir: Path, golden_root: Path) -> None:
    """Delete a staging dir after a failed capture, once it is shown to be one.

    Raises:
        RuntimeError: if stage_dir is not a staging dir directly under golden_root.
    """
    ok = (
        stage_dir.is_dir()
        and stage_dir.name.startswith(STAGING_PREFIX)
        and stage_dir.resolve().parent == golden_root.resolve()
    )
    if not ok:
        raise RuntimeError(f'refusing to delete {stage_dir}, not a staging dir under {golden_root}')
    shutil.rmtree(stage_dir)


def _cmd_capture_golden(args: argparse.Namespace, scns: list[Scenario]) -> None:
    """Capture the full matrix into a staging dir, then move it to tests/golden/<version>."""
    version = args.version
    if VERSION_RE.fullmatch(version) is None:
        raise ValueError(f'--version must look like v0, got {version!r}')
    if args.scenario is not None:
        raise ValueError('--scenario with --version would write a partial golden, use --out DIR')
    if args.self_contained and version not in SELF_CONTAINED_VERSIONS:
        raise ValueError(
            f'--self-contained but {version!r} not in {sorted(SELF_CONTAINED_VERSIONS)}'
        )
    self_contained = args.self_contained or version in SELF_CONTAINED_VERSIONS

    final = GOLDEN_ROOT / version
    if final.exists():
        raise FileExistsError(f'golden version {final} already exists, refusing to touch it')

    GOLDEN_ROOT.mkdir(parents=True, exist_ok=True)
    # inside the golden root so the final rename stays on one volume
    stage_dir = Path(tempfile.mkdtemp(prefix=f'{STAGING_PREFIX}{version}-', dir=GOLDEN_ROOT))

    try:
        _capture_all(scns, args.impl, stage_dir)
        manifest = _build_manifest(stage_dir, GOLDEN_ROOT, version, args.impl, scns, self_contained)
        _publish(stage_dir, GOLDEN_ROOT, manifest, self_contained)
    except BaseException:
        _discard_staging(stage_dir, GOLDEN_ROOT)
        raise
    refs = sum(e['ref'] is not None for e in manifest['artifacts'].values())
    print(f'wrote {final}: {len(manifest["artifacts"])} artifacts, {refs} refs')


def _cmd_capture(args: argparse.Namespace) -> int:
    scns = _pick_scenarios(args.scenario)
    if args.out is None:
        _cmd_capture_golden(args, scns)
        return 0

    if args.self_contained:
        raise ValueError('--self-contained only applies with --version')
    _capture_all(scns, args.impl, args.out)
    print(f'wrote run dir {args.out}')
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    names = [s.name for s in SCENARIOS]
    ref = compare.load_version(GOLDEN_ROOT, args.ref, names)
    new = compare.load_version(GOLDEN_ROOT, args.new, names) if args.new else Path(args.run)
    rows = compare.diff_versions(ref, new)
    compare.write_diff_report(rows, args.out)
    print(f'{len(rows)} changed rows, report at {args.out}.md and {args.out}.json')
    for (scenario, status), n in sorted(Counter((r.scenario, r.status) for r in rows).items()):
        print(f'  {scenario} {status}: {n}')
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    names = [s.name for s in SCENARIOS]
    golden = compare.load_version(GOLDEN_ROOT, args.version, names)
    impl = golden.manifest['impl']
    # a no-artifact golden would diff clean against an empty run
    if not golden.manifest['artifacts']:
        raise RuntimeError(f'golden {args.version} lists 0 artifacts')

    with tempfile.TemporaryDirectory(prefix='qcm-verify-', ignore_cleanup_errors=True) as tmp:
        _capture_all(list(SCENARIOS), impl, Path(tmp))
        rows = compare.diff_versions(golden, Path(tmp))
    if args.out is not None:
        compare.write_diff_report(rows, args.out)

    for row in rows:
        print(f'changed: {row.anchor} {row.status}')
    verdict = 'deterministic' if not rows else 'NOT deterministic'
    print(f'verify {args.version} ({impl}): {len(rows)} changed rows, {verdict}')
    return 1 if rows else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Capture, diff, and verify golden versions.')
    sub = parser.add_subparsers(dest='command', required=True)

    cap = sub.add_parser('capture', help='capture a golden version or a run dir')
    where = cap.add_mutually_exclusive_group(required=True)
    where.add_argument('--version', help=f'golden version to create, like {GOLDEN_VERSION}')
    where.add_argument('--out', type=Path, help='run dir to write instead, no manifest')
    cap.add_argument('--impl', choices=IMPLS, required=True, help='implementation to run')
    cap.add_argument('--scenario', nargs='+', help='scenario names, only with --out')
    cap.add_argument(
        '--self-contained',
        action='store_true',
        help='store every blob, no refs (version must be in SELF_CONTAINED_VERSIONS)',
    )
    cap.set_defaults(func=_cmd_capture)

    diff = sub.add_parser('diff', help='diff a golden version against another or a run dir')
    diff.add_argument('--ref', required=True, help='golden version to diff against')
    target = diff.add_mutually_exclusive_group(required=True)
    target.add_argument('--new', help='golden version to diff')
    target.add_argument('--run', type=Path, help='run dir to diff')
    diff.add_argument('--out', type=Path, required=True, help='report path without suffix')
    diff.set_defaults(func=_cmd_diff)

    ver = sub.add_parser('verify', help='re-capture a golden version and require zero changes')
    ver.add_argument('--version', required=True, help='golden version to verify')
    ver.add_argument('--out', type=Path, help='report path without suffix')
    ver.set_defaults(func=_cmd_verify)
    return parser


def main() -> int:
    args = _parser().parse_args()
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
