"""
iso_resolver.py
────────────────
Resolves an entry from iso_sources.json into a real, currently-live direct
download URL — without hardcoding version numbers that go stale.

Design note: this file is intentionally separate from distros.json. That
file's `dl` field is a "learn more" / official homepage link meant for a
human to click; iso_sources.json is a machine-readable overlay that says
"and here specifically is how a script can fetch the actual bytes, if at
all." Keeping them apart means distros.json doesn't need to change, and
iso_sources.json can be regenerated / hand-edited independently as sites
change.

Four resolver types:

  direct_file
      The URL in the config already points straight at a real .iso/.exe.
      Used as-is. Cheapest and fastest, but a few of these have a version
      number baked into the filename (e.g. drweb-livedisk-900-cd.iso) and
      will silently 404 once the vendor bumps it — worth a periodic
      liveness re-check (see check_all_liveness below).

  sourceforge_latest
      SourceForge provides a permanent convenience endpoint,
      .../files/latest/download, which always 302-redirects to whichever
      file the project most recently uploaded. This is the single biggest
      category (39 of 131 distros here) and needs no per-distro
      maintenance — SourceForge maintains the "latest" pointer for us.
      Caveat: if a project's last upload wasn't actually the ISO (e.g. a
      README or signature file), this will fetch the wrong thing. Low
      risk in practice but worth spot-checking.

  dirtree
      Crawls a standard Apache/nginx directory index (the kind you get
      at releases.ubuntu.com, cdimage.ubuntu.com, download.fedoraproject.org,
      cdimage.kali.org, etc.), at each hop preferring the
      highest-numbered subfolder, until it finds a filename matching the
      distro's existing `pattern` glob from distros.json. This is what
      lets us avoid hardcoding "24.04.4" anywhere: we just always look at
      whatever's actually there right now.

  unsupported
      No resolver exists — either the distro's official distribution
      channel is a marketing page with no stable underlying path we've
      verified (most of the 79 "landing_page" distros.json entries), or
      there's genuinely no source at all. No Download button should be
      shown for these; Browse-for-ISO remains the only path.

Only urllib (stdlib) is used deliberately — no extra dependency to bundle
into the portable build.
"""

from __future__ import annotations

import fnmatch
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Optional

USER_AGENT = "UUI-Python-ISO-Downloader/1.0 (+https://github.com/) Python-urllib"
# SourceForge decides between "302 straight to a mirror" and "HTML page with a
# 5-second countdown" by looking at the User-Agent: command-line downloaders
# (wget/curl) get the redirect, anything else gets the countdown page. The
# countdown page is a 200 OK full of HTML, so a downloader that doesn't send a
# CLI-style UA never receives the ISO. Use one for sourceforge.net / sf.net hosts.
SOURCEFORGE_USER_AGENT = "Wget/1.21.4"
DEFAULT_TIMEOUT = 15


def user_agent_for(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host == "sourceforge.net" or host.endswith(".sourceforge.net") or host.endswith(".sf.net"):
        return SOURCEFORGE_USER_AGENT
    return USER_AGENT


class ResolveError(Exception):
    """Raised when a configured resolver can't find/confirm a real file."""


# ── SSL / portable-Python note ───────────────────────────────────────────────
# Portable or from-source Python builds sometimes ship without a usable CA
# bundle, which makes every HTTPS request fail with a cert verify error long
# before it ever reaches a distro's server. If that happens in your build,
# bundle `certifi` and point the context at it explicitly, e.g.:
#
#   import certifi
#   _CTX = ssl.create_default_context(cafile=certifi.where())
#
# and pass context=_CTX into every urlopen() call below. Left as stdlib
# defaults here since it depends on how your specific build was compiled.


class _LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for k, v in attrs:
                if k == "href" and v:
                    self.hrefs.append(v)


def _open(url: str, timeout: int = DEFAULT_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent_for(url)})
    return urllib.request.urlopen(req, timeout=timeout)


def _fetch_links(url: str, timeout: int = DEFAULT_TIMEOUT) -> list[str]:
    try:
        with _open(url, timeout) as resp:
            html = resp.read(2_000_000).decode("utf-8", errors="replace")
    except urllib.error.URLError as e:
        raise ResolveError(f"Couldn't reach {url}: {e}") from e
    parser = _LinkExtractor()
    parser.feed(html)
    return parser.hrefs


_VERSION_DIR_RE = re.compile(r"^\d+(\.\d+)*/?$")
_NAMED_HOP_FALLBACKS = ("release", "workstation", "x86_64", "amd64", "iso", "live")


_PRERELEASE_RE = re.compile(r"[-_.~](rc|beta|alpha|pre)[-_.]?\d*([-_.]|$)")


def _natural_key(name: str):
    """Sort key that compares the numbers in a file name as numbers, so
    'x-3.24.10.iso' sorts after 'x-3.24.9.iso' (plain string order gets that
    backwards)."""
    parts = re.split(r"(\d+)", name.lower())
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in parts]


def _version_key(name: str):
    return [int(p) for p in name.rstrip("/").split(".") if p.isdigit()]


def _resolve_dirtree(base_url: str, pattern: str, max_hops: int = 3) -> str:
    """
    Walk an Apache/nginx-style directory index. At each hop:
      1. If a filename in the current directory matches `pattern`
         (fnmatch glob, taken straight from distros.json), return it.
      2. Otherwise descend into version-numbered subfolders, highest first
         (e.g. try '26.10/' before '24.04/'), then named fallback folders
         ('release/', 'x86_64/', ...).
    Gives up after max_hops descents down any one path.

    Backtracks across siblings: if the highest-numbered subfolder turns out
    to be a dead end (no match found anywhere below it within the hop
    budget), the next-highest sibling is tried instead, and so on. This
    matters because release servers commonly pre-create a folder for the
    *next* dev cycle (e.g. cdimage.ubuntu.com/kubuntu/releases/26.10/)
    months before it actually ships - it sorts higher than the current
    stable release but only contains empty daily-snapshot scaffolding, not
    a real ISO. Picking the single highest folder and committing to it
    (the original approach) walked straight into that empty folder and
    dead-ended instead of falling back to the real current release.
    """
    url = base_url if base_url.endswith("/") else base_url + "/"
    found = _resolve_dirtree_at(url, pattern, max_hops)
    if found is None:
        raise ResolveError(f"No file matching {pattern!r} found under {base_url} "
                            f"(within {max_hops} hops)")
    return found


def _resolve_dirtree_at(url: str, pattern: str, hops_left: int) -> Optional[str]:
    """One node of the backtracking search used by _resolve_dirtree. Returns
    a direct URL on success, or None if this subtree is a dead end (caller
    tries the next sibling instead of raising)."""
    try:
        hrefs = _fetch_links(url)
    except ResolveError:
        return None

    matches = [h for h in hrefs if fnmatch.fnmatch(h.rstrip("/"), pattern)]
    if matches:
        # Loose patterns like "ubuntu-*.iso" also match the server ISO
        # sitting in the same directory. Prefer non-server variants
        # unless a server image is literally the only thing that matched.
        non_server = [m for m in matches if "server" not in m.lower()]
        if non_server:
            matches = non_server
        # Release candidates / betas sit next to the real releases in some folders
        # (Alpine's latest-stable keeps 3.24.0_rc1 beside 3.24.4) - skip them when a
        # final release is there too.
        final = [m for m in matches if not _PRERELEASE_RE.search(m.lower())]
        if final:
            matches = final
        best = max(matches, key=_natural_key)   # newest by version: 3.24.10 beats 3.24.9
        return url + best

    if hops_left <= 0:
        return None

    def _descend(name: str) -> str:
        sub = url + name
        return sub if sub.endswith("/") else sub + "/"

    version_dirs = sorted(
        (h for h in hrefs if _VERSION_DIR_RE.match(h)),
        key=_version_key, reverse=True,
    )
    for d in version_dirs:
        result = _resolve_dirtree_at(_descend(d), pattern, hops_left - 1)
        if result is not None:
            return result

    named = sorted(h for h in hrefs if h.rstrip("/").lower() in _NAMED_HOP_FALLBACKS)
    for d in named:
        result = _resolve_dirtree_at(_descend(d), pattern, hops_left - 1)
        if result is not None:
            return result

    return None


def _resolve_sourceforge_latest(url: str) -> str:
    """SourceForge's /files/latest/download 302-redirects to the newest upload."""
    try:
        with _open(url) as resp:
            return resp.geturl()
    except urllib.error.URLError as e:
        raise ResolveError(f"SourceForge latest-download check failed: {e}") from e


def resolve(entry: dict) -> str:
    """
    entry: one value from iso_sources.json["entries"][distro_name], e.g.
      {"type": "dirtree", "base": "https://cdimage.kali.org/current/",
       "pattern": "kali*live*.iso", "max_hops": 0}

    Returns a direct, currently-live URL ready to stream-download.
    Raises ResolveError if nothing usable could be found right now.
    """
    t = entry.get("type")

    if t == "direct_file":
        return entry["url"]

    if t == "sourceforge_latest":
        return _resolve_sourceforge_latest(entry["url"])

    if t == "dirtree":
        return _resolve_dirtree(entry["base"], entry["pattern"],
                                 entry.get("max_hops", 3))

    raise ResolveError(f"No resolver implemented for type={t!r}")
