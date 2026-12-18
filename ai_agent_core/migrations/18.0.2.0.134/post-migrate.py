"""Post-migration for 18.0.2.0.134 — OKF-cronen blir uppsamlingsskydd.

`ai_okf_index_dirty` (cron.task 137) gick var 5:e minut och letade
`okf_dirty = True`. Med NOTIFY-triggern (okf-notify-trigger) väcker en
dirty-post indexeraren direkt — cronen blir uppsamlingsskyddet som fångar
allt NOTIFY tappat (lyssnaren nere, omstart, notis före triggern).

`data/cron_okf_index_dirty.xml` har `noupdate="1"`, så XML-ändringen
(5 → 60 min) slår inte igenom på en befintlig installation — därför den
här migrationen.
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return
    cr.execute(
        """
        UPDATE cron_task
           SET interval_number = 60,
               interval_type = 'minutes'
         WHERE technical_name = 'ai_okf_index_dirty'
           AND interval_number = 5
        """)
    _logger.info(
        'OKF cron: ai_okf_index_dirty 5 -> 60 min (uppsamlingsskydd)')
