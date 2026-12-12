"""Remove the packages that requirements.txt no longer needs.

``pip install -r requirements.txt`` adds and upgrades, but it never removes a
package that a newer requirements.txt dropped. A venv kept by setup.sh, and the
Python runtime that macapp/build_app.sh caches in build-app/, would then keep
it, so the two installs would differ from a fresh one and from each other.

Both scripts run this file right after their pip install, with the interpreter
of the environment they install into:

    <python> macapp/prune_packages.py requirements.txt [--dry-run]

It reads requirements.txt, follows the dependencies of the installed packages
(with the extras requirements.txt asks for and the markers of this Python), and
uninstalls every other installed package except pip, setuptools and wheel. It
uses only the installed metadata, so it needs no network. When a package that
requirements.txt names is not installed, it stops and removes nothing.
"""

import subprocess
import sys
from importlib import metadata

try:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:  # a bare runtime: pip carries its own copy
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name

# The installer's own tools stay, as a fresh venv has them.
KEEP = frozenset({"pip", "setuptools", "wheel"})


def requirements(path: str) -> list[Requirement]:
    """The requirements in ``path`` that apply to this Python."""
    found = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            req = Requirement(line)
            if req.marker is None or req.marker.evaluate():
                found.append(req)
    return found


def installed() -> dict[str, metadata.Distribution]:
    dists = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            dists[canonicalize_name(name)] = dist
    return dists


def needed(roots: list[Requirement], dists: dict[str, metadata.Distribution]) -> set[str]:
    """The names of ``roots`` and of everything they need, with their extras."""
    keep: set[str] = set()
    seen: set[tuple[str, frozenset[str]]] = set()
    stack = [(canonicalize_name(r.name), frozenset(r.extras)) for r in roots]
    while stack:
        name, extras = stack.pop()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        keep.add(name)
        dist = dists.get(name)
        if dist is None:
            continue
        for spec in dist.requires or []:
            req = Requirement(spec)
            if req.marker is not None:
                envs = [{"extra": e} for e in sorted(extras)] or [{"extra": ""}]
                if not any(req.marker.evaluate(env) for env in envs):
                    continue
            stack.append((canonicalize_name(req.name), frozenset(req.extras)))
    return keep


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        print("usage: python prune_packages.py requirements.txt [--dry-run]", file=sys.stderr)
        return 2
    dry_run = "--dry-run" in argv[1:]
    roots = requirements(argv[0])
    dists = installed()
    missing = sorted(canonicalize_name(r.name) for r in roots)
    missing = [n for n in missing if n not in dists]
    if missing:
        print(
            f"Not pruning: requirements.txt names packages that are not installed: "
            f"{', '.join(missing)}",
            file=sys.stderr,
        )
        return 1
    stale = sorted(set(dists) - needed(roots, dists) - KEEP)
    if not stale:
        print("No stale packages.")
        return 0
    print(f"Stale packages ({len(stale)}): {' '.join(stale)}")
    if dry_run:
        return 0
    return subprocess.call([sys.executable, "-m", "pip", "uninstall", "-y", *stale])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
