"""A reviewed change may give an existing package a platform it did not have.

The platform has no table before the change: every version it lists is an
addition, verified like any other, and the other platforms are untouched.
"""
import pytest
from test_update import FakeGitHub
from test_xim import descriptor

from xpkgindex_update.adapters import xim_pkgindex as xim

WINDOWS = '''        windows = { ["latest"] = { ref = "1.0.0" },
            ["1.0.0"] = { url = "old.zip", sha256 = "old-win" }, },
'''


@pytest.fixture
def index(tmp_path):
    path = tmp_path / 'pkgs/f/foo.lua'
    path.parent.mkdir(parents=True)
    return tmp_path, path


def divergent(text):
    return text.replace('        source = "https://github.com/acme/foo/releases",',
                        '        divergence = "platform", source = "https://github.com/acme/foo/releases",', 1)


def test_a_platform_the_package_did_not_have_is_an_addition(index):
    root, path = index
    after = divergent(descriptor())
    assert WINDOWS in after
    before = after.replace(WINDOWS, '')
    # the new platform's entry is the declared asset, its digest the one served
    after = after.replace('url = "old.zip", sha256 = "old-win"',
                          'url = "https://example.org/v1.0.0/foo.zip", sha256 = "%s"' % ('b' * 64))
    path.write_text(after)
    reports = xim.verify_candidates(xim.package_info(path, root), before, FakeGitHub(), reviewed=True)
    cells = {(a['platform'], a['arch']) for r in reports for a in r['assets']}
    assert ('windows', 'shared') in cells
    assert not any(p == 'linux' for p, _ in cells), 'the untouched platform is not re-verified'
