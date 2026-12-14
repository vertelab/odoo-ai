# -*- coding: utf-8 -*-
"""Post-migration 18.0.2.0.116: städa superseded-pending (okf-embedding-backfill-batch D4).

VARFÖR
------
`ai_okf_concept.status` är ett Selection (draft/stable/deprecated). Värdet
`superseded` sattes före 2026-10-26, då konceptet var en versionslogg. Sedan
beslutet "en rad per nyckel" skrivs inga nya superseded-rader.

En rad som är `superseded` och samtidigt `pending` (eller `failed`) kan
aldrig bli aktuell igen — men den låg kvar i efterfyllnadens urval och, med
sitt lägre id, främst i kön: 850 rader blockerade de 12 397 aktuella.

MIGRERINGEN
-----------
Sätter `embedding_state='skipped'` på rader som är `superseded` och saknar
vektor. Ingen `status`-skrivning (värdet ligger utanför Selection), ingen
arkivering (raderna är historik som fortfarande ska kunna läsas).

Idempotent: en UPDATE med predikat som inte matchar en rad som redan fått
`skipped`.
"""

import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        return

    cr.execute("""
        UPDATE ai_okf_concept
           SET embedding_state = 'skipped'
         WHERE status = 'superseded'
           AND embedding_state IN ('pending', 'failed')
    """)
    _logger.info(
        '18.0.2.0.116: %s superseded-koncept utan vektor markerade skipped',
        cr.rowcount)
