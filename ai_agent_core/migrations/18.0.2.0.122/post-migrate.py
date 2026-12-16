# -*- coding: utf-8 -*-
"""Post-migration 18.0.2.0.122: ai_graph_sync cadence hour -> 6 hours.

VARFÖR
------
`data/cron_graph_sync.xml` är `noupdate="1"` — Odoo läser XML:en EN gång,
när posten skapas. En ändring av `interval_number`/`interval_type` i XML:en
når därför aldrig en redan installerad `cron_task`-post (samma fälla som
`18.0.2.0.115` dokumenterade för `ai_graph_sync` och `18.0.2.0.121` för
`ai_model_drift_check`).

MÄTT 2026-12-16: `ai_graph_sync` tog 1 116 858 ms (18,6 min) och
överskred sin timeout (600 s). `cron.tick hour` svarade "another worker is
already running — skipping" 14 gånger av 16 — hela tim-kadensen (9 tasks)
stod still.

MIGRERINGEN
-----------
En `UPDATE` per `technical_name`, idempotent: en post som redan har en
annan kadens (t.ex. satt med flit) skrivs inte över. `cadence` nollas
eftersom cron.task använder ETT av cadence och intervall, aldrig båda.
"""

import logging

_logger = logging.getLogger(__name__)

#: Technical name, nytt intervall (6 timmar).
_GRAPH_SYNC_CADENCE = ('ai_graph_sync', 6, 'hours')


def migrate(cr, version):
    if not version:
        return

    technical_name, number, kind = _GRAPH_SYNC_CADENCE
    # Bara om posten har kvar den gamla kadensen (hour) — en post som
    # redan har ett intervall lämnas orörd.
    cr.execute("""
        UPDATE cron_task
           SET cadence = NULL,
               interval_number = %s,
               interval_type = %s
         WHERE technical_name = %s
           AND cadence = 'hour'
           AND (interval_type IS NULL OR interval_type = '')
    """, (number, kind, technical_name))
    if cr.rowcount:
        _logger.info(
            '18.0.2.0.122: %s -> interval %s %s (was cadence=hour)',
            technical_name, number, kind)
    else:
        _logger.info(
            '18.0.2.0.122: %s redan ändrad eller saknas — lämnad orörd',
            technical_name)
