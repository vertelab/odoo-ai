#!/usr/bin/env python3
"""pfiles-gate-version.py -- keep every caller on the latest gate tag.

The shared gate lives in vertelab/pfiles-ci. Callers pin a tag, because a
tag is a reviewed, immutable copy -- a change reaches nobody until someone
decides it should. The cost is that the callers drift: three repos on three
different tags, each behaving differently, and a fix that lands in one repo
and not the others.

This script closes that gap. It reads the highest tag in pfiles-ci and
rewrites the `uses:` line in every caller so they all point at it.

Usage:
    pfiles-gate-version.py --check          # report drift, exit 1 if any
    pfiles-gate-version.py --apply          # rewrite the callers' workflows
    pfiles-gate-version.py --apply --push    # ...and commit + push

    --repos   comma-separated paths (default: the Vertel odoo-* repos)
    --gate    the gate repository (default: vertelab/pfiles-ci)
    --branches  edition branches to check (default: 18.0,19.0,20.0)

Exit:
    0  all callers on the latest tag (or --apply completed)
    1  drift (--check)
    2  invalid usage
    5  environment error
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

WORKFLOW = ".github/workflows/pfiles.yml"

# The `uses:` line and any comment that names a tag. Both are rewritten so
# the file does not contradict itself.
USES_RE = re.compile(r"(vertelab/pfiles-ci[^@\s]*@)(v\d+|main)")
COMMENT_RE = re.compile(r"(vertelab/pfiles-ci@)(v\d+|main)")


def git(repo, *args, check=True):
    return subprocess.run(["git", "-C", repo] + list(args),
                          capture_output=True, text=True, check=check)


def latest_tag(gate):
    """The highest version tag in the gate repository.

    Sorted numerically, not lexically: v10 must beat v9.
    """
    out = git(gate, "ls-remote", "--tags", "origin", check=False)
    if out.returncode != 0:
        # No origin (a scratch repo in a test, or a local clone with no
        # remote): fall back to the local tags. Reading origin is preferred
        # because a local clone can be behind, but a repo without a remote
        # still has tags.
        out = git(gate, "tag", "--list", "v*", check=False)
        if out.returncode != 0:
            die("cannot read tags from %s: %s" % (gate, out.stderr.strip()), 5)
        names = out.stdout.split()
    else:
        names = []
        for line in out.stdout.splitlines():
            if line.endswith("^{}"):
                continue
            ref = line.rsplit("\t", 1)[-1]
            names.append(ref.rsplit("/", 1)[-1])
    tags = []
    for name in names:
        m = re.fullmatch(r"v(\d+)", name)
        if m:
            tags.append((int(m.group(1)), name))
    if not tags:
        die("no v<N> tags in %s" % gate, 5)
    return max(tags)[1]


def callers(repos, branches):
    """Yield (repo, branch, current_tag) for every caller that pins a tag."""
    for repo in repos:
        if not os.path.isdir(os.path.join(repo, ".git")):
            continue
        git(repo, "fetch", "-q", "origin", check=False)
        for branch in branches:
            ref = "origin/%s" % branch
            if git(repo, "cat-file", "-e", "%s:%s" % (ref, WORKFLOW),
                   check=False).returncode != 0:
                continue
            body = git(repo, "show", "%s:%s" % (ref, WORKFLOW)).stdout
            m = USES_RE.search(body)
            if m:
                yield repo, branch, m.group(2)


def rewrite(body, tag):
    body = USES_RE.sub(lambda m: m.group(1) + tag, body)
    body = COMMENT_RE.sub(lambda m: m.group(1) + tag, body)
    return body


def apply(repo, branch, tag, push, message):
    work = "/tmp/pfiles-gate-%s-%s" % (os.path.basename(repo), branch)
    subprocess.run(["rm", "-rf", work], capture_output=True)
    git(repo, "worktree", "add", "-q", "-f", "--detach", work, "origin/%s" % branch)

    path = os.path.join(work, WORKFLOW)
    with open(path, encoding="utf-8") as fh:
        body = fh.read()
    new = rewrite(body, tag)
    if new == body:
        git(repo, "worktree", "remove", "--force", work, check=False)
        return None
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)

    git(work, "add", WORKFLOW)
    git(work, "-c", "user.name=Marcus Karlsson",
        "-c", "user.email=marcus.karlsson@vertel.se",
        "commit", "-q", "-m", message)
    sha = git(work, "rev-parse", "HEAD").stdout.strip()
    git(repo, "worktree", "remove", "--force", work, check=False)

    # Move the branch. If it is checked out in the main worktree, move it
    # there instead -- a force-update would be refused.
    if git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == branch:
        git(repo, "reset", "--hard", "-q", sha)
    else:
        git(repo, "branch", "-f", branch, sha)

    if push:
        p = git(repo, "push", "origin", "%s:refs/heads/%s" % (branch, branch),
                check=False)
        if p.returncode != 0:
            return sha, "PUSH FAILED: %s" % p.stderr.strip()[:200]
    return sha, None


def die(msg, code):
    print("pfiles-gate-version: %s" % msg, file=sys.stderr)
    sys.exit(code)


def main():
    ap = argparse.ArgumentParser(description="Keep pfiles gate callers on the latest tag.")
    ap.add_argument("--gate", default="/tmp/pfci-main",
                    help="local clone of vertelab/pfiles-ci")
    ap.add_argument("--repos", default=None,
                    help="comma-separated caller repos")
    ap.add_argument("--branches", default="18.0,19.0,20.0")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--push", action="store_true")
    args = ap.parse_args()

    if not args.check and not args.apply:
        die("specify --check or --apply", 2)

    repos = (args.repos.split(",") if args.repos else
             ["/usr/share/" + d for d in sorted(os.listdir("/usr/share"))
              if d.startswith("odoo-")])
    branches = [b.strip() for b in args.branches.split(",") if b.strip()]

    tag = latest_tag(args.gate)
    print("latest gate tag: %s" % tag)

    drift = []
    for repo, branch, current in callers(repos, branches):
        name = os.path.basename(repo)
        if current == tag:
            print("  ok    %-22s %-5s %s" % (name, branch, current))
        else:
            print("  DRIFT %-22s %-5s %s -> %s" % (name, branch, current, tag))
            drift.append((repo, branch, current))

    if args.check:
        return 1 if drift else 0

    if not drift:
        print("nothing to do")
        return 0

    message = ("ci(pfiles): move the shared gate to %s\n\n"
               "Every caller pins the same gate tag. A fix in vertelab/pfiles-ci\n"
               "reaches nobody until the callers are bumped, and when they are\n"
               "bumped one at a time they drift apart -- three repos on three\n"
               "different tags, each behaving differently.\n\n"
               "%s is the reviewed copy all callers now run." % (tag, tag))

    failed = 0
    for repo, branch, _current in drift:
        sha, err = apply(repo, branch, tag, args.push, message)
        name = os.path.basename(repo)
        if sha is None:
            print("  noop  %-22s %-5s" % (name, branch))
        elif err:
            print("  FAIL  %-22s %-5s %s" % (name, branch, err))
            failed += 1
        else:
            print("  done  %-22s %-5s %s" % (name, branch, sha[:7]))

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
