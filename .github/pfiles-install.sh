#!/usr/bin/env bash
#
# pfiles-install.sh -- install an expanded module in the right Odoo edition.
#
# The install gate. Deliberately separates three outcomes, because they need
# different action:
#
#   OK        modulen installerades (rc=0)
#   MODULE    Odoo startade men modulen gick inte att ladda  -> trasig modul
#   ENV       Odoo could not start at all                    -> environment error
#
# The distinction is the spec's requirement "a missing test environment is
# told apart from a broken module". A broken module must point at the module;
# an environment error must point at the environment and not blame the code.
#
# Usage:
#   pfiles-install.sh <edition> <module-dir> [module-name]
#
# Environment:
#   PFILES_OCB_SRC   existing OCB repo (local runs). When absent, OCB is
#                    OCB shallow till PFILES_OCB_CACHE.
#   PFILES_OCB_CACHE katalog att klona till (default /tmp/pfiles-ocb)
#   PFILES_EXTRA_ADDONS  colon-separated list of extra addons directories
#                    (e.g. an odoo-base worktree holding dependencies that are
#                    not in OCB). Missing dependencies are an environment
#                    error, not a broken module.
#   PFILES_DB_NAME   database (default pfiles_ci_<edition>)
#   PFILES_DB_USER / PFILES_DB_PASSWORD  roll (default odoo / pfiles-scratch)
#
# Exitkoder:
#   0  OK
#   2  invalid usage
#   4  ENV  -- Odoo/OCB/database could not be started
#   6  MODULE — modulen laddades inte
#
set -euo pipefail

VERSION="${1:-}"
MODDIR="${2:-}"
MODNAME="${3:-}"
[ -n "$VERSION" ] && [ -n "$MODDIR" ] || {
  echo "pfiles-install: usage: pfiles-install.sh <edition> <module-dir> [module-name]" >&2
  exit 2
}
[[ "$VERSION" =~ ^[0-9]{2}\.0$ ]] || { echo "pfiles-install: the edition must look like 20.0" >&2; exit 2; }

MODDIR="$(cd "$MODDIR" && pwd)"
MODNAME="${MODNAME:-$(basename "$MODDIR")}"

log()  { echo "pfiles-install: $*" >&2; }

env_fail() { echo "pfiles-install: ENV: $*" >&2; exit 4; }
mod_fail() { echo "pfiles-install: MODULE: $*" >&2; exit 6; }

# The interpreter that runs odoo-bin. In CI this is the setup-python that the
# workflow pip-installed Odoo's dependencies into, so 'python3' is right. In a
# local run against a pfile venv it is NOT: PATH gives the system python,
# which lacks babel and decorator, so `odoo-bin --version` crashes and the
# script reports "wrong edition would run" for a tree that is perfectly fine.
# Set PFILES_PYTHON to the venv's python for local runs.
PYTHON="${PFILES_PYTHON:-python3}"
command -v "$PYTHON" >/dev/null || env_fail "interpreter '$PYTHON' not found (set PFILES_PYTHON)"

# --- Odoo source ----------------------------------------------------------

OCB_SRC="${PFILES_OCB_SRC:-}"
OCB_CACHE="${PFILES_OCB_CACHE:-/tmp/pfiles-ocb}"

fresh_clone=0
user_supplied=1
if [ -z "$OCB_SRC" ]; then
  user_supplied=0
  repo="$OCB_CACHE/OCB"
  if [ ! -d "$repo/.git" ]; then
    fresh_clone=1
    log "klonar OCB $VERSION shallow till $repo"
    rm -rf "$repo"
    mkdir -p "$OCB_CACHE"
    if ! timeout 900 git clone --quiet --depth 1 --branch "$VERSION" \
          https://github.com/OCA/OCB.git "$repo" 2>&1 | sed 's/^/pfiles-install: git: /' >&2; then
      env_fail "could not clone OCB $VERSION -- is the network/branch reachable?"
    fi
  else
    log "reusing OCB clone $repo"
  fi
  OCB_SRC="$repo"
fi

[ -x "$OCB_SRC/odoo-bin" ] || env_fail "odoo-bin saknas i $OCB_SRC"

# Keep an inherited PYTHONPATH. Setting PYTHONPATH="$OCB_SRC" alone REPLACES
# it, and Odoo then loses the packages in site-packages (babel, jinja2). The
# failure reads as "wrong edition would run" because --version crashes.
ODOO_PYPATH="$OCB_SRC${PYTHONPATH:+:$PYTHONPATH}"

# PEP420: OCB 19/20 skeppar odoo/init.py men ingen odoo/__init__.py. Utan
# the symlink the system-installed Odoo is imported instead -- silently, and
# the errors you see point at the wrong thing.
#
# The link is placed ONLY in a tree we fetched ourselves in this run. An
# existing tree (local development, reused cache) is left untouched: if
# someone removed the link there the assertion below must FAIL, not repair
# silently.
# Samma princip som --fix i scripts/pfiles-ocb.sh.
# The link is placed when the tree is OURS (cloned or cached by this script).
# A tree the user pointed at with PFILES_OCB_SRC is left untouched: there a
# removed link must fail the assertion below, not be repaired silently --
# otherwise the developer can never discover that their own environment runs
# the wrong edition.
if [ "$user_supplied" -eq 0 ] && [ -f "$OCB_SRC/odoo/init.py" ] && [ ! -e "$OCB_SRC/odoo/__init__.py" ]; then
  log "adding symlink odoo/__init__.py -> init.py (PEP420 fix)"
  ln -sfn init.py "$OCB_SRC/odoo/__init__.py" || env_fail "could not create the PEP420 symlink"
fi

# --- hard version assertion ----------------------------------------------
# Without it the whole step can run 18.0 and report 20.0 errors that never existed.
actual="$(PYTHONPATH="$ODOO_PYPATH" "$PYTHON" "$OCB_SRC/odoo-bin" --version 2>&1 | tail -1 || true)"
series="$(printf '%s' "$actual" | grep -oE '[0-9]{2}\.0' | head -1 || true)"
if [ "$series" != "$VERSION" ]; then
  env_fail "wrong edition would run: asked for $VERSION, got '${series:-unknown}' ($actual)"
fi
log "Odoo $series i $OCB_SRC"

# --- databas --------------------------------------------------------------
# Peer auth does not work for the shell user; we always use TCP with an
# explicit role. If the database is already created by the workflow it is
# reused.
DB="${PFILES_DB_NAME:-pfiles_ci_${VERSION//./_}}"

DB_USER="${PFILES_DB_USER:-odoo}"
DB_PASS="${PFILES_DB_PASSWORD:-pfiles-scratch}"

# A module must be tested in a CLEAN database. Otherwise it inherits the
# neighbours' half-finished installations and fails for defects that are not
# its own -- a module failure that is really a test-method failure. The
# workflow sets PFILES_DB_FRESH=1 and gets a fresh database per module.
if [ "${PFILES_DB_FRESH:-0}" = "1" ]; then
  # Without a psql client we cannot guarantee a clean database. Carrying on
  # against a database that already has the neighbours installed gives a
  # false green: a broken module is "installed" without anything loading,
  # because Odoo skips a module already marked installed. That happened on a
  # psql — linkedin_contacts med en trasig xpath rapporterades som OK.
  command -v psql >/dev/null \
    || env_fail "PFILES_DB_FRESH=1 but psql is missing -- cannot create a clean database (environment error)"
  # Connect as superuser over TCP. In CI postgres is a service container where
  # the POSTGRES_USER role is already superuser; locally sudo -u postgres is
  # needed because the shell user has no role. We try sudo first and fall
  # back to TCP, so the same script works in both places.
  psql_admin() {
    if sudo -n -u postgres psql -v ON_ERROR_STOP=1 -tAc "SELECT 1" >/dev/null 2>&1; then
      sudo -n -u postgres psql -v ON_ERROR_STOP=1 -tAc "$1"
    else
      # I CI ar POSTGRES_USER redan superuser men har ett annat losenord an
      # DB_PASS. Vi provar DB_PASS forst och faller tillbaka pa losenordet
      # postgres-tjansten satt, annars misslyckas CREATE DATABASE tyst och
      # varje modul blir ENV av fel anledning.
      if PGPASSWORD="$DB_PASS" psql -h 127.0.0.1 -U "$DB_USER" -d postgres \
           -v ON_ERROR_STOP=1 -tAc "SELECT 1" >/dev/null 2>&1; then
        PGPASSWORD="$DB_PASS" psql -h 127.0.0.1 -U "$DB_USER" -d postgres \
          -v ON_ERROR_STOP=1 -tAc "$1"
      else
        PGPASSWORD="${POSTGRES_PASSWORD:-postgres}" psql -h 127.0.0.1 -U "$DB_USER" -d postgres \
          -v ON_ERROR_STOP=1 -tAc "$1"
      fi
    fi
  }
  # DROP kan misslyckas tyst om en anslutning ligger kvar. Da finns databasen
  # kvar med grannmodulerna installerade och nasta modul "installeras" utan
  # att nagot laddas. Vi kollar efterat att databasen verkligen ar borta och
  # skapar den sedan — ordningen maste vara DROP -> verifiera -> CREATE.
  psql_admin "DROP DATABASE IF EXISTS \"$DB\" WITH (FORCE)" >/dev/null 2>&1 || true
  still_there="$(psql_admin "SELECT 1 FROM pg_database WHERE datname='$DB'" 2>/dev/null | tr -d ' ' || true)"
  if [ -n "$still_there" ]; then
    psql_admin "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='$DB'" >/dev/null 2>&1 || true
    psql_admin "DROP DATABASE IF EXISTS \"$DB\" WITH (FORCE)" >/dev/null 2>&1 || true
    still_there="$(psql_admin "SELECT 1 FROM pg_database WHERE datname='$DB'" 2>/dev/null | tr -d ' ' || true)"
    [ -z "$still_there" ] || env_fail "could not drop database $DB (environment error)"
  fi
  if ! psql_admin "CREATE DATABASE \"$DB\" OWNER \"$DB_USER\"" >/dev/null 2>&1; then
    # Visa VARFOR det gick fel, inte bara att det gick fel. Utan orsaken gar
    # det inte att skilja en trasig miljo fran en trasig grind.
    why="$(psql_admin "CREATE DATABASE \"$DB\" OWNER \"$DB_USER\"" 2>&1 | head -2 | tr '\n' ' ')"
    env_fail "could not create a clean database $DB (environment error): $why"
  fi
  psql_admin "ALTER ROLE \"$DB_USER\" WITH PASSWORD '$DB_PASS'" >/dev/null 2>&1 || true

  # Verifiera att databasen verkligen ar NY. Om DROP/CREATE tyst misslyckades
  # (fel roll, ingen rattighet) skulle modulen koras mot en databas dar
  # grannarna redan ar installerade — och da ar "installerad" ett falskt
  # gront, eftersom Odoo hoppar over en modul som redan star som installerad.
  # Rak TCP-anslutning som primar vag. psql_admin valjer sudo forst, och i
  # en runner dar sudo finns men postgres-rollen inte gor det kan det ge tom
  # utdata — vilket gjorde att ALLA moduler rapporterades som "inte ren
  # databas". Samma anslutningssatt som workflowens miljosteg anvander.
  n_tables="$(PGPASSWORD="$DB_PASS" psql -h 127.0.0.1 -U "$DB_USER" -d "$DB" \
      -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'" \
      2>/dev/null | tr -d ' \n' || true)"
  if [ -z "$n_tables" ]; then
    n_tables="$(psql_admin "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'" 2>/dev/null | tr -d ' \n' || true)"
  fi
  if [ "${n_tables:-x}" != "0" ]; then
    env_fail "databasen $DB ar inte ren (${n_tables:-okant} tabeller) — kan inte bevisa nagot om modulen (miljofel)"
  fi
fi

if command -v pg_isready >/dev/null; then
  pg_isready -q -h 127.0.0.1 || env_fail "PostgreSQL is not responding on 127.0.0.1 (environment error)"
fi

# --- run ------------------------------------------------------------------
# We run against a copy of the module directory: Odoo writes __pycache__ and
# can in the worst case create files next to the module, and the CI tree must
# stay untouched so the next edition's comparison is not affected.
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
addons="$work/addons"
mkdir -p "$addons"
cp -a "$MODDIR" "$addons/$MODNAME"

# Extra addons directories (dependencies living outside OCB). They are placed
# after the module's own directory but before OCB's, so a local copy wins over a
# eventuell OCB-version med samma namn.
addons_path="$addons"
if [ -n "${PFILES_EXTRA_ADDONS:-}" ]; then
  IFS=':' read -r -a extra <<< "$PFILES_EXTRA_ADDONS"
  for d in "${extra[@]}"; do
    # Hoppa over kataloger som inte finns i stallet for att falla. Listan
    # kommer fran en sokning i .deps och kan innehalla t.ex. docs/ som inte
    # ar en addons-katalog; att falla pa en sadan gor att HELA sokvagen
    # forkastas och modulen rapporteras sakna ett beroende den hade.
    [ -d "$d" ] || continue
    addons_path="$addons_path,$d"
  done
fi
addons_path="$addons_path,$OCB_SRC/addons,$OCB_SRC/odoo/addons"

# The roots a module directory can live under, one per word. PFILES_EXTRA_ADDONS
# is COLON-separated; 'for root in $VAR' splits on whitespace only, so without
# this the whole list arrives as one token and never matches a frame path.
# That is why naming the culprit silently did nothing.
ADDON_ROOTS="$addons${PFILES_EXTRA_ADDONS:+:${PFILES_EXTRA_ADDONS//:/ }}"
ADDON_ROOTS="${ADDON_ROOTS//:/ }"

logfile="$work/odoo.log"
set +e
PYTHONPATH="$ODOO_PYPATH" "$PYTHON" "$OCB_SRC/odoo-bin" \
  --addons-path="$addons_path" \
  --db_host=127.0.0.1 --db_port=5432 \
  --db_user="$DB_USER" --db_password="$DB_PASS" \
  -d "$DB" -i "$MODNAME" --stop-after-init --without-demo=all \
  --log-level=info >"$logfile" 2>&1
rc=$?
set -e

if [ "$rc" -eq 0 ]; then
  # rc=0 is not enough: Odoo can log the error and still exit zero. Check
  # that the module really is installed, otherwise we silently approve a
  # modul som inte laddades.
  # Las modulens state ur databasen. Vi fragar efter en MARKOR i utdata i
  # stallet for att lita pa sista raden: odoo-bin shell skriver en banner och
  # kan skriva varningar efter svaret, sa `tail -1` kan ge en varning som
  # state. Det gjorde att ett falskt gront slank igenom pa en runner.
  state="$(PYTHONPATH="$ODOO_PYPATH" "$PYTHON" "$OCB_SRC/odoo-bin" shell \
      --db_host=127.0.0.1 --db_port=5432 --db_user="$DB_USER" --db_password="$DB_PASS" \
      -d "$DB" --no-http 2>/dev/null <<PYSTATE || true
print("PFILES_STATE=" + (env['ir.module.module'].search([('name','=','$MODNAME')]).state or 'missing'))
PYSTATE
)"
  state="$(printf '%s\n' "$state" | grep -o 'PFILES_STATE=.*' | head -1 | cut -d= -f2)"

  # Tom state betyder att fragan aldrig nadde databasen — det ar ett miljofel,
  # inte ett godkannande. Utan den kontrollen blir ett trasigt svar "OK".
  if [ -z "$state" ]; then
    tail -20 "$logfile" >&2
    env_fail "kunde inte lasa modulstatus for $MODNAME i $DB (miljofel)"
  fi
  if [ "$state" != "installed" ]; then
    log "modulen ar inte installerad (state='$state'), rc=$rc"
    # 'uninstallable' betyder att Odoo sjalv fann modulen oinstallerbar —
    # nastan alltid ett beroende som inte finns. Det ar ett miljofel, inte
    # en trasig modul, och ska inte skicka utvecklaren att leta i sin kod.
    # Vilka beroenden som saknas star i loggen (Module <x> not found).
    # Fraga databasen vilka beroenden modulen har och om de finns. Forst om
    # ett beroende SAKNAS ar det ett miljofel. 'uninstallable' med alla
    # beroenden pa plats betyder att modulen sjalv ar trasig (t.ex. en vy som
    # inte kan laddas) och da ar MODULE ratt svar.
    if [ "$state" = "uninstallable" ]; then
      # A module that DECLARES 'installable': False is not a defect. It says
      # so on purpose: it is empty on this edition (its only view became
      # standard, the model it extends is gone), or it is not ported yet.
      # Odoo records exactly that as state='uninstallable' -- the same state
      # a broken module gets -- so the state alone cannot tell them apart.
      #
      # Ask the manifest instead. A module that declares itself not
      # installable has nothing to prove, and failing the edition for it
      # reports a decision as a defect. Five modules in odoo-account were
      # failed this way on all three editions.
      declared="$(PYTHONPATH="$ODOO_PYPATH" "$PYTHON" - "$MODDIR" <<'PYDECL' || true
import ast, os, sys
root = sys.argv[1]
for name in ("__manifest__.py", "__manifest__.p.py"):
    path = os.path.join(root, name)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = ast.literal_eval(fh.read())
        except Exception:
            continue
        print("PFILES_INSTALLABLE=" + ("False" if data.get("installable") is False else "True"))
        break
PYDECL
)"
      declared="$(printf '%s\n' "$declared" | grep -o 'PFILES_INSTALLABLE=.*' | head -1 | cut -d= -f2)"
      if [ "$declared" = "False" ]; then
        log "SKIPPED: $MODNAME deklarerar installable=False i $VERSION -- inget att installera"
        exit 0
      fi
      # Tva olika saker gor en modul 'uninstallable', och bara en av dem ar
      # modulens eget fel:
      #
      #   1. ett beroende SAKNAS (finns inte i addons-path)
      #   2. ett beroende FINNS men ar sjalvt oinstallerbart (trasig manifest,
      #      saknad Python-modul) — da arver modulen felet
      #
      # Den forsta versionen av den har kontrollen fragade bara om beroendena
      # hade en RAD i ir.module.module. Ett beroende som finns men sjalvt ar
      # 'uninstallable' svarade da 'inga saknade' — och modulen anklagades for
      # ett fel som lag i en ANNAN modul. Det var sa crm_builtwith rapporterades
      # som trasig i 20.0: partner_builtwith (i odoo-base) finns, men importerar
      # Python-paketet 'builtwith' som inte ar installerat, sa den ar
      # oinstallerbar och drar med sig crm_builtwith.
      #
      # Vi fragar darfor efter bade namn och state, och skiljer pa:
      #   saknas helt          -> ENV (beroendet ar inte pa addons-path)
      #   finns men trasigt     -> ENV, men NAMNGER beroendet som orsak
      #   finns och ar frisk    -> MODULE (modulen sjalv kan inte laddas)
      deps_info="$(PYTHONPATH="$ODOO_PYPATH" "$PYTHON" "$OCB_SRC/odoo-bin" shell \
          --db_host=127.0.0.1 --db_port=5432 --db_user="$DB_USER" --db_password="$DB_PASS" \
          -d "$DB" --no-http 2>/dev/null <<PYDEPS || true
m = env['ir.module.module'].search([('name','=','$MODNAME')])
deps = m.dependencies_id.mapped('name')
rows = {r.name: r.state for r in env['ir.module.module'].search([('name','in',deps)])}
missing = sorted(d for d in deps if d not in rows)
# Ett beroende ar 'broken' om det finns men inte kan installeras eller redan
# ar kjort i botten. 'uninstallable' ar det starka fallet; 'to remove' raknas
# ocksa, eftersom modulen da aldrig kan na 'installed'.
broken = sorted('%s(%s)' % (d, s) for d, s in rows.items()
                if s in ('uninstallable', 'to remove'))
print('PFILES_MISSING=' + (','.join(missing) if missing else 'NONE'))
print('PFILES_BROKEN=' + (','.join(broken) if broken else 'NONE'))
PYDEPS
)"
      missing="$(printf '%s\n' "$deps_info" | grep -o 'PFILES_MISSING=.*' | head -1 | cut -d= -f2)"
      broken="$(printf '%s\n' "$deps_info" | grep -o 'PFILES_BROKEN=.*' | head -1 | cut -d= -f2)"
      if [ -n "$missing" ] && [ "$missing" != "NONE" ]; then
        tail -20 "$logfile" >&2
        env_fail "$MODNAME ar oinstallerbar i $VERSION — saknade beroenden: $missing (miljofel)"
      fi
      if [ -n "$broken" ] && [ "$broken" != "NONE" ]; then
        # Beroendet finns men ar sjalvt oinstallerbart. Modulen ar INTE
        # bevisat trasig — den arver ett fel som ligger nagon annanstans, och
        # det ar dit utvecklaren ska. Att klassa det som MODULE skickar dem
        # att leta i sin egen kod, vilket ar precis vad som hande.
        tail -30 "$logfile" >&2
        env_fail "$MODNAME ar oinstallerbar i $VERSION for att ett BERGENDE ar oinstallerbart: $broken — felet ligger i beroendet, inte i $MODNAME (miljofel)"
      fi
      # Alla beroenden finns och ar friska: modulen ar trasig, inte miljon.
      tail -40 "$logfile" >&2
      mod_fail "$MODNAME ar oinstallerbar i $VERSION trots att beroendena finns och ar friska — modulen kan inte laddas"
    fi
    tail -40 "$logfile" >&2
    mod_fail "$MODNAME installerades inte i $VERSION (state='$state')"
  fi
  log "OK: $MODNAME installerades i $VERSION"
  grep -E "ERROR|CRITICAL|Traceback" "$logfile" >&2 || true
  exit 0
fi

# A missing DEPENDENCY is an environment error: the module is not broken, it is
# testsviten som inte fick med sig beroendet. Att klassa det som MODULE
# skickar utvecklaren att leta fel i sin egen kod.
# Odoo splits the message across TWO lines:
#   You try to install module "x" that depends on module "y".
#   But the latter module is not available in your system.
# A grep for the whole phrase on one line therefore never matches -- that was
# the defect that first classified missing dependencies as broken modules.
if grep -qF 'But the latter module is not available' "$logfile"; then
  missing="$(grep -oE 'depends on module "[^"]+"' "$logfile" | head -1 | sed 's/.*"\(.*\)"/\1/')"
  tail -20 "$logfile" >&2
  env_fail "dependency '${missing:-unknown}' is not on the addons path -- add it with PFILES_EXTRA_ADDONS (environment error, not a module error)"
fi

# An unmet EXTERNAL dependency (a Python package or a binary named in
# 'external_dependencies') is also an environment error. Odoo refuses to
# install the module, and the message names the module -- which makes it look
# like a module defect even though the fix is `pip install`.
#
# This is what happened to crm_builtwith and crm_allabolag in odoo-crm 20.0:
#    odoo.exceptions.UserError: Unable to install module "partner_builtwith"
#    because an external dependency is not met: External dependency builtwith
#    not installed
# The gate reported crm_builtwith as a broken module and mailed about it;
# the actual fault was a missing pip package in the environment.
if grep -qF 'because an external dependency is not met' "$logfile"; then
  ext="$(grep -oE 'external dependency is not met: [^\"]*' "$logfile" | head -1 | sed 's/.*met: *//' | cut -c1-120 || true)"
  owner="$(grep -oE 'Unable to install module "[^"]+"' "$logfile" | head -1 | sed 's/.*"\(.*\)"/\1/' || true)"
  tail -20 "$logfile" >&2
  if [ -n "$owner" ] && [ "$owner" != "$MODNAME" ]; then
    env_fail "$MODNAME kan inte installeras i $VERSION for att BEROENDET $owner saknar en extern dependency ($ext) — felet ligger i beroendet, inte i $MODNAME (miljofel)"
  fi
  env_fail "$MODNAME saknar en extern dependency i $VERSION: $ext — installera den (pip/systempaket), det ar ett miljofel, inte en trasig modul"
fi

# A manifest that names an edition in its version is unreadable to Odoo on any
# OTHER edition: adapt_version() prefixes the series again and the version regex
# fails, which raises ValueError and can fail the WHOLE registry load. The
# traceback then points at the innocent module under test.
if grep -qE "Invalid version '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+'" "$logfile"; then
  badver="$(grep -oE "Invalid version '[^']+'" "$logfile" | head -1 | sed "s/Invalid version '\(.*\)'/\1/" || true)"
  badmod="$(grep -oE 'Module [A-Za-z0-9_]+: invalid manifest' "$logfile" | head -1 | sed 's/Module \(.*\):.*/\1/' || true)"
  tail -25 "$logfile" >&2
  env_fail "manifestet for '${badmod:-ett beroende}' har versionen '$badver' som Odoo inte kan lasa i $VERSION (serien far inte sta i manifestet — Odoo lagger den till sjalv). Felet ligger i ${badmod:-beroendet}, inte i $MODNAME (miljofel)"
fi

# Tell environment errors from module errors. A module that cannot load
# typically gives KeyError/ParseError/ValueError with the module name in the
# trace, and Odoo gets as far as starting the registry. An environment error
# (DB refuses, port closed, wrong password) shows up
# som anslutningsfel INNAN registret laddas.
if grep -qE "could not connect|Connection refused|password authentication failed|FATAL:|database .* does not exist|psycopg2.OperationalError" "$logfile"; then
  tail -30 "$logfile" >&2
  env_fail "could not connect to database $DB (environment error, not a module error)"
fi

if grep -qE "CRITICAL.*Failed to (load|initialize) (registry|database)|Failed to initialize database" "$logfile"; then
  # A data-file error raised while loading ANOTHER module's file is that
  # module's defect, not the module under test. Odoo installs the whole
  # dependency chain, so a broken view in a dependency fails every module
  # above it -- and each of them used to get its own failure annotation and
  # its own mail. crm_campaign_product failed for an <gantt> view that lives
  # in crm_campaign_addons.
  #
  # MODULE still fails the edition (the chain really is uninstallable), but
  # the message names the owner so the developer reads the right file.
  # Match only a real path ("while parsing /x/y.xml"), not the prose in
  # "Error while parsing or validating view". And tolerate no match: with
  # `set -o pipefail` a non-matching grep would otherwise exit the script
  # before it classified anything.
  owner="$(grep -oE 'while parsing /[^: ]+\.[a-z]+' "$logfile" | tail -1 | sed 's|while parsing ||' || true)"
  if [ -n "$owner" ]; then
    for root in $ADDON_ROOTS; do
      [ -n "$root" ] || continue
      case "$owner" in
        "$root"/*)
          rel="${owner#$root/}"
          owner="${rel%%/*}"
          break
          ;;
      esac
    done
    case "$owner" in
      /*) owner="" ;;  # still an absolute path: not under a known root
    esac
  fi
  if [ -n "$owner" ] && [ "$owner" != "$MODNAME" ]; then
    tail -30 "$logfile" >&2
    mod_fail "$MODNAME kunde inte installeras i $VERSION: felet ligger i BEROENDET $owner (se filen i tracen ovan), inte i $MODNAME"
  fi
  if grep -qE 'ModuleNotFoundError|ImportError' "$logfile"; then
    imp="$(grep -oE "(ModuleNotFoundError|ImportError): .*" "$logfile" | head -1 | cut -c1-140 || true)"
    # Which module owns the frame that raised? Odoo's own source is one answer
    # (an OCB gap, not ours), a sibling module is the other. Take the LAST
    # traceback frame that lives under an addons root, and name the directory
    # just below that root. Matching on '/addons/' alone is not enough: the
    # extra addons roots (PFILES_EXTRA_ADDONS) ARE module directories, so their
    # frames look like '<root>/<module>/...' with no '/addons/' in them.
    frame_file="$(grep -oE 'File "[^"]+\.py"' "$logfile" | tail -1 | sed 's/File "//; s/"$//' || true)"
    culprit=""
    for root in $ADDON_ROOTS; do
      [ -n "$root" ] || continue
      case "$frame_file" in
        "$root"/*)
          rel="${frame_file#$root/}"
          culprit="${rel%%/*}"
          ;;
      esac
    done
    # OCB frames mean the Python package is missing from the OCB install.
    case "$frame_file" in
      "$OCB_SRC"/*) culprit="" ;;
    esac
    if [ -n "$culprit" ] && [ "$culprit" != "$MODNAME" ]; then
      tail -30 "$logfile" >&2
      env_fail "$MODNAME kunde inte laddas i $VERSION for att $culprit saknar ett Python-paket ($imp) — felet ligger i $culprit, inte i $MODNAME (miljofel, installera paketet)"
    fi
    tail -30 "$logfile" >&2
    env_fail "$MODNAME kunde inte laddas i $VERSION: ett Python-paket saknas ($imp) — det ar ett miljofel, inte en trasig modul"
  fi
  tail -40 "$logfile" >&2
  mod_fail "$MODNAME could not be loaded in $VERSION (rc=$rc) -- see the trace above"
fi

tail -40 "$logfile" >&2
mod_fail "$MODNAME returned rc=$rc in $VERSION and could not be classified as an environment error"
