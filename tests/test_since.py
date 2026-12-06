"""`since`: a declared floor lets a reviewed historical backfill omit a cell upstream had not yet published.

The floor is the only way a backfill may name fewer architectures than the
declaration; update candidates never take it (docs/usage.md).
"""
import pytest
from test_entry_form import TEMPLATED
from test_entry_form import descriptor as form_descriptor
from test_update import FakeGitHub
from test_xim import BACKFILL, WINDOWS_BACKFILL, backfilled, descriptor

from xpkgindex_update.adapters import xim_pkgindex as xim
from xpkgindex_update.lua_edit import Invalid

B = 'b' * 64
RESOURCES = '        resources = {'
FLOOR = '        since = { linux = { aarch64 = "0.9.0" } },\n'
PARTIAL = BACKFILL.replace('                aarch64 = {', '                -- aarch64 = {')


@pytest.fixture
def index(tmp_path):
    path = tmp_path / 'pkgs/f/foo.lua'
    path.parent.mkdir(parents=True)
    return tmp_path, path


def with_floor(text, floor=FLOOR):
    return text.replace(RESOURCES, floor + RESOURCES, 1) if floor else text


def verify(index, floor, linux):
    root, path = index
    path.write_text(with_floor(descriptor(), floor))
    before = path.read_text()
    path.write_text(backfilled(before, linux, WINDOWS_BACKFILL))
    return xim.verify_candidates(xim.package_info(path, root), before, FakeGitHub())


def cells(report):
    return {(a['platform'], a['arch']) for a in report['assets']}


def test_a_cell_below_its_floor_may_be_left_out(index):
    [report] = verify(index, FLOOR, PARTIAL)
    assert cells(report) == {('linux', 'x86_64'), ('windows', 'shared')}


def test_a_cell_at_or_above_its_floor_is_still_required(index):
    with pytest.raises(Invalid, match='architecture matrix'):
        verify(index, FLOOR.replace('0.9.0', '0.5.0'), PARTIAL)


def test_a_cell_below_its_floor_may_still_be_given_and_is_checked(index):
    [report] = verify(index, FLOOR, BACKFILL)
    assert ('linux', 'aarch64') in cells(report)
    with pytest.raises(Invalid, match='SHA256 mismatch'):
        verify(index, FLOOR, BACKFILL.replace('sha256 = "%s"' % B, 'sha256 = "%s"' % ('c' * 64), 1))


def test_without_a_floor_a_partial_backfill_is_still_refused(index):
    with pytest.raises(Invalid, match='architecture matrix'):
        verify(index, '', PARTIAL)


def test_a_floor_for_one_cell_leaves_the_others_required(index):
    # linux x86_64 is not floored, so a backfill that drops it is still refused.
    only_arm = BACKFILL.replace('                x86_64 = {', '                -- x86_64 = {')
    with pytest.raises(Invalid, match='architecture matrix'):
        verify(index, FLOOR, only_arm)


def test_a_floor_never_relaxes_an_update_candidate(index):
    root, path = index
    path.write_text(with_floor(descriptor()))
    before = path.read_text()
    newer = backfilled(before, PARTIAL, WINDOWS_BACKFILL).replace('"0.8.0"', '"1.2.0"').replace('/0.8.0/', '/v1.2.0/')
    path.write_text(newer)
    # validate_config refuses it first: the newest entry names fewer architectures than declared.
    with pytest.raises(Invalid, match='architecture'):
        xim.verify_candidates(xim.package_info(path, root), before, FakeGitHub())


@pytest.mark.parametrize(('since', 'error'), [
    ('{ linux = { riscv64 = "0.9.0" } }', 'do not declare'),
    ('{ macosx = { aarch64 = "0.9.0" } }', 'do not declare'),
    ('{ linux = { aarch64 = "not-a-version" } }', 'ordered version'),
    ('{ linux = { aarch64 = 9 } }', 'ordered version'),
    ('{ linux = "0.9.0" }', 'ordered version'),
])
def test_a_floor_names_a_declared_cell_and_an_ordered_version(index, since, error):
    root, path = index
    path.write_text(with_floor(descriptor(), '        since = %s,\n' % since))
    with pytest.raises(Invalid, match=error):
        xim.validate_config(xim.package_info(path, root))


# The other two spellings of an entry compare their architectures too: a
# template with a digest per architecture, and one artifact named for them.

def backfill_of(text, entry, floor):
    return with_floor(text, floor).replace('            ["1.0.0"] = {', entry + '            ["1.0.0"] = {', 1)


def check(index, before, after):
    root, path = index
    path.write_text(after)
    return xim.verify_candidates(xim.package_info(path, root), before, FakeGitHub())


TEMPLATE_ENTRY = '''            ["0.8.0"] = {
                arch_alias = { x86_64 = "amd64" },
                sha256 = { x86_64 = "%s" },
            },
''' % B


@pytest.mark.parametrize(('floor', 'error'), [(FLOOR, None), ('', 'architecture matrix')])
def test_the_template_form_may_omit_a_cell_below_its_floor(index, floor, error):
    before = with_floor(TEMPLATED, floor)
    after = backfill_of(TEMPLATED, TEMPLATE_ENTRY, floor)
    if error:
        with pytest.raises(Invalid, match=error):
            check(index, before, after)
        return
    [report] = check(index, before, after)
    assert cells(report) == {('linux', 'x86_64')}
    assert report['assets'][0]['resources']['GLOBAL']['url'] == 'https://example.org/v0.8.0/foo-amd64.tar.gz'


NAMED = '{ x86_64 = "https://example.org/${tag}/foo.tar.gz", aarch64 = "https://example.org/${tag}/foo.tar.gz" }'
NAMED_ENTRY = '''            ["0.8.0"] = {
                url = "https://example.org/v0.8.0/foo.tar.gz",
                sha256 = { x86_64 = "%s" },
            },
''' % B


@pytest.mark.parametrize(('floor', 'error'), [(FLOOR, None), ('', 'other architectures')])
def test_one_named_artifact_may_omit_a_cell_below_its_floor(index, floor, error):
    base = form_descriptor(NAMED, '{ x86_64 = "%s", aarch64 = "%s" }' % (B, B))
    before = with_floor(base, floor)
    after = backfill_of(base, NAMED_ENTRY, floor)
    if error:
        with pytest.raises(Invalid, match=error):
            check(index, before, after)
        return
    [report] = check(index, before, after)
    assert cells(report) == {('linux', 'x86_64')}
