#!/usr/bin/env python3
"""
fetch_ventoy.py - download the latest official Ventoy release for the UUI-Py build.

Used by build-onefile.bat / build-onefile.sh / build-manylinux2014.sh. Standard
library only. Fetches Ventoy's own, unmodified

    ventoy-<ver>-windows.zip  ->  UUI4Windows/tools/
    ventoy-<ver>-linux.tar.gz ->  UUI4Linux/

verifies them against the release's sha256.txt (when it can be fetched) and
removes older Ventoy packages of the same kind. Never fails the build: with no
network (or UUI_SKIP_VENTOY_FETCH=1) it keeps whatever is already there.

Usage: python fetch_ventoy.py [--windows] [--linux] [--version 1.1.05]
       (no --windows/--linux = both)
Exit code: 0 = ok / nothing to do / kept existing; 1 = download or checksum
failed AND no package of that kind exists locally.
"""
import argparse
import hashlib
import os
import re
import sys
import urllib.request

REPO = "ventoy/Ventoy"
HERE = os.path.dirname(os.path.abspath(__file__))
KINDS = {
    "windows": (os.path.join(HERE, "UUI4Windows", "tools"),
                "ventoy-{v}-windows.zip", re.compile(r"^ventoy-(\d+(?:\.\d+)*)-windows\.zip$")),
    "linux": (os.path.join(HERE, "UUI4Linux"),
              "ventoy-{v}-linux.tar.gz", re.compile(r"^ventoy-(\d+(?:\.\d+)*)-linux\.tar\.gz$")),
}


def vkey(v):
    return tuple(int(x) for x in v.split("."))


def _open(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "UUI-Py-build"})
    return urllib.request.urlopen(req, timeout=timeout)


def latest_version():
    """Version of the newest release, read from the redirect of
    github.com/<repo>/releases/latest (no API token or rate limit involved)."""
    with _open(f"https://github.com/{REPO}/releases/latest") as r:
        m = re.search(r"/tag/v?(\d+(?:\.\d+)+)\s*$", r.geturl())
        if m:
            return m.group(1)
    raise RuntimeError("could not work out the latest Ventoy version")


def local_versions(folder, rx):
    out = []
    if os.path.isdir(folder):
        for n in os.listdir(folder):
            m = rx.match(n)
            if m:
                out.append((m.group(1), n))
    return sorted(out, key=lambda t: vkey(t[0]))


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def expected_hashes(ver):
    """{file name: sha256} from the release's sha256.txt, or {} if unavailable."""
    try:
        with _open(f"https://github.com/{REPO}/releases/download/v{ver}/sha256.txt") as r:
            text = r.read().decode("utf-8", "replace")
    except Exception:
        return {}
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(\S+)\s*$", line)
        if m:
            out[os.path.basename(m.group(2))] = m.group(1).lower()
    return out


def download(url, dest):
    tmp = dest + ".part"
    done = 0
    with _open(url, timeout=120) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                sys.stdout.write(f"\r    {done >> 20} / {total >> 20} MB")
                sys.stdout.flush()
    sys.stdout.write("\n")
    os.replace(tmp, dest)


def fetch(kind, ver, hashes):
    folder, pattern, rx = KINDS[kind]
    name = pattern.format(v=ver)
    dest = os.path.join(folder, name)
    have = local_versions(folder, rx)
    if os.path.isfile(dest):
        want = hashes.get(name)
        if not want or sha256_of(dest) == want:
            print(f"  {name}: already present")
            prune(folder, rx, ver)
            return True
        print(f"  {name}: checksum differs, downloading again")
    os.makedirs(folder, exist_ok=True)
    url = f"https://github.com/{REPO}/releases/download/v{ver}/{name}"
    print(f"  downloading {url}")
    try:
        download(url, dest)
        want = hashes.get(name)
        if want and sha256_of(dest) != want:
            os.remove(dest)
            raise RuntimeError("SHA-256 mismatch")
    except Exception as exc:
        print(f"  WARNING: {name} not downloaded ({exc})")
        for p in (dest, dest + ".part"):
            if os.path.exists(p):
                os.remove(p)
        return bool(have)
    prune(folder, rx, ver)
    print(f"  {name}: ok")
    return True


def prune(folder, rx, keep_ver):
    for v, n in local_versions(folder, rx):
        if v != keep_ver:
            try:
                os.remove(os.path.join(folder, n))
                print(f"  removed older {n}")
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--windows", action="store_true")
    ap.add_argument("--linux", action="store_true")
    ap.add_argument("--version", help="use this Ventoy version instead of the latest")
    a = ap.parse_args()
    kinds = [k for k in ("windows", "linux") if getattr(a, k)] or ["windows", "linux"]
    if os.environ.get("UUI_SKIP_VENTOY_FETCH") == "1":
        print("Ventoy download skipped (UUI_SKIP_VENTOY_FETCH=1)")
        return 0
    try:
        ver = a.version or latest_version()
    except Exception as exc:
        print(f"WARNING: cannot reach GitHub ({exc}) - keeping the Ventoy packages already present.")
        return 0 if all(local_versions(KINDS[k][0], KINDS[k][2]) for k in kinds) else 1
    print(f"Latest Ventoy: {ver}")
    hashes = expected_hashes(ver)
    if not hashes:
        print("  (sha256.txt not available - skipping checksum verification)")
    ok = True
    for k in kinds:
        ok = fetch(k, ver, hashes) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
