# -*- coding: utf-8 -*-
"""18.0.2.0.120 — ai_okf_index_dirty: timeout_seconds 120 -> 300.

`data/cron_okf_index_dirty.xml` är `noupdate="1"` (som alla cron.task-
definitioner). Odoo läser XML:en EN gång, när posten skapas — en senare
ändring av `timeout_seconds` i XML:en når aldrig den befintliga posten.
Samma fälla som `18.0.2.0.115` dokumenterade för `ai_graph_sync`.

MÄTT 2026-12-15 på ledningssystem: `ai_okf_index_dirty` kör 123–286 s per
varv, och `OKF_CRON_TIME_BUDGET` är 240 s (4 min < 5 min intervall).
Standardgränsen 120 s gjorde att VARJE varv loggade

    cron.task ai_okf_index_dirty exceeded the time limit: 173600 ms > 120 s

Gränsen mäter bara — `timeout_seconds` är en soft limit i cron_tick och
avbryter inte körningen. 300 s = budgeten + marginal: en körning inom
budgeten ska inte larma.

MIGRERINGEN sätter 300 BARA på poster som fortfarande har 120 (defaultvärdet
= "aldrig uppdaterad"). En post som någon ställt in med flit lämnas orörd.
"""

import logging

_logger = logging.getLogger(__name__)

_TARGETS = (
    'ai_okf_index_dirty',
    'ai_okf_catchup',
)


def migrate(cr, version):
    if not version:
        return

    for technical_name in _TARGETS:
        cr.execute("""
            SELECT id, timeout_seconds
              FROM cron_task
             WHERE technical_name = %s
        """, (technical_name,))
        row = cr.fetchone()
        if not row:
            _logger.info(
                '18.0.2.0.120: %s saknas — inget att migrera', technical_name)
            continue
        task_id, timeout = row
        if timeout == 300:
            _logger.info(
                '18.0.2.0.120: %s redan korrekt (timeout 300 s)',
                technical_name)
            continue
        if timeout != 120:
            _logger.info(
                '18.0.2.0.120: %s har timeout %r (inte default 120) — '
                'lämnad orörd', technical_name, timeout)
            continue
        cr.execute("""
            UPDATE cron_task
               SET timeout_seconds = 300
             WHERE id = %s
               AND timeout_seconds = 120
        """, (task_id,))
        if cr.rowcount:
            _logger.info(
                '18.0.2.0.120: %s -> timeout_seconds 300 (was 120)',
                technical_name)
