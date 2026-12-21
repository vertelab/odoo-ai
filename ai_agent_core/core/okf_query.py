# -*- coding: utf-8 -*-
"""Strukturerad läsning av OKF-koncept genom ORM (okf-query).

VARFÖR: `okf_search` svarar på relevans ("vilka koncept handlar om X").
De frågor som INTE är relevans går inte att ställa: vilka koncept är
föråldrade, hur många per artefakttyp, vilka pekar på ett visst projekt.
Svaren finns i tabellen — men en rå SQL-väg skulle kringgå Odoos
rättighetshantering, som sitter i ORM (`_search` → `_apply_ir_rules`),
inte i databasen. Det finns ingen RLS som fångar upp det.

Därför bygger den här modulen en VANLIG Odoo-domän och skickar den till
ORM. All access är Odoos egen:

  * `ir.model.access` och `ir.rule` — via `search`, `search_count` och
    `_read_group` (som internt anropar `_search` → `_apply_ir_rules`).
  * Ägarskapet — via `_visible_owner_pairs()`, samma metod som
    `visible_to()` använder. Anroparen kan inte välja ägare.
  * Källgrinden — via `_resolve_visible_sources()` och
    `_get_visible_lines()`, samma fail-closed-logik som injektionen.

Ingen `sudo()`, ingen `cr.execute`, ingen ny access-modell.
"""

import json as _json
import logging

from odoo.exceptions import AccessError

_logger = logging.getLogger(__name__)

# ── Whitelist ─────────────────────────────────────────────────────────
#
# Bara fält som går att filtrera på. `embedding` och `distill_html` är
# aldrig läsbara; ägarkolumnerna är härledda och får inte sättas av
# anroparen (se _OWNER_FIELDS).
LIST_FIELDS = (
    'concept_key', 'scope', 'status', 'archived', 'stale_after',
    'source_date', 'temporal_role', 'artifact_type_id', 'okf_tags',
    'write_date', 'create_date', 'reviewed_at', 'in_inbox',
    'is_my_memory', 'dirty', 'embedding_state', 'source_ref',
    'retention_purpose', 'retention_end',
)

READ_FIELDS = (
    'concept_key', 'title', 'summary', 'scope', 'status',
    'artifact_type_id', 'source_ref', 'source_date', 'temporal_role',
    'stale_after', 'archived', 'reviewed_at', 'write_date',
    'create_date', 'okf_tags',
)

GROUPBY_FIELDS = (
    'scope', 'status', 'artifact_type_id', 'okf_tags', 'temporal_role',
    'archived', 'embedding_state', 'dirty', 'retention_purpose',
)

AGGREGATES = ('__count', 'id:count_distinct')

OWNER_FIELDS = (
    'owner_company_id', 'owner_user_id', 'owner_coworker_id',
    'source_user_id',
)

HARD_LIMIT = 500
MAX_OFFSET = 5000


def _err(message, **kw):
    """ToolError byggs av tools.py (för att undvika en cirkulär import)."""
    from .tools import ToolError
    return ToolError(message, tool_name='okf_query', **kw)


def _valid_fields():
    return sorted(set(LIST_FIELDS) | set(READ_FIELDS) | set(GROUPBY_FIELDS))


def _field_error(field, model='ai.okf.concept'):
    from .tools import _unknown_field_error
    return _unknown_field_error(model, field, _valid_fields(),
                                tool_name='okf_query')


# ── Domänen ───────────────────────────────────────────────────────────

def _check_filter(filter_domain):
    """Validera anroparens filter mot whitelisten.

    Returnerar (domain, error_dict) — domain är en lista av tupler i Odoo
    domänform. Ägarkolumner avvisas: de är härledda.
    """
    if filter_domain is None:
        return [], None
    if not isinstance(filter_domain, (list, tuple)):
        return None, _err(
            "filter must be a list of domain tuples",
            parameter='filter',
            expected='e.g. [["status", "=", "stable"]]',
            actual=type(filter_domain).__name__).to_dict()

    domain = []
    for term in filter_domain:
        # Logiska operatorer ('|', '&', '!') och nästlade listor
        if isinstance(term, str):
            if term not in ('|', '&', '!'):
                return None, _err(
                    "invalid logical operator in filter",
                    parameter='filter', expected="'|', '&' or '!'",
                    actual=term).to_dict()
            domain.append(term)
            continue
        if isinstance(term, (list, tuple)) and len(term) == 3:
            fname, operator, value = term
            if not isinstance(fname, str):
                return None, _err(
                    "filter field must be a string", parameter='filter',
                    expected='a field name', actual=repr(fname)).to_dict()
            if fname in OWNER_FIELDS:
                return None, _err(
                    "owner fields are derived from the calling user and "
                    "cannot be filtered on",
                    parameter='filter',
                    expected='a field other than %s' % ', '.join(OWNER_FIELDS),
                    actual=fname,
                    hint=('Ownership is resolved from _visible_owner_pairs() '
                          '— the caller cannot pick another owner.')).to_dict()
            if fname not in LIST_FIELDS:
                return None, _field_error(fname).to_dict()
            domain.append((fname, operator, value))
            continue
        # Nästlad domän (prefix-notation)
        if isinstance(term, (list, tuple)):
            sub, sub_err = _check_filter(list(term))
            if sub_err:
                return None, sub_err
            domain.extend(sub)
            continue
        return None, _err(
            "invalid filter term", parameter='filter',
            expected='a [field, operator, value] tuple',
            actual=repr(term)).to_dict()
    return domain, None


def _owner_domain(env):
    """Domän för användarens synliga (scope, ägare)-par.

    Samma sanning som `visible_to()` använder. `_visible_owner_pairs()`
    returnerar alltid minst company-paret för en inloggad användare.

    Domänen byggs med `expression.OR` — inte för hand med prefix-`|`.
    En prefix-domän där antalet `|` inte matchar antalet termer tolkas
    tyst som något annat (eller kastar), och det är fel ställe att gissa.
    """
    from odoo.osv import expression as _expr

    Concept = env['ai.okf.concept']
    pairs = Concept._visible_owner_pairs(env.user)
    if not pairs:
        return None
    branches = []
    for scope, owner_id in pairs:
        if scope == 'company':
            col = 'owner_company_id'
        elif scope == 'personal':
            col = 'owner_user_id'
        elif scope == 'coworker':
            col = 'owner_coworker_id'
        else:
            continue
        branches.append([('scope', '=', scope), (col, '=', owner_id)])
    if not branches:
        return None
    return _expr.OR(branches)


def _combined_domain(env, filter_domain):
    domain, err = _check_filter(filter_domain)
    if err:
        return None, err
    from odoo.osv import expression as _expr

    owner = _owner_domain(env)
    if owner is None:
        return None, _err(
            "no visible ownership scope for the current user",
            parameter='filter', retryable=False).to_dict()
    # Ägar-domänen är ett OR över paren; den ANDas med anroparens filter.
    return _expr.AND([owner, domain]), None


# ── Sökvägen (källgrinden) ────────────────────────────────────────────

def _search_mode(env, filter_domain, fields, limit, offset):
    Concept = env['ai.okf.concept']
    domain, err = _combined_domain(env, filter_domain)
    if err:
        return None, err

    read_fields = [f for f in (fields or READ_FIELDS) if f in READ_FIELDS]
    if fields and not read_fields:
        return None, _err(
            "fields contains no readable field", parameter='fields',
            expected='one of: %s' % ', '.join(sorted(READ_FIELDS)),
            actual=str(fields)).to_dict()
    capped = min(int(limit or 100), HARD_LIMIT)
    was_capped = int(limit or 100) > HARD_LIMIT
    offset = int(offset or 0)

    try:
        records = Concept.search(domain, limit=capped + 1, offset=offset)
    except AccessError:
        raise
    # Dedup på senaste version per (scope, ägare, concept_key) — samma
    # som _latest_per_key(), men före källgrinden.
    recordset = records._latest_per_key() if records else records
    truncated = len(recordset) > capped
    recordset = recordset[:capped]

    visible = recordset._resolve_visible_sources(recordset, user=env.user)
    visible_lines = recordset._get_visible_lines(visible)

    rows = []
    hidden = 0
    for rec in recordset:
        refs = []
        if rec.source_ref:
            refs.append(rec.source_ref)
        if rec.attribution:
            refs.extend(a.get('source_ref') for a in rec.attribution
                        if a.get('source_ref'))
        if rec.sources:
            refs.extend(s.get('resource') for s in rec.sources
                        if s.get('resource'))
        vis = visible.get(rec.id, {})
        if refs:
            if not any(vis.get(r, False) for r in refs):
                hidden += 1
                continue
        else:
            hidden += 1
            continue
        row = {f: rec[f] for f in read_fields if f in rec._fields}
        lines = visible_lines.get(rec.id) or {}
        if 'summary' in row and lines.get('lines'):
            row['summary'] = '\n'.join(lines['lines'])
        rows.append(row)

    return {
        'mode': 'search',
        'access': 'source',
        'results': rows,
        'count': len(rows),
        'hidden': hidden,
        'capped': was_capped,
        'limit': capped,
        'offset': offset,
    }, None


# ── Aggregat ──────────────────────────────────────────────────────────

def _latest_ids(env, domain):
    Concept = env['ai.okf.concept']
    records = Concept.search(domain)
    return records._latest_per_key().ids if records else []


def _count_mode(env, filter_domain):
    Concept = env['ai.okf.concept']
    domain, err = _combined_domain(env, filter_domain)
    if err:
        return None, err
    ids = _latest_ids(env, domain)
    return {
        'mode': 'count',
        'access': 'model',
        'count': len(ids),
    }, None


def _group_mode(env, filter_domain, groupby, aggregates):
    Concept = env['ai.okf.concept']
    groupby = groupby or []
    aggregates = aggregates or ['__count']
    groupby = [g for g in groupby if g in GROUPBY_FIELDS]
    if not groupby:
        return None, _err(
            "groupby is required for mode='group'", parameter='groupby',
            expected='one or more of: %s' % ', '.join(GROUPBY_FIELDS),
            actual=str(groupby)).to_dict()
    bad = [a for a in aggregates if a not in AGGREGATES]
    if bad:
        return None, _err(
            "unsupported aggregate", parameter='aggregates',
            expected='one of: %s' % ', '.join(AGGREGATES),
            actual=str(bad[0])).to_dict()

    domain, err = _combined_domain(env, filter_domain)
    if err:
        return None, err
    ids = _latest_ids(env, domain)
    if not ids:
        return {
            'mode': 'group', 'access': 'model', 'groups': [],
            'count': 0,
        }, None

    rows = Concept._read_group([('id', 'in', ids)], groupby, aggregates)
    groups = []
    for row in rows:
        if isinstance(row, dict):
            item = dict(row)
        else:
            item = dict(zip(groupby + aggregates, row))
        for g in groupby:
            val = item.get(g)
            if val is not None and hasattr(val, 'id'):
                item[g] = val.id if hasattr(val, '_name') else val
        groups.append(item)
    return {
        'mode': 'group', 'access': 'model', 'groups': groups,
        'count': sum(g.get('__count', 0) for g in groups),
    }, None


# ── Bakåtlänkar ───────────────────────────────────────────────────────

def _pointing_to_mode(env, model, res_id, limit):
    if not model or not str(model).strip():
        return None, _err(
            "mode='pointing_to' requires 'model'", parameter='model',
            expected="an Odoo model name, e.g. 'project.project'",
            actual='').to_dict()
    if not res_id:
        return None, _err(
            "mode='pointing_to' requires 'res_id'", parameter='res_id',
            expected='an integer record id', actual='').to_dict()
    if model not in env.registry:
        return None, _err(
            "Unknown model: %s" % model, parameter='model',
            expected='an installed Odoo model').to_dict()
    Concept = env['ai.okf.concept']
    capped = min(int(limit or 20), HARD_LIMIT)
    recs = Concept._okf_concepts_pointing_to(model, int(res_id),
                                             limit=capped, user=env.user)
    return {
        'mode': 'pointing_to', 'access': 'source',
        'model': model, 'res_id': int(res_id),
        'results': [{
            'id': r.id, 'concept_key': r.concept_key,
            'title': r.title, 'summary': (r.summary or '')[:500],
            'scope': r.scope, 'status': r.status,
        } for r in recs],
        'count': len(recs),
    }, None


# ── Ingången ──────────────────────────────────────────────────────────

def run(env, mode='search', filter=None, groupby=None, aggregates=None,
        fields=None, limit=100, offset=0, model=None, res_id=None):
    """Kör en strukturerad OKF-fråga genom ORM.

    Returnerar en JSON-sträng. `mode` styr vad som körs:
      search        filter + fields, källgrindat svar
      count         antal koncept (modell + ägare)
      group         aggregat per fält (modell + ägare)
      pointing_to   bakåtlänkar till ett visst event
    """
    try:
        if 'ai.okf.concept' not in env:
            return _json.dumps({
                'error': 'OKF not available — ai.okf.concept is not installed'})
        mode = (mode or 'search').strip().lower()
        if mode not in ('search', 'count', 'group', 'pointing_to'):
            return _err(
                "unknown mode", parameter='mode',
                expected="'search', 'count', 'group' or 'pointing_to'",
                actual=mode).to_json()

        if mode == 'search':
            payload, err = _search_mode(env, filter, fields, limit, offset)
        elif mode == 'count':
            payload, err = _count_mode(env, filter)
        elif mode == 'group':
            payload, err = _group_mode(env, filter, groupby, aggregates)
        else:
            payload, err = _pointing_to_mode(env, model, res_id, limit)

        if err:
            return _json.dumps(err, ensure_ascii=False, default=str)
        return _json.dumps(payload, ensure_ascii=False, default=str)
    except AccessError as e:
        # AccessError från ORM: låt den bära vidare — den ska synas som ett
        # nekande, inte som ett tomt svar.
        raise
    except Exception as e:  # noqa: BLE001
        _logger.warning('okf_query failed: %s', e, exc_info=True)
        try:
            from .tools import _internal_error
            return _internal_error('okf_query', e).to_json()
        except Exception:  # noqa: BLE001
            return _json.dumps({'error': 'okf_query failed: %s' % e})
