"""A reviewed change may promote latest to a version already in the table.

Automatic updates stay append-only: the updater writes only a version it just
verified and appends. A reviewed change (a hand-opened line promotion, e.g.
llvm moving latest from 22.1.8 to the already published 23.1.3 entries) may
move latest to an existing newer version when the target is listed on every
platform that carries latest, its entry is preserved, and the move is strictly
forward. These tests state that rule and each way it is refused.
"""
import pytest
from test_update import FakeGitHub

from xpkgindex_update.adapters import xim_pkgindex as xim
from xpkgindex_update.lua_edit import Invalid

H = 'a' * 64


def descriptor(latest_linux='1.1.0', latest_windows='1.1.0', linux_11=True, windows_11=True):
    linux_11_entry = (
        '            ["1.1.0"] = { url = "https://example.org/1.1.0/foo-linux.tar.gz", sha256 = "%s" },\n' % H
        if linux_11 else '')
    windows_11_entry = (
        '            ["1.1.0"] = { url = "https://example.org/1.1.0/foo-win.zip", sha256 = "%s" },\n' % H
        if windows_11 else '')
    return '''package = {
    name = "foo", spec = "2",
    extensions = { autoupdate = {
        source = "https://github.com/acme/foo/releases", tag = "v${version}",
        resources = { GLOBAL = { url = {
            linux = "https://example.org/${tag}/foo-linux.tar.gz",
            windows = "https://example.org/${tag}/foo-win.zip",
        } } },
    } },
    xpm = {
        linux = {
            ["latest"] = { ref = "1.0.0" },
            ["1.0.0"] = { url = "https://example.org/1.0.0/foo-linux.tar.gz", sha256 = "%s" },
%s        },
        windows = {
            ["latest"] = { ref = "1.0.0" },
            ["1.0.0"] = { url = "https://example.org/1.0.0/foo-win.zip", sha256 = "%s" },
%s        },
    },
}
''' % (H, linux_11_entry, H, windows_11_entry)


def moved(before, target='1.1.0', linux=None, windows=None):
    after = before.replace('["latest"] = { ref = "1.0.0" }', '["latest"] = { ref = "%s" }' % target)
    if linux is not None:
        after = after.replace('["latest"] = { ref = "%s" }\n            ["1.0.0"] = { url = "https://example.org/1.0.0/foo-linux.tar.gz"' % target,
                              '["latest"] = { ref = "%s" }\n            ["1.0.0"] = { url = "https://example.org/1.0.0/foo-linux.tar.gz"' % linux)
    return after


def test_reviewed_advance_to_an_existing_newer_version_passes():
    before = descriptor()
    after = moved(before)
    with pytest.raises(Invalid, match='newly appended'):
        xim.guard(before, after)
    xim.guard(before, after, reviewed=True)


def test_advance_to_an_existing_version_is_rejected_when_automatic():
    before = descriptor()
    with pytest.raises(Invalid, match='newly appended'):
        xim.guard(before, moved(before), reviewed=False)


def test_advance_must_be_strictly_newer():
    before = descriptor().replace('["latest"] = { ref = "1.0.0" }', '["latest"] = { ref = "1.1.0" }')
    # Moving back to the earlier listed version is not an advance.
    after = before.replace('["latest"] = { ref = "1.1.0" }', '["latest"] = { ref = "1.0.0" }')
    with pytest.raises(Invalid, match='newer'):
        xim.guard(before, after, reviewed=True)
    # Staying on the same version is no movement (accepted, unchanged).
    xim.guard(before, before, reviewed=True)


def test_advance_to_a_target_missing_from_the_table_is_rejected():
    before = descriptor()
    with pytest.raises(Invalid, match='does not exist'):
        xim.guard(before, moved(before, target='1.2.0'), reviewed=True)


def test_advance_target_missing_on_a_platform_is_rejected():
    before = descriptor(windows_11=False)
    with pytest.raises(Invalid, match='does not exist'):
        xim.guard(before, moved(before), reviewed=True)


def test_reviewed_advance_does_not_allow_changing_the_target_entry():
    before = descriptor()
    after = moved(before).replace(H, 'b' * 64, 1)
    with pytest.raises(Invalid):
        xim.guard(before, after, reviewed=True)


def test_reviewed_advance_still_allows_metadata_and_hook_fixes():
    before = descriptor()
    after = moved(before).replace('    xpm = {', '    xpm = {').replace(
        'name = "foo", spec = "2",', 'name = "foo", spec = "2", extra = true,')
    xim.guard(before, after, reviewed=True)


def test_reviewed_advance_verifies_the_existing_target_resources(tmp_path):
    before = descriptor()
    after = moved(before)
    path = tmp_path / 'pkgs/f/foo.lua'
    path.parent.mkdir(parents=True)
    path.write_text(after)
    client = FakeGitHub()
    client.artifact = lambda url: {'url': url, 'size': 12, 'sha256': H, 'final_host': 'example.org'}
    [report] = xim.verify_candidates(xim.package_info(path, tmp_path), before, client, reviewed=True)
    assert report['candidate'] == '1.1.0' and report['kind'] == 'existing-latest'
    assert {a['platform'] for a in report['assets']} == {'linux', 'windows'}


def test_reviewed_advance_verification_checks_every_platform_resource(tmp_path):
    before = descriptor(windows_11=False)
    after = moved(before)
    path = tmp_path / 'pkgs/f/foo.lua'
    path.parent.mkdir(parents=True)
    path.write_text(after)
    client = FakeGitHub()
    client.artifact = lambda url: {'url': url, 'size': 12, 'sha256': H, 'final_host': 'example.org'}
    with pytest.raises(Invalid, match='does not exist'):
        xim.verify_candidates(xim.package_info(path, tmp_path), before, client, reviewed=True)


def test_reviewed_advance_verifies_a_source_template_target(tmp_path):
    before = '''package = {
    name = "foo", spec = "2",
    extensions = { autoupdate = {
        source = "https://github.com/acme/foo/releases",
        resources = { GLOBAL = "https://example.org/foo-${version}.tar.gz" },
    } },
    xpm = {
        source = "https://example.org/foo-${version}.tar.gz",
        linux = {
            ["latest"] = { ref = "1.0.0" },
            ["1.0.0"] = { sha256 = { x86_64 = "%s" } },
            ["1.1.0"] = { sha256 = { x86_64 = "%s" } },
        },
    },
}
''' % (H, H)
    after = before.replace('["latest"] = { ref = "1.0.0" }', '["latest"] = { ref = "1.1.0" }')
    path = tmp_path / 'pkgs/f/foo.lua'
    path.parent.mkdir(parents=True)
    path.write_text(after)
    client = FakeGitHub()
    client.artifact = lambda url: {'url': url, 'size': 12, 'sha256': H, 'final_host': 'example.org'}
    [report] = xim.verify_candidates(xim.package_info(path, tmp_path), before, client, reviewed=True)
    assert report['candidate'] == '1.1.0' and report['kind'] == 'existing-latest'
    assert report['assets'][0]['resources']['GLOBAL']['url'] == 'https://example.org/foo-1.1.0.tar.gz'
