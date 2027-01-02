"""One table of images that the systems refer to.

A package whose releases are images for every system states them once, in `xpm.openkal`; `linux`, `macosx` and `windows`
keep the versions they had as programs of their own and take the others from it.
"""
import pytest
from test_update import FakeGitHub

from xpkgindex_update.adapters import xim_pkgindex as xim
from xpkgindex_update.lua_edit import Invalid, parse
from xpkgindex_update.manifest import latest_of

IMAGE = '''["2.0.0"] = {
                x86_64 = { url = "https://example.org/v2.0.0/foo.okb", sha256 = "image" },
                aarch64 = { url = "https://example.org/v2.0.0/foo.okb", sha256 = "image" },
            },'''


def package(platforms, tables):
    urls = ''.join(f'{p} = {{ x86_64 = "https://example.org/${{tag}}/foo.okb", aarch64 = "https://example.org/${{tag}}/foo.okb" }}, '
                   for p in platforms)
    return f'''package = {{
    name = "foo", spec = "2",
    extensions = {{ autoupdate = {{
        source = "https://github.com/acme/foo/releases", tag = "v${{version}}",
        resources = {{ GLOBAL = {{ url = {{ {urls} }} }} }},
    }} }},
    xpm = {{
{tables}    }},
}}
'''


def own(platform):
    return f'''        {platform} = {{
            ["latest"] = {{ ref = "2.0.0" }},
            ["1.0.0"] = {{ url = "{platform}.tar.gz", sha256 = "{platform}" }},
            {IMAGE}
        }},
'''


BEFORE = package(['linux', 'windows'], own('linux') + own('windows'))
AFTER = package(['openkal'], f'''        openkal = {{
            ["latest"] = {{ ref = "2.0.0" }},
            {IMAGE}
        }},
        linux = {{
            inherits = "openkal",
            ["1.0.0"] = {{ url = "linux.tar.gz", sha256 = "linux" }},
        }},
        windows = {{
            inherits = "openkal",
            ["1.0.0"] = {{ url = "windows.tar.gz", sha256 = "windows" }},
        }},
''')


@pytest.fixture
def index(tmp_path):
    path = tmp_path / 'pkgs/f/foo.lua'
    path.parent.mkdir(parents=True)
    path.write_text(AFTER)
    return tmp_path, path


def test_tables_that_refer_to_the_images_hold_history(index):
    root, path = index
    info = xim.package_info(path, root)
    assert list(info['platforms']) == ['openkal']
    xim.validate_config(info)
    xpm = parse(AFTER).fields['xpm'].fields
    assert [latest_of(xpm, p).fields['ref'].string() for p in ('linux', 'windows', 'openkal')] == ['2.0.0'] * 3


def test_moving_the_images_to_one_table_is_a_review_and_downloads_nothing(index):
    root, path = index
    client = FakeGitHub()
    client.artifact = lambda url: pytest.fail(f'{url} was there before')
    assert xim.verify_candidates(xim.package_info(path, root), BEFORE, client, reviewed=True) == []
    with pytest.raises(Invalid, match='automatic updates'):
        xim.guard(BEFORE, AFTER)


def test_a_moved_image_is_the_one_that_was_there(index):
    root, path = index
    other = AFTER.replace('sha256 = "image"', 'sha256 = "another"')
    with pytest.raises(Invalid, match='existing version changed'):
        xim.guard(BEFORE, other, reviewed=True)
    with pytest.raises(Invalid, match='existing version was removed'):
        xim.guard(BEFORE, AFTER.replace('["1.0.0"] = { url = "linux.tar.gz", sha256 = "linux" },', ''), reviewed=True)


def test_versions_written_newest_first_keep_their_order_in_each_table():
    def newest_first(text):
        for system in ('linux', 'windows'):
            line = f'["1.0.0"] = {{ url = "{system}.tar.gz", sha256 = "{system}" }},'
            text = text.replace('            ' + line + '\n            ' + IMAGE, '            ' + IMAGE + '\n            ' + line)
        return text
    before = newest_first(BEFORE)
    assert before != BEFORE
    xim.guard(before, AFTER, reviewed=True)
    swapped = AFTER.replace('["1.0.0"] = { url = "linux.tar.gz", sha256 = "linux" },',
                            '["1.0.0"] = { url = "linux.tar.gz", sha256 = "linux" }, ["0.9.0"] = { url = "l", sha256 = "l" },')
    first = before.replace('["1.0.0"] = { url = "linux.tar.gz", sha256 = "linux" },',
                           '["0.9.0"] = { url = "l", sha256 = "l" }, ["1.0.0"] = { url = "linux.tar.gz", sha256 = "linux" },')
    with pytest.raises(Invalid, match='order changed'):
        xim.guard(first, swapped, reviewed=True)


def test_a_new_version_is_written_once(index):
    root, path = index
    client = FakeGitHub()
    client.releases = [{'tag_name': 'v2.1.0'}]
    record = xim.check_package(xim.package_info(path, root), client)
    assert record['status'] == 'update-ready', record
    assert {(a['platform'], a['arch']) for a in record['assets']} == {('openkal', 'x86_64'), ('openkal', 'aarch64')}
    assert xim.append(root, record, client)
    after = path.read_text()
    assert after.count('["2.1.0"] = {') == 1
    xpm = parse(after).fields['xpm'].fields
    assert latest_of(xpm, 'linux').fields['ref'].string() == '2.1.0'
    assert 'latest' not in xpm['linux'].fields


def test_an_entry_of_expressions_is_no_moved_one():
    old = parse('package = { xpm = { linux = { ["1.0.0"] = { url = base .. "a", sha256 = "a" }, '
                '["2.0.0"] = { url = "b", sha256 = "b" } } } }').fields['xpm'].fields
    new = parse('package = { xpm = { openkal = { ["1.0.0"] = { url = base .. "a", sha256 = "a" }, '
                '["2.0.0"] = { url = "b", sha256 = "b" } } } }').fields['xpm'].fields['openkal'].fields
    assert xim.moved_entries(old, new) == {"2.0.0"}


def test_a_revision_of_the_images_is_their_own_and_one_of_a_system_is_every_systems():
    """The images of a version are built apart from the systems' archives, so a repack of either leaves the other."""
    def stating(**revisions):
        return package(['linux'], ''.join(
            f'        {platform} = {{\n            ["latest"] = {{ ref = "1.0.0" }},\n            ["1.0.0"] = {{ '
            + (f'revision = {revisions[platform]}, ' if platform in revisions else '')
            + f'url = "{platform}.tar.gz", sha256 = "{platform}" }},\n        }},\n'
            for platform in ('openkal', 'linux', 'windows')))

    xim.guard(stating(), stating(openkal=1), reviewed=True)
    xim.guard(stating(), stating(linux=1, windows=1), reviewed=True)
    with pytest.raises(Invalid, match='must cover every platform; still unchanged: windows$'):
        xim.guard(stating(), stating(linux=1), reviewed=True)
    with pytest.raises(Invalid, match='must cover every platform; still unchanged: linux$'):
        xim.guard(stating(), stating(openkal=1, windows=1), reviewed=True)
