#!/usr/bin/env python3
"""Keeps the nixos workflow's cache down to what only CI builds.

Almost all of the system comes from cache.nixos.org, which is quick (about 20s for
the whole closure). The slow part is what no public cache has: opkssh (overridden,
with its test suite), comin and sops-install-secrets (both built against our
nixpkgs), a few minutes of Go. Earlier attempts cached the whole store and were
slower than downloading it (or hit GitHub's cache API rate limit).

This is a file:// binary cache of just those paths: the ones in the system's
closure that cache.nixos.org hasn't signed. A binary cache won't take a path whose
references it lacks, so `nix copy` writes the whole closure; this then drops the
NARs of signed paths (cache.nixos.org serves them) but keeps their small .narinfo
files, so the next run's `nix copy` skips them and writes only what's new. Entries
no longer in the closure are removed, so the cache doesn't grow with each nixpkgs
update.

    nix-built-cache.py prune <cache dir> <closure paths file>
"""

import sys
from pathlib import Path

SIGNED = "Sig: cache.nixos.org-1:"


def fields(narinfo: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in narinfo.read_text().splitlines():
        key, _, value = line.partition(": ")
        out.setdefault(key, []).append(value)
    return out


def prune(cache: Path, closure: set[str]) -> None:
    kept = dropped = 0
    for narinfo in cache.glob("*.narinfo"):
        info = fields(narinfo)
        nar = cache / info["URL"][0]
        signed = any(f"Sig: {s}".startswith(SIGNED) for s in info.get("Sig", []))
        if info["StorePath"][0] not in closure:
            narinfo.unlink()
            nar.unlink(missing_ok=True)
            dropped += 1
        elif signed:
            nar.unlink(missing_ok=True)
        else:
            kept += 1
    print(f"cache: {kept} built paths kept, {dropped} stale entries removed")


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "prune":
        sys.exit(__doc__)
    prune(Path(sys.argv[2]), set(Path(sys.argv[3]).read_text().split()))
