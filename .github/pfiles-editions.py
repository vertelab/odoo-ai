#!/usr/bin/env python3
"""pfiles-editions.py -- read .pfiles-ci and emit the editions CI needs.

The workflow needs two things: which editions to run, and which of them
actually have a branch. This script answers both and distinguishes "the
edition is switched off" from "the edition is requested but the branch is
missing" -- the latter is a configuration error, not a broken module.

Usage:
    pfiles-editions.py --repo . --format json
    pfiles-editions.py --repo . --format github-matrix
    pfiles-editions.py --repo . --check        # validation only

Output (--format json):
    {"editions": ["18.0", "19.0", "20.0"], "missing_branches": [], "source": ".pfiles-ci"}

--format github-matrix writes what an actions matrix expects:
    {"edition": ["18.0", "19.0", "20.0"]}

Exit codes:
    0  the configuration is readable and every requested branch exists
    2  invalid usage
    5  configuration error (unknown edition, branch missing, broken syntax)

The script asks git for branches. In CI the checkout is shallow, so the
workflow fetches the branches first (fetch-depth: 0); if they are still
missing the workflow reports that as an environment error, not this script.
"""

import argparse
import json
import os
import re
import subprocess
import sys

# Same set as EDITION_PROFILES in pfiles-check.py. An edition missing there
# would run the coverage check without the format check -- exactly the silent
# half-check we want to avoid.
KNOWN_EDITIONS = ["18.0", "19.0", "20.0"]

DEFAULT_SOURCE = ".pfiles-ci"

# The repositories the modules depend on, from 'deps:' in .pfiles-ci. Filled
# in by parse_config() and emitted in the JSON output so the workflow can
# clone them.
DEPENDENCIES = []
EDITION_RE = re.compile(r"^\d{2}\.0$")


def fail(msg, code=5):
    print("pfiles-editions: %s" % msg, file=sys.stderr)
    sys.exit(code)


# Which repository a module lives in, when it is not in this repo and not in
# Odoo core. The map is the INDEX; it is not the answer. deps: is computed
# from the modules' own 'depends' (see derive_deps) and this map only names
# the repo for a module the repo actually depends on.
#
# A module that is not here and not in this map is reported, not guessed: a
# wrong repo would clone something and still leave the dependency missing.
MODULE_REPOS = {
    "account_asset_management": "OCA/account-financial-tools",
    "account_chart_update": "OCA/account-financial-tools",
    "account_fiscal_year": "OCA/account-financial-tools",
    "account_fiscal_year_closing": "OCA/account-financial-tools",
    "account_loan": "OCA/account-financial-tools",
    "account_banking_pain_base": "OCA/bank-payment",
    "account_banking_sepa_credit_transfer": "OCA/bank-payment",
    "account_banking_sepa_direct_debit": "OCA/bank-payment",
    "account_payment_order": "OCA/bank-payment",
    "account_payment_order_tier_validation": "OCA/bank-payment",
    "account_payment_partner": "OCA/bank-payment",
    "account_payment_sale": "OCA/bank-payment",
    "account_financial_report": "OCA/account-financial-reporting",
    "mis_builder_cash_flow": "OCA/account-financial-reporting",
    "partner_statement": "OCA/account-financial-reporting",
    "account_invoice_import": "OCA/edi",
    "account_invoice_supplierinfo_update": "OCA/account-invoicing",
    "account_invoice_ubl": "OCA/account-invoicing",
    "account_move_tier_validation": "OCA/account-invoicing",
    "account_reconcile_model_oca": "OCA/account-reconcile",
    "account_reconcile_oca": "OCA/account-reconcile",
    "account_reconcile_wizard": "OCA/account-reconcile",
    "base_tier_validation": "OCA/server-ux",
    "base_tier_validation_report": "OCA/server-ux",
    "date_range": "OCA/server-ux",
    "mis_builder": "OCA/mis-builder",
    "mis_builder_budget": "OCA/mis-builder",
    "report_xlsx_helper": "OCA/reporting-engine",
    "hr_personal_equipment_stock": "OCA/hr",
    "contract": "OCA/contract",
    "ai_agent": "vertelab/odoo-ai",
    "ai_agent_core": "vertelab/odoo-ai",
    "contract_invoicingplan": "vertelab/odoo-contract",
    "cron_tick": "vertelab/odoo-base",
    "edi_base": "vertelab/odoo-edi",
    "l10n_se_credit_transfer": "vertelab/odoo-l10n_se",
    "l10n_se_currency_revaluation": "vertelab/odoo-l10n_se",
    "web_pwa_push": "vertelab/odoo-web",
}


def ocb_dirs(repo):
    """Module names in Odoo core, if an OCB checkout is available.

    The editions job does not clone OCB (the install job does), so this is
    usually empty. That is fine: a module that is neither here nor in the map
    is reported as unknown, and the map is the index for the rest. When an
    Odoo source tree IS on disk the list is exact and fewer modules are
    reported as unknown.
    """
    for candidate in (os.environ.get("OCB_SRC"),
                      os.path.join(repo, ".ocb", "OCB"),
                      "/opt/odoo/pfile/20.0/src"):
        if not candidate or not os.path.isdir(candidate):
            continue
        names = set()
        for sub in ("addons", os.path.join("odoo", "addons")):
            path = os.path.join(candidate, sub)
            if os.path.isdir(path):
                names.update(os.listdir(path))
        if names:
            return names
    return set()


def normalise_repo(name):
    """'vertelab/odoo-ai' and 'odoo-ai' are the same repo.

    The workflow assumes vertelab for a bare name, so the two spellings
    would clone the same thing twice. Keep the bare form for vertelab.
    """
    if name.startswith("vertelab/"):
        return name.split("/", 1)[1]
    return name


def repo_modules(repo):
    """The module names this repository holds: a directory with a manifest."""
    mods = set()
    for entry in os.listdir(repo):
        path = os.path.join(repo, entry)
        if not os.path.isdir(path) or entry.startswith("."):
            continue
        if (os.path.isfile(os.path.join(path, "__manifest__.py"))
                or os.path.isfile(os.path.join(path, "__manifest__.p.py"))):
            mods.add(entry)
    return mods


def module_depends(repo, module):
    """The 'depends' list of one module, from whichever manifest exists.

    The p-file is the source, but a module that is not p-filed yet has only
    the plain manifest. Both are read; the p-file wins when both exist.
    """
    import ast
    for name in ("__manifest__.p.py", "__manifest__.py"):
        path = os.path.join(repo, module, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                data = ast.literal_eval(fh.read())
        except Exception:
            continue
        deps = data.get("depends") or []
        return [d for d in deps if isinstance(d, str)]
    return []


def derive_deps(repo, ocb_dirs=()):
    """The repositories this repo's modules depend on, from their 'depends'.

    A module that is not in this repo and not in Odoo core (OCB) has to come
    from somewhere else. MODULE_REPOS names the repo; the result is the set
    of repos, not a hand-written list that drifts when a module is added.

    Returns (repos, unknown) where unknown is the modules that are neither
    here, nor in OCB, nor in the map -- reported, never guessed.
    """
    here = repo_modules(repo)
    ocb = set(ocb_dirs)
    repos = set()
    unknown = set()
    for module in here:
        for dep in module_depends(repo, module):
            if dep in here or dep in ocb:
                continue
            repo_name = MODULE_REPOS.get(dep)
            if repo_name is None:
                unknown.add(dep)
            else:
                repos.add(repo_name)
    # 'unknown' is only meaningful when Odoo core is known: without an OCB
    # tree every core module (base, mail, account, ...) is "unknown", and
    # reporting those would bury the real ones. The editions job does not
    # clone OCB, so this is the normal case there.
    if not ocb:
        unknown = set()
    return sorted(repos), sorted(unknown)


def parse_config(path):
    """Return the list of editions from .pfiles-ci, or None if the file is absent."""
    if not os.path.exists(path):
        return None
    editions = []
    deps = []
    with open(path, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if ":" not in line:
                fail("%s:%d: expected 'key: value', got %r" % (path, lineno, line))
            key, value = line.split(":", 1)
            key, value = key.strip(), value.strip()
            if key == "deps":
                # The repositories the modules depend on. Cloned by the
                # workflow before the modules are tested -- otherwise they are
                # "uninstallable" for a false reason, because the neighbour
                # simply is not on the addons path.
                deps.extend(p for p in re.split(r"[\s,]+", value) if p)
                continue
            if key != "editions":
                # pfiles-ci: 1 is a format marker, not an edition.
                continue
            parts = [p for p in re.split(r"[\s,]+", value) if p]
            if not parts:
                fail("%s:%d: 'editions:' is empty" % (path, lineno))
            for part in parts:
                if not EDITION_RE.match(part):
                    fail(
                        "%s:%d: %r is not an edition (expected e.g. 18.0)"
                        % (path, lineno, part)
                    )
                editions.append(part)
    if not editions:
        fail("%s: ingen 'editions:'-rad hittades" % path)
    DEPENDENCIES[:] = deps
    # Keep the order but drop duplicates.
    seen, unique = set(), []
    for e in editions:
        if e not in seen:
            seen.add(e)
            unique.append(e)
    return unique


def branches(repo):
    """Local and remote-tracking branch names, without the 'origin/' prefix."""
    try:
        out = subprocess.run(
            ["git", "-C", repo, "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes"],
            capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        fail("could not read branches from %s: %s" % (repo, exc))
    names = set()
    for line in out.splitlines():
        line = line.strip()
        if not line or line.endswith("/HEAD"):
            continue
        names.add(line.rsplit("/", 1)[-1])
    return names


def main():
    ap = argparse.ArgumentParser(description="Read .pfiles-ci and emit the editions.")
    ap.add_argument("--repo", default=".", help="repository to read the configuration from")
    ap.add_argument("--source", default=DEFAULT_SOURCE, help="konfigurationsfil (default .pfiles-ci)")
    ap.add_argument("--format", choices=["json", "github-matrix", "lines"], default="json")
    ap.add_argument("--check", action="store_true", help="validera och avsluta (inget matrisutdata)")
    ap.add_argument(
        "--allow-missing-branches",
        action="store_true",
        help="report missing branches but exit 0 (for local runs)",
    )
    args = ap.parse_args()

    path = os.path.join(args.repo, args.source)
    configured = parse_config(path)
    source = args.source if configured is not None else "<default>"

    have = branches(args.repo)

    if configured is None:
        # No configuration file: derive from the edition branches that
        # actually exist in the repo. A repo with only 18.0 then runs 18.0
        # without anyone writing a configuration (spec: "Repo with fewer
        # editions"). Assuming every known edition instead would fail every
        # such repo on a branch that never existed.
        configured = [e for e in KNOWN_EDITIONS if e in have]
        if not configured:
            fail(
                "no .pfiles-ci and no edition branch (18.0/19.0/20.0) found "
                "in %s -- cannot determine which editions to run" % args.repo
            )

    unknown = [e for e in configured if e not in KNOWN_EDITIONS]
    if unknown:
        fail(
            "edition %s is not known to pfiles-check.py (known: %s)"
            % (", ".join(unknown), ", ".join(KNOWN_EDITIONS))
        )

    missing = [e for e in configured if e not in have]

    # deps: is DERIVED from the modules' own 'depends', not hand-written.
    # A .pfiles-ci 'deps:' line is an override for what the map cannot know
    # (a repo the module lives in that is not in MODULE_REPOS).
    derived, unknown = derive_deps(args.repo, ocb_dirs(args.repo))
    deps = sorted({normalise_repo(d) for d in set(derived) | set(DEPENDENCIES)})
    if unknown:
        print("pfiles-editions: modules with no known repo: %s -- add them "
              "to MODULE_REPOS or to 'deps:' in .pfiles-ci"
              % ", ".join(unknown), file=sys.stderr)

    result = {"editions": configured, "missing_branches": missing,
              "deps": deps, "source": source}

    if args.format == "github-matrix":
        print(json.dumps({"edition": configured}))
    elif args.format == "lines":
        for edition in configured:
            print(edition)
    else:
        print(json.dumps(result, ensure_ascii=False))

    if missing and not args.allow_missing_branches:
        fail(
            "edition %s is configured in %s but the branch does not exist -- "
            "remove the edition from %s or create the branch. "
            "This is a configuration error, not a broken module."
            % (", ".join(missing), source, source)
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
