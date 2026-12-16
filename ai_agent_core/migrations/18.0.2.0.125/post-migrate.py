# -*- coding: utf-8 -*-
"""18.0.2.0.125 — legacy-OKF-indexerarnas dubbletter arkiveras.

VARFÖR
------
De sex legacy-indexerarna i `data/cron_company_memory_indexers.xml` skrev
samma poster som `ai_okf_index_dirty` men med en ANNAN `concept_key`:

    ai_company_memory_partners    partner,<id>     vs  res.partner,<id>
    ai_company_memory_suppliers   partner,<id>     vs  res.partner,<id>
    ai_company_memory_knowledge   knowledge,<id>   vs  knowledge.article,<id>
    ai_company_memory_dms         dms,<id>         vs  dms.file,<id>
    ai_company_memory_website     website,<id>     vs  website.page,<id>
    ai_company_memory_strategy    strategy,<id>    (ingen kanonisk motsvarighet)

Resultatet var två koncept för samma källpost (mätt 2026-12-15 på
ledningssystem: 167 `partner,<id>`, 5 `website,<id>`). Cronerna är
avstängda i XML:en (design D1); den här migrationen städar de rader som
redan skrivits.

VAD MIGRERINGEN GÖR (design D3)
-------------------------------
För varje rad vars `concept_key` inte följer `'<modell>,<id>'`-formen:

1. Plockar ut `(modell, id)` ur nyckeln via prefixkartan nedan.
2. Letar efter den kanoniska raden (`concept_key = '<modell>,<id>'`) med
   SAMMA ägare (scope + owner_*-kolumner) — en kanonisk rad som tillhör en
   annan ägare är inte en motsvarighet.
3. Finns den: `archived = True` + en anteckning i `generated` som namnger
   att raden är en legacy-dubblett.
4. Finns den inte: raden lämnas orörd — den är då den enda kopian och ska
   granskas av en människa.

INGEN RADERING. Arkivering är reversibel (`archived = False`), och
historiken är beviset på vad som hände (ADD-only-principen).

RAPPORTEN: antalet arkiverade per nyckelrymd loggas. Migrationen är
idempotent — en rad som redan är arkiverad matchar inte predikatet.
"""

import json
import logging

_logger = logging.getLogger(__name__)

#: Prefixkarta: legacy-nyckelns prefix → den kanoniska modellens namn.
#: `strategy` och `mgmt_summary` har ingen kanonisk motsvarighet och står
#: därför inte här — deras rader lämnas orörda.
_LEGACY_PREFIX = {
    'partner': 'res.partner',
    'knowledge': 'knowledge.article',
    'dms': 'dms.file',
    'website': 'website.page',
}

#: Legacy-indexerarna som ska vara avstängda (design D1). XML:en är
#: `noupdate="1"` — en ändring av `active` når aldrig en redan skapad
#: cron_task-post, så migrationen sätter flaggan på de befintliga raderna.
#: `ai_company_memory_mgmt_summary` står INTE här (design D4).
_LEGACY_INDEXERS = (
    'ai_company_memory_partners',
    'ai_company_memory_suppliers',
    'ai_company_memory_knowledge',
    'ai_company_memory_dms',
    'ai_company_memory_website',
    'ai_company_memory_strategy',
)

#: `disabled_reason` är obligatorisk när active=False (cron_tick 18.0.2.6.0).
_LEGACY_DISABLED_REASON = (
    'Legacy indexer: writes concept_key with its own key namespace '
    '(partner,<id>, dms,<id>, website,<id> ...). Replaced by '
    'ai_okf_index_dirty with the canonical key <model>,<id> '
    '(legacy-okf-indexer-duplicates D1).')


def _deactivate_legacy_indexers(cr):
    """Sätt active=False på de sex legacy-indexerarna (noupdate-fällan).

    Bara rader som fortfarande är aktiva skrivs — en post som någon redan
    stängt av lämnas orörd. `disabled_reason` sätts samtidigt eftersom
    cron.task kräver den när active är False.
    """
    deactivated = 0
    for technical_name in _LEGACY_INDEXERS:
        cr.execute("""
            UPDATE cron_task
               SET active = FALSE,
                   disabled_reason = %s
             WHERE technical_name = %s
               AND active = TRUE
        """, (_LEGACY_DISABLED_REASON, technical_name))
        if cr.rowcount:
            deactivated += 1
    if deactivated:
        _logger.info(
            '18.0.2.0.125: deactivated %d legacy OKF indexer(s)',
            deactivated)
    else:
        _logger.info(
            '18.0.2.0.125: legacy OKF indexers already inactive or missing')
    return deactivated


def _canonical_key(concept_key):
    """Legacy-nyckel → kanonisk nyckel, eller None.

    `partner,1523` → `res.partner,1523`. En nyckel som redan har en
    modellpunkt (`res.partner,1523`) eller ett okänt prefix → None.
    """
    if not concept_key or ',' not in concept_key:
        return None
    prefix, rest = concept_key.split(',', 1)
    if prefix not in _LEGACY_PREFIX:
        return None
    # Bara `<id>` (eller `<id>,<suffix>`) — inte en nyckel som redan är
    # kanonisk (då innehåller prefixet en punkt och står inte i kartan).
    if not rest or not rest.split(',', 1)[0].isdigit():
        return None
    return '%s,%s' % (_LEGACY_PREFIX[prefix], rest)


def migrate(cr, version):
    if not version:
        return

    deactivated = _deactivate_legacy_indexers(cr)

    # Alla legacy-rader: nycklar vars prefix står i kartan och vars första
    # led efter kommat är ett heltal. `LIKE 'partner,%'` är för brett
    # (matchar `partner,abc`), så vi filtrerar i Python.
    cr.execute("""
        SELECT id, concept_key, scope,
               owner_company_id, owner_user_id, owner_coworker_id
          FROM ai_okf_concept
         WHERE archived = FALSE
           AND concept_key IN (
               SELECT concept_key FROM ai_okf_concept
                WHERE archived = FALSE
                  AND (concept_key LIKE 'partner,%%'
                       OR concept_key LIKE 'knowledge,%%'
                       OR concept_key LIKE 'dms,%%'
                       OR concept_key LIKE 'website,%%')
           )
         ORDER BY id
    """)
    rows = cr.fetchall()

    archived_by_prefix = {}
    skipped_no_canonical = {}

    for (row_id, concept_key, scope,
         owner_company_id, owner_user_id, owner_coworker_id) in rows:
        canonical = _canonical_key(concept_key)
        if not canonical:
            continue
        prefix = concept_key.split(',', 1)[0]

        # Kanonisk rad med SAMMA ägare (scope + owner_*-kolumner).
        cr.execute("""
            SELECT id
              FROM ai_okf_concept
             WHERE concept_key = %s
               AND scope = %s
               AND owner_company_id IS NOT DISTINCT FROM %s
               AND owner_user_id IS NOT DISTINCT FROM %s
               AND owner_coworker_id IS NOT DISTINCT FROM %s
             LIMIT 1
        """, (canonical, scope, owner_company_id, owner_user_id,
              owner_coworker_id))
        hit = cr.fetchone()
        if not hit:
            skipped_no_canonical[prefix] = (
                skipped_no_canonical.get(prefix, 0) + 1)
            continue

        cr.execute("""
            UPDATE ai_okf_concept
               SET archived = TRUE,
                   generated = COALESCE(generated, '{}'::jsonb)
                               || %s::jsonb
             WHERE id = %s
               AND archived = FALSE
        """, (json.dumps({
            'archived_by': 'legacy-okf-indexer-duplicates',
            'duplicate_of': canonical,
        }), row_id))
        if cr.rowcount:
            archived_by_prefix[prefix] = (
                archived_by_prefix.get(prefix, 0) + 1)

    if archived_by_prefix:
        _logger.info(
            '18.0.2.0.125: archived %d legacy OKF duplicates: %s',
            sum(archived_by_prefix.values()),
            ', '.join('%s=%d' % (k, v)
                      for k, v in sorted(archived_by_prefix.items())))
    else:
        _logger.info(
            '18.0.2.0.125: no legacy OKF duplicates with a canonical '
            'counterpart — nothing archived')
    if skipped_no_canonical:
        _logger.info(
            '18.0.2.0.125: left untouched (no canonical counterpart): %s',
            ', '.join('%s=%d' % (k, v)
                      for k, v in sorted(skipped_no_canonical.items())))

    return {
        'archived': archived_by_prefix,
        'no_canonical': skipped_no_canonical,
        'deactivated': deactivated,
    }
