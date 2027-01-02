"""Explicit xim policy: complete resource matrices and atomic latest advancement."""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .. import appcast
from ..github import BudgetExceeded, GitHub, WaitingAssets
from ..lua_edit import Invalid, parse
from ..manifest import (
    PLATFORMS,
    assert_preserved,
    descriptor_digest,
    expand,
    latest_of,
    ordered,
    platform_chain,
    referred,
    resolved_entry,
    tag_version,
)
from ..manifest import (
    version_key as release_key,
)

FORMAT = 2
ARCHES = {'x86_64', 'aarch64', 'x86', 'armv7', 'riscv64'}


def version_key(version):
    # A numeric upstream build is part of the index identity (e.g. JDK +7).
    build = version.partition('+')[2]
    return (*release_key(version), int(build) if build.isdigit() else -1)


def package_info(path: Path, root: Path) -> dict:
    root = root.resolve()
    original, path = path, path.resolve()
    if original.is_symlink() or not path.is_relative_to(root / 'pkgs'):
        raise Invalid('descriptor must be a regular file inside pkgs')
    text = path.read_bytes().decode('utf-8')
    pkg = parse(text).table()
    ns = pkg.get('namespace')
    ext = pkg.get('extensions')
    auto = ext.table().get('autoupdate') if ext else None
    platforms = {}
    xpm = pkg.get('xpm')
    if xpm:
        for plat, node in xpm.table().items():
            if plat in PLATFORMS and node.kind == 'table':
                # A table that refers to another one of the package and states no `latest` of its own holds history: new
                # versions are the other table's, which it reads (`linux = { inherits = "openkal", ["1.0"] = ... }`).
                if referred(node) in xpm.table() and 'latest' not in node.fields:
                    continue
                entries = {v: n for v, n in node.fields.items() if re.match(r'^(?:[0-9]|b[0-9])', v)}
                if entries:
                    platforms[plat] = {'node': node, 'entries': entries}
    return {'id': (ns.string() if ns else 'xim') + ':' + pkg['name'].string(),
            'path': path.relative_to(root).as_posix(), 'text': text, 'package': pkg,
            'platforms': platforms, 'direct': [], 'autoupdate': auto.plain() if auto else None}


def regions(value):
    if isinstance(value, str):
        return {'GLOBAL': value}
    if isinstance(value, dict) and value and set(value) <= {'GLOBAL', 'CN'}:
        return value
    raise Invalid('resource must be an HTTPS URL or a region map')


def config(info):
    """Normalize the public URL-based declaration; no legacy xim translation."""
    auto = info['autoupdate']
    if not isinstance(auto, dict) or not {'source', 'resources'} <= set(auto) or set(auto) - {'source', 'resources', 'tag', 'latest', 'verify', 'divergence', 'since'}:
        raise Invalid('xim autoupdate requires source and resources; optional tag, latest, verify, divergence, since')
    if auto.get('divergence', 'shared') not in ('shared', 'platform'):
        raise Invalid('divergence must be shared or platform')
    floors = auto.get('since', {})
    if not isinstance(floors, dict) or any(
            not isinstance(arches, dict) or any(not isinstance(v, str) or not ordered(v) for v in arches.values())
            for arches in floors.values()):
        raise Invalid('since must map platform and architecture to an ordered version')
    source = auto['source']
    match = re.fullmatch(r'https://github\.com/([\w.-]+/[\w.-]+)/(releases|tags)/?', source if isinstance(source, str) else '')
    if not match and not appcast.is_appcast(source):
        raise Invalid('unsupported-source: no version parser for this source URL')
    if not match and 'tag' in auto:
        raise Invalid('tag templates apply only to GitHub sources')
    targets = auto['resources']
    if not isinstance(targets, dict) or not targets or set(targets) - {'GLOBAL', 'CN'}:
        raise Invalid('resources must declare GLOBAL and/or CN')
    normalized = {}
    for region, value in targets.items():
        value = {'url': value} if isinstance(value, str) else value
        if not isinstance(value, dict) or 'url' not in value or set(value) - {'url', 'required'}:
            raise Invalid('resource target requires url; optional required')
        required = value.get('required', True)
        if not isinstance(required, bool):
            raise Invalid('required must be boolean')
        normalized[region] = {**value, 'required': required}
    if not any(v['required'] for v in normalized.values()):
        raise Invalid('at least one resource target must be required')
    return {**auto, 'upstream': match[1] if match else source,
            'discovery': match[2] if match else 'appcast',
            'latest': auto.get('latest', 'advance'), 'targets': normalized}


def release_version(auto, tag):
    if 'tag' in auto:
        return tag_version(auto['tag'], tag)
    return tag_version('v${version}' if tag.startswith('v') else '${version}', tag)


def matrix(info):
    result = {}
    for region, target in config(info)['targets'].items():
        urls = target['url']
        if isinstance(urls, dict) and set(urls) <= set(PLATFORMS):
            if set(urls) != set(info['platforms']):
                raise Invalid('URL platforms must equal the versioned platform set')
        else:
            urls = dict.fromkeys(info['platforms'], urls)
        for plat, value in urls.items():
            arches = value if isinstance(value, dict) and set(value) <= ARCHES else {'shared': value}
            if not arches:
                raise Invalid('empty architecture matrix')
            for arch, url in arches.items():
                if not isinstance(url, str):
                    raise Invalid('resource leaf must be an HTTPS URL template')
                result.setdefault(plat, {}).setdefault(arch, {})[region] = url
    for arches in result.values():
        if any(set(regions) != set(config(info)['targets']) for regions in arches.values()):
            raise Invalid('resource targets must declare identical platform/architecture matrices')
    return result


def platform_divergent(info):
    auto = info['autoupdate']
    return isinstance(auto, dict) and auto.get('divergence') == 'platform'


def latest_refs(info):
    refs = {}
    for plat, p in info['platforms'].items():
        latest = p['node'].fields.get('latest')
        if latest is None or set(latest.table()) != {'ref'}:
            raise Invalid('every versioned platform needs a literal latest.ref')
        ref = latest.fields['ref'].string()
        if ref not in p['entries'] or not ordered(ref):
            raise Invalid('latest must name an existing ordered version')
        refs[plat] = ref
    if len(set(refs.values())) != 1 and not platform_divergent(info):
        raise Invalid('policy-required: current platform latest refs disagree')
    return refs


def entry_arches(entry):
    if entry.kind != 'table':
        return None
    arches = set(entry.fields) & ARCHES
    if arches:
        return arches
    sha = entry.fields.get('sha256')
    return set(sha.fields) if sha and sha.kind == 'table' else None


def platform_source(xpm_fields, plat):
    """The `source` an entry without a URL downloads: its platform's, else xpm's."""
    section = xpm_fields.get(plat)
    node = section.fields.get('source') if section is not None and section.kind == 'table' else None
    return node if node is not None else xpm_fields.get('source')


def named_artifact(entry, source=None):
    """The architectures one artifact is named for, or None.

    `{ url = <fixed url>, sha256 = { x86_64 = h } }` is one artifact for x86_64;
    `sha256 = { x86_64 = h, aarch64 = h }` (the same hash under each) is one
    artifact without machine code, for both (xim-pkgindex: an entry names the
    architectures it is for). A URL template with ${arch} beside a digest
    table is an artifact per architecture instead, as is a per-architecture
    resource map."""
    if entry is None or entry.kind != 'table' or set(entry.fields) & ARCHES:
        return None
    sha, url = entry.fields.get('sha256'), entry.fields.get('url') or source
    if not sha or sha.kind != 'table' or not sha.fields or url is None:
        return None
    try:
        urls = regions(url.plain())
    except Invalid:
        return None
    if any('${arch' in u for u in urls.values()):
        return None
    if set(sha.fields) - ARCHES or len({n.plain() for n in sha.fields.values()}) != 1:
        return None
    return list(sha.fields)


def newest_entry(info, plat):
    entries = info['platforms'][plat]['entries']
    return entries[max((v for v in entries if ordered(v)), key=version_key)]


def artifact_form(info, plat, arches):
    """The architectures a new version's one artifact is written under, when
    the platform's newest entry is one named artifact and the declaration
    gives one URL for it (shared, or under those same architectures, all the
    same template). None: the new version is written per architecture, or
    as one unnamed artifact, as the declaration gives it."""
    named = named_artifact(newest_entry(info, plat), platform_source(info['package']['xpm'].fields, plat))
    if not named:
        return None
    if set(arches) == {'shared'}:
        return named
    templates = {json.dumps(regions_, sort_keys=True) for regions_ in arches.values()}
    if set(arches) == set(named) and len(templates) == 1:
        return named
    return None


SOURCE_VARIABLES = {'${version}', '${arch_alias}', '${arch}'}


def template_aliases(entry):
    """The aliases of a template-form entry, or None.

    `{ arch_alias = { x86_64 = "amd64" }, sha256 = { x86_64 = h } }` downloads
    through its platform's `source` template: the alias fills `${arch_alias}`
    and each architecture has its own digest. An entry that names a URL or an
    architecture key is another form."""
    if entry is None or entry.kind != 'table' or set(entry.fields) & ARCHES or 'url' in entry.fields:
        return None
    alias, sha = entry.fields.get('arch_alias'), entry.fields.get('sha256')
    if alias is None or sha is None or alias.kind != 'table' or sha.kind != 'table' or not sha.fields:
        return None
    aliases, digests = alias.plain(), sha.plain()
    if set(digests) - ARCHES or not set(digests) <= set(aliases) or not all(isinstance(v, str) for v in aliases.values()):
        return None
    return aliases


def source_urls(source, version, arch, alias):
    """The URL of each region of a platform `source` for one architecture, or None
    when the template needs more than the version and the architecture."""
    try:
        urls = regions(source.plain())
    except Invalid:
        return None
    result = {}
    for region, template in urls.items():
        if set(re.findall(r'\$\{[^}]*\}', template)) - SOURCE_VARIABLES:
            return None
        result[region] = template.replace('${version}', version).replace('${arch_alias}', alias).replace('${arch}', arch)
    return result


def template_form(info, plat, version, values):
    """The entry for a new version in the form of the platform's newest entry
    when that is a template-form entry and the verified URLs are what its
    `source` template gives for the version. None: written per architecture."""
    source = platform_source(info['package']['xpm'].fields, plat)
    aliases = template_aliases(newest_entry(info, plat))
    if source is None or aliases is None or 'shared' in values or set(values) - set(aliases):
        return None
    for arch, value in values.items():
        urls = source_urls(source, version, arch, aliases[arch])
        resource = value['url'] if isinstance(value['url'], dict) else {'GLOBAL': value['url']}
        if urls is None or any(urls.get(region) != url for region, url in resource.items()):
            return None
    return {'arch_alias': {arch: aliases[arch] for arch in values}, 'sha256': {arch: value['sha256'] for arch, value in values.items()}}


def validate_config(info):
    auto = config(info)
    if auto['latest'] not in ('advance', 'keep'):
        raise Invalid('latest policy must be advance or keep')
    if auto.get('verify') not in (None, 'sha256-sidecar'):
        raise Invalid('unsupported verification policy')
    if 'tag' in auto:
        if not isinstance(auto['tag'], str):
            raise Invalid('tag must be a string')
        tag_version(auto['tag'], '')
    if not info['platforms']:
        raise Invalid('no versioned platforms')
    refs = latest_refs(info)
    for plat, floors in auto.get('since', {}).items():
        if any(arch not in matrix(info).get(plat, {}) for arch in floors):
            raise Invalid('since names a platform or architecture the resources do not declare')
    for plat, arches in matrix(info).items():
        entries = info['platforms'][plat]['entries']
        newest = max((v for v in entries if ordered(v)), key=version_key)
        expected = entry_arches(entries[newest]) or entry_arches(entries[refs[plat]])
        if named_artifact(entries[newest], platform_source(info['package']['xpm'].fields, plat)) \
                and set(arches) == {'shared'}:
            expected = None   # one artifact, written under the architectures it names
        if expected and set(arches) != expected:
            raise Invalid(f'architecture set changed for {plat}: {sorted(expected)} -> {sorted(arches)}')
        if not expected and len(arches) > 1:
            baseline = info['platforms'][plat]['entries'][refs[plat]]
            declared = info['package'].get('archs')
            declared = {n.string() for n in declared.fields.values()} if declared else set()
            declared = {'aarch64' if a == 'arm64' else a for a in declared}
            if baseline.kind != 'expr' or set(arches) != declared:
                raise Invalid(f'policy-required: {plat} has no verified multi-architecture baseline')
        for resources in arches.values():
            for url in resources.values():
                if not isinstance(url, str) or not url.startswith('https://'):
                    raise Invalid('URL template must use HTTPS')
                if '${version}' not in url and '${tag}' not in url:
                    raise Invalid('resource URL must be versioned')
                expand(url, '0.0', 'v0.0')


def verify_resource(github, url, sidecar):
    resource = github.artifact(url)
    if sidecar:
        match = re.fullmatch(r'([0-9a-fA-F]{64})\s+\*?(.+?)\s*', github.text(url + '.sha256'))
        filename = unquote(urlsplit(url).path.rsplit('/', 1)[-1])
        if not match or match[2] != filename or match[1].lower() != resource['sha256']:
            raise Invalid(f'sidecar filename/hash mismatch: {url}')
        resource = {**resource, 'sidecar_sha256': match[1].lower()}
    return resource


def check_package(info, github: GitHub):
    record = {'id': info['id'], 'path': info['path'], 'status': 'error'}
    try:
        validate_config(info)
        auto = config(info)
        refs = latest_refs(info)
        current = max(refs.values(), key=version_key)
        existing = set().union(*(p['entries'] for p in info['platforms'].values()))
        if any(not ordered(v) for v in existing):
            raise Invalid('policy-required: historical version has no release ordering')
        floor = max(existing, key=version_key)
        record.update(current=current, repo=auto['upstream'], latest_policy=auto['latest'],
                      latest_before=refs, descriptor_sha256=descriptor_digest(info['text']))
        if auto['discovery'] == 'appcast':
            return check_appcast(info, github, record, floor)
        releases = github.listing(auto['upstream'], 'releases') if auto['discovery'] == 'releases' else []
        dates = [r.get('published_at', '') for r in releases if release_version(auto, r['tag_name']) == current]
        current_date = max(dates, default='')
        excluded = {r['tag_name'] for r in releases if r.get('draft') or r.get('prerelease')}
        candidates = {}
        for r in releases:
            if r['tag_name'] in excluded or current_date and r.get('published_at', '') < current_date:
                continue
            v = release_version(auto, r['tag_name'])
            if v:
                candidates[r['tag_name']] = v
        record['discovery'] = 'releases'
        if not candidates:
            record['discovery'] = 'tags'
            for t in github.listing(auto['upstream'], 'tags'):
                v = release_version(auto, t['name'])
                if v and t['name'] not in excluded:
                    candidates[t['name']] = v
        if not candidates:
            raise Invalid('policy-required: no matching stable release or numeric tag')
        newest = max(candidates.values(), key=version_key)
        presence = [newest in p['entries'] for p in info['platforms'].values()]
        if any(presence) and not all(presence):
            raise Invalid('existing-version-conflict: candidate exists on only some platforms')
        ahead = {t: v for t, v in candidates.items() if version_key(v)[0] == version_key(floor)[0] and version_key(v) > version_key(floor)}
        if not ahead:
            record['status'] = 'up-to-date'
            return record
        # The first complete candidate is the newest true intersection.
        record['attempts'] = []
        for tag in sorted(ahead, key=lambda t: version_key(ahead[t]), reverse=True):
            candidate = ahead[tag]
            record['attempted_candidate'] = candidate
            if sum(version_key(v) == version_key(candidate) for v in ahead.values()) != 1:
                raise Invalid('ambiguous version spellings or tags')
            try:
                assets, unavailable = collect_assets(info, github, candidate, tag)
            except WaitingAssets as exc:
                record['attempts'].append({'version': candidate, 'reason': str(exc)})
                continue
            record.update(candidate=candidate, tag=tag, upstream_commit=github.commit(auto['upstream'], tag),
                          latest_after=candidate if auto['latest'] == 'advance' else current,
                          status='update-ready', assets=assets, optional_unavailable=unavailable)
            return record
        record.update(status='waiting-assets', reason='no newer version has all required resources')
    except WaitingAssets as exc:
        record.update(status='waiting-assets', reason=str(exc))
    except BudgetExceeded as exc:
        record.update(status='budget-deferred', reason=str(exc))
    except (Invalid, OSError, ValueError, KeyError) as exc:
        reason = str(exc)
        status = next((s for s in ('policy-required', 'existing-version-conflict') if reason.startswith(s)), 'error')
        record.update(status=status, reason=reason)
    return record


def check_appcast(info, github, record, floor):
    auto = config(info)
    releases = appcast.releases(github, auto['source'])
    record.pop('repo')
    record.update(source=auto['source'], discovery='appcast', attempts=[])
    ahead = sorted((v for v in releases if version_key(v) > version_key(floor)), key=version_key, reverse=True)
    if not ahead:
        record['status'] = 'up-to-date'
        return record
    for version in ahead:
        record['attempted_candidate'] = version
        try:
            assets, unavailable = collect_assets(info, github, version, version)
        except WaitingAssets as exc:
            record['attempts'].append({'version': version, 'reason': str(exc)})
            continue
        appcast.validate_assets(releases[version], assets, auto['targets'])
        record.update(candidate=version, tag=version,
                      source_release_sha256=appcast.digest(releases[version]),
                      latest_after=version if auto['latest'] == 'advance' else record['current'],
                      status='update-ready', assets=assets, optional_unavailable=unavailable)
        return record
    record.update(status='waiting-assets', reason='no newer appcast version has all required resources')
    return record


def resource_host(resource):
    return resource.get('final_host') or urlsplit(resource.get('final_url', resource['url'])).hostname or ''


def github_fallback(resource):
    host = resource_host(resource)
    return host == 'github.com' or host.endswith('.githubusercontent.com')


def global_fallback(resources):
    """An external CN endpoint redirecting to GLOBAL's host is not a ready mirror."""
    if not {'GLOBAL', 'CN'} <= set(resources):
        return False
    global_resource, cn_resource = resources['GLOBAL'], resources['CN']
    return (urlsplit(global_resource['url']).hostname != urlsplit(cn_resource['url']).hostname
            and resource_host(global_resource) == resource_host(cn_resource))


def collect_assets(info, github, version, tag):
    """A target covers the complete matrix, or is omitted in its entirety."""
    auto, expected = config(info), matrix(info)
    checked, unavailable = {}, {}
    for region, target in auto['targets'].items():
        resources = {}
        try:
            for plat, arches in expected.items():
                for arch, templates in arches.items():
                    url = expand(templates[region], version, tag)
                    resource = verify_resource(github, url, auto.get('verify') == 'sha256-sidecar')
                    if region == 'CN' and github_fallback(resource):
                        raise WaitingAssets('CN mirror redirects to GitHub; mirror asset is not available')
                    resources[plat, arch] = resource
        except BudgetExceeded:
            raise
        except (WaitingAssets, Invalid, OSError, ValueError) as exc:
            if target['required']:
                raise
            unavailable[region] = str(exc)
            continue
        checked[region] = resources
    assets = []
    for plat, arches in expected.items():
        for arch in arches:
            resources = {region: checks[plat, arch] for region, checks in checked.items()}
            if global_fallback(resources):
                if auto['targets']['CN']['required']:
                    raise WaitingAssets('CN mirror redirects to the GLOBAL download host')
                unavailable['CN'] = 'CN mirror redirects to the GLOBAL download host'
            required_hashes = {r['sha256'] for region, r in resources.items() if auto['targets'][region]['required']}
            if len(required_hashes) != 1:
                raise Invalid(f'required resource hashes differ for {plat}/{arch}: ' + ', '.join(f"{region}={r['sha256']} ({r['size']} bytes)" for region, r in resources.items() if auto['targets'][region]['required']))
            for region in list(resources):
                if resources[region]['sha256'] not in required_hashes:
                    unavailable[region] = 'optional mirror content differs from required resource'
            assets.append({'platform': plat, 'arch': arch, 'resources': resources})
    # Omit an optional target from all cells if any of its resources disagree.
    for asset in assets:
        asset['resources'] = {r: v for r, v in asset['resources'].items() if r not in unavailable}
    return assets, unavailable


def candidate_tag(info, version, assets):
    auto, expected = config(info), matrix(info)
    if 'tag' in auto:
        choices = [auto['tag'].replace('${version:dash}', version.replace('.', '-')).replace('${version:underscore}', version.replace('.', '_')).replace('${version}', version)]
    else:
        choices = [version, 'v' + version]
    matches = [tag for tag in choices if all(
        resource['url'] == expand(expected[a['platform']][a['arch']][region], version, tag)
        for a in assets for region, resource in a['resources'].items())]
    if not matches:
        raise Invalid('candidate URLs differ from the declared matrix')
    # When no URL uses ${tag}, either spelling yields the same artifacts. Resolve
    # against the upstream commit in append; candidate verification checks bytes.
    return matches[0]


def historical(version, old):
    """A version the updater can never append: not newer than every existing one.

    append() only writes a candidate newer than every version already declared,
    so an older addition is a reviewed backfill, not an update candidate. Its
    resources are checked as declared rather than against the release template,
    which describes the asset shape of future releases only."""
    existing = [version_key(v) for p in old.values() if p.kind == 'table'
                for v in p.fields if ordered(v)]
    return bool(existing) and version_key(version) < max(existing)


def accepts(info, plat, version, declared, have, backfill):
    """Whether an addition's architectures satisfy the declared matrix.

    An update candidate carries exactly the declared architectures. A historical
    backfill may leave out the ones `since` says upstream had not yet published
    at that version, and nothing else."""
    if declared == {'shared'}:
        return True
    if not backfill:
        return have == declared
    floors = config(info).get('since', {}).get(plat, {})
    required = {a for a in declared if a not in floors or version_key(version) >= version_key(floors[a])}
    return bool(have) and required <= have <= declared


def moved_entries(old, entries):
    """The versions of `entries` that a platform's table of the package before had with the same resource."""
    def resource(version, node):
        # An entry of expressions names no resource that could be compared.
        try:
            return version, repr(node.plain())
        except Invalid:
            return None
    had = {resource(v, n) for plat in PLATFORMS for block in platform_chain(old, plat)
           for v, n in block.fields.items() if ordered(v)} - {None}
    return {v for v, n in entries.items() if resource(v, n) in had}


def verify_candidates(info, before, github, reviewed=False):
    """Verify versions added in this diff and a reviewed latest advance target.

    New versions are verified without discovering future releases; a reviewed
    change may also move latest to an already-listed version, and then that
    target version is verified too (its declared matrix and every configured
    resource), while automatic updates still add only new versions. Historical
    additions keep the same platform, architecture, region and SHA256
    requirements, but their URLs are the ones the reviewed entry declares."""
    guard(before.replace('\r\n', '\n'), info['text'].replace('\r\n', '\n'), reviewed=reviewed)
    validate_config(info)
    old = parse(before).fields['xpm'].fields
    # A platform the package did not have before this change has no old table: every
    # version it lists is an addition, but one that another platform's table had: an entry that was moved, whose
    # resource is the same.
    additions = {p: set(data['entries']) - (set(old[p].fields) if p in old else moved_entries(old, data['entries']))
                 for p, data in info['platforms'].items()}
    versions = set().union(*additions.values()) if additions else set()
    if not platform_divergent(info) and any(added != versions for added in additions.values()):
        raise Invalid('candidate additions must cover every platform')
    auto, expected = config(info), matrix(info)
    latest_after = {plat: data['node'].fields['latest'].table()['ref'].string()
                    for plat, data in info['platforms'].items() if 'latest' in data['node'].fields}
    existing_targets = set()
    if reviewed:
        for plat, data in info['platforms'].items():
            old_plat = old.get(plat)
            if old_plat is None or plat not in latest_after:
                continue
            old_latest = old_plat.fields.get('latest')
            if old_latest is None:
                continue
            old_ref = old_latest.table()['ref'].string()
            new_ref = latest_after[plat]
            if new_ref != old_ref and new_ref in old_plat.fields and new_ref not in additions.get(plat, set()):
                existing_targets.add(new_ref)
    reports = []
    for version in sorted(versions | existing_targets, key=version_key):
        is_existing = version in existing_targets
        backfill = False if is_existing else historical(version, old)
        assets = []
        for plat, arches in expected.items():
            if version in additions[plat]:
                node = info['platforms'][plat]['entries'][version]
            elif is_existing and plat in info['platforms'] and version in info['platforms'][plat]['entries'] \
                    and latest_after.get(plat) == version:
                node = info['platforms'][plat]['entries'][version]
            else:
                continue
            entry = node.plain()
            source = platform_source(info['package']['xpm'].fields, plat)
            aliases = template_aliases(node)
            if aliases is not None:
                # The platform's template form: the URLs are its `source` for this
                # version, the digest is the entry's, per architecture.
                if set(arches) == {'shared'} or not accepts(info, plat, version, set(arches), set(entry['sha256']), backfill):
                    raise Invalid('candidate resource architecture matrix differs from declaration')
                for arch in sorted(set(entry['sha256'])):
                    urls = source_urls(source, version, arch, aliases[arch])
                    if urls is None:
                        raise Invalid('candidate source template needs more than the version and the architecture')
                    resources = {region: {'url': url, 'sha256': entry['sha256'][arch]}
                                 for region, url in urls.items() if region in auto['targets']}
                    if any(t['required'] and r not in resources for r, t in auto['targets'].items()):
                        raise Invalid('candidate omits a required resource or adds an undeclared region')
                    assets.append({'platform': plat, 'arch': arch, 'resources': resources})
                continue
            named = named_artifact(node, source)
            if named:
                # One artifact named for its architectures: the form of the
                # platform's entries (the newest one before this change).
                previous = [v for v in old[plat].fields if ordered(v)] if plat in old else []
                form = named_artifact(old[plat].fields[max(previous, key=version_key)],
                                      platform_source(old, plat)) if previous else None
                if form is not None and not accepts(info, plat, version, set(form), set(named), backfill):
                    raise Invalid('candidate names other architectures than the platform\'s entries')
                if not accepts(info, plat, version, set(arches), set(named), backfill):
                    raise Invalid('candidate resource architecture matrix differs from declaration')
                entry = {**entry, 'sha256': next(iter(entry['sha256'].values()))}
            elif not accepts(info, plat, version, set(arches), entry_arches(node) or {'shared'}, backfill):
                raise Invalid('candidate resource architecture matrix differs from declaration')
            for arch in [a for a in arches if a == 'shared' or a in (named or entry)]:
                resource = entry if arch == 'shared' or named else entry[arch] if isinstance(entry, dict) else None
                if not isinstance(resource, dict) or 'sha256' not in resource:
                    raise Invalid('candidate must contain explicit URL and SHA256 resources')
                if 'url' in resource:
                    url_regions = regions(resource['url'])
                else:
                    source_node = platform_source(info['package']['xpm'].fields, plat)
                    if source_node is None:
                        raise Invalid('candidate has no URL')
                    url_regions = {}
                    for region, template in regions(source_node.plain()).items():
                        url = template.replace('${version}', version)
                        if '${' in url:
                            raise Invalid('candidate source template needs more than the version')
                        url_regions[region] = url
                resources = {region: {'url': url, 'sha256': resource['sha256']}
                             for region, url in url_regions.items()}
                if set(resources) - set(auto['targets']) or any(t['required'] and r not in resources for r, t in auto['targets'].items()):
                    raise Invalid('candidate omits a required resource or adds an undeclared region')
                assets.append({'platform': plat, 'arch': arch, 'resources': resources})
        if not assets:
            continue
        if len({tuple(sorted(a['resources'])) for a in assets}) != 1:
            raise Invalid('candidate optional targets must cover the full matrix')
        tag = None if backfill or is_existing else candidate_tag(info, version, assets)
        for asset in assets:
            for region, resource in asset['resources'].items():
                checked = verify_resource(github, resource['url'], auto.get('verify') == 'sha256-sidecar')
                if region == 'CN' and github_fallback(checked):
                    raise Invalid('CN mirror redirects to GitHub')
                if checked['sha256'] != resource['sha256']:
                    raise Invalid('candidate resource SHA256 mismatch')
                asset['resources'][region] = checked
            if global_fallback(asset['resources']):
                raise Invalid('CN mirror redirects to the GLOBAL download host')
        report = {'id': info['id'], 'candidate': version, 'status': 'verified', 'assets': assets}
        if is_existing:
            reports.append({**report, 'kind': 'existing-latest'})
        elif backfill:
            reports.append({**report, 'kind': 'historical'})
        else:
            reports.append({**report, 'tag': tag})
    return reports


def literal(value, indent=''):
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    if not isinstance(value, dict):
        raise Invalid('only literal resource tables can be generated')
    def key(k):
        return k if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", k) else "[" + literal(k) + "]"
    return '{\n' + ''.join(f'{indent}    {key(k)} = {literal(v, indent + "    ")},\n' for k, v in value.items()) + indent + '}' 


def append(root: Path, record: dict, github: GitHub):
    if record.get('status') != 'update-ready':
        raise Invalid('only update-ready records can be applied')
    info = package_info(root / record['path'], root)
    validate_config(info)
    auto = config(info)
    source_identity = record.get('source') if auto['discovery'] == 'appcast' else record.get('repo')
    if info['id'] != record['id'] or auto['upstream'] != source_identity:
        raise Invalid('plan identity/repository mismatch')
    if descriptor_digest(info['text']) != record['descriptor_sha256']:
        raise Invalid('descriptor changed since check; regenerate plan')
    refs = latest_refs(info)
    if refs != record['latest_before'] or auto['latest'] != record['latest_policy']:
        raise Invalid('plan latest policy/baseline mismatch')
    candidate = record['candidate']
    if release_version(auto, record['tag']) != candidate:
        raise Invalid('plan tag/version mismatch')
    for p in info['platforms'].values():
        if any(not ordered(v) or version_key(v) >= version_key(candidate) for v in p['entries']):
            raise Invalid('candidate is not newer than every existing version')
    target = candidate if auto['latest'] == 'advance' else next(iter(refs.values()))
    if record['latest_after'] != target:
        raise Invalid('plan latest target mismatch')
    release = None
    if auto['discovery'] == 'appcast':
        # Revalidate only the pinned release; newly published items do not alter
        # this plan, and a missing/replaced item must require a fresh check.
        release = appcast.releases(github, auto['source']).get(candidate)
        if release is None or appcast.digest(release) != record.get('source_release_sha256'):
            raise Invalid('appcast release changed since check')
    elif github.commit(record['repo'], record['tag']) != record['upstream_commit']:
        raise Invalid('upstream tag moved since check')
    assets = {(a['platform'], a['arch']): dict(a['resources']) for a in record['assets']}
    expected = matrix(info)
    if set(assets) != {(p, a) for p, arches in expected.items() for a in arches} or len(assets) != len(record['assets']):
        raise Invalid('plan platform/architecture matrix mismatch')
    if len({tuple(sorted(resources)) for resources in assets.values()}) != 1:
        raise Invalid('plan optional targets must cover the full matrix')
    if release is not None:
        appcast.validate_assets(release, record['assets'], auto['targets'])
    versions = {}
    for plat, arches in expected.items():
        values = {}
        for arch, templates in arches.items():
            resources = assets[plat, arch]
            if set(resources) - set(templates) or any(t['required'] and r not in resources for r, t in auto['targets'].items()):
                raise Invalid('plan URL regions mismatch')
            for region in resources:
                template = templates[region]
                url = expand(template, candidate, record['tag'])
                checked = verify_resource(github, url, auto.get('verify') == 'sha256-sidecar')
                if region == 'CN' and github_fallback(checked):
                    raise Invalid('CN mirror redirects to GitHub')
                if {k: v for k, v in checked.items() if k != 'final_host'} != {k: v for k, v in resources[region].items() if k != 'final_host'}:
                    raise Invalid('artifact changed since check or plan URL was altered')
                resources[region] = checked
            if global_fallback(resources):
                raise Invalid('CN mirror redirects to the GLOBAL download host')
            if len({r['sha256'] for r in resources.values()}) != 1:
                raise Invalid('mirror content conflict')
            urls = {region: r['url'] for region, r in resources.items()}
            values[arch] = {'url': urls['GLOBAL'] if set(urls) == {'GLOBAL'} else urls,
                            'sha256': next(iter(resources.values()))['sha256']}
        named = artifact_form(info, plat, arches)
        if named:
            # The form of the platform's entries: one artifact, named for the
            # architectures they name.
            value = next(iter(values.values()))
            versions[plat] = {'url': value['url'], 'sha256': {a: value['sha256'] for a in named}}
        else:
            versions[plat] = template_form(info, plat, candidate, values) or (values['shared'] if set(values) == {'shared'} else values)
    text = info['text']
    edits = []
    seen_nodes = set()
    for plat, value in versions.items():
        node = info['platforms'][plat]['node'].definition()
        if node.start in seen_nodes:
            raise Invalid('shared mutable platform tables need an explicit xim policy')
        seen_nodes.add(node.start)
        close = node.end - 1
        line = text.rfind('\n', 0, close) + 1
        if text[line:close].strip():
            position, indent, lead, tail = close, '    ', '\n', '\n'
        else:
            position, indent, lead, tail = line, text[line:close] + '    ', '', ''
        last = max(node.fields.values(), key=lambda n: n.end)
        if not re.match(r'\s*[,;]', text[last.end:close]):
            edits.append((last.end, last.end, ','))
        edits.append((position, position, lead + indent + f'[{literal(candidate)}] = ' + literal(value, indent) + ',\n' + tail))
        if auto['latest'] == 'advance':
            ref = node.fields['latest'].fields['ref']
            edits.append((ref.start, ref.end, literal(candidate)))
    updated = text
    for start, end, replacement in sorted(edits, reverse=True):
        updated = updated[:start] + replacement + updated[end:]
    guard(text, updated)
    parsed = parse(updated).fields['xpm'].fields
    for plat, value in versions.items():
        if parsed[plat].fields[candidate].plain() != value:
            raise Invalid('generated resource does not match verified plan')
    path = root / info['path']
    temporary = path.with_name(path.name + '.xpkgindex-update.tmp')
    try:
        temporary.write_bytes(updated.encode('utf-8'))
        temporary.chmod(path.stat().st_mode & 0o777)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def protected_metadata(text):
    root = parse(text)
    def value(node, path):
        if node.kind != "table":
            return (node.kind, text[node.start:node.end]) if node.kind == "expr" else (node.kind, node.value)
        fields = {}
        for key, child in node.fields.items():
            if path == ("extensions",) and key == "autoupdate":
                continue
            if path == ("ci",) and key == "update":
                continue
            if len(path) == 2 and path[0] == "xpm" and path[1] in PLATFORMS:
                if ordered(key) or key in ("latest", "url_template", "res_versioned"):
                    continue
            item = value(child, (*path, key))
            if path == () and key in ("extensions", "ci") and item == ("table", {}):
                continue
            fields[key] = item
        return "table", fields
    return value(root, ())


def guard(before, after, reviewed=False):
    """Published history and the latest policy hold for every change.

    Dependencies, other runtime metadata and hooks are what the updater never
    writes, so an automatic change must leave them untouched. A reviewed change
    (reviewed=True) may correct them; the index's package CI installs it."""
    assert_preserved(before, after)
    _assert_revision_covers_platforms(before, after)
    if not reviewed and protected_metadata(before) != protected_metadata(after):
        raise Invalid("automatic updates must not change dependencies or other runtime metadata")
    old, new = parse(before).fields.get('xpm'), parse(after).fields.get('xpm')
    if not old:
        return
    ext = parse(after).fields.get('extensions')
    auto = ext.fields.get('autoupdate') if ext else None
    for plat in PLATFORMS:
        # Read as an installer reads it: a table may take `latest` and its versions from the one it refers to.
        ref = latest_of(old.fields, plat)
        if ref is None:
            continue
        target = latest_of(new.fields, plat) if new else None
        if target is None:
            raise Invalid('latest was removed')
        if ref.plain() == target.plain():
            continue
        if auto is None or auto.plain().get('latest', 'advance') != 'advance':
            raise Invalid('latest movement requires the advance policy')
        old_v, new_v = ref.table()['ref'].string(), target.table()['ref'].string()
        if version_key(new_v) <= version_key(old_v):
            raise Invalid('latest must advance to a newer version')
        existing_target = resolved_entry(old.fields, plat, new_v) is not None
        if existing_target and not reviewed:
            raise Invalid('latest must advance to a newly appended version')
        if resolved_entry(new.fields, plat, new_v) is None:
            raise Invalid('latest target does not exist')
        if existing_target:
            # A reviewed advance may point latest at a version already listed
            # (a line promotion, e.g. llvm moving to the 23.1.3 entries it
            # already published). The target must be present on every
            # platform block that names it as latest; the entry itself stays
            # protected by assert_preserved above.
            for plat_name in PLATFORMS:
                named = latest_of(new.fields, plat_name) if new else None
                if named is not None and named.table()['ref'].string() == new_v and resolved_entry(new.fields, plat_name, new_v) is None:
                    raise Invalid(f'latest target does not exist on {plat_name}')

    def latest(xpm, plat):
        node = latest_of(xpm.fields, plat)
        return node.plain() if node is not None else None
    moved = any(latest(old, p) and latest(new, p) and latest(old, p) != latest(new, p) for p in PLATFORMS)
    divergent = auto is not None and auto.plain().get('divergence') == 'platform'
    if moved and not divergent:
        targets = [latest_of(new.fields, p).fields["ref"].string() for p in PLATFORMS if latest(old, p)]
        if len(set(targets)) != 1:
            raise Invalid("latest advancement must cover every platform")
    if not reviewed and parse(before).end and before[parse(before).end:] != after[parse(after).end:]:
        raise Invalid("automatic updates must not change runtime hooks")


def _assert_revision_covers_platforms(before, after):
    """A corrective repack of one version lands on every platform that carries
    the version. One platform's fix alone would leave the others serving the
    superseded archive under the same version key -- the omission reads as a
    stale mirror, not a choice, which is what the version-set parity test
    states for the keys themselves. An entry that only gains an artifact for
    another architecture repacks nothing: it is one platform's. The images of
    a version (`openkal`) are a release of their own, built apart from the
    systems' archives: a repack of either says nothing of the other."""
    from ..manifest import _entry_plain, gains_architectures, resolved_entry, version_blocks
    old, new = version_blocks(before), version_blocks(after)
    old_xpm, new_xpm = parse(before).fields['xpm'].fields, parse(after).fields['xpm'].fields
    changed = {}
    for plat, entries in old.items():
        for version, raw in entries.items():
            if plat in new and version in new[plat] and new[plat][version] != raw:
                if gains_architectures(_entry_plain(resolved_entry(old_xpm, plat, version)),
                                       _entry_plain(resolved_entry(new_xpm, plat, version))):
                    continue
                changed.setdefault(version, set()).add(plat)
    for version, plats in changed.items():
        carrying = {plat for plat, entries in old.items() if version in entries}
        for kind in ({'openkal'}, set(PLATFORMS) - {'openkal'}):
            if plats & kind and (missing := (carrying & kind) - plats):
                raise Invalid(f"corrective revision of {version} must cover every platform; "
                              f"still unchanged: {', '.join(sorted(missing))}")
