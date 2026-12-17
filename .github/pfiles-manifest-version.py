#!/usr/bin/env python3
"""pfiles-manifest-version.py -- strip a hardcoded Odoo edition from a p-file manifest.

A p-file is the source for every edition, so its manifest must not name one.
Odoo adds the series itself when it loads the module, in adapt_version():

    adapt_version('1.0.0')  ->  '18.0.1.0.0'   (on 18.0)
                            ->  '20.0.1.0.0'   (on 20.0)

So the p-file -- and the .py expanded from it, which preprocess leaves alone --
carries the plain module version. A literal prefix is not merely redundant:

  * on its own edition adapt_version() leaves it alone, so the manifest just
    repeats what Odoo would have added;
  * on any other edition the string does not start with that series, so
    adapt_version() prefixes it *again* -> '20.0.18.0.1.0.0', which fails its
    version regex and raises ValueError. get_manifest() re-raises for an
    installable module, so the whole registry load can fail.

An `#if VERSION` chain is NOT the fix: it makes the p-file edition-specific,
which is exactly what p-files exist to avoid. This script therefore *removes*
the prefix and writes a single version line -- it does not write a chain.

    # before
    'version': '18.0.1.0.0',
    # after
    'version': '1.0.0',

Usage:
    pfiles-manifest-version.py --repo .            # report what would change
    pfiles-manifest-version.py --repo . --check    # exit 1 if anything needs it
    pfiles-manifest-version.py --repo . --apply    # rewrite the p-files

    # Series to recognise as an edition prefix. Default: .pfiles-ci editions,
    # or the edition in the branch name. An unknown series is still caught when
    # it matches the '<major>.<minor>.…' shape.
    pfiles-manifest-version.py --repo . --series 14.0 18.0 20.0

A p-file that already holds an #if VERSION chain is migrated too: the chain
collapses into the single module version it was written to produce.

Exit:
    0  nothing to migrate (or --apply completed)
    1  something needs migration (--check / report mode)
    2  invalid usage
    5  environment error
"""
from __future__ import annotations

import argparse
import os
import shutil
import re
import subprocess
import sys

# Directory walk exclusions, same set as the other pfiles scripts.
EXCLUDED_DIRS = {".git", "__pycache__", ".tox", ".venv", "venv", "node_modules",
                 ".idea", ".mypy_cache", ".pytest_cache"}

# Matches the version line, keeping its indentation and quote style. Not
# anchored at the line start: a manifest is often written on one line
# ({'name': 'M', 'version': '1.0'}), so the version entry can sit anywhere.
VERSION_LINE_RE = re.compile(
    r"""(?P<indent>[ \t]*)['"]version['"]\s*:\s*(?P<quote>['"])(?P<value>[^'"]*)(?P=quote)""")

# A preprocess #if-chain around the version line. Both the '# #if' form used in
# Python and the '<!-- #if -->' form used in XML are recognised; the chain is
# only ever collapsed in a .p.py manifest.
#
# Not re.VERBOSE: the XML marker contains a space ('<!-- #if'), and verbose mode
# would strip it and silently match the wrong thing.
VERSION_COND_RE = re.compile(r"^[ \t]*(#|<!--)[ \t]*(#)?[ \t]*(if|elif)\b.*\bVERSION\b",
                             re.MULTILINE)
_DIRECTIVE = r"#[ \t]*#|<!--[ \t]*#?"
COND_BLOCK_RE = re.compile(
    r"(?P<start>^[ \t]*(?:" + _DIRECTIVE + r")[ \t]*(?:if|elif)\b.*\bVERSION\b.*?$)"
    r".*?"
    r"(^[ \t]*(?:" + _DIRECTIVE + r")[ \t]*endif\b.*?$)",
    re.MULTILINE | re.DOTALL)

# A module version is digits and dots: '1.0', '1.0.1'.
MODULE_VERSION_RE = re.compile(r"^\d+(\.\d+)*$")

# '<major>.<minor>.<rest>' is the shape of an edition prefix -- two numbers is
# not enough, because '1.0.0' has exactly that shape and is a plain module
# version. The first number is the discriminator: an Odoo series major is at
# least 8, a module version major is a small number that only grows with the
# module. A value whose head IS one of the known series is always a prefix; an
# unknown head is only treated as a prefix when it is large enough to be an
# Odoo release. '14.0.3.1' is caught, '1.0.0' is left alone.
EDITION_SHAPE_RE = re.compile(r"^(?P<series>\d+\.\d+)\.(?P<rest>\d+(?:\.\d+)*)$")
MIN_SERIES_MAJOR = 8

DEFAULT_SERIES_RE = re.compile(r"^(?P<series>\d+\.\d+)$")


def pfiles(repo):
    """Every __manifest__.p.py in the repo, as absolute paths."""
    found = []
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
        if "__manifest__.p.py" in files:
            found.append(os.path.join(root, "__manifest__.p.py"))
    return sorted(found)


def read_series(repo):
    """Series from .pfiles-ci ('editions: 18.0 20.0'), or []."""
    path = os.path.join(repo, ".pfiles-ci")
    if not os.path.isfile(path):
        return []
    series = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line.startswith("editions:"):
                series.extend(p for p in line.split(":", 1)[1].replace(",", " ").split() if p)
    return series


def branch_series(repo):
    """The edition named by the current branch, or [].

    A repo without .pfiles-ci still needs the migration, and the branch is the
    one place the edition is already written down: '18.0' or 'pfiles/port-19-20'.
    An ambiguous branch name (two editions in it) gives [] on purpose -- guessing
    which one is meant is how the wrong series gets stripped.
    """
    try:
        proc = subprocess.run(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"],
                              capture_output=True, text=True)
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    found = DEFAULT_SERIES_RE.findall(proc.stdout)
    return [found[0]] if len(found) == 1 else []


def parse_series(values):
    """Validate --series values: '18.0' -- two numbers."""
    out = []
    for value in values:
        if not re.match(r"^\d+\.\d+$", value):
            sys.exit("pfiles-manifest-version: invalid series %r (expected e.g. 18.0)" % value)
        out.append(value)
    return out


def strip_series(value, series):
    """The module version inside a version string, and what was stripped.

    '1.0.0'         -> '1.0.0'   (nothing to strip -- major 1 is no series)
    '1.0'           -> '1.0'
    '18.0'          -> '1.0'     (a bare known series, no module version)
    '18.0.1.0.0'    -> '1.0.0'   (known series)
    '19.0.1.0'      -> '1.0'
    '20.0.1.0.0'    -> '1.0.0'   (not in `series`, still edition-shaped)
    '14.0.3.1'      -> '3.1'     (unknown but Odoo-plausible major)

    Returns (module_version, stripped_series_or_None).
    """
    value = value.strip()
    if not value:
        return "1.0", None
    if value in series:
        return "1.0", value
    shape = EDITION_SHAPE_RE.match(value)
    if shape:
        head = shape.group("series")
        major = int(head.split(".")[0])
        if head in series or major >= MIN_SERIES_MAJOR:
            return shape.group("rest"), head
    if MODULE_VERSION_RE.match(value):
        return value, None
    return "1.0", None


def single_line(indent, quote, modver):
    """The replacement text: one plain version line."""
    return "%s'version': %s%s%s," % (indent, quote, modver, quote)


def plan(path, series):
    """What would change in one p-file: (old, new_block, match) or None."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()

    chain = COND_BLOCK_RE.search(text)
    if chain is not None:
        # An #if VERSION chain: collapse it to the version it produces for
        # this p-file's default branch. Take the value from the LAST branch --
        # that is the '#else' arm, which every preprocess build falls back to.
        values = [m.group("value") for m in VERSION_LINE_RE.finditer(chain.group(0))]
        if not values:
            return None
        modver, _ = strip_series(values[-1], series)
        # Reuse the indentation and quote style of the first line in the chain.
        first = VERSION_LINE_RE.search(chain.group(0))
        block = single_line(first.group("indent"), first.group("quote"), modver)
        return values[-1], block, chain
    match = VERSION_LINE_RE.search(text)
    if match is None:
        return None
    old = match.group("value")
    modver, stripped = strip_series(old, series)
    if stripped is None and modver == old:
        return None                       # already a plain module version
    block = single_line(match.group("indent"), match.group("quote"), modver)
    return old, block, match


def rewrite(path, block, match):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    new_text = text[:match.start()] + block + text[match.end():]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new_text)


def expand(repo, series):
    """Regenerate the committed output for each series. Returns failures."""
    preprocess = shutil.which("preprocess")
    if preprocess is None:
        print("pfiles-manifest-version: preprocess not in PATH -- the p-files were "
              "rewritten but the output was not regenerated", file=sys.stderr)
        return 1
    failed = 0
    for edition in series:
        for path in pfiles(repo):
            out = path[: -len(".p.py")] + ".py"
            proc = subprocess.run([preprocess, "-f", "-D", "VERSION=" + edition,
                                   "-o", out, path],
                                  capture_output=True, text=True)
            if proc.returncode != 0:
                print("  ✗ %s (%s): %s" % (os.path.relpath(out, repo), edition,
                                           proc.stderr.strip()[:200]), file=sys.stderr)
                failed += 1
    return failed


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Strip a hardcoded Odoo edition from p-file manifests.")
    ap.add_argument("--repo", default=".", help="repository to migrate (default: .)")
    ap.add_argument("--series", nargs="*", default=None,
                    help="editions to recognise as a prefix (default: .pfiles-ci, "
                         "else the branch name)")
    ap.add_argument("--check", action="store_true",
                    help="exit 1 if any p-file needs migration")
    ap.add_argument("--apply", action="store_true",
                    help="rewrite the p-files and regenerate the output")
    args = ap.parse_args(argv)

    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        sys.exit("pfiles-manifest-version: %s is not a directory" % repo)

    if args.series:
        series = parse_series(args.series)
    else:
        series = read_series(repo) or branch_series(repo)
    # An empty series list is workable: EDITION_SHAPE_RE catches the prefix by
    # shape alone. It is only worth a note, not a failure -- a repo without
    # .pfiles-ci and on a feature branch still needs its prefix removed.
    if not series:
        print("pfiles-manifest-version: no series from .pfiles-ci or the branch -- "
              "prefixes are recognised by shape (<major>.<minor>.<rest>) only",
              file=sys.stderr)
    series = sorted(set(series))

    todo = []
    for path in pfiles(repo):
        result = plan(path, series)
        if result is not None:
            todo.append((path, result))

    if not todo:
        print("✓ every p-file manifest already holds a plain module version")
        return 0

    for path, (old, block, _match) in todo:
        print("  %s  version '%s' ->" % (os.path.relpath(path, repo), old))
        print("      " + block.strip())

    if args.check or not args.apply:
        print("\n%d p-file(s) need migration. Run with --apply to rewrite them."
              % len(todo))
        return 1

    for path, (_old, block, match) in todo:
        rewrite(path, block, match)
    print("\n%d p-file(s) rewritten." % len(todo))

    if not series:
        print("no series known -- the output was not regenerated; run "
              "preprocess -D VERSION=<edition> yourself", file=sys.stderr)
        return 0
    failures = expand(repo, series)
    if failures:
        print("%d file(s) failed to expand -- fix them before committing" % failures,
              file=sys.stderr)
        return 5 if os.environ.get("PFILES_STRICT") else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
