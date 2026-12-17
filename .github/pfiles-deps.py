#!/usr/bin/env python3
"""pfiles-deps.py -- the repositories a repo's modules depend on.

deps: is DERIVED, not hand-written. Every module in the repo names its
dependencies in 'depends'; a name that is neither in this repo nor in Odoo
core has to come from somewhere else. MODULE_REPOS in pfiles-editions.py
names the repo for each such module.

That covers the DIRECT dependencies. A dependency can itself depend on a
module in a THIRD repo, and no manifest in this repo names it:

    ai_agent_core (odoo-ai) depends on web_pwa_push (odoo-web)

derive_deps() only reads this repo's modules, so the list it returns is not
enough. This script closes the gap: given the repos already fetched into
.deps, it reads THEIR manifests and reports the repos they still need. The
workflow runs it in a loop until nothing new comes back -- the chain is
short.

Usage:
    pfiles-deps.py --repo . --deps-dir .deps

Output: one repository per line (empty when nothing is missing).

Exit codes:
    0  ok (the list may be empty)
    2  invalid usage
"""

import argparse
import ast
import importlib.util
import os
import sys


def load_mapping(script_dir):
    """MODULE_REPOS from pfiles-editions.py -- one source for the index."""
    path = os.path.join(script_dir, "pfiles-editions.py")
    try:
        spec = importlib.util.spec_from_file_location("pfiles_editions", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return getattr(module, "MODULE_REPOS", {})
    except Exception:
        return {}


def modules_in(root):
    """(module_name, manifest_path) for every module under root."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        for name in ("__manifest__.py", "__manifest__.p.py"):
            if name in filenames:
                yield os.path.basename(dirpath), os.path.join(dirpath, name)
                break


def depends_of(manifest_path):
    try:
        with open(manifest_path, encoding="utf-8") as fh:
            data = ast.literal_eval(fh.read())
    except Exception:
        return []
    deps = data.get("depends") or []
    return [d for d in deps if isinstance(d, str)]


def main():
    ap = argparse.ArgumentParser(description="Repos the fetched deps still need.")
    ap.add_argument("--repo", default=".", help="the repository under test")
    ap.add_argument("--deps-dir", default=".deps",
                    help="where the fetched repos live")
    args = ap.parse_args()

    mapping = load_mapping(os.path.dirname(os.path.abspath(__file__)))

    have = set()
    for root in (args.repo, args.deps_dir):
        if os.path.isdir(root):
            have.update(name for name, _ in modules_in(root))

    # Odoo core is not in .deps; a name we cannot place is not a repo.
    missing = set()
    for root in (args.repo, args.deps_dir):
        if not os.path.isdir(root):
            continue
        for _name, manifest in modules_in(root):
            for dep in depends_of(manifest):
                if dep in have:
                    continue
                repo = mapping.get(dep)
                if repo:
                    missing.add(repo)

    for repo in sorted(missing):
        print(repo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
