"""A public version reset must not silently skip packaged-app acceptance checks."""
import ast
import json
from pathlib import Path
import re
import zipfile

import pytest

from shiori import __version__
from scripts.smoke_contract import effective_contract_version
from scripts import package_source
from scripts.package_beta import is_test_build_of, label


ROOT = Path(__file__).resolve().parents[1]
# The last public release. A test build is that release's tree with only its
# version labels changed (scripts/package_beta.py), so its documents and
# packaged-app acceptance defaults still name the release.
RELEASE = '0.2.10'


def test_first_public_release_keeps_all_current_packaged_app_checks():
    public = effective_contract_version('0.1.0')
    assert public == effective_contract_version('0.10.0')
    # These contracts introduced knowledge import, routing, MCP, isolation,
    # backup/replay, and the frozen worker/admin/computer/distillation suite.
    assert all(public >= threshold for threshold in ((0, 2), (0, 3), (0, 4), (0, 5), (0, 6), (0, 8)))


@pytest.mark.parametrize('version', ['0.1.1', '0.1.2', '0.1.999'])
def test_public_patch_releases_keep_the_full_contract(version):
    assert effective_contract_version(version) == effective_contract_version('0.10.0')


@pytest.mark.parametrize('version, expected', [
    ('0.2.0', (0, 10)), ('0.2.1', (0, 10)), ('0.2.1-beta', (0, 10)),
    ('0.2.1-rc.1', (0, 10)), ('0.3.0', (0, 10)),
    ('0.4.0', (0, 10)), ('0.5.0', (0, 10)), ('0.6.0', (0, 10)),
    ('0.8.0', (0, 10)), ('0.9.0', (0, 10)), ('0.10.0', (0, 10)),
    ('0.11.0', (0, 11)), ('1.0.0', (1, 0)),
])
def test_later_public_releases_do_not_reduce_acceptance_coverage(version, expected):
    assert effective_contract_version(version) == expected


@pytest.mark.parametrize('name', ['smoke_portable.py', 'smoke_installer.py'])
@pytest.mark.parametrize('version', ['0.1.0', '0.1.6', __version__, '0.3.0'])
def test_actual_smoke_feature_guards_use_the_full_public_contract(name, version):
    tree = ast.parse((ROOT / 'scripts' / name).read_text('utf-8-sig'))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    assignment = next(node for node in ast.walk(main) if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == 'version' for target in node.targets))
    assert isinstance(assignment.value, ast.Call)
    assert assignment.value.func.id == 'effective_contract_version'
    guards = []
    for node in ast.walk(main):
        if not isinstance(node, ast.Compare) or not any(isinstance(op, (ast.GtE, ast.Gt, ast.Lt, ast.LtE)) for op in node.ops):
            continue
        # Do not let a later check bypass the public-to-internal mapping.
        assert not any(isinstance(part, ast.Attribute) and part.attr in ('version', 'expect_version')
                       for part in ast.walk(node)), ast.unparse(node)
        if any(isinstance(part, ast.Name) and part.id == 'version' for part in ast.walk(node)):
            guards.append(node)
    assert guards, 'Packaged-app feature acceptance gates unexpectedly disappeared'
    for guard in guards:
        enabled = eval(compile(ast.Expression(body=guard), name, 'eval'), {'__builtins__': {}},
                       {'version': effective_contract_version(version)})
        assert enabled, 'Public release skipped: ' + ast.unparse(guard)


def test_release_version_and_web_asset_cache_labels_match():
    assert __version__ == RELEASE or is_test_build_of(__version__, RELEASE)
    versions = re.findall(r'\?v=([^"&\s]+)', (ROOT / 'shiori/static/index.html').read_text('utf-8'))
    assert versions and set(versions) == {__version__}


def test_beta_release_source_archive_preserves_version_and_identity(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    version_file = source / 'shiori' / '__init__.py'
    version_file.parent.mkdir(parents=True)
    version_file.write_text("__version__ = '0.2.1-beta'\n", encoding='utf-8')
    monkeypatch.setattr(package_source, 'source_files', lambda root: [version_file])
    result = package_source.package(source)
    assert result['version'] == '0.2.1-beta'
    archive = source / 'dist' / 'shiori-0.2.1-beta-source.zip'
    with zipfile.ZipFile(archive) as packaged:
        assert packaged.namelist() == [
            'shiori-0.2.1-beta-source/shiori/__init__.py',
            'shiori-0.2.1-beta-source/SOURCE_MANIFEST.json',
        ]
        manifest = json.loads(packaged.read('shiori-0.2.1-beta-source/SOURCE_MANIFEST.json'))
        assert manifest['version'] == '0.2.1-beta'
    # The checksum file must be in `sha256sum -c` format with a bare LF, also on Windows.
    checksum = (source / 'dist' / 'shiori-0.2.1-beta-source.sha256').read_bytes()
    assert checksum == f"{result['sha256']}  shiori-0.2.1-beta-source.zip\n".encode('ascii')


@pytest.mark.parametrize('version', ['0.2.1-', '0.2.1-beta/', '0.2.1-beta\n'])
def test_invalid_prerelease_labels_cannot_be_used_as_package_paths(tmp_path, version):
    path = tmp_path / 'shiori' / '__init__.py'
    path.parent.mkdir()
    path.write_text(f'__version__ = {version!r}\n', encoding='utf-8')
    with pytest.raises(ValueError):
        package_source.release_version(tmp_path)


@pytest.mark.parametrize('name', ['smoke_auth_v9.py', 'smoke_workflow_v9.py', 'smoke_portable.py', 'smoke_installer.py'])
def test_packaged_acceptance_defaults_target_the_public_release(name):
    tree = ast.parse((ROOT / 'scripts' / name).read_text('utf-8-sig'))
    options = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Attribute) and node.func.attr == 'add_argument'
               and any(isinstance(arg, ast.Constant) and arg.value == '--expect-version' for arg in node.args)]
    assert len(options) == 1
    assert next(item.value.value for item in options[0].keywords if item.arg == 'default') == RELEASE


@pytest.mark.parametrize('version, release, expected', [
    ('0.2.9-beta.4', '0.2.8', True), ('0.3.0-beta.1', '0.2.8', True), ('1.0.0-beta.12', '0.2.8', True),
    ('0.2.8-beta.1', '0.2.8', False), ('0.2.7-beta.1', '0.2.8', False), ('0.2.9', '0.2.8', False),
    ('0.2.9-beta', '0.2.8', False), ('0.2.9-rc.1', '0.2.8', False), ('0.2.9-beta.1', '0.2.8-beta.3', False),
])
def test_a_test_build_is_a_numbered_beta_of_a_later_version(version, release, expected):
    assert is_test_build_of(version, release) is expected


def release_tree(path, quote="'"):
    (path / 'shiori' / 'static').mkdir(parents=True)
    (path / 'shiori' / '__init__.py').write_text(f'__version__ = {quote}0.2.8{quote}\n', encoding='utf-8')
    (path / 'shiori' / 'static' / 'app.js').write_text(
        'const versionLabel = (state.boot?.version || "0.2.8").replace(/-beta$/, " beta");\n', encoding='utf-8')
    (path / 'shiori' / 'static' / 'index.html').write_text(
        '<link href="/static/app.css?v=0.2.8&amp;x=1"><script src="/static/app.js?v=0.2.8"></script>\n', encoding='utf-8')
    return path


@pytest.mark.parametrize('quote', ["'", '"'])
def test_labelling_a_test_build_changes_only_the_three_version_labels(tmp_path, quote):
    tree = release_tree(tmp_path, quote)
    notes = tree / 'RELEASE_NOTES.md'
    notes.write_text('# Shiori 0.2.8\n', encoding='utf-8')
    assert label(tree, '0.2.9-beta.4') == {'release': '0.2.8', 'version': '0.2.9-beta.4', 'index_labels': 2}
    assert (tree / 'shiori' / '__init__.py').read_text('utf-8') == f'__version__ = {quote}0.2.9-beta.4{quote}\n'
    assert '"0.2.9-beta.4"' in (tree / 'shiori' / 'static' / 'app.js').read_text('utf-8')
    index = (tree / 'shiori' / 'static' / 'index.html').read_text('utf-8')
    assert set(re.findall(r'\?v=([^"&\s]+)', index)) == {'0.2.9-beta.4'}
    assert notes.read_text('utf-8') == '# Shiori 0.2.8\n'
    assert b'\r' not in (tree / 'shiori' / 'static' / 'index.html').read_bytes()


@pytest.mark.parametrize('version', ['0.2.8-beta.1', '0.2.9', '0.2.9-rc.1'])
def test_labelling_refuses_a_version_that_is_not_a_later_beta(tmp_path, version):
    tree = release_tree(tmp_path)
    with pytest.raises(ValueError):
        label(tree, version)
    assert (tree / 'shiori' / '__init__.py').read_text('utf-8') == "__version__ = '0.2.8'\n"


def test_labelling_refuses_a_tree_whose_labels_do_not_all_name_the_release(tmp_path):
    tree = release_tree(tmp_path)
    index = tree / 'shiori' / 'static' / 'index.html'
    index.write_text(index.read_text('utf-8') + '<script src="/static/old.js?v=0.2.7"></script>\n', encoding='utf-8')
    with pytest.raises(ValueError, match='left over'):
        label(tree, '0.2.9-beta.1')
