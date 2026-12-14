# -*- coding: utf-8 -*-
"""18.0.2.0.115 — cron_graph_sync: noupdate-fällan (graph-sync-cost 6.1).

`data/cron_graph_sync.xml` säger `cadence=hour` och `timeout_seconds=600`,
men posten skapades med `interval_number=5, interval_type=minutes` och
`timeout_seconds=120` — Odoo:s defaultvärden.

VARFÖR: filen är `noupdate="1"` (som alla cron.task-definitioner). Då
läser ORM:en XML:en EN gång, när posten skapas. En senare ändring av
värdet i XML:en når aldrig den befintliga posten — den blir stående på
det värde som råkade gälla vid skapandet.

FYND 2026-12-15 på luke18:
    cron_task 39: cadence='' interval=5 min timeout=120
    XML:          cadence=hour            timeout=600 (sedan 2026-11-16)
Körningarna pågick var 5:e minut — men varje körning tar 8–12 minuter, så
min-tickens 5-minutersfönster var ständigt upptaget.

På ledningssystem var posten redan korrekt (cadence='hour', timeout=600):
där skapades den EFTER att XML:en ändrades. Buggens symptom är alltså
databeroende — exakt den typen av fälla som `noupdate` skapar.

MIGRERINGEN: sätt värdena på de poster som fortfarande har de gamla
defaultvärdena. Skriv INTE över en post som någon redan ställt in med
flit (t.ex. en annan cadence) — bara de som har kvar exakt de värden
som betyder "aldrig uppdaterad".
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return

    # Posten: technical_name står i cron_task, inte i ir_model_data.
    cr.execute("""
        SELECT id, cadence, interval_number, interval_type, timeout_seconds
          FROM cron_task
         WHERE technical_name = 'ai_graph_sync'
    """)
    row = cr.fetchone()
    if not row:
        _logger.info(
            '18.0.2.0.115: ai_graph_sync saknas — inget att migrera')
        return

    task_id, cadence, interval_number, interval_type, timeout = row
    # Bara om posten har kvar de värden som betyder "skapad med defaultarna
    # och aldrig uppdaterad". Allt annat är en medveten inställning.
    if cadence == 'hour' and timeout == 900:
        _logger.info(
            '18.0.2.0.115: ai_graph_sync redan korrekt (hour, 900 s)')
        return

    # Cadence och timeout hör ihop: en task med cadence='hour' ska inte
    # köras var 5:e minut. Vi sätter båda.
    cr.execute("""
        UPDATE cron_task
           SET cadence = 'hour',
               interval_number = 0,
               interval_type = NULL,
               timeout_seconds = 900
         WHERE id = %s
           AND (cadence IS NULL OR cadence = '')
           AND interval_number = 5
           AND interval_type = 'minutes'
    """, (task_id,))
    updated = cr.rowcount
    if updated:
        _logger.info(
            '18.0.2.0.115: ai_graph_sync -> cadence=hour, timeout=900 '
            '(was interval 5 min, timeout 120)')
    else:
        _logger.info(
            '18.0.2.0.115: ai_graph_sync har en annan konfiguration '
            '(cadence=%r interval=%r %r timeout=%r) — lämnad orörd',
            cadence, interval_number, interval_type, timeout)
