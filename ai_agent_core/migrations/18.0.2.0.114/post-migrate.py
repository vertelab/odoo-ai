# -*- coding: utf-8 -*-
"""Post-migration 18.0.2.0.111: skill_id → skill_ids (session-line-dimensions).

EN SKILL ÄR INTE ETT VAL
------------------------
`ai.coworker.session.line.skill_id` var ett Many2one med help-texten
"where that is known" — och det var aldrig känt. Nu blir det `skill_ids`
(Many2many), eftersom injektionen kan lägga in flera skills i samma tur
(`_pi_skills_to_load()` rankar upp till 3). Ett Many2one tvingar fram ett
"första" som inte är sant.

MIGRERINGEN
-----------
1. Flytta befintliga `skill_id`-värden till M2M-tabellen.
2. Verifiera att antalet stämmer (annars avbryt — en tyst halv migrering
   är värre än ingen).
3. Droppa kolumnen.

VARFÖR SQL OCH INTE ORM
-----------------------
`ai_coworker_session_line` har hundratusentals rader i drift. Att iterera
dem i Python har dödat processen förut (se 18.0.2.0.91). Här är det en
`INSERT ... SELECT` och en `ALTER TABLE` — inget att iterera.

⚠ `--init` HOPPAR ÖVER MIGRATIONER
----------------------------------
En färsk databas har ingen `skill_id`-kolumn att flytta; `IF EXISTS`-grindarna
gör filen idempotent och ofarlig där.
"""

import logging

from odoo import api, SUPERUSER_ID

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    if not version:
        # Färsk installation: kolumnen finns inte, inget att flytta.
        return

    # 1. Finns kolumnen kvar? (Idempotent — en omkörning gör inget.)
    cr.execute("""
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'ai_coworker_session_line'
          AND column_name = 'skill_id'
    """)
    if not cr.fetchone():
        _logger.info(
            'session-line-dimensions: skill_id already dropped, nothing to do')
        return

    # 2. M2M-tabellen skapas av ORM:en vid modelluppdateringen. Om den inte
    #    finns ännu (migreringen körs före fältets auto_init) hoppar vi över
    #    flytten — kolumnen droppas då inte heller, och nästa uppgradering
    #    tar den. Att droppa utan att flytta vore dataförlust.
    cr.execute("""
        SELECT 1 FROM information_schema.tables
        WHERE table_name = 'ai_session_line_skill_rel'
    """)
    if not cr.fetchone():
        _logger.warning(
            'session-line-dimensions: ai_session_line_skill_rel does not '
            'exist yet — keeping skill_id until the next upgrade')
        return

    # 3. Antal före — sanningen att jämföra mot.
    cr.execute("""
        SELECT count(*) FROM ai_coworker_session_line
        WHERE skill_id IS NOT NULL
    """)
    before = cr.fetchone()[0]

    # 4. Flytta. ON CONFLICT gör omkörning ofarlig.
    cr.execute("""
        INSERT INTO ai_session_line_skill_rel (line_id, skill_id)
        SELECT id, skill_id FROM ai_coworker_session_line
        WHERE skill_id IS NOT NULL
        ON CONFLICT DO NOTHING
    """)

    # 5. Verifiera att varje rad med skill_id har en M2M-rad.
    cr.execute("""
        SELECT count(*) FROM ai_coworker_session_line l
        WHERE l.skill_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM ai_session_line_skill_rel r
              WHERE r.line_id = l.id AND r.skill_id = l.skill_id)
    """)
    missing = cr.fetchone()[0]
    if missing:
        # Avbryt INNAN kolumnen droppas: en tyst halv migrering är värre
        # än ingen migrering.
        raise Exception(
            'session-line-dimensions: %d of %d lines were not migrated to '
            'skill_ids — aborting before dropping skill_id'
            % (missing, before))

    _logger.info(
        'session-line-dimensions: migrated %d skill_id values to '
        'ai_session_line_skill_rel', before)

    # 6. Droppa kolumnen. Indexet följer med.
    cr.execute(
        'ALTER TABLE ai_coworker_session_line DROP COLUMN IF EXISTS skill_id')
    _logger.info('session-line-dimensions: dropped ai_coworker_session_line.skill_id')

    # 7. Kolumndroppet byggde om tabellen och tog den unika constrainten
    #    med sig. Återskapa den — annars kan två rader få samma sekvens.
    _restore_sequence_constraint(cr)


def _restore_sequence_constraint(cr):
    """Återskapa UNIQUE(session_id, sequence) efter kolumndroppet.

    FYND 2026-12-11: `ALTER TABLE ... DROP COLUMN skill_id` fick
    `ai_coworker_session_line` att byggas om, och den unika constrainten
    `session_sequence_uniq` försvann tyst med den. Utan den kan två rader
    få samma sekvens — och då går historiken inte att sortera
    deterministiskt (`_build_history_from_lines` kan para fel
    assistant-rad med fel verktygsspår).

    Migration 18.0.1.334 städade dubbletter FÖRE constrainten lades på.
    Den har redan kört, så här städas de igen — annars faller ALTER TABLE
    och hela uppgraderingen rullas tillbaka.

    Dedup-regeln: behåll den rad med LÄGST id (den skrevs först; senare
    rader med samma sekvens är kollisioner från den olåsta
    `_next_session_sequence`). Rader som dedupas bort tas bort — de är
    dubbletter, inte historik.
    """
    cr.execute("""
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ai_coworker_session_line_session_sequence_uniq'
    """)
    if cr.fetchone():
        return  # redan på plats

    # Städa dubbletter först — constrainten kan inte läggas på smutsig data.
    cr.execute("""
        DELETE FROM ai_coworker_session_line a
        USING ai_coworker_session_line b
        WHERE a.session_id = b.session_id
          AND a.sequence = b.sequence
          AND a.id > b.id
    """)
    removed = cr.rowcount
    if removed:
        _logger.warning(
            'session-line-dimensions: removed %d duplicate (session, '
            'sequence) rows before restoring the unique constraint', removed)

    cr.execute("""
        ALTER TABLE ai_coworker_session_line
        ADD CONSTRAINT ai_coworker_session_line_session_sequence_uniq
        UNIQUE (session_id, sequence)
    """)
    _logger.info(
        'session-line-dimensions: restored UNIQUE(session_id, sequence)')
