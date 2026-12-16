"""Package a test build from a commit: export it, give it a beta version, and zip it.

  python scripts/package_beta.py <commit> <version> --output <dir> [--tree <dir>]

The commit keeps the version of its last public release everywhere except the
three labels the running program shows: `__version__` in `shiori/__init__.py`,
the version fallback in `shiori/static/app.js`, and the `?v=` cache labels in
`shiori/static/index.html`. The version must be `X.Y.Z-beta.N` and later than
that release. The export uses `core.autocrlf=false`, so the files keep the
repository's LF line endings on Windows too. The exported tree is kept, so the
test suite can be run in it before the package is deployed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.package_source import package, release_version  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
TEST_BUILD = re.compile(r'(\d+)\.(\d+)\.(\d+)-beta\.(\d+)')


def is_test_build_of(version: str, release: str) -> bool:
    """A test build carries a beta label of a version later than the release it was built from."""
    match = TEST_BUILD.fullmatch(version)
    if not match or not re.fullmatch(r'\d+\.\d+\.\d+', release):
        return False
    return tuple(map(int, match.groups()[:3])) > tuple(map(int, release.split('.')))


def _replace(path: Path, old: str, new: str, count: int | None = None) -> int:
    text = path.read_text('utf-8')
    found = text.count(old)
    if not found or count is not None and found != count:
        raise ValueError(f'{path.name}: expected {count or "some"} of {old!r}, found {found}')
    path.write_bytes(text.replace(old, new).encode('utf-8'))
    return found


def label(tree: Path, version: str) -> dict:
    """Change the three version labels in an exported release tree."""
    release = release_version(tree)
    if not is_test_build_of(version, release):
        raise ValueError(f'{version} is not X.Y.Z-beta.N of a version later than {release}')
    init = tree / 'shiori' / '__init__.py'
    quoted = re.search(r"""__version__ = (['"])""" + re.escape(release) + r'\1', init.read_text('utf-8'))
    if not quoted:
        raise ValueError(f'shiori/__init__.py does not set __version__ to {release}')
    _replace(init, quoted.group(0), f'__version__ = {quoted.group(1)}{version}{quoted.group(1)}', 1)
    _replace(tree / 'shiori' / 'static' / 'app.js', f'state.boot?.version || "{release}"',
             f'state.boot?.version || "{version}"', 1)
    index = tree / 'shiori' / 'static' / 'index.html'
    labels = _replace(index, f'?v={release}', f'?v={version}')
    left = set(re.findall(r'\?v=([^"&\s]+)', index.read_text('utf-8')))
    if left != {version} or release_version(tree) != version:
        raise ValueError(f'version labels left over after labelling: {sorted(left)}')
    return {'release': release, 'version': version, 'index_labels': labels}


def export(commit: str, tree: Path) -> str:
    """Write the commit's files into an empty folder with LF line endings."""
    if tree.exists() and any(tree.iterdir()):
        raise ValueError(f'{tree} is not empty')
    tree.mkdir(parents=True, exist_ok=True)
    full = subprocess.run(['git', 'rev-parse', '--verify', commit + '^{commit}'], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as scratch:
        archive = Path(scratch) / 'tree.tar'
        subprocess.run(['git', '-c', 'core.autocrlf=false', 'archive', '--format=tar', '-o', str(archive), full],
                       cwd=ROOT, check=True)
        with tarfile.open(archive) as source:
            source.extractall(tree, filter='data')
    return full


def main(argv=None) -> dict:
    parser = argparse.ArgumentParser(description='Package a Shiori test build from a commit')
    parser.add_argument('commit')
    parser.add_argument('version', help='X.Y.Z-beta.N, later than the release the commit carries')
    parser.add_argument('--output', type=Path, required=True, help='folder for the zip and its .sha256')
    parser.add_argument('--tree', type=Path, help='empty folder for the exported files (default: a new temporary folder)')
    args = parser.parse_args(argv)
    if not TEST_BUILD.fullmatch(args.version):
        parser.error('version must be X.Y.Z-beta.N')
    tree = (args.tree or Path(tempfile.mkdtemp(prefix=f'shiori-{args.version}-'))).resolve()
    commit = export(args.commit, tree)
    labels = label(tree, args.version)
    result = package(tree, args.output.resolve() / f'shiori-{args.version}-source.zip')
    return {'commit': commit, 'tree': str(tree), **labels, **result}


if __name__ == '__main__':
    print(json.dumps(main(), ensure_ascii=False, indent=1))
