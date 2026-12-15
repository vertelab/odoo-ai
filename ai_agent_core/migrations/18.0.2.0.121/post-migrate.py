# -*- coding: utf-8 -*-
"""Post-migration 18.0.2.0.121: pensionera två döda cron-uppgifter.

VARFÖR
------
`data/okf_migrate_legacy.xml` och `data/cron_memory_reembed.xml` är
`noupdate="1"` — Odoo läser XML:en en gång, när posten skapas. En ändring av
`active` i XML:en når därför aldrig en redan installerad `cron_task`-post
(samma fälla som `18.0.2.0.115` dokumenterade för `ai_graph_sync`).

De två posterna sätts `active = False`:

- `ai_okf_migrate_legacy_once` — en engångsmigrering som redan gjorts. Den
  scannar varje dygn hela `ai.company.memory` + `ai.personal.memory` +
  `ai.memory` och hittar noll nya poster (10–13 s per dygn).
- `ai_memory_reembed` — `result_count = 0` i fem körningar i rad
  (2026-12-11→15). `ai.memory` är pensionerad och den nya modellens saknade
  vektorer fylls av `ai_okf_backfill_embeddings`.

Posterna behålls i registret (för manuell körning från dashboarden) — bara
`active` sätts.

KADENSEN FÖR `ai_model_drift_check` (1 d → 7 d) MÅSTE OCKSÅ MIGRERAS:
`data/cron_model_drift.xml` är `noupdate="1"` på samma sätt, så
`interval_number = 7` i XML:en når aldrig en befintlig post. Mätt
2026-12-15 på luke18_test: posten stod kvar på `interval_number = 1`
efter uppgraderingen.

MIGRERINGEN
-----------
En `UPDATE` per `technical_name`, idempotent: en post som redan är inaktiv
matchar inte predikatet. Ingen `unlink`, ingen historik raderas.
"""

import logging

_logger = logging.getLogger(__name__)

#: Technical names som ska vara inaktiva (cron-retire-dead-jobs).
_RETIRED = (
    'ai_okf_migrate_legacy_once',
    'ai_memory_reembed',
)

#: Kadensen som ska sättas på ai_model_drift_check (samma som ai_bifrost_sync).
_DRIFT_CADENCE = ('ai_model_drift_check', 7, 'days')


def migrate(cr, version):
    if not version:
        return

    for technical_name in _RETIRED:
        cr.execute("""
            UPDATE cron_task
               SET active = FALSE
             WHERE technical_name = %s
               AND active = TRUE
        """, (technical_name,))
        updated = cr.rowcount
        if updated:
            _logger.info(
                '18.0.2.0.121: %s -> active=False (cron-retire-dead-jobs)',
                technical_name)
        else:
            _logger.info(
                '18.0.2.0.121: %s redan inaktiv eller saknas — lämnad orörd',
                technical_name)

    # Kadensen: bara om posten har kvar det gamla värdet (1 dag) — en post
    # som någon ställt in med flit lämnas orörd.
    technical_name, number, kind = _DRIFT_CADENCE
    cr.execute("""
        UPDATE cron_task
           SET interval_number = %s,
               interval_type = %s
         WHERE technical_name = %s
           AND interval_number = 1
           AND interval_type = 'days'
    """, (number, kind, technical_name))
    if cr.rowcount:
        _logger.info(
            '18.0.2.0.121: %s -> interval %s %s (was 1 days)',
            technical_name, number, kind)
    else:
        _logger.info(
            '18.0.2.0.121: %s redan ändrad eller saknas — lämnad orörd',
            technical_name)
