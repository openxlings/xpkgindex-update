"""Version discovery and fixed update plans."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .github import BudgetExceeded, GitHub, WaitingAssets
from .lua_edit import Invalid, Node, parse

# What a package is made for. `openkal` is the platform of images, which start on every system (xpkg spec 4.10).
PLATFORMS = ("linux", "macosx", "windows", "openkal")


def descriptor_digest(text: str) -> str:
    """Compare Git text across LF/CRLF checkouts, without rewriting source bytes."""
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def version_key(version: str) -> tuple:
    if re.search(r"-[0-9a-f]{7,40}$", version):
        raise Invalid(f"commit snapshot has no release ordering: {version}")
    match = re.fullmatch(r"(b?)([0-9]+(?:\.[0-9]+)*)([a-z]?)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", version)
    if not match:
        raise Invalid(f"not an ordered release version: {version}")
    parts = [int(x) for x in match[2].split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    if match[4]:
        prerelease = tuple((0, int(p)) if p.isdigit() else (1, p) for p in match[4].split("."))
        suffix = (-1, prerelease)
    else:
        suffix = (1 if match[3] else 0, match[3])
    return match[1], tuple(parts), suffix


def ordered(version: str) -> bool:
    try:
        version_key(version)
        return True
    except Invalid:
        return False


def expand(template: str, version: str, tag: str) -> str:
    base, _, build = version.partition("+")
    value = template.replace("${version:base}", base).replace("${version:build}", build)
    value = value.replace("${version:compact}", version.replace(".", ""))
    value = value.replace("${version}", version).replace("${tag}", tag)
    if "${" in value:
        raise Invalid(f"unknown URL placeholder: {template}")
    return value


def tag_version(template: str, tag: str) -> str | None:
    slots = [s for s in ("${version}", "${version:dash}", "${version:underscore}") if s in template]
    if len(slots) != 1:
        raise Invalid("tag must have exactly one version placeholder")
    slot = slots[0]
    if template.count(slot) != 1 or "${" in template.replace(slot, ""):
        raise Invalid("tag must have exactly one version placeholder")
    left, right = template.split(slot)
    separator = "-" if slot.endswith(":dash}") else "_" if slot.endswith(":underscore}") else None
    grammar = rf"([0-9]+(?:{separator}[0-9]+)*)" if separator else r"(b?[0-9]+(?:\.[0-9]+)*[a-z]?(?:\+[0-9]+)?)"
    match = re.fullmatch(re.escape(left) + grammar + re.escape(right), tag)
    if not match:
        return None
    return match[1].replace(separator, ".") if separator else match[1]


# Keys of a platform table that are not versions.
PLATFORM_KEYS = ("latest", "source", "url_template", "res_versioned", "deps", "inherits", "ref", "exports", "strip")


def referred(node: Node) -> str | None:
    """The platform a platform table refers to, or None: the xpackage V1
    platform reference, `macosx = { ref = "linux" }`, or `inherits = "linux"`."""
    if node.kind != "table":
        return None
    for key in ("inherits", "ref"):
        value = node.fields.get(key)
        if value is not None and value.kind == "string":
            return value.string()
    return None


def platform_chain(xpm: dict[str, Node], plat: str) -> list[Node]:
    """The tables a platform reads, its own first, then each table referred to
    in turn, as the installer (libxpkg) resolves them: the platform holds the
    versions it does not state itself. A platform already passed, or one xpm
    has no table for, ends the chain."""
    chain, seen, name = [], set(), plat
    while name and name not in seen and name in xpm and xpm[name].kind == "table":
        seen.add(name)
        chain.append(xpm[name].definition())
        name = referred(xpm[name])
    return chain


def latest_of(xpm: dict[str, Node], plat: str) -> Node | None:
    """The `latest` a platform reads: its own, else the one of the tables it refers to."""
    return next((block.fields["latest"] for block in platform_chain(xpm, plat) if "latest" in block.fields), None)


def version_entries(node: Node) -> dict[str, Node]:
    """The versions a platform table states itself."""
    entries = {k: v for k, v in node.table().items() if not k.startswith("#") and k not in PLATFORM_KEYS}
    # Only table entries with a URL/hash or historical sentinels are versions.
    return {k: v for k, v in entries.items() if v.kind == "table" and
            ("url" in v.fields or "sha256" in v.fields) or v.kind == "string"}


def resolved_entry(xpm: dict[str, Node], plat: str, version: str) -> Node | None:
    """A platform's version, through its references."""
    return next((block.fields[version] for block in platform_chain(xpm, plat)
                 if version in block.fields), None)


def package_info(path: Path, root: Path) -> dict:
    root = root.resolve()
    path = path.resolve()
    if not path.is_relative_to(root / "pkgs"):
        raise Invalid("descriptor is outside pkgs")
    text = path.read_bytes().decode("utf-8")
    root_node = parse(text)
    pkg = root_node.table()
    namespace = pkg.get("namespace")
    identity = (namespace.string() if namespace else "mcpplibs") + ":" + pkg["name"].string()
    extension = pkg.get("extensions")
    auto = extension.table().get("autoupdate") if extension else None
    platforms = {}
    xpm = pkg["xpm"].table()
    source = xpm.get("source")
    for plat in PLATFORMS:
        # A platform that refers to another holds that table's versions; a new
        # version goes to the first table of the chain that states versions,
        # so platforms sharing one table are edited once.
        chain = platform_chain(xpm, plat)
        entries, holder = {}, None
        for block in chain:
            own = version_entries(block)
            if own and holder is None:
                holder = block
            for key, value in own.items():
                entries.setdefault(key, value)
        if entries:
            platforms[plat] = {"node": holder, "entries": entries,
                               "source": next((b.fields["source"] for b in chain if "source" in b.fields), source)}
    direct = []
    for plat, info in platforms.items():
        for version, entry in info["entries"].items():
            url = entry.fields.get("url") if entry.kind == "table" else None
            if url and url.kind == "string" and url.string().startswith("https://github.com/"):
                direct.append({"platform": plat, "version": version, "url": url.string()})
    return {"id": identity, "path": path.relative_to(root).as_posix(), "text": text,
            "package": pkg, "bindings": root_node.bindings, "platforms": platforms, "direct": direct,
            "autoupdate": auto.plain() if auto else None}


def url_for(config: dict, plat: str):
    urls = config["url"]
    if isinstance(urls, str) or isinstance(urls, dict) and set(urls) == {"GLOBAL", "CN"}:
        return urls
    if isinstance(urls, dict) and set(urls) <= set(PLATFORMS) and plat in urls:
        return urls[plat]
    raise Invalid(f"incomplete or mixed URL mapping for {plat}")


def validate_config(info: dict) -> None:
    config = info["autoupdate"]
    if not isinstance(config, dict) or set(config) != {"tag", "url"}:
        raise Invalid("autoupdate must contain exactly tag and url")
    if not isinstance(config["tag"], str):
        raise Invalid("tag must be a string")
    tag_version(config["tag"], "")
    # Unknown expressions must not disappear from version discovery and make
    # an older release look like the newest published version.
    for plat in PLATFORMS:
        node = info["package"]["xpm"].table().get(plat)
        if node:
            for version, entry in node.table().items():
                if not re.match(r"^(?:[0-9]|b[0-9])", version):
                    continue
                if entry.kind == "expr":
                    raise Invalid("dynamic version entries are not supported")
                for key in ("url", "sha256"):
                    if key in entry.fields:
                        entry.fields[key].plain()
    if not info["platforms"]:
        raise Invalid("no versioned platforms")
    urls = config["url"]
    if isinstance(urls, dict) and set(urls) <= set(PLATFORMS) and set(urls) != set(info["platforms"]):
        raise Invalid("URL platforms must equal the versioned platform set")
    for plat in info["platforms"]:
        spec = url_for(config, plat)
        if isinstance(spec, dict):
            if set(spec) != {"GLOBAL", "CN"}:
                raise Invalid("mirror requires GLOBAL and CN")
            values = spec.values()
        else:
            values = [spec]
        for value in values:
            if not isinstance(value, str) or not value.startswith("https://"):
                raise Invalid("URL template must use HTTPS")
            expand(value, "0.0", "v0.0")


def repo_for(info: dict) -> str:
    # Explicit download templates identify forks/mirrors more precisely than homepage repo.
    repos = set()
    for plat in info["platforms"]:
        spec = url_for(info["autoupdate"], plat)
        url = spec["GLOBAL"] if isinstance(spec, dict) else spec
        match = re.match(r"https://github\.com/([^/]+/[^/]+)/", url)
        if match:
            repos.add(match[1])
    if len(repos) > 1:
        raise Invalid("platforms refer to different GitHub repositories")
    if repos:
        return repos.pop()
    repo = info["package"].get("repo")
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+?)(?:\.git)?/?", repo.string() if repo else "")
    if not match:
        raise Invalid("no GitHub upstream repository")
    return match[1]


def check_package(info: dict, github: GitHub) -> dict:
    record = {"id": info["id"], "path": info["path"], "status": "error"}
    try:
        validate_config(info)
        sets = [set(p["entries"]) for p in info["platforms"].values()]
        if any(s != sets[0] for s in sets):
            raise Invalid("existing platform versions diverge; no automatic repair")
        versions = sets[0]
        numeric = [v for v in versions if ordered(v)]
        record["existing_versions"] = sorted(versions)
        if not numeric:
            record.update(status="pinned-snapshot", reason="commit snapshot has no release ordering; never follows a branch")
            return record
        current = max(numeric, key=version_key)
        record["current"] = current
        current_urls = []
        for platform in info["platforms"].values():
            entry = platform["entries"][current]
            url = entry.fields.get("url")
            if url and url.kind == "string":
                current_urls.append(url.string())
            elif url and url.kind == "table" and "GLOBAL" in url.fields:
                current_urls.append(url.fields["GLOBAL"].string())
        if current_urls and all(re.search(r"/archive/[0-9a-f]{40}\.tar", u) for u in current_urls):
            record.update(status="pinned-snapshot", reason="current payload is a commit snapshot; never follows a branch")
            return record
        # A package's own release counter may differ from its vendored source version.
        for plat, platform in info["platforms"].items():
            entry = platform["entries"][current]
            url = entry.fields.get("url")
            actual = url.string() if url and url.kind == "string" else (
                url.fields["GLOBAL"].string() if url and "GLOBAL" in url.fields else None)
            if actual:
                spec = url_for(info["autoupdate"], plat)
                template = spec["GLOBAL"] if isinstance(spec, dict) else spec
                tag_template = info["autoupdate"]["tag"]
                expected_tag = tag_template.replace("${version:dash}", current.replace(".", "-")).replace("${version}", current)
                if expand(template, current, expected_tag) != actual:
                    record.update(status="pinned-version-map", reason="index version does not map to current source URL; explicit release policy required")
                    return record
        repo = repo_for(info)
        record["repo"] = repo
        releases = github.listing(repo, "releases")
        candidates = {}
        current_dates = [r.get("published_at", "") for r in releases
                         if tag_version(info["autoupdate"]["tag"], r["tag_name"]) == current]
        current_date = max(current_dates, default="")
        for release in releases:
            if release.get("draft") or release.get("prerelease"):
                continue
            # Some projects changed numbering schemes (SafeInt 3.24 -> 3.0.28a).
            # A larger-looking historical spelling must not propose older source.
            if current_date and release.get("published_at", "") < current_date:
                continue
            tag = release["tag_name"]
            version = tag_version(info["autoupdate"]["tag"], tag)
            if version:
                candidates[tag] = version
        record["discovery"] = "releases"
        if not candidates:
            record["discovery"] = "tags"
            # Don't re-admit release tags explicitly marked as draft/prerelease.
            excluded = {r["tag_name"] for r in releases if r.get("draft") or r.get("prerelease")}
            for tag in github.listing(repo, "tags"):
                version = tag_version(info["autoupdate"]["tag"], tag["name"])
                if version and tag["name"] not in excluded:
                    candidates[tag["name"]] = version
        if not candidates:
            raise Invalid("no matching stable release or numeric tag")
        matching = {tag: v for tag, v in candidates.items() if version_key(v)[0] == version_key(current)[0]}
        ahead = {t: v for t, v in matching.items() if version_key(v) > version_key(current)}
        if not ahead:
            record["status"] = "up-to-date"
            return record
        tag = max(ahead, key=lambda t: version_key(ahead[t]))
        candidate = ahead[tag]
        if sum(version_key(v) == version_key(candidate) for v in ahead.values()) != 1:
            raise Invalid("ambiguous version spellings or tags")
        commit = github.commit(repo, tag)
        record.update(candidate=candidate, tag=tag, upstream_commit=commit,
                      descriptor_sha256=descriptor_digest(info["text"]))
        assets = []
        for plat in info["platforms"]:
            spec = url_for(info["autoupdate"], plat)
            urls = spec if isinstance(spec, dict) else {"GLOBAL": spec}
            checks = {region: github.artifact(expand(url, candidate, tag)) for region, url in urls.items()}
            if len({c["sha256"] for c in checks.values()}) != 1:
                raise Invalid("GLOBAL/CN hashes differ")
            assets.append({"platform": plat, "resources": checks})
        record.update(status="update-ready", assets=assets)
    except WaitingAssets as exc:
        record.update(status="waiting-assets", reason=str(exc))
    except BudgetExceeded as exc:
        record.update(status="budget-deferred", reason=str(exc))
    except (Invalid, OSError, ValueError, KeyError) as exc:
        record.update(status="error", reason=str(exc))
    return record


def inventory(root: Path) -> list[dict]:
    return [package_info(p, root) for p in sorted((root / "pkgs").glob("*/*.lua"))]


def source_value(text: str, node: Node) -> str:
    """Keep both a reference spelling and the resource it actually resolves to."""
    raw = text[node.start:node.end]
    if node.reference:
        return raw + "\0" + source_value(text, node.reference)
    # Literal tables may themselves contain references (e.g. a shared URL map).
    references = [(key, source_value(text, value)) for key, value in node.fields.items()
                  if value.reference or any_reference(value)]
    return raw + (repr(references) if references else "")


def any_reference(node: Node) -> bool:
    return bool(node.reference) or any(any_reference(value) for value in node.fields.values())


def version_blocks(text: str) -> dict[str, dict[str, str]]:
    """Every platform's versions and their source text, through platform
    references: a platform written as `{ ref = "linux" }` still lists every
    version it holds, so writing shared versions once removes none."""
    xpm = parse(text).table()["xpm"].fields
    out = {}
    for plat in PLATFORMS:
        chain = platform_chain(xpm, plat)
        if chain:
            blocks: dict[str, str] = {}
            for node in chain:
                for key, value in node.fields.items():
                    if (ordered(key) or re.match(r"^(?:\d|b\d)", key)) and key not in blocks:
                        blocks[key] = source_value(text, value)
            out[plat] = blocks
    return out


def _entry_plain(node):
    """The value an entry carries, tables flattened to plain dicts."""
    if node is None:
        return None
    if node.kind != "table":
        return node.plain() if hasattr(node, "plain") else node.value
    out = {}
    for key, child in node.fields.items():
        out[key] = _entry_plain(child)
    return out


def _urls_of(plain) -> set[str]:
    """Every url string an entry names, under any arch subkey or directly."""
    urls = set()
    if not isinstance(plain, dict):
        return urls
    for key, value in plain.items():
        if key == "url":
            urls |= set(value.values()) if isinstance(value, dict) else {value}
        elif isinstance(value, dict):
            urls |= _urls_of(value)
    return urls


def _revision_of(plain) -> int:
    """An entry's packaging revision. One that states none has revision 0
    (xim-pkgindex docs/specs/xpackage-v2.md, "revision"), as the client reads it:
    its first corrective repack is revision 1, assets marked `-r1` (the form
    glibc 2.44.3's revision 1 took)."""
    if isinstance(plain, dict) and isinstance(plain.get("revision"), int):
        return plain["revision"]
    return 0


def _digests_of(plain) -> set:
    """Every digest an entry names: a `sha256` string, or the values of a
    `sha256` table keyed by architecture (`{ x86_64 = "...", aarch64 = "..." }`),
    as `_urls_of` reads a `url` table."""
    values = set()
    if isinstance(plain, dict):
        for key, value in plain.items():
            if key == "sha256":
                values |= set(value.values()) if isinstance(value, dict) else {value}
            elif isinstance(value, dict):
                values |= _digests_of(value)
    return values


def _shape_of(plain):
    """The entry minus everything a corrective repack may legitimately set."""
    if not isinstance(plain, dict):
        return plain
    out = {}
    for key, value in plain.items():
        if key in ("revision", "floor", "url", "sha256"):
            continue
        out[key] = _shape_of(value)
    return out


def is_corrective_revision(old_plain, new_plain, version: str) -> bool:
    """Whether one entry's change is a corrective repack of the same version.

    The form xpackage-v2's revision field describes: the payload was repacked
    by us, the upstream version did not move, so the same version key carries
    a raised revision naming a new asset. The rules keep the change honest --
    a raised revision with unchanged resources restates a configuration-only
    repack (the form llvm's own revision 1 took); changed resources require
    every new url to name the corrective asset, `<version>-r<revision>`, so an
    old archive cannot be retagged as new; digests move together with urls;
    and nothing else about the entry may change. floor may only follow.

    An entry spelled as the shared url template (a bare string) carries no
    resources of its own, and a corrective asset lives under its own release
    tag, which no template spelling reaches -- so that entry becomes an
    explicit table here, held to the marker rule alone.
    """
    if not isinstance(new_plain, dict):
        return False
    old_rev, new_rev = _revision_of(old_plain), _revision_of(new_plain)
    if new_rev <= old_rev:
        return False
    from_template = not isinstance(old_plain, dict)
    old_urls, new_urls = _urls_of(old_plain), _urls_of(new_plain)
    urls_moved = from_template or new_urls != old_urls
    if urls_moved:
        marker = f"{version}-r{new_rev}"
        if not new_urls or not all(marker in url for url in new_urls):
            return False
    if not from_template and (_digests_of(new_plain) == _digests_of(old_plain)) != (not urls_moved):
        return False
    old_floor = old_plain.get("floor", 0) if isinstance(old_plain, dict) else 0
    new_floor = new_plain.get("floor", 0)
    if not (isinstance(new_floor, int) and old_floor <= new_floor <= new_rev):
        return False
    return from_template or _shape_of(new_plain) == _shape_of(old_plain)


_ARCHES = {"x86_64", "aarch64", "x86", "armv7", "riscv64"}


def _artifacts_of(plain) -> dict | None:
    """arch (or "*" for every one) -> (url, digest) of an entry's artifacts,
    with what else the entry states; None when the entry is not a table.
    An entry written as a string (`["1.0"] = "XLINGS_RES"`) is its url."""
    if isinstance(plain, str):
        plain = {"url": plain}
    if not isinstance(plain, dict):
        return None
    arches = {k: v for k, v in plain.items() if k in _ARCHES and isinstance(v, dict)}
    if arches:
        artifacts = {a: (repr(v.get("url")), v.get("sha256")) for a, v in arches.items()}
        rest = {k: v for k, v in plain.items() if k not in arches}
    else:
        digest = plain.get("sha256")
        url = repr(plain.get("url"))
        if isinstance(digest, dict):
            artifacts = {a: (url, h) for a, h in digest.items()}
        else:
            artifacts = {"*": (url, digest)}
        rest = {k: v for k, v in plain.items() if k not in ("url", "sha256")}
    return {"artifacts": artifacts, "rest": rest}


def gains_architectures(old_plain, new_plain) -> bool:
    """Whether one entry's change only adds an artifact for another architecture.

    The entry keeps every artifact it had -- the same URL and digest for each
    architecture it named, or, when it named none, for at least one -- and
    adds artifacts under architectures it did not name; `revision` may rise
    (a client that installed the one artifact on the wrong machine is offered
    the new one), nothing else changes. xim-pkgindex writes this when an
    upstream that ships an aarch64 archive was given only its x86_64 one."""
    old, new = _artifacts_of(old_plain), _artifacts_of(new_plain)
    if old is None or new is None or "*" in new["artifacts"]:
        return False
    def kept(before, after):
        # The same URL and digest; an artifact that had no digest may gain
        # one (that strengthens it, as the index's revision gate reads it).
        return after is not None and after[0] == before[0] and before[1] in (None, after[1])
    if "*" in old["artifacts"]:
        if not any(kept(old["artifacts"]["*"], a) for a in new["artifacts"].values()):
            return False
    elif any(not kept(v, new["artifacts"].get(a)) for a, v in old["artifacts"].items()):
        return False
    if "*" in old["artifacts"]:
        if len(new["artifacts"]) < 2:
            return False
    elif not set(new["artifacts"]) - set(old["artifacts"]):
        return False
    old_rest, new_rest = dict(old["rest"]), dict(new["rest"])
    old_rev, new_rev = _revision_of(old_rest), _revision_of(new_rest)
    if new_rev < old_rev or old_rest.get("floor", 0) != new_rest.get("floor", 0):
        return False
    for rest in (old_rest, new_rest):
        rest.pop("revision", None)
    return old_rest == new_rest


def assert_preserved(before: str, after: str) -> None:
    old = version_blocks(before)
    new = version_blocks(after)
    old_xpm, new_xpm = parse(before).table()["xpm"].fields, parse(after).table()["xpm"].fields
    for plat, entries in old.items():
        if not set(entries) <= set(new.get(plat, {})):
            raise Invalid("existing version was removed")
        # Of each table: versions moved into one that a platform refers to stand there in the order they had.
        for block in platform_chain(new_xpm, plat):
            kept = [k for k in block.fields if k in entries]
            if kept != [k for k in entries if k in block.fields]:
                raise Invalid("existing version order changed")
        for version, raw in entries.items():
            if new[plat][version] != raw:
                old_plain = _entry_plain(resolved_entry(old_xpm, plat, version))
                new_plain = _entry_plain(resolved_entry(new_xpm, plat, version))
                if not (is_corrective_revision(old_plain, new_plain, version)
                        or gains_architectures(old_plain, new_plain)):
                    raise Invalid(f"existing version changed: {plat}/{version}")


def runtime_signature(text: str):
    """Compare runtime inputs; only known CI-only declarations are excluded."""
    node = parse(text)
    def value(n, path):
        if n.kind == "table":
            fields = {}
            for key, child in n.fields.items():
                if not path and key == "ci":
                    continue
                if path == ("extensions",) and key == "autoupdate":
                    continue
                if path and path[0] == "xpm" and len(path) <= 2 and key in ("url_template", "res_versioned"):
                    continue
                item = value(child, (*path, key))
                if path == () and key == "extensions" and item == ("table", {}):
                    continue
                fields[key] = item
            return "table", fields
        if n.kind == "expr":
            return "expr", text[n.start:n.end]
        return n.kind, n.value
    return value(node, ()), text[:node.start], text[node.end:]
