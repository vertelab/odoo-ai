# -*- coding: utf-8 -*-
"""ai.okf.concept — OKF-konceptlagret (Open Knowledge Format).

Tunn concept-modell: metadata + summary + source_ref — aldrig innehållskopior.
Per-rad attribution möjliggör exakt injektion per användares rättigheter.
Trigger-modell: dirty-flag → cron → dashboard, alla via _okf_upsert().
"""

import json
import logging
from datetime import datetime, timedelta

from psycopg2 import errors as pg_errors

from odoo import models, fields, api, _
from odoo.tools import sql
from odoo.exceptions import AccessError, MissingError, ValidationError, UserError

from ..fields.pg_vector import PgVector

_logger = logging.getLogger(__name__)

# PostgreSQL-vektorlängd (standardiserad — beslut: text-embedding-3-small @ 1024d)
EMBEDDING_DIM = 1024

# Tak för antalet texter i ett embedding-batch-anrop. Samma värde som
# `ai.okf.mixin.OKF_EMBED_BATCH_MAX` — konceptet ärver inte mixinen, så
# konstanten måste finnas även här. Bifrost tog 256 i ett anrop i mätningen
# 2026-10-08, men gränsen är inte dokumenterad → 64 är väl bevisat.
OKF_EMBED_BATCH_MAX = 64


class AIOkfConcept(models.Model):
    _name = 'ai.okf.concept'
    _description = 'OKF Concept'
    _order = 'scope, concept_key'
    _rec_name = 'title'
    # Retention-varningen (D3) är en `mail.activity` på konceptet — den
    # hamnar i ägarens aktivitetslista i stället för i en egen inkorg som
    # ingen öppnar. Mixinen ger `activity_schedule()`; utan den kastade
    # `_schedule_retention_warning()` AttributeError, som fångades och
    # gjorde varningen till en tyst loggrad: fristen verkställdes, men
    # ingen fick veta i förväg.
    _inherit = ['mail.thread', 'mail.activity.mixin']

    def _auto_init(self):
        """Skapa OKF SQL-hjälpfunktioner idempotent vid varje modulinladdning.

        Migration 1.12 skapar dem också, men checkmodule kör --init och
        migrations körs inte — därför behövs CREATE OR REPLACE här (test
        test_okf_can_read_sql). SECURITY DEFINER + bara anrop via
        autentiserade Odoo-metoder.
        """
        res = super()._auto_init()
        self._create_okf_sql_functions()
        # Vyn refererar `ai_artifact_type` (LEFT JOIN) — en tabell som tillhör
        # en ANNAN modell, registrerad före/efter denna beroende på
        # importordningen i `models/__init__.py`. På en FÄRSK installation
        # finns tabellen därför inte än när `_auto_init` körs för konceptet
        # (mätt 2026-12-29, checkmodule --init):
        #
        #   create or replace view okf_documents ... LEFT JOIN ai_artifact_type
        #   UndefinedTable: relation "ai_artifact_type" does not exist
        #
        # -> hela modulinladdningen föll (CRITICAL, registry kunde inte laddas).
        # Ett uppgraderingsuppdrag (tabellen finns redan) såg aldrig felet,
        # och en ren utvecklingsdag kunde därför gå sönder först vid nästa
        # nyinstallation. Vänta tills hela registret är initierat: `post_init`
        # körs i slutet av `registry.init_models` när ALLA tabeller finns.
        if sql.table_exists(self.env.cr, 'ai_artifact_type'):
            self._create_okf_documents_view()
        else:
            self.env.registry.post_init(
                lambda env=self.env: env['ai.okf.concept']
                ._create_okf_documents_view())
        return res

    @api.model
    def _create_okf_sql_functions(self):
        """Idempotent: CREATE OR REPLACE ai_okf_can_read + ai_okf_is_follower."""
        cr = self.env.cr
        cr.execute("""
            CREATE OR REPLACE FUNCTION ai_okf_can_read(p_user_id integer, p_model text)
            RETURNS boolean
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public
            AS $$
            DECLARE
                v_model_id integer;
                v_count integer;
            BEGIN
                SELECT id INTO v_model_id FROM ir_model WHERE model = p_model;
                IF v_model_id IS NULL THEN
                    RETURN FALSE;
                END IF;
                SELECT COUNT(*) INTO v_count
                FROM ir_model_access a
                WHERE a.model_id = v_model_id
                  AND a.perm_read = TRUE
                  AND (a.group_id IS NULL OR EXISTS (
                      SELECT 1 FROM res_groups_users_rel g
                      WHERE g.gid = a.group_id AND g.uid = p_user_id
                  ));
                RETURN v_count > 0;
            END;
            $$;
        """)
        cr.execute("""
            CREATE OR REPLACE FUNCTION ai_okf_is_follower(p_user_id integer, p_model text, p_res_id integer)
            RETURNS boolean
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public
            AS $$
            DECLARE
                v_partner_id integer;
                v_count integer;
            BEGIN
                SELECT partner_id INTO v_partner_id FROM res_users WHERE id = p_user_id;
                IF v_partner_id IS NULL THEN
                    RETURN FALSE;
                END IF;
                SELECT COUNT(*) INTO v_count
                FROM mail_followers f
                WHERE f.res_model = p_model
                  AND f.res_id = p_res_id
                  AND f.partner_id = v_partner_id;
                RETURN v_count > 0;
            END;
            $$;
        """)

    @api.model
    def _create_okf_documents_view(self):
        """Idempotent: CREATE OR REPLACE VIEW okf_documents.

        Vyn är en projektion av `ai_okf_concept` — inget samlas in, inget
        kopieras. Den formaterar om fälten som redan finns till ett dokument:

          doc_path      'docs/' || concept_key || '.md' — stabil adress,
                        härledd ur concept_key (kanoniskt <modell>,<id>),
                        samma ref som okf_links bär.
          okf_markdown  YAML-frontmatter (type, title, status, source, tags,
                        links) + summary + source_text.
          needs_review  write_date > reviewed_at — en jämförelse i läsningen,
                        inte en flagga som skrivs.

        En VIEW, inte en MATERIALIZED VIEW: en enskild rad via doc_path är
        snabb (index på concept_key), och listning går via `_okf_search` —
        inte via vyn. En materialiserad kopia vore en andra sanning som kan
        glida isär.
        """
        cr = self.env.cr
        cr.execute("""
            CREATE OR REPLACE VIEW okf_documents AS
            SELECT
                c.id AS concept_id,
                c.concept_key,
                'docs/' || c.concept_key || '.md' AS doc_path,
                c.title,
                c.status,
                c.scope,
                c.source_ref,
                c.write_date,
                c.reviewed_at,
                (c.reviewed_at IS NULL
                 OR c.write_date > c.reviewed_at) AS needs_review,
                '---' || E'\n'
                || 'type: ' || COALESCE(NULLIF(at.name, ''), 'concept')
                    || E'\n'
                || 'title: ' || COALESCE(NULLIF(c.title, ''), c.concept_key)
                    || E'\n'
                || 'status: ' || COALESCE(c.status, '') || E'\n'
                || 'source: ' || COALESCE(c.source_ref, '') || E'\n'
                || 'tags:' || COALESCE(
                    (SELECT E'\n' || string_agg('  - ' || t.name, E'\n'
                                                ORDER BY t.name)
                       FROM ai_okf_concept_tag_rel r
                       JOIN ai_okf_tag t ON t.id = r.tag_id
                      WHERE r.concept_id = c.id), '')
                    || E'\n'
                || 'links:' || COALESCE(
                    (SELECT E'\n' || string_agg(
                                '  - docs/' || (l->>'ref') || '.md',
                                E'\n' ORDER BY l->>'ref')
                       FROM jsonb_array_elements(
                                CASE
                                  WHEN jsonb_typeof(c.okf_links) = 'array'
                                  THEN c.okf_links
                                  ELSE '[]'::jsonb
                                END) AS l
                      WHERE l->>'ref' IS NOT NULL
                        AND l->>'ref' <> ''), '')
                    || E'\n'
                || '---' || E'\n\n'
                || COALESCE(c.summary, '')
                || CASE WHEN COALESCE(c.source_text, '') <> ''
                        THEN E'\n\n' || c.source_text
                        ELSE '' END AS okf_markdown
            FROM ai_okf_concept c
            LEFT JOIN ai_artifact_type at ON at.id = c.artifact_type_id
            WHERE COALESCE(c.archived, FALSE) = FALSE
        """)

    # ── Tre ägar-scopes (exakt en ska vara satt) ──
    owner_company_id = fields.Many2one('res.company', string='Company')
    owner_user_id = fields.Many2one('res.users', string='User')
    owner_coworker_id = fields.Many2one('ai.coworker', string='Coworker')

    # ── Avgränsare för coworker-scopet ──
    # Ett coworker-koncept ägs av coworkern men LÄRDES ur EN
    # användares session. Utan denna avgränsare delas coworker-
    # minnet av alla som pratar med coworkern (läckage).
    # Tomt = coworker-globalt (t.ex. kaizen-skrivet) och injiceras
    # för alla användare.
    source_user_id = fields.Many2one(
        'res.users', string='Source User', index=True,
        help='The user whose session the concept was learned from. Scopes the coworker scope per user. Empty = coworker-global.')

    scope = fields.Selection([
        ('company', 'Company'),
        ('personal', 'Personal'),
        ('coworker', 'Coworker'),
    ], string='Scope', required=True,
        help='Derived from the owner field. Unique per (scope, concept_key).')

    # ── Artefakttyp + kind ──
    artifact_type_id = fields.Many2one(
        'ai.artifact.type', string='Artifact Type', required=True,
        help='Carries kind (memory|knowledge), which steers the behaviour.')

    # -- Identitet: ETT koncept per (scope, agare, concept_key) --
    #
    # Ingen versionshantering (beslut 2026-10-26). Modellen ar en SPEGEL av
    # kallan, inte en logg over indexeringar.
    #
    # VARFOR: `okf_contract.stale_policy = "source"` sager att konceptet ska
    # folja kallposten. En `superseded`-kedja ar oforenlig med det -- och i
    # drift blev den en logg over cron-korningar, inte over andringar:
    #
    #   dms,1     49 versioner, en per dygn, identiskt innehall
    #   website,4 49 versioner, samma
    #
    # Historiken finns redan i kallan (document.page.history, mail.message pa
    # project.task, dms-filversioner). Att duplicera den har gav en andra
    # sanning som gled isar -- och 1 591 rader som konkurrerade i sokindexet.
    concept_key = fields.Char(
        string='Concept Key', required=True,
        help='Identifierar konceptet, t.ex. res.partner,42. Unik inom scope '
             'och agare.')

    # ── Innehåll ──
    title = fields.Char(string='Title')
    summary = fields.Text(
        string='Summary',
        help='Markdown summary — the thin concept (no copy of the content).')
    attribution = fields.Json(
        string='Attribution',
        help='Per-line source attribution: [{"line": 1, "source_ref": "res.partner,42"}, ...]')
    okf_tags = fields.Many2many(
        'ai.okf.tag', 'ai_okf_concept_tag_rel', 'concept_id', 'tag_id',
        string='Tags',
        help='The OKF frontmatter tags — labels, not links. A tag has no content to index and therefore gets no mixin of its own.')
    source_text = fields.Text(
        'Source Text',
        help='The source text the summary was derived from (okf-mixin D5). Stored as it is — the concept mirrors the source.')
    # ── Länkar (okf-temporal-recall D9) ──
    #
    # KONCEPTET BÄR SINA EGNA LÄNKAR. De bodde tidigare bara på källposten
    # (`ai.okf.mixin.okf_links`), vilket gjorde bakåtuppslaget omöjligt:
    # "vilka koncept pekar på project.project,7" gick inte att ställa,
    # eftersom konceptet inte hade något att fråga på. Att gå via
    # källposterna hade krävt en fråga per modell och tappat kopplingen
    # till konceptet (som är det som bär access-prövningen).
    #
    # Formen är typad: [{'ref': 'project.task,42', 'kind': 'project_task',
    # 'date': '2026-11-12T00:00:00', 'basis': 'explicit'}]. En gammal naken
    # sträng ('project.project,7') läses som kind=reference,
    # basis=explicit — ingen datamigrering krävs (D9).
    okf_links = fields.Json(
        string='OKF Links', default=list,
        help='Typed references to other records: ref, kind, date, basis. '
             'basis distinguishes an established link (explicit) from a '
             'suggestion made only because the target lies close in time '
             '(temporal). Broken links are allowed — the target may not '
             'have a concept yet.')
    source_ref = fields.Char(
        string='Source Ref',
        help='Primary source reference, t.ex. res.partner,42')
    sources = fields.Json(
        string='Sources',
        help='OKF frontmatter: [{"resource": "res.partner,42", "last_modified": "...", "usage_count": 3}, ...]')

    # ── Metadata (OKF) ──
    generated = fields.Json(
        string='Generated',
        help='{"by": "cron_sync_graph|process|ai", "at": "..."}')
    verified = fields.Json(
        string='Verified',
        help='{"by": "process|human:<user>", "at": "..."} (derived, not manual)')
    status = fields.Selection([
        ('draft', 'Draft'),
        ('stable', 'Stable'),
        ('deprecated', 'Deprecated'),
    ], string='Status', default='stable',
        help='Livscykel for konceptet. Ingen superseded: ett koncept per '
             'concept_key, alltid den aktuella speglingen av kallan.')

    # ── Källdatum (okf-temporal-recall D1) ──
    #
    # TVÅ OLIKA AXLAR, samma distinktion som stale_after/retention_end:
    #
    #   create_date/write_date  NÄR KONCEPTET SKREVS   (indexeringstid)
    #   source_date             NÄR POSTEN I KÄLLAN AVSES (frågetid)
    #
    # Ett mail som skrevs 2024 och indexerades i dag är inte "nytt". Utan
    # source_date kunde sökningen bara filtrera på write_date, och
    # `time_window` gjorde därför exakt det felet.
    #
    # Fältet fylls av bryggan via `_okf_source_date()`. Saknas det lämnas
    # det TOMT — konceptet deltar då i sökningen precis som förut, utan
    # tidsvikt. Ett tomt källdatum får aldrig utesluta en rad.
    source_date = fields.Datetime(
        string='Source Date', index=True,
        help='The time the source record is about (a mail receipt, a meeting start) — not when the concept was indexed. Empty = unknown; the concept then ranks without a temporal weight.')
    temporal_role = fields.Selection([
        ('received', 'Received'),
        ('event_start', 'Event Start'),
        ('event_stop', 'Event Stop'),
        ('modified', 'Modified'),
    ], string='Temporal Role',
        help='What the source date means. received = when it arrived, event_start/event_stop = when it begins/ends, modified = when it changed. Empty = no role.')

    # ── Livscykel ──
    stale_after = fields.Datetime(
        string='Stale After',
        help='Absolute freshness deadline (OKF, not TTL). Kontrollerar '
             'injektion, inte existens.')
    retention_purpose = fields.Selection([
        ('accounting', 'Accounting'),
        ('tax', 'Tax'),
        ('crm_lead', 'CRM Lead'),
        ('employment', 'Employment'),
        ('marketing', 'Marketing'),
        ('none', 'None'),
    ], string='Retention Purpose', default='none')
    # ── Retention (memory-retention-enforcement) ──
    #
    # TVÅ OLIKA AXLAR (design D1). Att slå ihop dem hade gjort en
    # gallringsfrist till en kvalitetsfråga — och då hade ingen gallrat:
    #
    #   stale_after    "använd inte den här datan"  (INJEKTION)
    #   retention_end  "behåll inte den här datan"  (EXISTENS)
    #
    # Ett koncept kan vara färskt men utgånget (en CRM-lead som är aktuell
    # men ska gallras efter 180 dagar enligt policy). `retention_end`
    # beräknas därför ur `create_date` + typens `retention_days`, oberoende
    # av `stale_after`.
    retention_end = fields.Datetime(
        string='Retention End', index=True,
        help='The last date the concept may be kept, computed from the artifact type retention_days and the concept create_date. Empty = no deadline. Enforced by _cron_enforce_retention(), which archives (never deletes) expired concepts.')
    retention_warned_at = fields.Datetime(
        string='Retention Warned At', readonly=True,
        help='When the owner was warned that the deadline approaches. Makes the warning one-shot — otherwise it becomes a daily activity nobody reads.')
    archived = fields.Boolean(
        string='Archived', default=False,
        help='Global soft delete — removed from ALL search and injection. Set by the retention cron once the deadline has passed; the row remains so the purge can be traced and undone.')
    reviewed_at = fields.Datetime(
        string='Reviewed At',
        help='When someone actually reviewed the document. `needs_review` in '
             'the okf_documents view is the comparison write_date > '
             'reviewed_at — not a flag that is written on every change.')

    # `archived` är INTE modellens active-fält: Odoo 18 tillåter bara
    # `active`/`x_active` som `_active_name` (assert i models._setup_base).
    # Arkiverade koncept exkluderas därför explicit i de domäner som
    # betyder "synlig" — `_fresh_domain()` för injektion, `_okf_search()`
    # för sökning. `search([('id','=',...)]` ser dem fortfarande, vilket är
    # avsiktligt: en arkiverad rad ska gå att granska och ångra.

    # ── Workspace inbox / PARA (D2) ──
    # ADD-only-konceptet skrivs aldrig — inbox-placering sker via
    # workspace.para.ref som pekar PÅ detta koncept (referens, ej kopia).
    para_ref_ids = fields.One2many(
        'workspace.para.ref', 'concept_id', string='PARA References',
        help='Workspace PARA-refs that point at this concept.')
    in_inbox = fields.Boolean(
        string='In Inbox', compute='_compute_in_inbox', search='_search_in_inbox',
        help='True when the concept is owned by a user, not archived, and has '
             'no PARA reference yet (i.e. it is unorganized capture material).')
    is_my_memory = fields.Boolean(
        string='Mina minnen', compute='_compute_is_my_memory',
        search='_search_is_my_memory',
        help="Concepts belonging to the logged-in user: personal (owner_user_id) or coworker concepts learned from their session (source_user_id). Coworker-global concepts are not included.")

    # ── Vektorer (pushdown, beslut 11) ──
    embedding = PgVector(
        string='Embedding', dimension=EMBEDDING_DIM,
        help='pgvector(%d) embedding (text-embedding-3-small @ 1024d). The column is vector(%d) type — set by hooks.py and migration 18.0.1.202 (migration 1.11 failed silently: the column was a dimensionless `vector`, which blocked the ivfflat index).'
             % (EMBEDDING_DIM, EMBEDDING_DIM))
    # search_vector — GENERATED COLUMN, skapad av SQL (hooks.py:
    # okf_ensure_search_infrastructure, körs i post_init_hook + migration
    # 18.0.1.202). Är avsiktligt INTE ett ORM-fält: en genererad kolumn
    # ska inte kunna glömmas bort av skrivsidan.
    #   to_tsvector('swedish', coalesce(summary,'') || ' ' || coalesce(title,''))
    # Verifierat i drift 2026-09-13: 110/110 koncept har en icke-tom vektor,
    # svensk stemming fungerar ('kund'/'kunder'/'kunden' → samma 44 träffar).
    entities = fields.Json(
        string='Entities',
        help='Extracted entities for entity linking.')

    # ── Trigger-modell ──
    dirty = fields.Boolean(
        string='Dirty', default=False,
        help='Set by write() hooks on the source models; cron picks it up and clears it after _okf_upsert().')

    embedding_state = fields.Selection(
        selection=[('pending', 'Pending'),
                   ('ready', 'Ready'),
                   ('failed', 'Failed'),
                   ('skipped', 'Skipped')],
        string='Embedding State', default='pending', index=True,
        help='How creating the concept vector went. pending = no provider/key at the time; cron fills in. failed = the provider answered but the vector was wrong (wrong dimension) — needs action. skipped = no text to vectorise. Needed so backfill knows what is missing — without the marker an empty column looks the same whatever the reason.')

    # Hybrid-sökningens vikt (okf-recall-path 2.4): hur mycket vektorsignalen
    # väger mot BM25-textsignalen. Konfigurerbar i stället för hårdkodad —
    # annars kan en installation utan embeddings (Bifrost) inte sänka den
    # till 0 utan att röra koden. `_okf_search` läser denna när anroparen
    # inte skickar en explicit `semantic_weight`.
    hybrid_semantic_weight = fields.Float(
        'Semantisk vikt (hybrid)', default=0.7,
        help='Weight for the vector signal in hybrid search (0-1). 0.7 = semantics dominate; 0 = pure BM25 (for installations without embeddings).')

    _sql_constraints = [
        # ETT koncept per (scope, AGARE, concept_key).
        #
        # AGAREN INGAR (okf-owner-and-access-scoping D6): tva agare kan ha
        # samma `concept_key` -- t.ex. samma kalenderhandelse for tva
        # deltagare. Utan agarkolumnerna avvisar villkoret den andra raden,
        # och hela "en post -> N agare"-formagan faller.
        #
        # Ingen `version` i villkoret (beslut 2026-10-26): modellen ar en
        # spegel av kallan, inte en versionslogg. Migration 18.0.1.338
        # kollapsar befintliga versioner till en rad per nyckel.
        ('concept_key_scope_uniq',
         'UNIQUE(scope, owner_company_id, owner_user_id, '
         'owner_coworker_id, concept_key)',
         'Concept key must be unique within scope and owner.'),
    ]

    @api.constrains('owner_company_id', 'owner_user_id', 'owner_coworker_id')
    def _check_exactly_one_owner(self):
        """Exakt en av de tre ägarfälten ska vara satt."""
        for rec in self:
            owners = sum(1 for f in ('owner_company_id', 'owner_user_id',
                                     'owner_coworker_id') if rec[f])
            if owners != 1:
                raise ValidationError(
                    _('Exactly one owner scope must be set (company, user or '
                      'coworker). Got %d.') % owners)

    @api.constrains('scope', 'owner_company_id', 'owner_user_id',
                    'owner_coworker_id')
    def _check_scope_matches_owner(self):
        """Scope måste matcha ägarfältet."""
        for rec in self:
            expected = None
            if rec.owner_company_id:
                expected = 'company'
            elif rec.owner_user_id:
                expected = 'personal'
            elif rec.owner_coworker_id:
                expected = 'coworker'
            if expected and rec.scope != expected:
                raise ValidationError(
                    _('Scope %s does not match owner field (expected %s).')
                    % (rec.scope, expected))

    def write(self, vals):
        """Konceptet ar en SPEGEL av kallan -- innehall far skrivas over.

        (Beslut 2026-10-26. Ersatter ADD-only-regeln fran beslut 10.)

        VARFOR ADD-ONLY FALLER: `okf_contract.stale_policy = "source"`
        sager att konceptet ska folja kallposten. Med ADD-only kunde det
        aldrig folja -- varje andring blev en ny rad, och den gamla la
        kvar som `superseded` i sokindexet. I drift blev kedjan en logg
        over cron-korningar (dms,1: 49 rader, en per dygn, identiskt
        innehall), inte over andringar.

        Historiken finns redan i kallan: document.page.history,
        mail.message pa project.task, dms-filversioner. Att duplicera den
        har gav en andra sanning som gled isar.

        Skrivbart: summary, source_text, title, source_ref, okf_tags,
        attribution, sources, embedding, embedding_state, stale_after,
        status, dirty, verified, archived.

        Inte skrivbart: concept_key, scope, owner_*, artifact_type_id.
        Identiteten ar inte innehall -- att byta den vore att gora om
        raden till ett annat koncept.
        """
        immutable = {'concept_key', 'scope', 'owner_company_id',
                     'owner_user_id', 'owner_coworker_id',
                     'artifact_type_id'}
        forbidden = set(vals) & immutable
        # Undantaget för `_recompute_retention()` (typbyte) — se dess
        # docstring. Nyckeln sätts bara där, aldrig av en anropare utifrån.
        if forbidden and not self.env.context.get('_okf_allow_identity_write'):
            raise ValidationError(
                _('ai.okf.concept identity fields are immutable. '
                  'Cannot write fields: %s') % ', '.join(sorted(forbidden)))
        return super().write(vals)

    @api.model_create_multi
    def create(self, vals_list):
        """Beräkna retention_end när konceptet skapas (1.3).

        Fristen räknas ur `create_date` — när uppgiften togs emot — inte ur
        källans `last_modified` (design D1). `create_date` sätts av Odoo i
        samma INSERT, så värdet finns inte i `vals`. Vi beräknar därför
        fristen EFTER create och skriver den med `sudo()`: fältet är
        maskinellt (härlett ur typen), inte användarens uppgift att sätta,
        och en användare utan skrivrätt på konceptet ska ändå få en frist.
        """
        records = super().create(vals_list)
        for rec in records:
            if rec.retention_end:
                continue
            end = rec._retention_end_for_type(rec.artifact_type_id)
            if end:
                rec.sudo().write({'retention_end': end})
        return records

    # ════════════════════════════════════════════
    # Retention — beräkning, varning, verkställighet
    # ════════════════════════════════════════════

    #: Hur långt före `retention_end` ägaren varnas. En gallring som sker
    #: obemärkt är en dataförlust ur användarens perspektiv; varningen gör
    #: den till ett beslut (design D3).
    RETENTION_WARN_DAYS = 30

    def _retention_end_for_type(self, artifact_type):
        """`create_date` + typens `retention_days`, eller False (1.2).

        Ingen frist när typen saknas, `retention_purpose='none'` eller
        `retention_days=0`. `create_date` sätts alltid av Odoo; saknas den
        ändå blir svaret False (fail-open på data — att hitta på ett datum
        vore värre än att sakna en frist).
        """
        self.ensure_one()
        if not artifact_type:
            return False
        purpose, days = artifact_type._get_retention()
        if purpose == 'none' or days <= 0:
            return False
        if not self.create_date:
            _logger.warning(
                'OKF: concept %s has no create_date — no retention_end computed despite retention_days=%s', self.id, days)
            return False
        return self.create_date + timedelta(days=days)

    @api.model
    def _cron_backfill_retention(self):
        """Engångs (idempotent): sätt retention_end på befintliga koncept (3.1).

        Arkiverar INTE koncept som redan passerat fristen (3.2) — de fångas
        av varnings-cronen först, så att en backfill på en produktions-
        databas inte gallrar i smyg vid uppgraderingen.
        """
        candidates = self.with_context(active_test=False).search([
            ('retention_end', '=', False),
            ('archived', '=', False),
        ])
        updated = 0
        for rec in candidates:
            end = rec._retention_end_for_type(rec.artifact_type_id)
            if not end:
                continue
            rec.sudo().write({'retention_end': end})
            updated += 1
        # Formaterad sträng, inte parametrar: loggraden är cronens enda
        # kvitto på att den gjorde något, och den ska gå att läsa i en
        # testlogg (assertLogs ser den oformaterade mallen annars).
        _logger.info(
            'OKF retention-backfill: %d av %d koncept utan frist fick en '
            '(ingen arkiverades)' % (updated, len(candidates)))
        return updated

    @api.model
    def _cron_warn_retention(self):
        """Varna ägaren 30 dagar före utgång (4.1–4.4).

        En `mail.activity` per koncept, en gång: `retention_warned_at`
        stämplas när aktiviteten skapats. Utan den stämpeln hade cronen
        skapat en ny aktivitet varje dygn i trettio dagar.
        """
        now = fields.Datetime.now()
        deadline = now + timedelta(days=self.RETENTION_WARN_DAYS)
        concepts = self.search([
            ('archived', '=', False),
            ('retention_end', '!=', False),
            ('retention_end', '<=', deadline),
            ('retention_warned_at', '=', False),
        ])
        warned = 0
        for rec in concepts:
            user = rec._retention_recipient()
            if not user:
                _logger.warning(
                    'OKF retention: concept %s (%s) expires %s but no recipient could be resolved — no warning sent',
                    rec.id, rec.concept_key, rec.retention_end)
                continue
            rec._schedule_retention_warning(user)
            rec.sudo().write({'retention_warned_at': now})
            warned += 1
        _logger.info(
            'OKF retention: %d varningar skapade (%d koncept inom %d dagar)'
            % (warned, len(concepts), self.RETENTION_WARN_DAYS))
        return warned

    def _retention_recipient(self):
        """Vem ska varnas? (4.3)

        `owner_user_id` om satt, annars coworkerns ägare (`chat_user_id` —
        den som får coworkerns automatiska körningar skrivna till sitt
        minne), annars systemadministratören. Ordningen är densamma som
        ägarskapet: den som äger konceptet ska få frågan om det ska gallras.
        """
        self.ensure_one()
        if self.owner_user_id:
            return self.owner_user_id
        if self.owner_coworker_id and self.owner_coworker_id.chat_user_id:
            return self.owner_coworker_id.chat_user_id
        admin = self.env.ref('base.user_admin', raise_if_not_found=False)
        if admin:
            return admin
        _logger.warning(
            'OKF retention: no recipient for concept %s (no owner, no coworker owner, no base.user_admin)', self.id)
        return self.env['res.users']

    def _schedule_retention_warning(self, user):
        """Skapa aktiviteten som namnger konceptet och utgångsdatumet."""
        self.ensure_one()
        end = fields.Datetime.to_datetime(self.retention_end)
        end_text = end.strftime('%Y-%m-%d') if end else '?'
        title = self.title or self.concept_key or ''
        try:
            return self.sudo().activity_schedule(
                'mail.mail_activity_data_todo',
                summary=_('Retention: %(title)s expires %(date)s',
                          title=title[:60], date=end_text),
                note=_(
                    'The concept will be archived on %(date)s according to '
                    'its artifact type\'s retention policy. Move it, change '
                    'the type, or let it expire.',
                    date=end_text),
                user_id=user.id,
            )
        except Exception as e:  # noqa: BLE001 — en varning får ej stoppa cronen
            _logger.warning(
                'OKF retention: could not create an activity for concept %s: %s',
                self.id, e)
            return None

    @api.model
    def _cron_enforce_retention(self):
        """Arkivera koncept vars frist passerat (5.1–5.3), och mät (6.1).

        Arkivering, inte radering (design D2): `archived` är redan den
        globala soft-deleten som exkluderar ur sökning och injektion. En
        felkonfigurerad `retention_days` (1 i stället för 365) töms då inte
        — den kan ångras.

        Cronen mäter sig själv (design D4): antal arkiverade och antal
        FÖRFALLNA MEN EJ ARKIVERADE skrivs till ir.config_parameter. En cron
        som slutar köra är annars tyst; med ett räknat eftersläp blir '
        tystnaden synlig för kaizen.
        """
        now = fields.Datetime.now()
        overdue_domain = [
            ('archived', '=', False),
            ('retention_end', '!=', False),
            ('retention_end', '<=', now),
        ]
        overdue = self.search(overdue_domain)
        archived = 0
        for rec in overdue:
            rec.sudo().write({'archived': True})
            archived += 1
        remaining = self.search_count(overdue_domain)
        # Historiken är det kaizen jämför mot (6.2): `overdue` ensamt säger
        # ingenting om riktningen. Bunden till de senaste körningarna —
        # parametern ska inte växa för evigt.
        history = self._read_retention_history()
        history.append({'at': now.isoformat(), 'archived': archived,
                        'overdue': remaining})
        metrics = {'archived': archived, 'overdue': remaining,
                   'history': history[-self.RETENTION_HISTORY_LIMIT:]}
        self.env['ir.config_parameter'].sudo().set_param(
            'ai_agent_core.retention_metrics',
            json.dumps(metrics, ensure_ascii=False))
        _logger.info(
            'OKF retention: %d concepts archived, %d expired left',
            archived, remaining)
        return metrics

    #: Antal körningar som sparas i mätvärdet. Två behövs för riktningen;
    #: tio räcker för att se en trend utan att parametern växer.
    RETENTION_HISTORY_LIMIT = 10

    @api.model
    def _read_retention_history(self):
        """Tidigare mätpunkter ur `ai_agent_core.retention_metrics`.

        En trasig eller saknad parameter ger en tom historik — cronen ska
        mäta, inte krascha på sitt eget mätvärde.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.retention_metrics')
        if not raw:
            return []
        try:
            history = json.loads(raw).get('history') or []
        except (TypeError, ValueError, AttributeError):
            return []
        return [h for h in history if isinstance(h, dict)]

    def _recompute_retention(self, artifact_type):
        """Räkna om fristen när artefakttypen ändras (7.1–7.3).

        `artifact_type_id` är låst i `write()` — identiteten är inte
        innehåll. Ett typbyte måste därför gå en uttrycklig väg, och det är
        den här: byt typ OCH räkna om fristen i samma andetag, så de två
        aldrig kan glida isär.

        Låset kringgås med kontextnyckeln `_okf_allow_identity_write` —
        samma mönster som Odoo använder för `active_test`. En spärr som
        bara kan kringgås genom att skriva förbi `write()` (rå SQL) är
        ingen spärr; en namngiven nyckel som bara den här metoden sätter
        är ett spårbart undantag.

        Fristen räknas om ur `create_date` med den nya typens
        `retention_days` (design D5). Ligger det nya värdet FÖRE det gamla
        — eller tas fristen bort — loggas ändringen med båda värdena: att
        byta typ är ett medvetet beslut, men att det tyst gallrar
        datalagret är det inte.

        Returns:
            bool: True om `retention_end` ändrades.
        """
        self.ensure_one()
        if not artifact_type:
            raise ValidationError(
                _('Cannot recompute retention without an artifact type.'))
        old_end = self.retention_end
        new_end = self._retention_end_for_type(artifact_type)
        self.sudo().with_context(_okf_allow_identity_write=True).write({
            'artifact_type_id': artifact_type.id,
            'retention_end': new_end,
        })
        if new_end == old_end:
            return False
        if not new_end or (old_end and new_end < old_end):
            _logger.info(
                'OKF retention: koncept %s (%s) bytte typ till %s — '
                'retention_end %s → %s'
                % (self.id, self.concept_key, artifact_type.name,
                   old_end or '(ingen)', new_end or '(ingen)'))
        return True


    # ════════════════════════════════════════════
    # _okf_upsert() — konventionen (task 2.4/5.4)
    # ════════════════════════════════════════════
    # ════════════════════════════════════════════
    # Personliga minneskällor (agent-memory-governance 5.x)
    # HR-befattning + personliga mål → OKF personal-koncept
    # ════════════════════════════════════════════

    @api.model
    def _index_user_role(self, user_id):
        """HR-indexerare: hr.employee.job_id → OKF personal (roll)."""
        user = self.env['res.users'].browse(user_id)
        if not user.exists():
            return 0
        try:
            emp = self.env['hr.employee'].search([
                ('work_email', '=', user.login),
            ], limit=1)
            if not emp and user.partner_id:
                emp = self.env['hr.employee'].search([
                    ('work_contact_id', '=', user.partner_id.id)], limit=1)
            if not emp or not emp.job_id:
                return 0
            dept = emp.department_id.name or ''
            summary = f"{user.name} is {emp.job_id.name}"
            if dept:
                summary += f" in the department {dept}"
            self._okf_upsert(
                'roll',
                concept_key=f'user.{user.id}.role',
                summary=summary,
                title=f'Roll: {emp.job_id.name}',
                source_ref=f'hr.employee,{emp.id}',
                # Schemat kräver source_ref + int line (se
                # _validate_attribution). Nyckeln 'source' utan 'line' gav
                # "Invalid attribution: each attribution item needs an int
                # line" — felet svaldes och roll-koncept skapades aldrig.
                attribution=[{
                    'source_ref': f'hr.employee,{emp.id}',
                    'line': 1,
                    'role': 'hr',
                }],
                owner_user_id=user.id,
                generated_by='hr_indexer',
            )
            return 1
        except Exception as e:
            _logger.warning('HR indexer failed for %s: %s', user_id, e)
            return 0

    @api.model
    def _index_user_goals(self, user_id):
        """Mål-indexerare: ai.personal.goal → OKF personal (mål).

        ⚠️ FYND 2026-11-05 (companion-memory-completeness 4.6): sökningen
        filtrerade på `('active', '=', True)`, men `ai.personal.goal` har
        INGET `active`-fält — den har `status` (proposed/accepted/active/
        completed/cancelled) och `archived`. Sökningen kastade därför
        `ValueError: Invalid field 'active'`, felet svaldes av
        `_index_all_personal_sources`, och resultatet blev F1:s mätning
        "goal_indexer = 0": L2-blocket för mål var alltid tomt.

        Urvalet är nu de mål som ska synas i minnet: aktiva eller accepterade,
        och inte arkiverade. `completed`/`cancelled` utesluts — de markeras
        dessutom `deprecated` i OKF av `action_complete`/`action_cancel`.
        """
        user = self.env['res.users'].browse(user_id)
        if not user.exists():
            return 0
        goals = self.env['ai.personal.goal'].search([
            ('user_id', '=', user.id),
            ('status', 'in', ['active', 'accepted']),
            ('archived', '=', False),
        ])
        count = 0
        for goal in goals:
            summary = f"Goal: {goal.name}"
            if goal.description:
                summary += f" — {goal.description[:200]}"
            try:
                self._okf_upsert(
                    'goal',
                    concept_key=f'user.{user.id}.goal.{goal.id}',
                    summary=summary,
                    title=goal.name[:80],
                    source_ref=f'ai.personal.goal,{goal.id}',
                    # Samma schema som hr_indexer: source_ref + int line.
                    attribution=[{
                        'source_ref': f'ai.personal.goal,{goal.id}',
                        'line': 1,
                        'role': 'goal',
                    }],
                    owner_user_id=user.id,
                    generated_by='goal_indexer',
                )
                count += 1
            except Exception as e:
                _logger.warning('Goal indexer failed for goal %s: %s',
                                goal.id, e)
        return count

    @api.model
    def _index_all_personal_sources(self):
        """Cron: indexera roll + mål för alla aktiva användare.

        14.3/14.4 (okf-recall-path): fel PROPAGERAR i stället för att sväljas.
        Den tysta `except: pass` gjorde att en användare vars indexering
        kraschade såg ut som en användare utan roll/mål — samma tysta noll som
        `okf-recall-path` jagat på fem andra ställen. Nu loggas felet med
        användar-id och räknas, så en trasig källa syns.
        """
        users = self.env['res.users'].search(
            [('active', '=', True), ('share', '=', False)])
        roles = goals = errors = 0
        for u in users:
            try:
                roles += self._index_user_role(u.id)
            except Exception as e:
                errors += 1
                _logger.warning(
                    'Personal indexing: role for user %s failed: %s',
                    u.id, e, exc_info=True)
            try:
                goals += self._index_user_goals(u.id)
            except Exception as e:
                errors += 1
                _logger.warning(
                    'Personal indexing: goal for user %s failed: %s',
                    u.id, e, exc_info=True)
        _logger.info(
            'Personal memory sources: %d roles, %d goals, %d errors',
            roles, goals, errors)
        return {'roles': roles, 'goals': goals, 'errors': errors}

    def _produce_embedding(self, summary, title=None, explicit=None):
        """Producera (eller validera) embedding för ett koncept (fas 3.1/3.2).

        Returnerar `(vector, state)` där state är:
          'ready'   — vektorn är giltig och kan användas
          'pending' — ingen vektor kunde skapas (ingen provider/nyckel/nät)
          'failed'  — provider svarade men vektorn var felaktig
          'skipped' — ingen text att vektorisera

        Anropas av `_okf_upsert` när `embedding` utelämnas. Skrivsidan ska
        inte behöva komma ihåg vektorn — den ska bara uppstå.
        """
        if explicit is not None:
            # Explicit vektor: validera ändå (fel dimension = tyst korrupt rad).
            # Modellnamnet används bara i loggning — längden kontrolleras mot
            # `dim`. Vi läser providerns fält i stället för den hårdkodade
            # konstanten, så loggen namnger den modell som faktiskt används.
            Prov = self.env['ai.provider']
            ok = Prov._validate_embedding(
                explicit,
                model=Prov._embedding_provider()._effective_embedding_model()
                if Prov._embedding_provider() else Prov.DEFAULT_EMBEDDING_MODEL,
                dim=EMBEDDING_DIM)
            return (explicit, 'ready') if ok else (None, 'failed')

        text = ' '.join(filter(None, [title, summary])).strip()
        if not text:
            return (None, 'skipped')

        provider = self.env['ai.provider']._embedding_provider()
        if not provider:
            _logger.warning(
                'OKF: no provider that can embed — the concept is saved without a vector (embedding_state=pending, cron fills in later)')
            return (None, 'pending')

        model = provider._effective_embedding_model()
        # Konceptet är ett DOKUMENT som senare ska hittas av en fråga —
        # alltså 'search_document'. Att utelämna input_type får gatewayen
        # att hänga i 45 s och ge tyst None (mätt 2026-09-14).
        #
        # `model` skickas INTE: `_get_embedding` använder då hela kedjan
        # (`_embedding_model_chain()`), inte bara den första modellen.
        # Att skicka den första modellen explicit kortade kedjan till en
        # (embedding-fallback-chain).
        vector = provider._get_embedding(
            input=text, input_type='search_document')
        if not vector:
            _logger.warning(
                'OKF: embedding failed for concept %r (provider=%s, model=%s)',
                self.env.context.get('okf_key', '?'), provider.name, model)
            return (None, 'pending')

        if not provider._validate_embedding(vector, model=model,
                                            dim=EMBEDDING_DIM):
            return (None, 'failed')
        return (vector, 'ready')

    # ── Personligt minne: skrivgräns (D2, companion-memory-completeness) ──
    #
    # Hermes avvisar en skrivning över taket och kräver konsolidering i
    # samma tur. odoo-ai hade bara en LÄS-trunkering (max_chars=2000 i
    # _okf_build_system_prompt_block) — OKF växte fritt och det som föll
    # utanför budgeten försvann tyst. Dessa metoder flyttar gränsen till
    # skrivvägen.

    # Standardtak för en användares personliga minne. 4 000 tecken var för
    # lågt: den som använt systemet i ett år låg på 2,2 miljoner, och varje
    # skrivning vägrades — inklusive digest-arkivering och OKF-cronen, som
    # bara loggade en varning och gick vidare. Taket ska fånga en verklig
    # överfull situation, inte normal drift. ADD-only + arkivering gäller
    # fortfarande; det är bara nivån som är rimlig.
    DEFAULT_CHAR_BUDGET = 2500000

    @api.model
    def _personal_memory_budget(self):
        """Teckenbudget för en användares personliga minne (konfigurerbar)."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'odoomind.personal_memory.char_budget',
            str(self.DEFAULT_CHAR_BUDGET))
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return self.DEFAULT_CHAR_BUDGET

    @api.model
    def _personal_memory_warn_pct(self):
        """Andel av budgeten där en konsolideringsvarning registreras."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'odoomind.personal_memory.warn_pct', '80')
        try:
            return min(100, max(0, int(raw)))
        except (TypeError, ValueError):
            return 80

    @api.model
    def _personal_memory_domain(self, uid):
        """Domänen för det som ÄR ett personligt minne.

        `scope` (ägare) och `kind` (artefakt) är två oberoende axlar.
        `_okf_upsert()` härleder `scope` ur ägaren, så en personligt ägd
        PDF blir `scope='personal'` utan att för den skull vara ett minne.
        Budgeten ska mäta minnen, inte allt en person äger — därför
        filtrerar domänen även på `artifact_type_id.kind`.

        EN definition, fyra konsumenter: bruk, arkiveringskandidater,
        budgetprövning och kunskapstaket. Går de isär mäter de olika saker.
        """
        uid = uid.id if hasattr(uid, 'id') else uid
        return [
            ('scope', '=', 'personal'),
            ('owner_user_id', '=', uid),
            ('archived', '=', False),
            ('artifact_type_id.kind', '=', 'memory'),
        ]

    @api.model
    def _personal_memory_usage(self, user):
        """Summerade tecken för en användares aktiva personal-koncept.

        Räknar `summary` (det som faktiskt injiceras), inte `source_text`.
        Ett koncept per nyckel (beslut 2026-10-26) — ingen version att
        filtrera bort.

        Mäts på `kind='memory'` (se `_personal_memory_domain`). Dokument,
        kalender, mail och anteckningar som råkar ägas av användaren är
        kunskap, inte minne, och belastar kunskapstaket i stället.
        """
        rows = self.search(self._personal_memory_domain(user))
        return sum(len(r.summary or '') for r in rows)

    @api.model
    def _personal_memory_archive_candidates(self, user, limit=5):
        """Koncept som är lämpligast att arkivera när taket nås.

        OKF-konceptet saknar `access_count`/`last_accessed` (de finns bara
        på legacy `ai.personal.memory`). Kandidaterna härleds därför ur
        ålder: äldst `create_date` först, med `okf_indexed_at` som
        tie-breaker. Det är en ärlig approximation — den säger "äldst",
        inte "minst använd", och felet namnger dem som just kandidater.
        """
        uid = user.id if hasattr(user, 'id') else user
        return self.search(
            self._personal_memory_domain(uid),
            order='create_date asc, id asc', limit=limit)

    @api.model
    def _check_personal_memory_budget(self, user, incoming_chars=0):
        """Pröva skrivgränsen innan en personal-skrivning (D2).

        - Under varningszonen: tyst.
        - I varningszonen: skrivningen går igenom, men en notis registreras.
        - Vid/över taket: `UserError` som namnger budget, bruk och
          arkiveringskandidater. Ingen rad skapas.

        `incoming_chars` är den nya radens `summary`-längd. Anropas av
        `_okf_upsert` för `scope='personal'`.
        """
        budget = self._personal_memory_budget()
        if budget <= 0:
            return  # 0 = ingen gräns (avstängd)
        usage = self._personal_memory_usage(user)
        projected = usage + max(0, int(incoming_chars))
        warn_at = budget * self._personal_memory_warn_pct() // 100
        if projected > budget:
            candidates = self._personal_memory_archive_candidates(user)
            names = '\n'.join(
                '  - %s (%s, %d tecken)' % (
                    (c.title or c.concept_key or '')[:60],
                    str(c.create_date or '')[:10],
                    len(c.summary or ''))
                for c in candidates) or '  (inga kandidater hittades)'
            raise UserError(_(
                'The personal memory is full.\n\nBudget: %(budget)d characters · in use: %(usage)d · the write would add %(add)d.\n\nConsolidate by archiving or merging — memory is ADD-only, nothing is overwritten.\n\nCandidates to archive (oldest first):\n%(names)s'
            ) % {
                'budget': budget,
                'usage': usage,
                'add': max(0, int(incoming_chars)),
                'names': names,
            })
        if projected >= warn_at:
            self._record_personal_budget_warning(user, budget, projected)

    @api.model
    def _personal_knowledge_budget(self):
        """Teckentak för en användares personliga KUNSKAP (konfigurerbart).

        Default `0` = inget tak. En oinstallerad eller oconfigurerad
        installation beter sig då exakt som före denna ändring — taket är
        en synlighetsåtgärd, inte en spärr som slår till av misstag.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'odoomind.personal_knowledge.char_budget', '0')
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 0

    @api.model
    def _personal_knowledge_usage(self, user):
        """Summerade tecken för en användares aktiva personal-KUNSKAP.

        Samma domän som minnet men med `kind='knowledge'` — dokument,
        kalender, mail, anteckningar. Detta är volymen som tidigare
        felaktigt belastade minnesbudgeten (93 % av det som mättes).
        """
        uid = user.id if hasattr(user, 'id') else user
        domain = [
            ('scope', '=', 'personal'),
            ('owner_user_id', '=', uid),
            ('archived', '=', False),
            ('artifact_type_id.kind', '=', 'knowledge'),
        ]
        rows = self.search(domain)
        return sum(len(r.summary or '') for r in rows)

    @api.model
    def _check_personal_knowledge_budget(self, user):
        """Rapportera kunskapsvolymen — varnar, spärrar aldrig.

        Fältet heter `char_budget` men får ALDRIG kasta `UserError`: det
        mäter något annat än minnet (dokument man äger), och att vägra
        lagra ett dokument för att en räknare är hög vore fel avvägning.
        Synlighet, inte spärr.
        """
        budget = self._personal_knowledge_budget()
        if budget <= 0:
            return  # 0 = inget tak
        usage = self._personal_knowledge_usage(user)
        if usage <= budget:
            return
        uid = user.id if hasattr(user, 'id') else user
        _logger.warning(
            'OKF: personal knowledge for user %s is %d characters, over the cap %d (%d %%). Knowledge is not blocked — archive it or move it to company scope if the volume must come down.',
            uid, usage, budget, usage * 100 // budget)

    def _record_personal_budget_warning(self, user, budget, projected):
        """Registrera en konsolideringsvarning (varningszonen)."""
        try:
            if 'workspace.activity.suggestion' not in self.env:
                return
            pct = (projected * 100 // budget) if budget else 0
            self.env['workspace.activity.suggestion']._create_suggestion(
                summary='Personligt minne %d %% fullt — konsolidera' % pct,
                detail=('The personal memory is %d of %d characters (%d %%). Archive or merge concepts to make room.'
                        % (projected, budget, pct)),
                suggestion_type='mail.activity', source='coworker',
                user=user,
            )
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln

    def _okf_upsert(self, artifact_type, concept_key, summary, title=None,
                    attribution=None, source_ref=None, sources=None,
                    owner_company_id=None, owner_user_id=None,
                    owner_coworker_id=None, generated_by='process',
                    status='stable', stale_after=None, entities=None,
                    embedding=None, search_vector=None, source_text=None,
                    force_new_version=False, okf_tags=None,
                    source_user_id=None, source_date=None,
                    temporal_role=None, okf_links=None, **kwargs):
        """Skapa eller UPPDATERA konceptet for (scope, agare, concept_key).

        ETT koncept per nyckel (beslut 2026-10-26). Modellen ar en spegel av
        kallan, inte en versionslogg.

        VARFOR: `okf_contract.stale_policy = "source"` sager att konceptet ska
        folja kallposten. Med ADD-only kunde det aldrig folja -- varje andring
        blev en ny rad, den gamla blev `superseded`, och bada lag kvar i
        sokindexet. I drift blev kedjan en logg over cron-korningar:

            dms,1     49 rader, en per dygn, identiskt innehall
            website,4 49 rader, samma
            crm.lead  732 nycklar med tva rader var

        Historiken finns redan i kallan (document.page.history, mail.message pa
        project.task, dms-filversioner). Att duplicera den har gav en andra
        sanning som gled isar.

        `force_new_version` behalls som parameter for bakåtkompatibilitet men
        har ingen verkan -- det finns ingen version att tvinga fram.
        """
        ArtifactType = self.env['ai.artifact.type']
        if isinstance(artifact_type, str):
            atype = ArtifactType.search([('name', '=', artifact_type)],
                                        limit=1)
            if not atype:
                raise ValidationError(
                    _('Unknown artifact type %r') % artifact_type)
        elif isinstance(artifact_type, models.BaseModel):
            atype = artifact_type
        else:
            atype = ArtifactType.browse(artifact_type)

        # Scope harleds fran agare (beslut 15)
        if owner_company_id:
            scope = 'company'
        elif owner_user_id:
            scope = 'personal'
        elif owner_coworker_id:
            scope = 'coworker'
        else:
            raise ValidationError(
                _('_okf_upsert() requires exactly one owner.'))

        # Befintligt koncept inom (scope, AGARE, concept_key).
        #
        # D7 (okf-owner-and-access-scoping): agarfiltret ar OBLIGATORISKT.
        # Utan det hittar A:s indexering B:s rad under samma nyckel och skriver
        # in i fel anvandares minne.
        owner_domain = self._owner_domain({
            'owner_company_id': owner_company_id,
            'owner_user_id': owner_user_id,
            'owner_coworker_id': owner_coworker_id,
        })
        existing = self.search([
            ('scope', '=', scope),
            ('concept_key', 'in', self._okf_lookup_keys(concept_key)),
        ] + owner_domain, limit=1)

        vec, vec_state = self._produce_embedding(
            summary, title=title, explicit=embedding)

        common = {
            'title': title,
            'summary': summary,
            'source_text': source_text,
            'okf_tags': okf_tags or [],
            'attribution': attribution or [],
            'source_ref': source_ref,
            'source_date': source_date,
            'temporal_role': temporal_role,
            'okf_links': okf_links or [],
            'sources': sources or [],
            'generated': {'by': generated_by,
                          'at': fields.Datetime.now().isoformat()},
            'verified': {'by': 'process',
                         'at': fields.Datetime.now().isoformat()},
            'status': status,
            'stale_after': stale_after,
            'entities': entities or [],
            'embedding': vec,
            'embedding_state': vec_state,
            'source_user_id': source_user_id,
        }

        if existing:
            # -- Spegla kallan: skriv over innehallsfalten --
            if scope == 'personal':
                delta = len(summary or '') - len(existing.summary or '')
                if delta > 0:
                    self._check_personal_memory_budget(
                        owner_user_id, incoming_chars=delta)
            existing.write(common)
            _logger.debug(
                'OKF: %s|%s speglad (inga versioner -- en rad per nyckel)',
                scope, concept_key)
            return existing

        # -- Nytt koncept --
        if scope == 'personal':
            self._check_personal_memory_budget(
                owner_user_id, incoming_chars=len(summary or ''))
            self._check_personal_knowledge_budget(owner_user_id)

        vals = dict(common)
        vals.update({
            'artifact_type_id': atype.id,
            'scope': scope,
            'concept_key': concept_key,
            'owner_company_id': owner_company_id,
            'owner_user_id': owner_user_id,
            'owner_coworker_id': owner_coworker_id,
            'retention_purpose': atype.okf_contract.get('retention_purpose', 'none')
            if atype.okf_contract else 'none',
        })
        # Fristen sätts inte här: den räknas ur `create_date`, som Odoo sätter
        # först i INSERT. `create()` beräknar den (memory-retention-
        # enforcement 1.3) — en väg, inte två.
        return self.create(vals)


    def _compute_stale_after(self, last_modified=None):
        """Beräkna stale_after från artefakttypens stale_policy (task 8.1).

        - stale_policy='source': stale_after = källans last_modified + ttl
        - stale_policy='fixed': stale_after = now + ttl
        - ttl=0 → None (aldrig stale)
        """
        self.ensure_one()
        atype = self.artifact_type_id
        if not atype:
            return None
        policy, ttl = atype._get_stale_policy()
        if not ttl:
            return None
        base = last_modified or fields.Datetime.now()
        return base + timedelta(days=ttl)

    @api.model
    def _fresh_domain(self, include_stale_searchable=True):
        """Domän för injektion: exkludera stale koncept (task 8.4).

        Stale-koncept exkluderas från injektion men behålls sökbara.
        Inkluderar alltid: icke-arkiverade, senaste versioner.
        """
        now = fields.Datetime.now()
        domain = [
            ('archived', '=', False),
        ]
        if not include_stale_searchable:
            domain.extend(['|', ('stale_after', '=', False),
                           ('stale_after', '>', now)])
        return domain

    def _injectable_concepts(self, limit=50):
        """Senaste versioner per (scope, concept_key), friska, ej arkiverade."""
        domain = self._fresh_domain(include_stale_searchable=False)
        latest = self.search(domain, order='create_date desc', limit=limit)
        return latest._latest_per_key()

    @api.model
    def _noise_floor_cosine(self, params, sample=2000):
        """Korpusens eget brus: p95 för cosinus mellan ORELATERADE par.

        Ett fast brusgolv (0.39) mättes mot nonsensfrågor när korpusen var
        liten. När `embed-multilingual-v3.0` lägger nästan allt i samma
        trakt ligger orelaterade par på cosinus ~0.99 — långt över vilket
        fast golv som helst som också släpper igenom riktiga träffar.

        Frågan "är den här raden nära frågan?" kan därför inte besvaras med
        ett absolut tal. Men frågan "sticker den här raden ut mot korpusens
        eget brus?" kan det. Vi mäter bruset vid sökningen: percentil 95 av
        cosinus mellan slumpade par i korpusen. En rad som ligger över den
        nivån är närmare frågan än 95 % av alla par är varandra.

        Returnerar ett cosinus-värde att använda som golv. Faller tillbaka
        på det gamla 0.39 när korpusen är för liten att mäta (under 20
        vektorer) — då finns ingen fördelning att tala om.
        """
        # ── CACHE (mätt 2026-11-12) ──────────────────────────────────
        # Brusgolvet är en egenskap hos KORPUSEN, inte hos frågan. Att mäta
        # det vid varje sökning kostade 13 s per anrop — och injektionen
        # kör ett anrop per scope (company/personal/coworker), så en vanlig
        # tur betalade ~39 s innan LLM:en ens anropades. Mätt på session
        # 28458: requesten tog 46 s, LLM-strömmen 2,9 s.
        #
        # Golvet ändras bara när korpusen ändras. Vi cachar det i en
        # systemparameter med TTL, så en normal tur slipper mätningen helt.
        import json as _json
        from datetime import datetime as _dt, timedelta as _td
        _P = self.env['ir.config_parameter'].sudo()
        _KEY = 'ai_agent_core.okf_noise_floor'
        _TTL_H = 6
        try:
            _cached = _json.loads(_P.get_param(_KEY, '') or '{}')
        except (ValueError, TypeError):
            _cached = {}
        _stamp = _cached.get('at')
        if _stamp and _cached.get('floor') is not None:
            try:
                _at = _dt.fromisoformat(_stamp)
                if _dt.now() - _at < _td(hours=_TTL_H):
                    return float(_cached['floor'])
            except (ValueError, TypeError):
                pass  # trasig cache = mät igen

        # Ett mindre stickprov räcker: percentilen är stabil långt under
        # 2000 (mätt: 500 gav samma golv inom 0,01). 2000×2000 var 4
        # miljoner radpar att sortera — 500×500 är 125 000.
        sample = min(int(sample or 500), 500)
        try:
            self.env.cr.execute("""
                SELECT percentile_cont(0.95) WITHIN GROUP (
                           ORDER BY 1 - (a.embedding <=> b.embedding))
                FROM (SELECT id, embedding FROM ai_okf_concept
                      WHERE archived = false AND embedding IS NOT NULL
                      ORDER BY id DESC
                      LIMIT %(sample)s) a
                JOIN (SELECT id, embedding FROM ai_okf_concept
                      WHERE archived = false AND embedding IS NOT NULL
                      ORDER BY id DESC
                      LIMIT %(sample)s) b
                  ON a.id < b.id
            """, {'sample': sample})
            row = self.env.cr.fetchone()
        except Exception as e:  # noqa: BLE001 — får ej stoppa sökningen
            _logger.warning(
                'OKF: could not measure the noise floor (%s) — using 0.39', e)
            return 0.39
        if not row or row[0] is None:
            return 0.39
        floor = float(row[0])
        # Ett golv som ligger under det gamla 0.39 är ingen förbättring —
        # då är korpusen liten och den gamla kalibreringen bättre.
        floor = max(floor, 0.39)
        try:
            _P.set_param(_KEY, _json.dumps({
                'floor': floor,
                'at': _dt.now().isoformat(timespec='seconds'),
                'sample': sample,
            }))
        except Exception:
            pass  # cachen är en optimering, aldrig ett krav
        return floor

    # ════════════════════════════════════════════
    # _okf_search() — sammansatt retrieval (task 7.9)
    # ════════════════════════════════════════════
    #: Hur många tecken av en sökfråga som faktiskt används. En sökfråga
    #: är en FRÅGA, inte ett dokument — de första ~200 tecknen bär ämnet,
    #: resten är instruktioner som bara kostar tid.
    SEARCH_QUERY_MAX_CHARS = 200

    #: Ord som är så vanliga i instruktionstext att de inte säger vad
    #: frågan handlar om. De filtreras bort innan FTS/vektor byggs, så att
    #: en systemprompt inte blir 60 OR-grenar av "you/are/the/and".
    _QUERY_STOPWORDS = frozenset((
        'the', 'and', 'are', 'you', 'your', 'for', 'with', 'that', 'this',
        'from', 'have', 'has', 'will', 'can', 'not', 'but', 'all', 'any',
        'into', 'out', 'its', 'their', 'they', 'them', 'was', 'were', 'been',
        'being', 'each', 'more', 'most', 'some', 'such', 'than', 'then',
        'there', 'these', 'those', 'when', 'where', 'which', 'while', 'who',
        'why', 'how', 'what', 'also', 'only', 'just', 'like', 'make', 'made',
        'use', 'used', 'using', 'via', 'per', 'may', 'must', 'should',
        'would', 'could', 'about', 'after', 'before', 'over', 'under',
        'och', 'att', 'som', 'det', 'den', 'detta', 'dessa', 'är', 'var',
        'för', 'med', 'till', 'från', 'har', 'hade', 'kan', 'skall', 'ska',
        'inte', 'men', 'alla', 'någon', 'något', 'eller', 'samt', 'vid',
        'även', 'efter', 'före', 'över', 'under', 'mellan', 'genom',
    ))

    @api.model
    def _search_query_from_prompt(self, prompt, max_chars=None):
        """Gör en SÖKFRÅGA av en (möjligen mycket lång) prompt.

        VARFÖR (drift 2026-11-25): OKF-injektionen skickade hela
        systemprompten som söksträng. `to_tsvector('swedish', <prompt>)`
        gav ~60 lexem som blev en OR-query med 60 grenar, där varje gren
        matchade tusentals rader och `ts_rank_cd` måste rangordna dem alla.
        Mätt: 17,5 s för en 476-teckensprompt mot 2,3 s för larmets trigger
        — 7,6× — med SAMMA antal träffar. Prompten tillförde noll
        sök kvalitet, bara kostnad. Värre: AND-passet matchade aldrig alla
        60 lexem, så OR-passet kördes VARJE gång (886 fallbacks i loggen).

        Reglerna, i ordning:
          1. Ta bort radbrytningar och markdown-brus (```, #, -).
          2. Kasta bort stopwords och rena siffror/enstaka tecken.
          3. Behåll de första `max_chars` tecknen av det som återstår.

        En prompt som redan ÄR en kort fråga påverkas inte: den har inga
        stopwords att tala om och ryms inom gränsen. Det är avsiktligt —
        funktionen ska vara en no-op för det vanliga fallet.
        """
        import re as _re
        limit = max_chars or self.SEARCH_QUERY_MAX_CHARS
        text = (prompt or '')
        if not text.strip():
            return ''
        # 1. Brus bort: kodstaket, rubriker, listpunkter.
        text = _re.sub(r'```.*?```', ' ', text, flags=_re.S)
        text = _re.sub(r'[#*`>|]+', ' ', text)
        # 2. Ord för ord, stopwords och enstaka tecken bort.
        words = []
        for w in _re.split(r'[\s,;:.!?()\[\]{}"\'/]+', text):
            w = w.strip()
            if len(w) < 2:
                continue
            if w.lower() in self._QUERY_STOPWORDS:
                continue
            if w.isdigit():
                continue
            words.append(w)
        # 3. Klipp till gränsen.
        out = ' '.join(words)
        return out[:limit].strip()

    def _okf_search(self, query, scope=None, artifact_type_ids=None,
                    department_context=None, time_window=None,
                    limit=20, user=None, hybrid=True, semantic_weight=None,
                    owner_id=None, cross_user=False, semantic=True, **kw):
        """Sammansatt retrieval-pipeline (D9).

        Ersätter den gamla tredelade fallback-kedjan (pgvector → ILIKE →
        create_date desc). Den kedjan hade tre fel som alla syntes i drift:

        1. **"2b. tsvector-hybrid (swedish FTS)" var en lögn i en
           kommentar** — koden var `summary ILIKE '%<hela prompten>%'`.
           En hel prompt matchar aldrig en konceptsammanfattning, så grenen
           var i praktiken död och föll alltid igenom till fallbacken.
        2. **pgvector-grenen dedupade inte.** `return self.browse(rows)`
           returnerade råa rad-id:n. I drift (`social`): 110 rader men bara
           4 unika koncept — `partner,15` har 44 versioner.
        3. **create_date desc var sista utvägen**, vilket betyder att en
           fråga utan träff returnerade de senaste koncepten som om de vore
           relevanta. Tystnaden såg ut som ett svar.

        Nu är det EN fråga. Poängen är en viktad summa av två signaler:

            (1 - (embedding <=> :q)) * w
          + ts_rank(search_vector, plainto_tsquery('swedish', :query)) * (1-w)

        `COALESCE`-en i 12.3 är hela poängen med sammanslagningen: en rad
        utan vektor (Bifrost saknar embedding-modeller, alla 110 är
        `pending`) får ändå sin text-signal. Utan den hade den semantiska
        blockeraren gjort sökningen helt blind i stället för halvblind.

        **Tomt är tomt.** Ingen fallback returnerar "de senaste koncepten"
        när frågan inte matchar — ett tomt resultat är ett ärligt svar, och
        loggas som `info` tillsammans med hur många koncept som fanns i
        scopet. Ett sökresultat som är tomt för att frågan KRASCHADE är
        däremot inte tomt på riktigt: det loggas som `warning` med
        traceback.
        """
        user = user or self.env.user

        # Tidsdiagnostiken från den senaste körningen (task 4.6). Läses av
        # `_tool_okf_search` och av loggen. En klassinstans kan inte bära
        # den — Odoo:s testramverk fäller nya klassattribut — så den landar
        # på context, som redan används för att bära körningens metadata.
        self._okf_record_temporal_diag(None)  # nollställ före körningen

        # ── ÄGARKONTROLL (odoo-mind-memory-scope-isolation) ──────────
        # Sökningen får ALDRIG bredda till andra ägare än den som
        # efterfrågas. Tidigare filtrerades bara `scope`, så ett
        # personal-scope returnerade ALLA användares personliga
        # koncept (och coworker-scope ALLA coworkers). Access-lagret
        # (_resolve_visible_sources) täcker inte detta — det prövar
        # källpostens läsbarhet, inte konceptets ägare.
        #
        # Regler:
        #   * scope satt utan owner_id → fel (tyst läcka förbjuden)
        #   * owner_id satt → filtrera på rätt owner_*-kolumn
        #   * coworker-scope → även source_user_id (om inte cross_user)
        #   * scope None (bred legacy-sökning) → tillåts, varnas
        owner_column = None
        if scope == 'company':
            owner_column = 'owner_company_id'
        elif scope == 'personal':
            owner_column = 'owner_user_id'
        elif scope == 'coworker':
            owner_column = 'owner_coworker_id'
        if scope and owner_column and owner_id is None:
            raise ValueError(
                "_okf_search(scope=%r) requires owner_id — a search without an owner would silently return other user concepts (odoo-mind-memory-scope-isolation)." % scope)
        if scope and not owner_column:
            raise ValueError(
                "_okf_search: unknown scope %r" % scope)
        if not scope:
            _logger.warning(
                '_okf_search without scope/owner (broad search) — query=%.60s',
                query)

        domain = self._fresh_domain(include_stale_searchable=False)
        if scope:
            domain.append(('scope', '=', scope))
        if owner_column and owner_id is not None:
            domain.append((owner_column, '=', owner_id))
        if scope == 'coworker' and not cross_user:
            # Avgränsa coworker-minnet per användare. Coworker-globala
            # koncept (source_user_id tomt, t.ex. kaizen) ingår alltid.
            src_user = user.id if user else self.env.uid
            domain.append(('source_user_id', 'in', [False, src_user]))
        if cross_user:
            _logger.info(
                '_okf_search cross_user=True (scope=%s, owner=%s) — reads across all users (the kaizen path)',
                scope, owner_id)
        if artifact_type_ids:
            domain.append(('artifact_type_id', 'in', artifact_type_ids))
        if time_window:
            # okf-temporal-recall (task 4.1): `time_window` jämförs mot
            # KÄLLDATUMET, inte mot `write_date`. Indexeringstid är inte
            # frågetid — ett gammalt mail som indexerades i dag är inte
            # "nytt". Den som uttryckligen vill filtrera på
            # indexeringstid använder `write_date` i ett eget villkor.
            domain.append(('source_date', '>=', time_window))

        # Hybrid kräver en fråga. Utan fråga är "senaste" ett ärligt svar.
        if not hybrid or not query or not query.strip():
            results = self.search(domain, order='create_date desc',
                                  limit=limit)
            return results._latest_per_key()

        # 1. Query-embedding. Misslyckas den fortsätter vi med ren BM25 —
        #    det är den ärliga halva som fungerar.
        #
        #    `semantic=False` (2026-10-14): HOPPA ÖVER HTTP-anropet helt.
        #    Embedding är ett synkront anrop till en extern provider med
        #    timeout 20 s × 3 försök — upp till 60 s för en sökning när
        #    providern hänger. För en interaktiv sökruta är det oanvändbart.
        #    Ren svensk FTS (BM25) svarar på millisekunder och räcker för
        #    "hitta mailet med fakturan". Anroparen väljer: interaktiv sökning
        #    → semantic=False; agent-retrieval (där kvaliteten väger tyngre
        #    än latensen) → semantic=True (default, bakåtkompatibelt).
        embedding = None
        if semantic:
            provider = self.env['ai.provider']._embedding_provider()
            if provider:
                # Frågan är en SÖKFRÅGA, inte ett dokument. Asymmetriska
                # modeller (som embed-multilingual-v3.0) lägger dem i olika
                # delar av rummet — fel val ger sämre träff, inte ett fel.
                embedding = provider._get_embedding(
                    input=query, input_type='search_query')
                if not embedding:
                    _logger.warning(
                        'OKF search: no query vector (provider=%s). Only the BM25 signal carries the result (query=%.60s)',
                        provider.name, query)
            else:
                _logger.warning(
                    'OKF search without an active ai.provider — BM25 only (query=%.60s)', query)

        # 2. Vikten. `semantic_weight` kommer från anroparen; annars
        #    modellens `hybrid_semantic_weight` (okf-recall-path 2.4) —
        #    konfigurerbar i stället för hårdkodad.
        #    Är vektorn borta sätts vikten till 0 — annars hade den
        #    semantiska termen blivit konstant och bara skjutit upp alla
        #    rader lika mycket (en vikt utan signal är brus).
        if semantic_weight is None:
            semantic_weight = self.hybrid_semantic_weight
        w = 0.7 if semantic_weight is None else float(semantic_weight)
        w = max(0.0, min(1.0, w))
        if not embedding:
            w = 0.0

        # 2b. TIDSVIKTEN (okf-temporal-recall D2, task 4.2–4.4).
        #
        # ADDITIV term i `score` — aldrig ett `WHERE`. Skälet är samma som
        # för `min_score`-filtret: ett hårt tidsfilter gör sökningen TYST
        # TOM, och det var precis den fällan som gjorde att trösklarna fick
        # varsin signal. `@@`-grinden är fortfarande den enda relevansgrind
        # vi litar på; tiden får bara flytta rader inom urvalet.
        #
        # Vikten är LÅG (0.2): en svagare närtidsträff får gå före en
        # starkare gammal, men bara när de ligger nära varandra i relevans.
        # Konfigurerbar per medarbetare via `temporal_default_enabled`.
        temporal_boost_sql = '0'
        temporal_diag = {'from': None, 'to': None, 'direction': None,
                         'source': 'none', 'unmatched': None}
        w_time = 0.0
        # Tolkningen sker ÄVEN när tidsvikten är avstängd: diagnostiken ska
        # kunna förklara varför inget fönster användes, och ett uttryck vi
        # inte förstår ska namnges oavsett (task 4.6). Vikten sätts sedan
        # bara när den är påslagen.
        from ..core import okf_temporal
        tz_name = (user.tz if user and user.tz else None)
        explicit = kw.get('temporal_window')
        if explicit is None and query and query.strip():
            resolved = okf_temporal.resolve(query, tz_name=tz_name)
            if resolved['date_from'] is not None:
                explicit = (resolved['date_from'], resolved['date_to'])
                temporal_diag.update({
                    'from': resolved['date_from'],
                    'to': resolved['date_to'],
                    'direction': resolved['direction'],
                    'source': 'explicit',
                })
            elif resolved['unmatched']:
                temporal_diag['unmatched'] = resolved['unmatched']
        if kw.get('temporal', True):
            if explicit is not None:
                temporal_boost_sql, tw_params = okf_temporal.build_boost_sql(
                    {}, explicit_window=explicit)
                params_extra = tw_params
            else:
                defaults = kw.get('temporal_defaults')
                if defaults is None:
                    defaults = self.env['ai.okf.mixin'] \
                        ._okf_temporal_defaults()
                temporal_boost_sql, params_extra = \
                    okf_temporal.build_boost_sql(
                        defaults, now=None, tz_name=tz_name)
                if temporal_boost_sql != '0':
                    temporal_diag['source'] = 'default'
            if temporal_boost_sql != '0':
                w_time = float(kw.get('temporal_weight', 0.2))
        else:
            params_extra = {}
        self._okf_record_temporal_diag(temporal_diag)

        # 3. EN fråga. ALL dedup sker i SQL — det var just frånvaron av
        #    dedup här som gjorde att pgvector-vägen returnerade 110 rader.
        #
        # TVÅ fallgropar som kostade en runda var att hitta:
        #
        # a) COALESCE runt vektortermen är inte kosmetik: `NULL <=> vektor`
        #    ger NULL, och NULL + <bm25> = NULL. Utan den hade HELA summan
        #    blivit NULL i exakt det läge som råder i drift idag (ingen
        #    embedding-modell) — och varje rad fått score NULL, vilket
        #    sorteringen tolkar som "lika", dvs. en tyst slumpordning.
        #
        # b) `qvec IS NULL OR ...` i WHERE måste bort. Den var tänkt som
        #    "utan vektor, lita på BM25" — men `IS NULL` är sant för ALLA
        #    rader, så filtret släppte igenom hela tabellen.
        #
        # c) Filtret `score > 0` räcker INTE ensamt. `ts_rank` returnerar
        #    aldrig exakt 0: en rad som inte matchar frågan får ett golv på
        #    ~1e-20 (verifierat i drift), vilket är strikt större än 0.
        #    Utan den explicita @@ -kontrollen nedan slank varje rad i
        #    tabellen igenom med en omätbar poäng — exakt samma tysta
        #    icke-tomma fallback som skulle bort. Filtret och @@-villkoret
        #    hör ihop; det ena utan det andra är en lögn.
        # ── TSQUERY: AND först, OR som brett omtag ──────────────────────
        # `plainto_tsquery` binder ALLA lexem med AND. Det är rätt för en
        # kort, precis fråga ("caddy 502") men fel för en naturlig mening:
        # "lista de 5 viktigaste / senaste mailen" blir
        # `'list' & '5' & 'vikt' & 'sen' & 'mail'`, och eftersom koncept-
        # sammanfattningarna är korta ("RE: Odoo SFA Sweden från …") matchar
        # de aldrig alla fem. Resultatet blev 0 träffar på en fråga som har
        # 248 relevanta rader i samma scope (mätt 2026-11-10, session 28076:
        # personal/140, 0 → 248).
        #
        # Därför TVÅ PASS: AND först (precisionen orörd — en fråga som
        # fungerar idag får exakt samma svar), och bara när det ger NOLL
        # rader görs ett omtag med OR mellan lexemen. OR:en kan inte
        # försämra ett befintligt resultat, för den körs aldrig när AND
        # gav träffar.
        #
        # Lexemen hämtas ur `to_tsvector` — samma normalisering som
        # `search_vector` byggdes med — så OR-formen matchar exakt de former
        # som finns i indexet. `quote_literal` escapas av PostgreSQL själv
        # (apostrof, backslash, @ i e-postadresser).
        #
        # RENA SIFFROR OCH ENSTAKA TECKEN UTESLUTS ur OR-formen: i "5
        # viktigaste" bär `5` ingen söksignal men matchar varenda rad med
        # ett årtal eller ett artikelnummer — mätt: `5` förekom i topp-3
        # för varje träff och tryckte bort de relevanta. Ett lexem på en
        # tecken är på samma sätt alltid brus i svensk text.
        tsquery_and = "plainto_tsquery('swedish', %(q)s)"
        tsquery_or = (
            "(SELECT to_tsquery('swedish', string_agg(quote_literal(lex), ' | '))"
            " FROM unnest(tsvector_to_array(to_tsvector('swedish', %(q)s))) AS lex"
            " WHERE lex !~ '^[0-9]+$' AND length(lex) > 1)"
        )

        def _build_sql(tsquery, coverage=False):
            # `coverage` lägger till antalet delade lexem (samma filter som
            # i tsquery_or: rena siffror och enstaka tecken räknas inte).
            # Bara OR-passet använder den — som TIE-BREAKER, inte som
            # huvudnyckel. Se sorteringskommentaren nedan.
            #
            # `ts_rank_cd(..., 32)` i stället för `ts_rank`: normalisering 32
            # delar ranken med (rank+1), vilket gör att ett KORT dokument
            # som matchar ett ord kan slå ett LÅNGT som matchar samma ord.
            # Utan det straffades mejlsammanfattningar (korta) mot
            # projektdokument (långa) — mätt 2026-11-10: en mejlfråga gav
            # bara projektdokument i topp. `ts_rank_cd` tar dessutom hänsyn
            # till närhet mellan termerna.
            _cov = (
                ", (SELECT count(*) FROM unnest("
                "tsvector_to_array(to_tsvector('swedish', %(q)s))) AS lex"
                " WHERE lex !~ '^[0-9]+$' AND length(lex) > 1"
                "   AND lex = ANY(tsvector_to_array(search_vector))) AS coverage"
                if coverage else ''
            )
            return """
            SELECT id, scope, concept_key,
                owner_company_id, owner_user_id, owner_coworker_id,
                COALESCE(1 - (embedding <=> %(qvec)s::vector), NULL)
                    AS cosine,
                ts_rank_cd(search_vector, __TSQUERY__, 32) AS ts_rank,
                (search_vector @@ __TSQUERY__) AS text_hit,
                (
                    COALESCE(1 - (embedding <=> %(qvec)s::vector), 0) * %(w)s
                  + ts_rank_cd(search_vector, __TSQUERY__, 32) * (1 - %(w)s)
                  + (__TEMPORAL_BOOST__) * %(w_time)s
                ) AS score__COVERAGE__
            FROM ai_okf_concept
            WHERE archived = false
              AND (search_vector @@ __TSQUERY__
                   OR (embedding IS NOT NULL AND %(has_qvec)s))
        """.replace('__TSQUERY__', tsquery).replace('__COVERAGE__', _cov)

        # Tidsvikten är ett SQL-UTTRYCK, inte ett värde. Det interpoleras
        # därför som text — inte som en bunden parameter (då hade psycopg2
        # citerat hela CASE-satsen som en sträng, och PostgreSQL svarat
        # "invalid input syntax for type numeric"). Uttrycket byggs enbart
        # ur kodbundna konstanter och bundna fönstergränser; ingen
        # användardata når strängen.
        #
        # Substitutionen sker i `_build_sql()` och inte efteråt: `sql`
        # kopieras in i `_with_dedup()` nedan, och en replace på den
        # yttre strängen hade aldrig nått det inre lagret (mätt
        # 2026-11-10: "column __temporal_boost__ does not exist").
        sql = _build_sql(tsquery_and).replace(
            '__TEMPORAL_BOOST__', temporal_boost_sql)
        params = {'q': query, 'w': w,
                  'w_time': w_time,
                  # D2: vektorgrenen i kandidatfiltret är bara öppen när vi
                  # faktiskt HAR en frågevektor. Utan den är
                  # `embedding IS NOT NULL` sant för varje rad med vektor —
                  # ett villkor som inte filtrerar något alls, och som i en
                  # OR släpper in hela tabellen oavsett fråga.
                  'has_qvec': bool(embedding)}
        if embedding:
            params['qvec'] = embedding if isinstance(embedding, str) \
                else '[%s]' % ','.join(str(x) for x in embedding)
        else:
            params['qvec'] = None
        # Tidsviktens parametrar (fönstergränser per artefakttyp).
        params.update(params_extra or {})

        if scope:
            sql += ' AND scope = %(scope)s'
            params['scope'] = scope
        # Ägarfilter (odoo-mind-memory-scope-isolation): SQL-vägen
        # måste filtrera ägaren precis som domain-vägen gör. Utan
        # detta returnerar personal-scope ALLA användares koncept.
        if owner_column and owner_id is not None:
            sql += ' AND ' + owner_column + ' = %(owner)s'
            params['owner'] = owner_id
        if scope == 'coworker' and not cross_user:
            sql += (' AND (source_user_id IS NULL OR '
                    'source_user_id = %(src_user)s)')
            params['src_user'] = src_user
        if artifact_type_ids:
            sql += ' AND artifact_type_id = ANY(%(atypes)s)'
            params['atypes'] = list(artifact_type_ids)
        if time_window:
            # Task 4.1 — samma axelbyte som domain-vägen ovan.
            sql += ' AND source_date >= %(tw)s'
            params['tw'] = time_window

        # ── SÖKFRÅGAN NORMALISERAS (drift 2026-11-25) ─────────────────
        # Skyddsnät i den DJUPASTA punkten: vilken anropare som helst kan
        # skicka en hel systemprompt. `_search_query_from_prompt()` tar bort
        # instruktionsbrus och klipper till 200 tecken. Anroparen
        # (`_build_injection_prompt`) gör samma sak — men försvaret ska
        # sitta här också, annars är det en tyst förutsättning.
        query = self._search_query_from_prompt(query)
        params['q'] = query

        # Dedup i SQL: senaste versionen per (scope, ÄGARE, concept_key).
        # Samma princip som _latest_per_key(), men FÖRE limit — annars hade
        # limit=20 kunnat fyllas av 20 versioner av SAMMA koncept.
        # Den inre sql bär psycopg2-platshållare. Ingen escape behövs:
        # .replace() kör ingen %-expansion, så de når psycopg2 intakta.
        # (Skriv dem INTE i den här kommentaren — den ligger utanför
        # strängen men inuti metodkroppen, och en platshållare här skulle
        # räknas som en saknad parameter.)

        def _with_dedup(inner, coverage=False):
            """Lägg dedup-CTE:n runt ett sökpass.

            `coverage` måste projiceras genom BÅDA lagren när det finns —
            samma lärdom som `score` (se kommentaren nedan): en kolumn som
            bara finns i det inre lagret går inte att sortera på i det
            yttre.
            """
            _cov = ', coverage' if coverage else ''
            return """
            WITH ranked AS (
                __INNER__
            ),
            deduped AS (
                SELECT DISTINCT ON (scope, owner_company_id, owner_user_id,
                                    owner_coworker_id, concept_key)
                    id, cosine, ts_rank, score, text_hit__COV__
                FROM ranked
                ORDER BY scope, owner_company_id, owner_user_id,
                         owner_coworker_id, concept_key
            )
            SELECT id, cosine, ts_rank, score, text_hit__COV__ FROM deduped
        """.replace('__INNER__', inner).replace('__COV__', _cov)

        inner_sql = _with_dedup(sql)

        # DISTINCT ON kräver att ORDER BY börjar med nycklarna — sorteringen
        # på score sker därför i ett yttre lager.
        #
        # ÄGAREN INGÅR I NYCKELN (okf-owner-and-access-scoping D7): två
        # ägares kedjor under samma `concept_key` (t.ex. samma
        # kalenderhändelse för två deltagare) måste dedupas var för sig.
        # Utan ägarkolumnerna kollapsade de till EN rad, och den ena
        # ägarens senaste version försvann ur urvalet.
        #
        # OBS: `score` MÅSTE projiceras genom båda lagren. Första versionen
        # valde bara `id` i det inre lagret och sorterade på `score` i det
        # yttre — en kolumn som då inte fanns. Felet såg ut som "inga
        # träffar", inte som ett SQL-fel, eftersom allt låg i en try/except.
        #
        # ── VÄG 2: tröskeln är PER SIGNAL (§17.4) ──────────────────────
        # Den summerade `score` är inte ett beslutsmått: den blandar en
        # cosine (0…1) med en onormaliserad ts_rank (~0…0.06) under en
        # vikt. Ett filter på summan är därför ett filter på en enhet som
        # inte finns.
        #
        # I stället ställs frågan varje signal kan svara på:
        #
        #   (cosine >= min_cosine)  ELLER  (ts_rank >= min_ts_rank)
        #
        # ELLER, inte OCH — det är hela poängen. En rad som hittas av den
        # ena signalen är en träff; den andra signalen är frånvarande
        # (NULL/0), inte underkänd. Med OCH hade varje rad utan vektor
        # krävt BM25 över tröskeln OCH tvärtom, dvs. bara de få rader där
        # båda är starka — exakt den blindhet väg 2 ska bota.
        #
        # Raden behåller sin `score` (viktad summa) för SORTERING — det är
        # rätt mått att rangordna på. Tröskeln är ett urval, summan en
        # ordning. De två rollerna ska inte blandas ihop, och det var
        # precis det den gamla koden gjorde.
        min_cosine = kw.get('min_cosine')
        min_ts_rank = kw.get('min_ts_rank')

        # ── DEN GEMENSAMMA NÄMNAREN: en rad måste vara RELEVANT ────────
        # Även utan anropartrösklar måste raden kvala in på NÅGON signal.
        #
        # Historik (och en riktig bugg som §18 avtäckte): kandidatfiltret
        # ovan är `embedding IS NOT NULL OR @@`. Så länge INGA rader hade
        # vektor var det ofarligt — `OR @@` var den enda vägen in, och
        # `@@` är ett äkta relevanskriterium. Men i samma stund som raderna
        # FICK vektorer blev `embedding IS NOT NULL` sant för ALLA, och då
        # släppte kandidatfiltret in hela tabellen oavsett fråga.
        #
        # `score > 0` fångade det inte: `embedding <=> q` är alltid ett
        # tal, så `score` är positivt även för en fråga som inte matchar
        # något. Utan grind returnerade sökningen allt — exakt den "tysta
        # icke-tomma fallback" som 12.5 skulle bota, bara med vektorn som
        # ny ursäkt.
        #
        # Därför: finns ingen tröskel, används BRUSGOLVET.
        #
        # KALIBRERINGEN 0.39 (mätt 2026-10-26 mot en liten korpus, där
        # nonsensfrågor gav 0.22–0.39 och riktiga träffar 0.48–0.71) GÄLLER
        # INTE LÄNGRE. Mätt 2026-11-01 på en korpus där alla vektorer ligger
        # i samma trakt — vad embed-multilingual-v3.0 producerar när den
        # fylls av korta, likartade texter — ligger ORELATERADE par på
        # cosinus 0.9907 (p50) och frågevektorn för en påhittad sträng på
        # 0.9901–0.9914. Frågan ligger alltså UNDER brusets eget p50.
        #
        # Slutsatsen är inte "höj golvet" — det finns ingen nivå som skiljer
        # dem, för det finns ingen skillnad att mäta. Cosinus mäter NÄRHET,
        # inte relevans. Golvet är därför kvar bara som skydd i det smala
        # undantaget (korpus utan text), och `_noise_floor_cosine()` mäter
        # korpusens eget brus i stället för att lita på ett fast tal.
        #
        # OMMÄT vid modellbyte, eller när en ny `artifact_type` dominerar
        # korpusen (design R3).
        #
        # Det här är den ENDA ärliga tolkningen av "ingen tröskel":
        # ingen KALIBRERAD tröskel per strategi — men fortfarande ett
        # golv under vilket allt är brus. Annars vore den ogrindade vägen
        # (som `_tool_okf_search` och alla tester använder) den gamla
        # tysta fallbacken i ny kostym.
        #
        # OBS att golvet bara gäller den SEMANTISKA signalen. En äkta
        # BM25-träff passerar alltid, hur svag vektorn än är — det är
        # ELLER-semantiken, och den får inte tappas här. Därför sätts
        # ALLTID båda klausulerna när golvet appliceras; annars hade en
        # rad med `cosine = NULL` (ingen vektor) mötts av ett ensamt
        # `cosine >= 0.39`, som NULL inte kan uppfylla — och en äkta
        # BM25-träff hade försvunnit. Det var precis vad som hände i
        # `test_bm25_alone_carries_result_when_no_embedding` (0 != 1).
        #
        # `min_ts_rank` är sedan D1 en FLAGGA, inte ett tal: är den satt
        # betyder det "kräv en äkta textmatchning (@@)". Värdet 1e-20
        # behålls som beteckning för "ja" så att anropare som skickar det
        # (och alla befintliga tester) fortsätter fungera.
        #
        # ── D3: brusgolvet är RELATIVT, inte ett fast tal ──────────────
        # Det gamla golvet 0.39 mättes mot nonsensfrågor när korpusen var
        # liten. Det håller inte längre: mätt på en korpus där alla
        # vektorer ligger i samma trakt (som embed-multilingual-v3.0
        # producerar) ligger ORELATERADE par på cosinus 0.99, och
        # frågevektorn på 0.9901–0.9914 — dvs. under brusets eget p50.
        #
        # Ett fast tal kan alltså aldrig skilja brus från träff i det
        # läget. I stället mäts korpusens eget brus vid sökningen: en rad
        # får bäras av vektorn ENDAST om den ligger över korpusens p95 för
        # par som inte är relevanta. Då är golvet per definition över
        # bruset, oavsett modell och korpusstorlek.
        #
        # `min_cosine` som anroparen skickar respekteras fortfarande — men
        # det är nu ett golv OVANPÅ brusgolvet, inte i stället för det.
        if min_cosine is None and min_ts_rank is None:
            min_cosine = self._noise_floor_cosine(params)
            min_ts_rank = 1e-20
        elif min_ts_rank is None:
            # Bara den semantiska tröskeln angavs. Utan ett eget BM25-golv
            # blir grinden ett ensamt `cosine >= x`, och då tystnar den
            # andra signalen helt: en rad utan vektor (cosine = NULL)
            # uppfyller aldrig villkoret, och en svag men ÄKTA BM25-träff
            # försvinner. Det var precis vad som hände i drift — en
            # anropare som satte `min_cosine` fick noll träffar på en
            # korpus utan embeddings. ELLER-semantiken kräver att BÅDA
            # signalerna har ett golv.
            min_ts_rank = 1e-20

        # ── D1: text-signalens golv är ett RELEVANSKRITERIUM ────────────
        # `ts_rank >= 1e-20` var tänkt som ett golv men är i praktiken en
        # no-op: `ts_rank` ger 0 för en rad som inte matchar (verifierat på
        # PostgreSQL 16.15), så villkoret är sant för varje rad som alls
        # har en poäng — och i en OR med cosinus-golvet släpper det in allt.
        #
        # Ett höjt `min_ts_rank` är inte heller rätt: skalan är
        # onormaliserad (~0…0.06) och beror på dokumentlängd och antal
        # matchande lexem, så ett mätt tal blir godtyckligt och går sönder
        # tyst vid nästa stora koncepttyp.
        #
        # `@@` är den enda binära uppgiften PostgreSQL ger oss: matchar
        # frågan dokumentet? Det är ett äkta relevanskriterium.
        # ── D1 (slutlig): `@@` är ett KRAV, inte en av två vägar ────────
        # Den ursprungliga ELLER-semantiken var rätt för sitt syfte: en rad
        # som hittas av den ena signalen är en träff, den andra är
        # FRÅNVARANDE (NULL/0), inte underkänd. Men den byggde på att
        # cosinus kunde säga något om relevans.
        #
        # Mätt visar den inte det. På en korpus där alla vektorer ligger i
        # samma trakt (vad embed-multilingual-v3.0 producerar) ligger
        # orelaterade par på cosinus 0.9907 (p50) och frågevektorn på
        # 0.9901–0.9914 — dvs. UNDER brusets eget p50 för en påhittad
        # sträng. Inget absolut golv och inget relativt golv kan skilja
        # dem, för det finns ingen skillnad att mäta.
        #
        # Konsekvensen: vektorn får rangordna, inte avgöra. En rad måste
        # matcha frågan i `search_vector` (@@) för att komma med; cosinus
        # avgör sedan var i listan den hamnar. Det bevarar den semantiska
        # signalens nytta (synonymfall rankas högre) utan att låta den
        # ensam fylla en limit med brus.
        #
        # Undantaget: när korpusen saknar text-signal alls (ingen rad
        # matchar @@) men vi HAR en frågevektor, tillåts vektorn bära —
        # annars vore semantisk sökning omöjlig på en korpus med bara
        # vektorer. Det läget är smalt och uttryckligt.
        having = []
        if min_ts_rank is not None:
            having.append('text_hit')
        if min_cosine is not None:
            params['min_cosine'] = float(min_cosine)
        gate = (' WHERE (' + ' OR '.join(having) + ')') if having else ''

        def _run_search(inner, tsquery, order_by='score DESC'):
            """Kör ett sökpass. Returnerar rad-id:n (tom lista vid fel)."""
            _inner = inner.replace('__TSQUERY__', tsquery) \
                if '__TSQUERY__' in inner else inner
            _sql = (
                'SELECT id FROM (' + _inner + ') latest' + gate +
                ' ORDER BY ' + order_by + ' LIMIT %(limit)s')
            self.env.cr.execute(_sql, params)
            return [r[0] for r in self.env.cr.fetchall()]

        # Tvåpass (se tsquery-kommentaren ovan): AND först, OR bara om
        # AND gav noll. `inner_sql` är dedup-omslaget runt AND-formen; OR-
        # passet bygger en egen variant ur samma mall (med `coverage`).
        inner_sql_or = _with_dedup(
            _build_sql(tsquery_or, coverage=True).replace(
                '__TEMPORAL_BOOST__', temporal_boost_sql), coverage=True)

        try:
            params['limit'] = limit
            rows = _run_search(inner_sql, tsquery_and)
            if not rows:
                # ── BRETT OMTAG ────────────────────────────────────────
                # AND gav noll. Det betyder inte att korpusen är tom på
                # relevant innehåll — bara att ingen enskild rad innehöll
                # ALLA frågans ord. OR mellan lexemen hittar de rader som
                # delar något, och `score` rangordnar dem fortfarande (en
                # rad som delar fler lexem får högre ts_rank).
                #
                # Bara när frågan har fler än ETT lexem: en enlexemfråga
                # har redan prövat exakt samma villkor i AND-passet, så
                # ett omtag vore en identisk, dyrbar andra körning.
                self.env.cr.execute(
                    "SELECT cardinality(tsvector_to_array("
                    "to_tsvector('swedish', %(q)s)))", {'q': query})
                _lex_count = (self.env.cr.fetchone() or [0])[0] or 0
                if _lex_count > 1:
                    # Sortering: `score` först (den viktade summan av
                    # ts_rank_cd och ev. cosinus) — den är IDR-viktad och
                    # straffar vanliga ord som "sen". `coverage` bara som
                    # tie-breaker: när två rader har samma score vinner den
                    # som delar fler av frågans ord.
                    #
                    # Mätt 2026-11-10: coverage som HUVUDnyckel gjorde att
                    # dokument med "vikt"/"sen" slog dokument med "mail" —
                    # fel, för coverage räknar ord utan att veta hur vanliga
                    # de är.
                    rows = _run_search(
                        inner_sql_or, tsquery_or,
                        order_by='score DESC, coverage DESC NULLS LAST')
                    if rows:
                        _logger.info(
                            'OKF search: AND gave 0 hits, the OR retake '
                            'gave %d (query=%.60s, %d lexemes)',
                            len(rows), query, _lex_count)

            # ── UNDANTAGET: korpusen saknar text-signal ────────────────
            # `@@` är ett krav ovan. Men om INGEN rad matchar frågan i
            # `search_vector` och vi HAR en frågevektor, vore ett tomt svar
            # att kasta bort den enda signal vi har. Då — och bara då —
            # får vektorn bära, med brusgolvet som enda skydd.
            #
            # Läget uppstår på en korpus där innehållet är embeddat men
            # inte textindexerat på svenska (t.ex. engelskspråkiga
            # koncept), och på synonymfall där frågan inte delar lexem
            # med dokumentet ("chef" mot "CEO").
            if not rows and embedding and min_cosine is not None:
                # Frågan är: saknar KORPUSEN text-signal, eller matchar
                # bara den här frågan inget? Skillnaden är avgörande —
                # annars blir undantaget den tysta fallbacken igen.
                #
                # Vi prövar med ett ord som varje svensk text har. Finns
                # det ingen textindexerad rad alls, är korpusen oembeddad
                # i textsignalen och vektorn är den enda vägen in. Finns
                # det textindexerade rader men frågan inte matchar dem,
                # är svaret ÄRLIGT TOMT.
                # `search_vector` är NULL/tom bara om summary är tom —
                # kolumnen är GENERATED. Så: finns det rader med icke-tom
                # summary, finns det text att matcha mot, och då är ett
                # tomt svar ärligt.
                self.env.cr.execute(
                    "SELECT 1 FROM ai_okf_concept "
                    "WHERE archived = false "
                    "  AND coalesce(summary, '') <> '' "
                    "LIMIT 1")
                corpus_has_text = self.env.cr.fetchone() is not None
                if not corpus_has_text:
                    fallback_sql = (
                        'SELECT id FROM (' + inner_sql + ') latest'
                        ' WHERE cosine >= %(min_cosine)s'
                        ' ORDER BY score DESC LIMIT %(limit)s')
                    self.env.cr.execute(fallback_sql, params)
                    rows = [r[0] for r in self.env.cr.fetchall()]
                    if rows:
                        _logger.info(
                            'OKF search: the corpus has no text index, the vector carries %d rows (query=%.60s)',
                            len(rows), query)
        except Exception as e:
            # Logga HELA felet, inte bara meddelandet. En tyst try/except
            # runt en SQL-sträng kostade tre felsökningsrundor i den här
            # fasen: både en saknad `score`-projektion och ett dict+list
            # typfel såg ut som "inga träffar". Ett sökresultat som är tomt
            # för att frågan KRASCHADE är inte samma sak som ett tomt
            # resultat för att inget matchade.
            _logger.warning('OKF hybrid search failed: %s', e,
                            exc_info=True)
            rows = []

        if rows:
            # 2.7: ange LÄGE så "inga träffar" kan skiljas från "ingen
            # semantik". Utan detta ser en BM25-only-körning (vektor saknas)
            # likadan ut som en hybrid-körning i loggen.
            _logger.debug(
                'OKF search: %d hits (mode=%s, weight=%.2f, query=%.60s)',
                len(rows), 'hybrid' if embedding and w > 0 else 'bm25-only',
                w, query)
            return self.browse(rows)

        # 12.5: ÄRLIGT TOMT. Ingen create_date desc-fallback — en fråga
        # utan träff ska vara tom, inte returnera de senaste koncepten som
        # om de vore svar.
        in_scope = self.search_count(domain)
        _logger.info(
            'OKF search gave 0 hits (mode=%s, query=%.60s, scope=%s, %d concepts in scope, vector=%s)',
            'hybrid' if embedding and w > 0 else 'bm25-only',
            query, scope or '-', in_scope,
            'ja' if embedding else 'nej')
        return self.browse([])


    # ════════════════════════════════════════════
    # visible_to() — användarvänd sökning (dms-global-search D2)
    # ════════════════════════════════════════════

    @api.model
    def _visible_owner_pairs(self, user=None):
        """De (scope, owner_id) par som `user` får söka i.

        EN sanning om vad en användare ser. `visible_to()` söker per par;
        inget annat får gissa samma sak på egen hand.

        Paret är alltid explicit. `_okf_search` kastar på scope utan ägare
        (odoo-mind-memory-scope-isolation), och det skyddet är funktionen —
        en global sökning ska vara globalt NÅBAR, aldrig globalt SCOPAD.

        Returnerar en lista av tupler, aldrig tom: company-paret finns alltid
        för en inloggad användare.
        """
        user = user or self.env.user
        pairs = []

        # 1. Company — det delade lagret för AKTIV company. Cross-company är
        #    en hård gräns (D1 Non-Goals): en multi-company-användare ser den
        #    aktiva companyn, inte unionen.
        if user.company_id:
            pairs.append(('company', user.company_id.id))

        # 2. Personal — användarens egna minnen.
        pairs.append(('personal', user.id))

        # 3. Coworker — de medarbetare användaren ÄGER (chat_user_id).
        #    Läses ur ai.coworker, gissas aldrig. En bot-ägd coworker hör
        #    alltså inte till någon människa, vilket är meningen: dess minne
        #    är isolerat.
        Coworker = self.env['ai.coworker'].sudo()
        owned = Coworker.search([('chat_user_id', '=', user.id)])
        for coworker in owned:
            pairs.append(('coworker', coworker.id))

        return pairs

    @api.model
    def visible_to(self, query, user=None, limit=20, semantic=False, **kw):
        """Sök allt `user` får se. Vidgar aldrig ett scope.

        Det här är den användarvända ingången (dms-global-search D2). Den
        löser upp användarens (scope, ägare)-par via `_visible_owner_pairs()`
        och anropar `_okf_search()` EN gång per par, sedan slås resultaten
        samman.

        Varför per par och inte en UNION över scopes: `_okf_search` räknar
        sin `score` i SQL per anrop. Att slå ihop i Python håller
        fusionsformeln på ETT ställe. En UNION hade krävt att vikterna
        applicerades utanför queryn — alltså formeln duplicerad, och två
        ställen att få fel på. Priset är tre till fem frågor i stället för
        en; alla är indexerade och BM25-only, så summan är ensiffrig ms.

        `semantic=False` är default (D3): `_okf_search` dokumenterar att ett
        embedding-anrop är 20 s × 3 försök — upp till 60 s för en sökning när
        providern hänger. För en sökruta är det oanvändbart. Anroparen väljer
        explicit när den vill betala.

        Returnerar en recordset sorterad på score, dedupad per
        (scope, ägare, concept_key) — samma dedup som `_okf_search` gör internt,
        men nödvändig igen eftersom samma koncept kan nås via två par.
        """
        user = user or self.env.user
        if not query or not query.strip():
            return self.browse([])

        pairs = self._visible_owner_pairs(user)
        if not pairs:
            return self.browse([])

        # Varje par får samma limit: det är det totala antalet vi vill ha,
        # inte per par. Ett par som ger 20 träffar får inte tränga ut ett
        # annat pars enda träff — därför söker vi brett och klipper sist.
        per_pair = max(limit, 20)

        merged = self.browse([])
        for scope, owner_id in pairs:
            hits = self._okf_search(
                query, scope=scope, owner_id=owner_id,
                limit=per_pair, user=user, semantic=semantic, **kw)
            if hits:
                merged |= hits

        if not merged:
            return self.browse([])

        # Dedup per (scope, ägare, concept_key) — `_latest_per_key()` gör
        # exakt det, och ägaren ingår i nyckeln (okf-owner-and-access-scoping
        # D7). Samma koncept kan alltså nås via två par utan att kollapsa.
        merged = merged._latest_per_key()

        # Sortering: `_okf_search` sorterar internt per anrop, men samman-
        # slagningen tappar den ordningen. Vi sorterar på `create_date` —
        # scoren är inte jämförbar mellan par (olika kandidatmängder ger
        # olika ts_rank-skala), och att låtsas annat vore att rangordna på
        # en enhet som inte finns. `create_date` är också det `_okf_search`
        # själv faller tillbaka på i icke-hybrid-grenen.
        merged = merged.sorted(lambda r: r.create_date or r.id, reverse=True)
        return merged[:limit]


    @api.model
    def _okf_owner_label(self, concept, user=None):
        """En läsbar ägarbadge: Company / Personal / coworker-namn.

        Svarar på "varför ser jag det här?" — frågan EFTER "vad är det?".

        Ingen ensure_one(): anropas av visible_to_grouped på en TOM
        model-recordset med konceptet som argument. Metoden läser allt ur
        ``concept``, aldrig ur ``self``.
        """
        if concept.scope == 'company':
            return _('Company')
        if concept.scope == 'personal':
            return _('Personal')
        if concept.scope == 'coworker':
            return concept.owner_coworker_id.name or _('Coworker')
        return ''

    @api.model
    def _okf_source_action(self, concept, user=None):
        """En act_window mot källposten — eller None om den inte får läsas.

        Ett läsbart koncept betyder INTE att källposten är läsbar. Knappen får
        aldrig bli en väg runt record rules, därför prövas både modellrättighet
        och postregel innan actionen byggs (dms-global-search D4).

        Ingen ensure_one(): anropas av visible_to_grouped på en TOM
        model-recordset med konceptet som argument. ``self`` används bara för
        ``self.env``, vilket fungerar på en tom recordset.
        """
        ref = concept.source_ref or ''
        if ',' not in ref:
            return None
        model_name, _, rid = ref.rpartition(',')
        if not model_name or not rid.isdigit():
            return None
        if model_name not in self.env:
            # Modellen är avinstallerad — visa träffen utan länk.
            return None
        try:
            model = self.env[model_name].with_user(user or self.env.user)
            model.check_access_rights('read')
            record = model.browse(int(rid))
            record.check_access_rule('read')
            if not record.exists():
                return None
        except (AccessError, MissingError, ValidationError):
            return None
        return {
            'type': 'ir.actions.act_window',
            'res_model': model_name,
            'res_id': int(rid),
            'view_mode': 'form',
            'target': 'current',
            'name': concept.title or record.display_name,
        }

    @api.model
    def _okf_excerpt(self, concept, query, width=160):
        """Ett utsnitt ur sammanfattningen runt den matchande termen.

        Vi klipper i Python, inte i SQL: sammanfattningen är redan hämtad, och
        ett andra indexeringspass för att hitta träffen hade kostat mer än det
        smakar.

        Ingen ensure_one(): anropas av visible_to_grouped på en TOM
        model-recordset med konceptet som argument.
        """
        text = (concept.summary or '').strip()
        if not text:
            return ''
        lowered = text.lower()
        pos = lowered.find((query or '').lower())
        if pos < 0:
            return text[:width] + ('…' if len(text) > width else '')
        start = max(0, pos - width // 3)
        end = min(len(text), start + width)
        prefix = '…' if start > 0 else ''
        suffix = '…' if end < len(text) else ''
        return prefix + text[start:end].strip() + suffix

    @api.model
    def visible_to_grouped(self, query, user=None, limit=30, semantic=False,
                           **kw):
        """visible_to() grupperat för sökytan (dms-global-search D6).

        Klienten får aldrig veta vilka scopes som finns — den frågar och får
        ett svar som redan är filtrerat. All ägarupplösning, dedup och
        access-prövning ligger i `visible_to()` / `_okf_search()`.
        """
        user = user or self.env.user
        hits = self.visible_to(query, user=user, limit=limit,
                               semantic=semantic, **kw)
        if not hits:
            return []

        groups = {}
        for concept in hits:
            artifact = concept.artifact_type_id
            key = artifact.id if artifact else 0
            group = groups.setdefault(key, {
                'key': key,
                'label': artifact.name if artifact else _('Other'),
                'concepts': [],
            })
            group['concepts'].append({
                'id': concept.id,
                'title': concept.title or concept.concept_key or '',
                'excerpt': self._okf_excerpt(concept, query),
                'owner_label': self._okf_owner_label(concept, user=user),
                'action': self._okf_source_action(concept, user=user),
            })

        # Största gruppen först — den bär mest sannolikt svaret.
        return sorted(groups.values(),
                      key=lambda g: len(g['concepts']), reverse=True)

    @api.model
    def _okf_lookup_keys(self, concept_key):
        """Nycklar att söka på för en given concept_key (1.9, D6).

        Fyra nyckelformer finns (okf-owner-and-access-scoping D6):

            '<modell>,<id>'                      basnyckel
            '<modell>,<id>,<lang>'               språksuffix
            '<modell>,<id>,user.<uid>'           ägarsuffix
            '<modell>,<id>,user.<uid>,<lang>'    båda

        Äldre rader kan ha basnyckeln `'<modell>,<id>'` (från tiden före
        språk- OCH ägarstödet). För att en befintlig kedja ska fortsätta —
        i stället för att en ny startas — returnerar vi basnyckeln UTÖVER
        den givna nyckeln när det finns suffix.

        Utan detta skulle varje språk- eller ägarmedveten omskrivning av en
        gammal rad skapa ett parallellt koncept i stället för version 2.

        Leden skiljs åt av `user.`-prefixet: `user.7` är ett ägarled,
        `sv_SE` är ett språkled. Ett ägarled följt av ett språkled ger
        basnyckeln de två första leden.
        """
        if not concept_key:
            return [concept_key]
        parts = concept_key.split(',')
        # Basnyckeln är alltid de två första leden: '<modell>,<id>'.
        # (Modellnamn innehåller inget komma; id:t är ett heltal.)
        if len(parts) >= 3 and parts[2]:
            base = '%s,%s' % (parts[0], parts[1])
            if base != concept_key:
                return [concept_key, base]
        return [concept_key]

    def _owner_domain(self, owner_vals):
        """Domän för ägarkolumnen ur ett `_okf_owner_vals()`-dict (D7).

        Används av `_okf_upsert` så att två ägares koncept under samma
        `concept_key` aldrig förväxlas. Utan detta hittar A:s indexering
        B:s rad och skriver version 2 av B:s koncept — en tyst
        korsanvändarskrivning som inte kastar något fel.
        """
        domain = []
        for field in ('owner_company_id', 'owner_user_id',
                      'owner_coworker_id'):
            value = (owner_vals or {}).get(field)
            if value:
                domain.append((field, '=', value.id
                               if hasattr(value, 'id') else value))
        return domain

    def _latest_per_key(self):
        """Returnera senaste versionen per (scope, ägare, concept_key).

        Ägaren ingår i grupperingen (okf-owner-and-access-scoping D7):
        annars kunde två ägares kedjor under samma nyckel kollapsa till en
        rad, och den ena ägarens senaste version försvinna ur urvalet.
        """
        latest_ids = self._read_group(
            [('id', 'in', self.ids)],
            ['scope', 'owner_company_id', 'owner_user_id',
             'owner_coworker_id', 'concept_key'],
            ['id:max'],
        )
        ids = []
        for r in latest_ids:
            # Odoo 18 kan returnera dict eller tuple beroende på version
            if isinstance(r, dict):
                ids.append(r['id'])
            else:
                ids.append(r[-1])
        return self.browse(ids)

    # ════════════════════════════════════════════
    # Per-rad attribution (sektion 3)
    # ════════════════════════════════════════════
    @api.model
    def _validate_attribution(self, attribution):
        """Validera attribution-JSON-schemat (task 3.1).

        Schema: [{"line": int, "source_ref": str}, ...]
        - line: 1-baserat radnummer i summary
        - source_ref: t.ex. "res.partner,42"
        Returnerar (ok, error_msg).
        """
        if attribution is None or attribution is False:
            return True, None
        if isinstance(attribution, str):
            # Json-fält kan returnera sträng — normalisera
            try:
                import json
                attribution = json.loads(attribution)
            except (ValueError, TypeError):
                return False, 'attribution must be a JSON list'
        if not isinstance(attribution, list):
            return False, 'attribution must be a list'
        for item in attribution:
            if not isinstance(item, dict):
                return False, 'attribution items must be objects'
            if 'line' not in item or not isinstance(item.get('line'), int):
                return False, 'each attribution item needs an int line'
            if not item.get('source_ref'):
                return False, 'each attribution item needs a source_ref'
        return True, None

    @api.constrains('attribution')
    def _check_attribution(self):
        """Attribution måste följa schemat vid write."""
        for rec in self:
            ok, err = self._validate_attribution(rec.attribution)
            if not ok:
                _logger.warning('OKF attribution invalid: %r (type=%s)',
                                rec.attribution, type(rec.attribution).__name__)
                raise ValidationError(_('Invalid attribution: %s') % err)

    def _filter_attribution(self, visible_source_ids):
        """Returnera bara rader vars källa är synlig (task 3.2).

        visible_source_ids: dict {source_ref: True} för de källreferenser
        användaren har access till (från access-resolvern).

        Returnerar (visible_lines, hidden_count):
        - visible_lines: list av summary-rader (individuella rader)
        - hidden_count: antal rader som dolts
        """
        self.ensure_one()
        if not self.attribution:
            # Ingen attribution → konservativt: behandla som icke-synlig
            # (fallback, task 3.3) — men bara om vi vet att access krävs.
            # Enklast: alla rader med summary är synliga om conceptet
            # i sig är synligt; här returnerar vi summary-rader utan filter.
            return self.summary.split('\n') if self.summary else [], 0

        lines = self.summary.split('\n') if self.summary else []
        visible_lines = []
        hidden = 0
        for item in self.attribution:
            line_no = item.get('line', 0) - 1  # 0-baserat
            src = item.get('source_ref', '')
            if line_no < 0 or line_no >= len(lines):
                # Rad utanför summary → konservativt: dölj
                hidden += 1
                continue
            if visible_source_ids.get(src):
                visible_lines.append(lines[line_no])
            else:
                hidden += 1
        return visible_lines, hidden

    def _filter_attribution_conservative(self, visible_source_ids):
        """Fallback för rader utan tillförlitlig attribution (task 3.3).

        Rader som saknar attribution-entry behandlas konservativt:
        - Om conceptet har attribution och raden inte finns i attributionen
          → exkludera (osäker källa).
        - Om conceptet helt saknar attribution → synligt om conceptet är
          synligt (ingen per-rad-filtrering möjlig).
        """
        self.ensure_one()
        lines = self.summary.split('\n') if self.summary else []
        if not self.attribution:
            # FAIL-CLOSED (okf-owner-and-access-scoping D1): ett koncept utan
            # attribution har ingen prövbar källa — då går det inte att bevisa
            # att raden är läsbar. Tidigare returnerades HELA sammanfattningen
            # här, vilket läckte varje rad i ett koncept vars källor blandade
            # läsbar och hemlig data. Nu utelämnas raderna, och anroparen
            # loggar varför (D4).
            return [], len(lines)

        attributed_lines = {item.get('line') for item in self.attribution}
        visible_lines = []
        hidden = 0
        for idx, line in enumerate(lines):
            line_no = idx + 1
            if line_no not in attributed_lines:
                # Rad utan attribution → konservativt: dölj
                hidden += 1
                continue
            # Hitta källan för denna rad
            src = next(
                (item.get('source_ref') for item in self.attribution
                 if item.get('line') == line_no), '')
            if visible_source_ids.get(src):
                visible_lines.append(line)
            else:
                hidden += 1
        return visible_lines, hidden

    # ════════════════════════════════════════════
    # Access-resolver (sektion 4)
    # ════════════════════════════════════════════
    #: Nyckel för tidsdiagnostiken i `env.context`. Context är rätt plats:
    #: den följer anropet, krockar inte mellan samtidiga sökningar, och
    #: Odoo:s testramverk fäller inte ett context-värde som det fäller ett
    #: nytt klassattribut.
    TEMPORAL_DIAG_KEY = 'ai_okf_temporal_diag'

    def _okf_record_temporal_diag(self, diag):
        """Spara/läs tidsdiagnostiken för den senaste sökningen."""
        if diag is None:
            self.env.context = dict(self.env.context)
            self.env.context.pop(self.TEMPORAL_DIAG_KEY, None)
            return None
        ctx = dict(self.env.context)
        ctx[self.TEMPORAL_DIAG_KEY] = diag
        self.env.context = ctx
        return diag

    @api.model
    def _okf_normalize_links(self, links):
        """Läs `okf_links` oavsett form (okf-temporal-recall D9).

        Bakåtkompatibilitet utan datamigrering: en NAKEN sträng
        (`'project.project,7'`) läses som

            {'ref': s, 'kind': 'reference', 'date': None,
             'basis': 'explicit'}

        Skrivaren skriver alltid den nya formen; läsaren accepterar båda.
        Utan detta hade varje befintligt koncept tappat sina länkar i samma
        stund som indexet byggdes.
        """
        out = []
        for entry in links or []:
            if isinstance(entry, str):
                if ',' not in entry:
                    continue
                out.append({'ref': entry, 'kind': 'reference',
                            'date': None, 'basis': 'explicit'})
            elif isinstance(entry, dict):
                ref = entry.get('ref')
                if not ref:
                    continue
                out.append({
                    'ref': ref,
                    'kind': entry.get('kind') or 'reference',
                    'date': entry.get('date'),
                    'basis': entry.get('basis') or 'explicit',
                    'role': entry.get('role'),
                })
        return out

    @api.model
    def _okf_concepts_pointing_to(self, model, res_id, limit=20,
                                  user=None):
        """Vilka koncept pekar på `(model, res_id)`? (task 9.5)

        BAKÅTuppslaget som `okf_links` saknade: fältet går att läsa framåt
        (koncept → dess länkar), men utan index blir den omvända frågan en
        full tabellskanning — och halva frågan ("vilka mail hör till det
        här projektet?") går då inte att svara på.

        Använder GIN-indexet från migration 18.0.2.0.60:
        `okf_links::jsonb @> '[{"ref": "..."}]'`.

        Access-prövningen är densamma som sökningens: en rad användaren
        inte får läsa utesluts INNAN `limit` tillämpas, så en osynlig rad
        inte konsumerar en plats (samma asymmetriska klassning).
        """
        ref = '%s,%s' % (model, res_id)
        user = user or self.env.user
        sql = (
            'SELECT id FROM ai_okf_concept '
            'WHERE archived = false '
            # TVÅ FORMER, en fråga (D9). Nya länkar är objekt
            # (`{"ref": "..."}`), gamla är nakna strängar
            # (`"project.project,9"`). `@>` mot objektformen matchar inte
            # en sträng, så båda prövas — annars tappade bakåtuppslaget
            # varje koncept som indexerats före ändringen.
            #
            # UTTRYCKSINDEX, inte kolumnindex (mätt 2026-11-10).
            # `coalesce` behövs: kolumnen är NULL på alla 76 757 befintliga
            # rader (Odoo sätter inget DB-default för fields.Json — varken
            # `attribution`, `sources` eller `okf_links` har det).
            #
            # Ett RAKT kolumnindex på `okf_links` kan därför inte användas:
            # `NULL @> '[...]'` ger NULL, inte false, så GIN-indexet måste
            # hantera NULL-sidan — det gör det inte, och planeraren faller
            # tillbaka på Seq Scan.
            #
            # Uttrycksindexet `(coalesce(okf_links, '[]'))` matchar frågan
            # exakt och ger Bitmap Index Scan även med NULL-rader:
            #
            #   coalesce(okf_links,'[]') @> ...  -> Bitmap Index Scan
            #   okf_links @> ... (NULL-rader)    -> Seq Scan
            #
            # Migration 18.0.2.0.61 skapar uttrycksindexet.
            "  AND (coalesce(okf_links, '[]'::jsonb)"
            "       @> %(needle)s::jsonb"
            "    OR coalesce(okf_links, '[]'::jsonb)"
            "       @> %(needle_str)s::jsonb)")
        params = {
            'needle': json.dumps([{'ref': ref}]),
            'needle_str': json.dumps([ref]),
        }

        condition, cond_params = \
            self.env['ai.access.resolver']._source_ref_condition(
                user, self._okf_source_models())
        if condition is None:
            return self.browse()
        if condition:
            sql += ' AND ' + condition
            params.update(cond_params)

        sql += ' ORDER BY source_date DESC NULLS LAST, id DESC LIMIT %(lim)s'
        params['lim'] = limit
        try:
            self.env.cr.execute(sql, params)
            ids = [r[0] for r in self.env.cr.fetchall()]
        except Exception as e:  # noqa: BLE001
            _logger.warning(
                'OKF backwards link lookup failed (%s): %s', ref, e,
                exc_info=True)
            return self.browse()
        return self.browse(ids)

    def _okf_temporal_diag(self):
        """Vilket tidsfönster användes, och varför? (task 4.6)"""
        return self.env.context.get(self.TEMPORAL_DIAG_KEY) or {
            'from': None, 'to': None, 'direction': None,
            'source': 'none', 'unmatched': None}

    @api.model
    def _okf_source_models(self):
        """Källmodeller som faktiskt förekommer i koncepten (D3).

        Läses ur datan, inte ur en hårdkodad lista: en ny brygga ska inte
        behöva registrera sig någonstans för att access-prövningen ska
        täcka den. `DISTINCT` på prefixet före första kommat — modellnamn
        innehåller inget komma.

        **Endast `source_ref` med komma är en modellreferens.** En
        `source_ref` utan komma är en *ogenomskinlig referens* (t.ex. ett
        mails Message-ID, `<abc@host>`) som inte kan prövas mot någon
        modell. Utan detta filter blev hela Message-ID:n ett påhittat
        "modellnamn" → `env.get()` None → CLOSED → tom sökning för hela
        mail-arkivet. Ogenomskinliga referenser faller i stället till
        D4-nätet i `_source_ref_condition`.

        En modell som inte finns i `self.env` filtreras bort av
        klassningen (→ CLOSED, fail-closed).
        """
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("""
                    SELECT DISTINCT split_part(source_ref, ',', 1) AS model
                      FROM ai_okf_concept
                     WHERE source_ref IS NOT NULL
                       AND source_ref <> ''
                       AND source_ref LIKE '%,%'
                       AND archived = false
                """)
                return sorted(r[0] for r in self.env.cr.fetchall() if r[0])
        except Exception as e:  # noqa: BLE001
            _logger.warning(
                'OKF access: could not read the source models — empty list (fail-closed): %s', e)
            return []

    def _split_source_ref(self, source_ref):
        """Splitta 'res.partner,42' → ('res.partner', 42)."""
        if not source_ref or ',' not in source_ref:
            return None, None
        model, _, rid = source_ref.rpartition(',')
        try:
            return model.strip(), int(rid.strip())
        except (ValueError, TypeError):
            return None, None

    # ════════════════════════════════════════════
    # Workspace inbox / PARA (tasks 3.1-3.6)
    # ════════════════════════════════════════════

    @api.depends('owner_user_id', 'source_user_id')
    def _compute_is_my_memory(self):
        uid = self.env.uid
        for rec in self:
            rec.is_my_memory = bool(
                rec.owner_user_id.id == uid
                or rec.source_user_id.id == uid)

    def _search_is_my_memory(self, operator, value):
        """Sökfilter 'Mina minnen' — dynamiskt mot inloggad användare."""
        uid = self.env.uid
        want = (operator == '=' and value) or (operator == '!=' and not value)
        domain = ['|', ('owner_user_id', '=', uid),
                  ('source_user_id', '=', uid)]
        if want:
            return domain
        return ['!'] + domain

    @api.depends('owner_user_id', 'archived', 'para_ref_ids')
    def _compute_in_inbox(self):
        """Inbox = owned, not archived, not yet placed in PARA."""
        for rec in self:
            rec.in_inbox = bool(
                rec.owner_user_id and not rec.archived and not rec.para_ref_ids)

    @api.model
    def _search_in_inbox(self, operator, value):
        """Support domain ['in_inbox', '=', True] in the Inbox view."""
        placed = self.env['workspace.para.ref'].search(
            [('model', '=', 'ai.okf.concept')]).mapped('res_id')
        # owned, not archived, and (not placed OR operator semantics)
        base = [('owner_user_id', '!=', False), ('archived', '=', False)]
        if (operator == '=' and value) or (operator == '!=' and not value):
            if placed:
                return ['&'] + base + [('id', 'not in', placed)]
            return base
        if placed:
            return ['&'] + base + [('id', 'in', placed)]
        return [('id', 'in', [])]

    @api.model
    def create_from_mail(self, subject, body, from_email=None, from_name=None,
                         user=None, eml_data=None, source_ref=None):
        """Create a personal OKF concept from an incoming email (task 3.2).

        - Adress → res.partner (find/create; simple partner if unknown,
          is_company=False)
        - Grafkoppling: source_ref pekar på källan (mail.message-id)
        - eml-bilaga läggs på konceptet (en källa till sanningen)

        Returns the concept record.
        """
        user = user or self.env.user
        ArtifactType = self.env['ai.artifact.type']
        atype = ArtifactType.search([('name', '=', 'mail')], limit=1) or \
            ArtifactType.search([('name', '=', 'knowledge')], limit=1)
        if not atype:
            atype = ArtifactType.create({'name': 'mail'})

        partner = None
        if from_email:
            partner = self.env['res.partner'].search(
                [('email', '=ilike', from_email)], limit=1)
            if not partner:
                partner = self.env['res.partner'].create({
                    'name': from_name or from_email.split('@')[0],
                    'email': from_email,
                    'is_company': False,
                })

        title = subject or '(No Subject)'
        summary = body[:4000] if body else title
        sources = [{'resource': 'res.partner,%d' % partner.id,
                    'last_modified': fields.Datetime.now().isoformat(),
                    'usage_count': 1}] if partner else None

        concept = self._okf_upsert(
            atype, 'mail:%s' % (source_ref or title), summary,
            title=title, source_ref=source_ref or (
                'res.partner,%d' % partner.id if partner else None),
            sources=sources, owner_user_id=user.id,
            generated_by='process', status='draft')

        # eml-bilaga: en källa till sanningen, sparas som ir.attachment
        if eml_data:
            self.env['ir.attachment'].create({
                'name': (subject or 'email')[:120] + '.eml',
                'datas': eml_data,
                'mimetype': 'message/rfc822',
                'res_model': 'ai.okf.concept',
                'res_id': concept.id,
            })
        return concept

    def action_place_in_para(self, container_id):
        """Manuell inbox→PARA-placering (task 3.3).

        Skapar en workspace.para.ref som pekar på konceptet — konceptet
        skrivs aldrig (ADD-only).
        """
        self.ensure_one()
        container = self.env['workspace.para.container'].browse(container_id)
        if not container.exists():
            raise ValidationError(_('Container not found.'))
        existing = self.env['workspace.para.ref'].search([
            ('model', '=', 'ai.okf.concept'),
            ('res_id', '=', self.id),
            ('container_id', '=', container.id),
        ], limit=1)
        if existing:
            return existing
        return self.env['workspace.para.ref'].create({
            'container_id': container.id,
            'model': 'ai.okf.concept',
            'res_id': self.id,
            'concept_id': self.id,
        })

    def action_nudge_para(self):
        """AI-nudging (en gång, task 3.4): föreslår P/A-placering via
        mail.activity på konceptet. R/A (knowledge/archive) placeras
        automatiskt."""
        self.ensure_one()
        # redan nudgead?
        #
        # Sökningen måste matcha den aktivitetstyp som faktiskt skapas
        # nedan (`mail.mail_activity_data_todo`), inte en påhittad
        # 'AI Nudge'. Med fel namn hittades aldrig den befintliga
        # aktiviteten, och varje anrop skapade en ny — "en gång" var i
        # praktiken "varje gång" (mätt: mail.activity(60) vs (61)).
        existing = self.env['mail.activity'].search([
            ('res_model', '=', 'ai.okf.concept'),
            ('res_id', '=', self.id),
            ('activity_type_id', '=',
             self.env.ref('mail.mail_activity_data_todo').id),
            ('summary', '=', 'AI: organisera i PARA (projekt/area)?'),
        ], limit=1)
        if existing:
            return existing
        # Auto för knowledge → resource-container
        atype = self.artifact_type_id
        if atype.kind == 'knowledge':
            container = self.env['workspace.para.container'].search([
                ('user_id', '=', self.owner_user_id.id),
                ('kind', '=', 'resource'),
            ], limit=1) or self.env['workspace.para.container'].create({
                'user_id': self.owner_user_id.id,
                'name': 'Resources',
                'kind': 'resource',
            })
            return self.action_place_in_para(container.id)
        # Stale/retention → archive
        if self.archived or self.status == 'deprecated':
            container = self.env['workspace.para.container'].search([
                ('user_id', '=', self.owner_user_id.id),
                ('kind', '=', 'archive'),
            ], limit=1) or self.env['workspace.para.container'].create({
                'user_id': self.owner_user_id.id,
                'name': 'Archive',
                'kind': 'archive',
            })
            return self.action_place_in_para(container.id)
        # Omdöme → nudge (en gång, via mail.activity)
        try:
            return self.activity_schedule(
                'mail.mail_activity_data_todo',
                summary='AI: organisera i PARA (projekt/area)?',
                note='The concept is in your inbox. Place it in a project or an area to activate activity suggestions.',
                user_id=self.owner_user_id.id or self.env.uid,
            )
        except Exception:
            _logger.warning('PARA nudge activity_schedule failed', exc_info=True)
            return None

    @api.model
    def _resolve_visible_sources(self, concepts, user=None):
        """Resolve access per källa (task 4.2).

        Access-hierarki: ir.access (modellnivå) ∩ ir.rule (recordnivå)
        ∩ resolver-domäner (AND-filter). Odoos egna metoder är sanning.

        Returnerar dict: {concept_id: set(visible_source_refs)}
        och dict: {concept_id: dict(source_ref → bool synlig)}.
        """
        user = user or self.env.user
        # Exekveringskontext (task 4.4): automatisk = konfigurerad user,
        # aldrig systemuser. (Kron-kontexten sätter detta via context.)
        uid = user.id if user.id != self.env.ref('base.public_user').id \
            else self.env.context.get('okf_resolve_user_id', user.id)

        # Samla unika källreferenser per modell
        by_model = {}  # model -> {(res_id, concept_id)}
        for concept in concepts:
            refs = set()
            if concept.source_ref:
                refs.add(concept.source_ref)
            if concept.attribution:
                refs.update(a.get('source_ref') for a in concept.attribution
                            if a.get('source_ref'))
            if concept.sources:
                refs.update(s.get('resource') for s in concept.sources
                            if s.get('resource'))
            for src in refs:
                model, rid = self._split_source_ref(src)
                if model and rid:
                    by_model.setdefault(model, set()).add((rid, concept.id))

        result = {c.id: {} for c in concepts}
        _logger.info('OKF resolve: concepts=%d by_model=%r', len(concepts),
                     {k: sorted(v) for k, v in by_model.items()})

        for model_name, pairs in by_model.items():
            _logger.info('OKF resolve model=%s pairs=%d', model_name,
                         len(pairs))
            Model = self.env.get(model_name)
            if Model is None:
                # env.get() returnerar tom recordset för befintliga modeller
                # (tomma recordsets är falsy i Odoo!) — bara None = saknas
                _logger.info('OKF resolve model=%s NOT LOADED', model_name)
                continue
            # 1. ir.access (modellnivå)
            try:
                can_read = Model.with_user(uid).check_access_rights(
                    'read', raise_exception=False)
            except Exception as e:
                _logger.info('OKF resolve model=%s access-err %r', model_name, e)
                can_read = False
            if not can_read:
                _logger.info('OKF resolve model=%s NO ACCESS', model_name)
                # Inga källor av denna modell är synliga
                for rid, cid in pairs:
                    result[cid]['%s,%s' % (model_name, rid)] = False
                continue

            # 2. ir.rule (recordnivå) via batch-ORM-search
            #    (söken applicerar ir.rule i SQL — Odoos egen översättare)
            rids = sorted({rid for rid, _ in pairs})
            try:
                visible_ids = Model.with_user(uid).search(
                    [('id', 'in', rids)], order='id')
                visible_set = set(visible_ids.ids)
            except Exception as e:
                _logger.warning('OKF batch search failed for %s: %s',
                                model_name, e)
                visible_set = set()

            # 3. Resolver-domäner (AND-filter, aldrig breddare)
            #    sudo(): resolvern är konfiguration — domänen model_id.model
            #    triggar en ir.model-subquery som begränsade användare inte
            #    får läsa (AccessError annars).
            resolver = self.env['ai.access.resolver'].sudo().search([
                ('model_id.model', '=', model_name),
                ('active', '=', True),
            ], limit=1)
            follower_domain = owner_domain = None
            if resolver:
                follower_domain, owner_domain = resolver._get_domains(
                    user.with_user(uid))

            extra_filtered = set()
            if resolver and (follower_domain or owner_domain):
                # Batch-ORM med AND-domäner: synliga = ir.rule-synliga ∩ resolver-domäner
                combined = [('id', 'in', list(visible_set))]
                if follower_domain:
                    combined += follower_domain
                if owner_domain:
                    combined += owner_domain
                try:
                    extra_filtered = set(
                        Model.with_user(uid).search(combined, order='id').ids)
                    _logger.info('OKF resolve combined=%r → %r', combined,
                                 sorted(extra_filtered))
                except Exception as e:
                    _logger.warning('OKF resolver domain failed for %s: %s',
                                    model_name, e)
                    extra_filtered = visible_set

            final_visible = extra_filtered if resolver and (
                follower_domain or owner_domain) else visible_set

            # 4. Kanalmedlemskap (discuss-channel-rights).
            #
            # Ett Discuss-meddelande kopplas till sin kanal via
            # `model='discuss.channel'` + `res_id=<channel.id>` — det finns
            # ingen `channel_id` på mail.message i Odoo 18. En resolver-
            # domän kan därför inte uttrycka medlemskapet (den prövar
            # fält på SAMMA modell). Vi slår upp kanalen och prövar
            # medlemskapet via `channel_partner_ids`, som är sökbar
            # (`_search_channel_partner_ids` -> channel_member_ids.partner_id).
            #
            # Regeln är: ett koncept vars källa är ett Discuss-meddelande
            # är läsbart för kanalens medlemmar — och bara dem. Ett DM
            # (channel_type='chat') har två medlemmar; rättigheten är då
            # trivial men innehållet personligt (se design D-scope).
            if model_name == 'mail.message':
                final_visible = self._filter_by_channel_membership(
                    final_visible, uid)

            for rid, cid in pairs:
                result[cid]['%s,%s' % (model_name, rid)] = rid in final_visible
            _logger.info('OKF resolve model=%s visible_set=%s final=%s',
                         model_name, sorted(visible_set),
                         sorted(final_visible))

        return result

    @api.model
    def _filter_by_channel_membership(self, message_ids, uid):
        """Behåll bara meddelanden vars kanal användaren är medlem i.

        Meddelanden som inte hör till en Discuss-kanal (t.ex. chatter på
        en order) påverkas inte — de har redan prövats av ir.rule.

        Ett meddelande vars kanal inte kan slås upp (borttagen kanal)
        utesluts: en källa vi inte kan verifiera är inte läsbar.
        """
        if not message_ids:
            return message_ids
        Message = self.env['mail.message'].sudo()
        messages = Message.browse(list(message_ids)).exists()
        discuss_msgs = messages.filtered(
            lambda m: m.model == 'discuss.channel')
        if not discuss_msgs:
            # Inga Discuss-meddelanden kvar — men ett ID som inte finns
            # alls är en overifierbar källa och ska uteslutas, inte
            # släppas igenom. Bara de som faktiskt existerar och inte är
            # Discuss behålls.
            return set(messages.ids)

        channel_ids = set(discuss_msgs.mapped('res_id'))
        Channel = self.env['discuss.channel'].sudo()
        member_channels = set(Channel.search([
            ('id', 'in', list(channel_ids)),
            ('channel_partner_ids', 'in',
             [self.env['res.users'].browse(uid).partner_id.id]),
        ]).ids)

        visible = set(message_ids)
        for msg in discuss_msgs:
            if msg.res_id not in member_channels:
                visible.discard(msg.id)
        return visible

    def _get_visible_lines(self, visible_map, conservative=True):
        """Returnera synliga summary-rader per concept (task 4.3).

        visible_map: dict {concept_id: {source_ref: bool}}
        upptäckt = union, injektion = per-källa.
        """
        out = {}
        for concept in self:
            vis = visible_map.get(concept.id, {})
            # FYND (okf-owner-and-access-scoping, task 1.3): här byggdes
            # tidigare ett SET, men både `_filter_attribution` och
            # `_filter_attribution_conservative` anropar `.get(src)` på
            # argumentet. Ett set har ingen `.get()` → `AttributeError` så
            # fort ett koncept med attribution nådde hit. Det är därför
            # metoden aldrig kopplades in i produktionskoden: den kraschade
            # första gången den användes. Kontraktet är en dict
            # `{source_ref: True}` — samma form som `_resolve_visible_sources`
            # returnerar och som testerna skickar.
            visible_refs = {src: True for src, ok in vis.items() if ok}
            if conservative:
                lines, hidden = concept._filter_attribution_conservative(
                    visible_refs)
            else:
                lines, hidden = concept._filter_attribution(visible_refs)
            out[concept.id] = {
                'lines': lines,
                'hidden': hidden,
                'any_visible': bool(lines) or (not concept.attribution and
                                               visible_refs),
            }
        return out

    # ── Express: publicera tillbaka (task 6.3, 6.4) ──

    def action_publish_to_company(self, company_id=None):
        """Publicera personligt→company (task 6.3).

        Explicit only. Eftersom koncept är ADD-only skapas en ny
        company-scope-kopia med samma innehåll + attribution — inget
        ägarskifte i raden (raden är oföränderlig).
        """
        self.ensure_one()
        if self.scope != 'personal':
            raise ValidationError(_('Endast personliga koncept kan publiceras.'))
        company = self.env.company if not company_id else \
            self.env['res.company'].browse(company_id)
        existing = self.search([
            ('scope', '=', 'company'),
            ('concept_key', '=', self.concept_key),
            ('owner_company_id', '=', company.id),
        ], limit=1)
        if existing:
            return existing
        return self._okf_upsert(
            self.artifact_type_id, self.concept_key, self.summary,
            title=self.title, attribution=self.attribution,
            source_ref=self.source_ref, sources=self.sources,
            owner_company_id=company.id,
            generated_by='express', status='stable')

    def action_publish_to_channel(self, channel_id, message=None):
        """Publicera till Discuss-kanal (task 6.4)."""
        self.ensure_one()
        channel = self.env['discuss.channel'].browse(channel_id)
        if not channel.exists():
            raise ValidationError(_('Kanalen finns inte.'))
        body = message or self.summary or self.title or ''
        return channel.message_post(body=body, record_name=self.title)

    # ── Distill attribution rendering (task 4.1) ──

    def render_attribution_html(self):
        """Render summary with per-line clickable source links (task 4.1).

        - Rader med känd källa → klickbar länk till källan.
        - Rader utan källa → flaggas som osäker (⚠ uncertain).

        Returns HTML string suitable for widget='html' in the concept form.
        """
        self.ensure_one()
        summary_lines = (self.summary or '').split('\n')
        attrib = self.attribution or []
        # source_ref → line mapping
        by_line = {}
        for item in attrib:
            ln = item.get('line')
            src = item.get('source_ref')
            if ln is not None and src:
                by_line[int(ln)] = src

        html_parts = []
        for idx, line in enumerate(summary_lines, start=1):
            if not line.strip():
                continue
            src = by_line.get(idx)
            if src:
                html_parts.append(
                    f'<p>{line} <a href="#" '
                    f'onclick="return false;" '
                    f'title="Source: {src}" class="text-muted" '
                    f'style="font-size: 0.8em; text-decoration: underline; '
                    f'cursor: help;">⤴ {src}</a></p>')
            else:
                html_parts.append(
                    f'<p>{line} <span title="Source missing — uncertain line" '
                    f'class="text-warning" style="font-size: 0.8em;">'
                    f'⚠ uncertain</span></p>')
        if not html_parts:
            html_parts.append('<p><i>No summary yet.</i></p>')
        return '<div class="okf-attribution">' + ''.join(html_parts) + '</div>'

    # ════════════════════════════════════════════
    # ir.rule-pushdown + access-cache (tasks 4.7/4.9)
    # ════════════════════════════════════════════
    @api.model
    def _get_ir_rule_domain(self, model_name, user=None):
        """Odoos effektiva ir.rule-domän för användaren (task 4.7).

        Använder Odoos egen översättare — ingen PL/pgSQL-återskapning av
        check_access_rule.
        """
        user = user or self.env.user
        Model = self.env.get(model_name)
        if not Model:
            return []
        try:
            return self.env['ir.rule']._compute_domain(
                model_name, mode='read')
        except Exception as e:
            _logger.warning('OKF ir.rule domain failed for %s: %s',
                            model_name, e)
            return []

    @api.model
    def _build_sql_where(self, model_name, user=None):
        """Bygg SQL-where från ir.rule via _where_calc (task 4.7).

        Returnerar (where_sql, params) eller (None, []) om ingen domän.
        """
        user = user or self.env.user
        domain = self._get_ir_rule_domain(model_name, user)
        if not domain:
            return None, []
        Model = self.env[model_name]
        try:
            query = Model._where_calc(domain)
            from odoo.osv import expression
            where_clause, params = query.get_sql()
            return where_clause, params
        except Exception as e:
            _logger.warning('OKF _where_calc failed for %s: %s',
                            model_name, e)
            return None, []

    @api.model
    def _invalidate_access_cache(self):
        """Ogiltigförklara access-cachen (task 4.9).

        Anropas via hook på ir.rule/followers/groups-ändringar — mycket heta
        vägar (`mail.followers` skrivs vid varje prenumeration).

        Räknaren bumpas under ett RADLÅS. En läs-modifiera-skriv (get_param +
        set_param) är en kapplöpning: två workers läser samma värde och skriver
        tillbaka det, och PostgreSQL avbryter den ena med "could not serialize
        access due to concurrent update" (Odoos set_param uppdaterar via en
        VALUES-join, som inte kan omvärderas vid en samtidig uppdatering).
        Låset serialiserar bumpen: den väntande transaktionen läser det
        committade värdet (READ COMMITTED) i stället för att krascha.

        Felet fortplantade sig tidigare upp i anroparens write() och gav 500
        på AI-endpoints (ledningssystem 2026-10-07, 67 ggr/dygn, spridda över
        hela arbetsdagen).

        LÅSET ÄR ETT ADVISORY-LÅS, INTE `SELECT ... FOR UPDATE` (mätt
        2026-12-17). `FOR UPDATE` tar ett RADLÅS på `ir_config_parameter`-
        raden — en GLOBAL rad som varje OKF-körning rör. En transaktion som
        håller låset (t.ex. en lång indexerings-cron som väntar på en LLM-
        sammanfattning) blockerar därmed VARJE annan worker som råkar bumpa
        räknaren, och en väntande transaktion som redan läst raden dör med
        "could not serialize access due to concurrent update" (REPEATABLE
        READ — Odoos isolationsnivå).

        `pg_advisory_xact_lock` serialiserar bumpen på samma sätt men tar
        INGET radlås: ingen annan transaktion som bara läser raden (Odoos
        parameter-cache, `get_param`) blir blockerad eller dör. Låset släpps
        automatiskt vid COMMIT/ROLLBACK (xact-varianten).
        """
        icp = self.env['ir.config_parameter']
        key = 'okf.access_cache_version'
        try:
            with self.env.cr.savepoint():
                # Samma serialisering som radlåset gav, men utan att låsa
                # raden för andra läsare. Låsnyckeln är en hash av parameterns
                # namn, så varje parameter får sin egen kö.
                self.env.cr.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
                self.env.cr.fetchone()
                self.env.cr.execute(
                    "SELECT value FROM ir_config_parameter "
                    "WHERE key = %s", (key,))
                row = self.env.cr.fetchone()
                try:
                    current = int(row[0]) if row and row[0] else 0
                except (TypeError, ValueError):
                    current = 0
                icp.set_param(key, str(current + 1))
        except pg_errors.SerializationFailure as e:
            # RADLÅSET RÄCKER INTE ENSAMT (mätt 2026-10-25). `FOR UPDATE`
            # serialiserar bumpen, men den kan ändå dö: en transaktion som
            # REDAN läst raden tidigare i samma transaktion (Odoos
            # parameter-cache, `get_param`) får "could not serialize access
            # due to concurrent update" när en annan worker hunnit committa
            # emellan. PostgreSQL tillåter inte att en sådan transaktion
            # läser om raden — den måste rullas tillbaka.
            #
            # Det gör inget: räknaren är en OGILTIGFÖRKLARING, inte data.
            # Nästa bump (eller nästa läsning efter commit) ser det nya
            # värdet. Att kasta vidare hade fällt anroparens write — det var
            # precis vad som gav 500 på AI-endpoints (67 ggr/dygn).
            _logger.info(
                'OKF: %s was bumped by another transaction — skipping this time (%s)', key, e)
            return False
        except Exception as e:
            # En cache-ogiltigförklaring får ALDRIG fälla anroparens write:
            # hookarna sitter på mail.followers/ir.rule/res.groups.
            _logger.warning('OKF: kunde inte bumpa %s: %s', key, e)
            return False
        return True

    @api.model
    def _get_access_cache_version(self):
        """Nuvarande cache-version (ogiltigförklaringsräknare)."""
        return self.env['ir.config_parameter'].get_param(
            'okf.access_cache_version', '0')

    # ════════════════════════════════════════════
    # Legacy-migrering (tasks 6.1–6.5)
    # ════════════════════════════════════════════
    @api.model
    def action_migrate_legacy(self):
        """Migrera legacy-modeller till ai.okf.concept (körs manuellt
        från dashboard eller via migration 1.13 vid uppgradering).

        6.1 company.memory → company-scope
        6.2 personal.memory → personal-scope
        6.3 ai.memory med quest_id → coworker-scope
        6.4 company.memory.category → ai.artifact.type
        6.5 legacy read-only-flagga
        """
        results = []

        # 6.1 — ai.company.memory
        Company = self.env['ai.company.memory'] if \
            'ai.company.memory' in self.env else None
        if Company is not None and hasattr(Company, 'content'):
            n = 0
            for mem in Company.search([]):
                key = 'ai.company.memory,%s' % mem.id
                if self.search_count([('concept_key', '=', key),
                                      ('scope', '=', 'company')]):
                    continue
                atype = None
                if mem.category_id and hasattr(mem.category_id,
                                               'artifact_type_id'):
                    atype = mem.category_id.artifact_type_id
                self._okf_upsert(
                    artifact_type=atype or 'knowledge',
                    concept_key=key,
                    summary=mem.content or '',
                    title=(mem.content or key)[:80],
                    source_ref=key,
                    owner_company_id=mem.company_id.id or self.env.company.id,
                    generated_by='migration',
                )
                n += 1
            results.append('company.memory: %s' % n)

        # 6.2 — ai.personal.memory
        Personal = self.env['ai.personal.memory'] if \
            'ai.personal.memory' in self.env else None
        if Personal is not None and hasattr(Personal, 'content'):
            n = 0
            for mem in Personal.search([]):
                if not mem.user_id:
                    continue
                key = 'ai.personal.memory,%s' % mem.id
                if self.search_count([('concept_key', '=', key),
                                      ('scope', '=', 'personal')]):
                    continue
                self._okf_upsert(
                    artifact_type='learning',
                    concept_key=key,
                    summary=mem.content or '',
                    title=(mem.content or key)[:80],
                    source_ref=key,
                    owner_user_id=mem.user_id.id,
                    generated_by='migration',
                )
                n += 1
            results.append('personal.memory: %s' % n)

        # 6.3 — ai.memory med quest_id → coworker
        Memory = self.env['ai.memory']
        # ai.memory har en FAISS-hjälpmetod som skuggar ORM:ts search —
        # använd base-sökningen via _search för att komma åt ORM:en
        mem_ids = Memory._search([('quest_id', '!=', False)])
        n = 0
        for mid in mem_ids:
            mem = Memory.browse(mid)
            key = 'ai.memory,%s' % mem.id
            if self.search_count([('concept_key', '=', key),
                                  ('scope', '=', 'coworker')]):
                continue
            self._okf_upsert(
                artifact_type=mem.artifact_type_id or 'learning',
                concept_key=key,
                summary=mem.content or '',
                title=mem.name or key,
                source_ref=key,
                owner_coworker_id=mem.quest_id.id,
                generated_by='migration',
            )
            n += 1
        results.append('ai.memory(coworker): %s' % n)

        # 6.4 — ai.company.memory.category → ai.artifact.type
        Category = self.env['ai.company.memory.category'] if \
            'ai.company.memory.category' in self.env else None
        if Category is not None:
            n = 0
            for cat in Category.search([]):
                name = cat.name or cat.category
                existing = self.env['ai.artifact.type'].search(
                    [('name', '=', name)], limit=1)
                if not existing:
                    self.env['ai.artifact.type'].create({
                        'name': name,
                        'kind': 'knowledge',
                        'bridge_module': 'ai_agent_core',
                        'group_ids': [(6, 0, cat.group_ids.ids)]
                        if hasattr(cat, 'group_ids') else [(6, 0, [])],
                    })
                    n += 1
            results.append('categories: %s' % n)

        # 6.5 — legacy read-only
        self.env['ir.config_parameter'].sudo().set_param(
            'okf.legacy_readonly', 'True')
        results.append('legacy: read-only')
        return '; '.join(results)

    # ════════════════════════════════════════════
    # System prompt-injektion från OKF (tasks 7.1/7.4)
    # ════════════════════════════════════════════
    @api.model
    def _okf_build_system_prompt_block(self, scope, owner_id,
                                       query=None, max_chars=2000,
                                       artifact_type_ids=None,
                                       user=None, include_level1=True,
                                       injection_level='summary_and_key',
                                       semantic_weight=None, limit=None,
                                       hybrid=True, semantic=None):
        """Bygg Hermes-kompatibel system prompt-block från ai.okf.concept.

        Nivåordning (task 7.4):
          Level 2 — Management Summary (först, viktigast)
          Level 3 — Strategy (näst)
          Level 1 — Indexerad data via _okf_search (sist)
          Level 0 — Råmaterial (endast full)

        Access via _resolve_visible_sources (ir.access ∩ ir.rule ∩
        resolver-domäner).

        Args:
            scope (str): company|personal|coworker
            owner_id (int): id för ägaren i scope
            query (str, optional): Sökfråga för Level 1
            max_chars (int): Max tecken totalt
            artifact_type_ids (list, optional): Begränsa till artefakttyper
            user (res.users, optional): Access-kontext
            include_level1 (bool): Inkludera indexerad data
            injection_level (str): summary_only|summary_and_key|full
                - summary_only → L2+L3 (komprimerad, ingen L1/L0)
                - summary_and_key → L2+L3+L1 (default)
                - full → L2+L3+L1+L0
            semantic_weight (float, optional): Vikt för vektorsignalen i L1.
                None → `_okf_search`:s default (0.7). Kommer från
                medarbetarens sökstrategi (fas 13.10).
            limit (int, optional): Max antal L1-koncept. None → 10.
            hybrid (bool): Slå samman vektor- och textsignalen (fas 12).
            semantic (bool, optional): Skickas vidare till `_okf_search`.
                None → läs `ai_agent_core.injection_semantic` (default False).
                Injektionen går i request-tråden, och ett synkront
                embedding-anrop (20 s × 3 försök) kan blockera workern i upp
                till 60 s per scope. BM25 räcker för injektionens syfte.

        Returns:
            str: Formatterad block eller tom sträng
        """
        user = user or self.env.user
        domain = [
            ('scope', '=', scope),
            ('archived', '=', False),
        ]
        if scope == 'company':
            domain.append(('owner_company_id', '=', owner_id))
        elif scope == 'personal':
            domain.append(('owner_user_id', '=', owner_id))
        elif scope == 'coworker':
            domain.append(('owner_coworker_id', '=', owner_id))
        if artifact_type_ids:
            domain.append(('artifact_type_id', 'in', artifact_type_ids))

        atype_names = {a.name: a.id for a in
                       self.env['ai.artifact.type'].search([])}

        # Level 2 — Management Summary
        mgmt_concepts = self.search(domain + [
            ('concept_key', 'ilike', 'mgmt_summary%'),
        ], order='id desc')
        if not mgmt_concepts:
            # Fallback: artifact type 'mgmt_summary' eller 'strategy'
            mgmt_concepts = self.search(domain + [
                ('artifact_type_id.name', '=', 'mgmt_summary'),
            ], order='id desc')

        parts = []
        injected_ids = []  # för lineage: koncept som faktiskt injiceras
        budget = max_chars
        mgmt_block = self._format_concept_block(
            mgmt_concepts._latest_per_key(), budget // 2, 'MANAGEMENT SUMMARY',
            user=user)
        if mgmt_block:
            parts.append(mgmt_block)
            budget -= len(mgmt_block)
            injected_ids.extend(mgmt_concepts._latest_per_key().ids)

        # Level 3 — Strategy
        strategy_concepts = self.search(domain + [
            ('artifact_type_id.name', 'in', ['strategy', 'knowledge']),
        ], order='id desc', limit=10)
        if not strategy_concepts:
            strategy_concepts = self.search(domain + [
                ('concept_key', 'ilike', 'strategy%'),
            ], order='id desc', limit=10)
        strategy_block = self._format_concept_block(
            strategy_concepts._latest_per_key(), max_chars // 2, 'STRATEGY',
            user=user)
        if strategy_block:
            parts.append(strategy_block)
            injected_ids.extend(strategy_concepts._latest_per_key().ids)

        # Level 2b — Personligt: vem användaren är och vart de är på väg
        # (D6). Kriteriet är TYP, inte innehåll — annars blir det en
        # LLM-dom som kan flippra mellan körningar. Bara två typer lyfts:
        #   - artifact_type 'roll' → L2 (vem användaren är)
        #   - artifact_type 'goal' → L2 (vart de är på väg)
        #
        # FYND (test 2026-10-14): `status` på ai.okf.concept är
        # draft/stable/deprecated — INTE active/completed (de
        # tillhör ai.personal.goal). Ett OKF-koncept för ett mål skapas
        # bara för mål med active=True (_index_user_goals), så ett
        # icke-deprecated 'goal'-koncept ÄR ett aktivt mål. Att filtrera på
        # status='active' här hade tystat regeln helt.
        if scope == 'personal':
            personal_l2 = self.search(domain + [
                ('artifact_type_id.name', 'in', ['roll', 'goal']),
                ('status', 'not in', ['deprecated']),
            ], order='id desc', limit=10)
            personal_l2 = personal_l2._latest_per_key()
            if personal_l2:
                p_block = self._format_concept_block(
                    personal_l2, max_chars // 4, 'PERSONLIGT', user=user)
                if p_block:
                    parts.append(p_block)
                    injected_ids.extend(personal_l2.ids)

        # Level 1 — Indexerad data via _okf_search
        want_l1 = injection_level in ('summary_and_key', 'full')
        if want_l1 and include_level1 and query:
            if semantic is None:
                # Injektionens semantik är opt-in (D7): anropet är synkront
                # och körs i request-tråden. Default av — se docstring.
                semantic = self.env['ir.config_parameter'].sudo().get_param(
                    'ai_agent_core.injection_semantic', 'False') == 'True'
            search_results = self._okf_search(
                query, scope=scope, owner_id=owner_id,
                artifact_type_ids=artifact_type_ids,
                limit=limit or 10, user=user, hybrid=hybrid,
                semantic_weight=semantic_weight, semantic=semantic)
            if search_results:
                # D6: koncept som redan lyfts till L2 ska inte injiceras en
                # andra gång i L1 — samma budget, dubbel kostnad.
                if scope == 'personal' and personal_l2:
                    _l2_ids = set(personal_l2.ids)
                    search_results = search_results.filtered(
                        lambda r: r.id not in _l2_ids)
                l1_block = self._format_concept_block(
                    search_results, max_chars // 3, 'RELEVANT KUNSKAP',
                    user=user)
                if l1_block:
                    parts.append(l1_block)
                    injected_ids.extend(search_results.ids)

        # Level 0 — Råmaterial (endast full)
        if injection_level == 'full':
            raw = self.search(domain + [
                ('artifact_type_id.name', '=', 'raw'),
            ], order='create_date desc', limit=3)
            if raw:
                raw_block = self._format_concept_block(
                    raw._latest_per_key(), max_chars // 3, 'RAW MATERIAL',
                    user=user)
                if raw_block:
                    parts.append(raw_block)
                    injected_ids.extend(raw._latest_per_key().ids)

        # Lineage: concept_injected (session → koncept) när sessionen känd
        session_id = self.env.context.get('ai_lineage_session_id')
        if session_id and injected_ids and 'ai.lineage.link' in self.env:
            Lineage = self.env['ai.lineage.link']
            for cid in dict.fromkeys(injected_ids):
                Lineage._add_edge(
                    'concept_injected',
                    f'ai.coworker.session,{session_id}',
                    f'ai.okf.concept,{cid}')

        if not parts:
            return ''
        return '\n\n'.join(parts)

    def _format_concept_block(self, concepts, max_chars, header_label,
                              user=None):
        """Formatera OKF-koncept till prompt-block (access-filtrerad)."""
        if not concepts:
            return ''
        concepts = concepts._latest_per_key()
        visible = self._resolve_visible_sources(concepts, user=user)
        # Radnivå: bara de rader vars källa är prövad och läsbar får injiceras.
        # `_get_visible_lines` fanns tidigare men anropades ALDRIG i
        # produktionskoden — bara från ett test. Utan den kopplingen kunde en
        # blandad sammanfattning (läsbar + hemlig källa) injiceras i sin helhet
        # (okf-owner-and-access-scoping D1).
        visible_lines = concepts._get_visible_lines(visible)
        entries = []
        chars = 0
        for c in concepts:
            # Access: om konceptet har källreferenser och inga är synliga → skippa
            refs = []
            if c.source_ref:
                refs.append(c.source_ref)
            if c.attribution:
                refs.extend(a.get('source_ref') for a in c.attribution
                            if a.get('source_ref'))
            if c.sources:
                refs.extend(s.get('resource') for s in c.sources
                            if s.get('resource'))
            # FAIL-CLOSED (D1): ett saknat prövningsresultat är INTE synligt.
            # `vis.get(r, True)` tolkade en oprövad källa som synlig — den
            # enda av de tre läckagen som var en verklig läcka, inte bara ett
            # fel svar.
            vis = visible.get(c.id, {})
            if refs:
                if not any(vis.get(r, False) for r in refs):
                    _logger.info(
                        'OKF injection: removes %s,%s (sources invisible: %s)',
                        c._name, c.id, sorted(refs)[:3])
                    continue
            else:
                # Ingen källhänvisning alls → ingen källa att pröva. Avför.
                _logger.info(
                    'OKF injection: removes %s,%s (no source reference)',
                    c._name, c.id)
                continue
            # Radnivå-filtreringen: använd bara de läsbara raderna.
            row = visible_lines.get(c.id) or {}
            lines = row.get('lines')
            if lines:
                content = '\n'.join(lines)
            elif row.get('any_visible'):
                content = c.summary or c.title or ''
            else:
                _logger.info(
                    'OKF injection: removes %s,%s (no readable lines, %s hidden)', c._name, c.id, row.get('hidden', 0))
                continue
            if chars + len(content) > max_chars:
                break
            entries.append(content)
            chars += len(content)

        if not entries:
            return ''
        content = '\n§ '.join(entries)
        pct = min(100, int(chars / max_chars * 100)) if max_chars else 0
        header = f"{header_label} [{pct}% — {chars:,}/{max_chars:,} chars]"
        separator = '═' * 46
        return f"{separator}\n{header}\n{separator}\n{content}"

    @api.model
    def _okf_backfill_batch_size(self):
        """Efterfyllnadens batchstorlek (konfigurerbar, 1..OKF_EMBED_BATCH_MAX).

        `cron.task._run` anropar metoden utan argument, så utan denna
        parameter vore storleken en hårdkodad konstant i koden. Risken är
        verklig: 20 per 30 min = 960/dygn, medan 13 147 koncept stod
        pending (mätt 2026-12-15). Parametern gör att driften kan sänka
        takten igen utan att deploya.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.okf_backfill_batch_size',
            str(OKF_EMBED_BATCH_MAX))
        try:
            return max(1, min(OKF_EMBED_BATCH_MAX, int(raw)))
        except (TypeError, ValueError):
            return OKF_EMBED_BATCH_MAX

    def _okf_backfill_embed(self, provider, model, chunk):
        """Embedda en chunk — dela i halvor om providern avvisar batchen.

        FYND 2026-12-15 i drift: 64 texter gav HTTP 400 "Too many tokens
        overall, split into more batches." (mistral-embed). Den gamla vägen
        föll då tillbaka på ett anrop PER KONCEPT — 64 anrop i rad, och
        18 hann igenom innan kvoten tog slut.

        Dela i stället batchen på hälften (64 → 32 → 16 …) tills den går
        igenom, eller vi är nere på en text — då är det ett riktigt radfel
        och raden lämnas `pending`.

        En 429 är hela kvotens svar: då avbryts körningen direkt i stället
        för att halvera vidare.

        Returns:
            (vectors, rate_limited, ok_size): vectors i samma ordning som
            chunk; `ok_size` är den storlek som faktiskt gick igenom (så
            nästa chunk kan börja där i stället för att pröva 64 igen).
        """
        texts = [text for _c, text in chunk]
        try:
            # `model` skickas INTE: `_get_embedding_batch` använder då hela
            # kedjan (`_embedding_model_chain()`), inte bara den första.
            vectors = provider._get_embedding_batch(
                inputs=texts, input_type='search_document')
        except Exception as e:  # noqa: BLE001
            _logger.warning(
                'OKF backfill: batch-embedding misslyckades (%s texter): %s',
                len(chunk), e)
            vectors = None

        if provider._embedding_rate_limited():
            return [None] * len(chunk), True, len(chunk)

        # `_get_embedding_batch` SÄLJER inte felet uppåt: den loggar och
        # returnerar `[None] * n`. En lista av None är TRUTHY och har rätt
        # längd — så `vectors and len(...) == len(chunk)` räknade en
        # avvisad batch som lyckad. Det var felet 2026-12-15: 64 koncept
        # gav HTTP 400 och körningen rapporterade "0 av 64 fick vektor"
        # utan att halvera. En lyckad batch har en vektor i varje post.
        if vectors and len(vectors) == len(chunk) and any(vectors):
            return vectors, False, len(chunk)

        if len(chunk) == 1:
            # En enda text och batchen gick inte: försök enskilt en sista
            # gång. Blir det inget är raden ett riktigt fel, inte en för
            # stor batch.
            vector = provider._get_embedding(
                input=texts[0], input_type='search_document')
            if provider._embedding_rate_limited():
                return [None], True, 1
            return [vector], False, 1

        mid = len(chunk) // 2
        _logger.info(
            'OKF backfill: batch avvisad för %s texter — delar i %s + %s',
            len(chunk), mid, len(chunk) - mid)
        left, limited, ok = self._okf_backfill_embed(
            provider, model, chunk[:mid])
        if limited:
            return left + [None] * (len(chunk) - mid), True, ok
        right, limited, _ok = self._okf_backfill_embed(
            provider, model, chunk[mid:])
        return left + right, limited, ok

    @api.model
    def _okf_cron_backfill_embeddings(self, batch_size=None):
        """Efterfyllnad av saknade vektorer (okf-recall-path fas 3.3).

        Flyttad hit från `ai.memory` (okf-mixin, 2026-09-22): den fyller
        vektorer på `ai.okf.concept` och är OKF:s egen efterfyllnad — den
        råkade bara bo på RAG-modellen (därför heter konstanten
        `EMBEDDING_DIM` — samma konstant, samma modul.)

        Plockar koncept vars `embedding_state` inte är 'ready' och försöker
        skapa vektorn. Idempotent: lyckade rader markeras 'ready' och plockas
        aldrig upp igen; misslyckade lämnas i sin markering.

        VARFÖR EN EGEN CRON: koncept skrivna innan embeddings fungerade har
        en tom vektorkolumn. Utan efterfyllnad kräver varje sådan rad en
        manuell åtgärd — och utan `embedding_state` går det inte att skilja
        "aldrig försökt" från "försökt och misslyckats".

        TRE EGENSKAPER SOM GÖR ATT KÖN RÖR SIG (okf-embedding-backfill-batch):

        - **Superseded-rader plockas inte upp.** De kan aldrig bli aktuella
          igen; förut åt de hela fönstret (850 rader med id lägre än alla
          aktuella → samma 20 rader varje körning).
        - **Ett batch-anrop per chunk** i stället för ett anrop per koncept
          (20 anrop × 1,75 s = 35 s → ett anrop). En avvisad chunk DELAS i
          halvor (`_okf_backfill_embed`), och nästa chunk börjar på den
          storlek som gick igenom.
        - **En 429 avbryter körningen.** Rate limit är en egenskap hos kvoten,
          inte hos raden; resten lämnas till nästa tick.

        Avsiktligt utan tung logik: tunga saker händer i `_produce_embedding`
        som REDAN körs via `_okf_upsert` på nya koncept. Denna cron räddar
        bara eftersläntrare.

        BATCHSTORLEKEN (2026-12-15): cron.task anropar metoden UTAN argument
        (`_run` gör `method()`), så en hårdkodad default är enda ratten —
        och 20 per 30 min = 960/dygn räckte inte för 13 000 eftersläntrare.
        Standard är nu OKF_EMBED_BATCH_MAX (64 — samma tak som
        `_get_embedding_batch` tål, mätt i drift: 20 texter = 1,7 s), och
        parametern `ai_agent_core.okf_backfill_batch_size` kan sänka den
        utan deploy.
        """
        if batch_size is None:
            batch_size = self._okf_backfill_batch_size()

        pending = self.search([
            ('embedding_state', 'in', ('pending', 'failed')),
            ('archived', '=', False),
            ('status', '!=', 'superseded'),
        ], limit=batch_size, order='id asc')

        if not pending:
            return 0

        provider = self.env['ai.provider']._embedding_provider()
        if not provider:
            _logger.warning(
                'OKF backfill: no provider that can embed — %s concepts still waiting', len(pending))
            return 0

        # Providerns EGNA modell — inte den hårdkodade konstanten.
        #
        # FYND på social 2026-09-23: `DEFAULT_EMBEDDING_MODEL` är
        # 'text-embedding-3-small', som inte finns i Bifrosts modellista.
        # Anropet routades till en trial-nyckel som inte svarar: 3 × 20 sek
        # = 60 sek per koncept. Med 118 pending-koncept blev backfill-cronen
        # två timmar lång — och höll `ir_cron`-låset.
        #
        # Providerns fält (`embedding_model`) är den enda sanningen;
        # `_effective_embedding_model()` läser det med fallback.
        model = provider._effective_embedding_model()

        # Tom text kostar inget anrop: markera 'skipped' innan batchen byggs.
        todo = []
        for concept in pending:
            text = ' '.join(filter(None, [concept.title, concept.summary])).strip()
            if not text:
                concept.write({'embedding_state': 'skipped'})
                continue
            todo.append((concept, text))

        if not todo:
            return 0

        filled = 0
        # Chunkstorleken börjar i taket och SJUNKER till den storlek som
        # providern faktiskt tog (FYND 2026-12-15: mistral-embed avvisar
        # 64 texter med "Too many tokens overall"). Att pröva 64 igen för
        # varje chunk kostar ett HTTP 400-anrop varje gång.
        chunk_size = OKF_EMBED_BATCH_MAX
        start = 0
        while start < len(todo):
            chunk = todo[start:start + chunk_size]
            vectors, rate_limited, ok_size = self._okf_backfill_embed(
                provider, model, chunk)
            chunk_size = max(1, ok_size)
            start += len(chunk)
            if rate_limited:
                _logger.warning(
                    'OKF backfill: provider rate limited (429) — stopping '
                    'this run, %s of %s concepts vectorised',
                    filled, len(todo))
                break

            for (concept, _text), vector in zip(chunk, vectors):
                if not vector:
                    # Lämna som pending — nästa körning försöker igen.
                    continue

                if not provider._validate_embedding(vector, model=model,
                                                    dim=EMBEDDING_DIM):
                    # Fel dimension: markera 'failed' så den kräver tillsyn.
                    concept.write({'embedding_state': 'failed'})
                    continue

                # Koncept-raden är en spegel (en rad per nyckel sedan
                # 2026-10-26): vektorn skrivs in på raden via _okf_upsert.
                #
                # `source_text` skickas INTE med flit. Efterfyllnaden lägger
                # till en vektor — det är en genuin ändring av raden, även om
                # sammanfattningen är identisk.
                owner = self._okf_owner_for_concept(concept)
                self._okf_upsert(
                    artifact_type=concept.artifact_type_id or 'learning',
                    concept_key=concept.concept_key,
                    summary=concept.summary,
                    title=concept.title,
                    source_ref=concept.source_ref,
                    entities=concept.entities,
                    generated_by='backfill',
                    embedding=vector,
                    force_new_version=True,
                    **owner
                )
                filled += 1

        _logger.info('OKF efterfyllnad: %s av %s koncept fick vektor',
                     filled, len(pending))
        return filled

    @api.model
    def _okf_owner_for_concept(self, concept):
        """Plocka ut ägar-argumenten från ett koncept för _okf_upsert.

        _okf_upsert kräver exakt ett ägarfält — inte ett browse-id.
        """
        if concept.owner_company_id:
            return {'owner_company_id': concept.owner_company_id.id}
        if concept.owner_user_id:
            return {'owner_user_id': concept.owner_user_id.id}
        if concept.owner_coworker_id:
            return {'owner_coworker_id': concept.owner_coworker_id.id}
        return {'owner_company_id': self.env.company.id}

    # ════════════════════════════════════════════
    # ÄGAR-ÅTGÄRDEN (okf-smart-buttons)
    # ════════════════════════════════════════════

    #: Modeller som kan ÄGA ett koncept → ägarfältet på ai.okf.concept.
    #: Används av _okf_action_for_owner(). Ägande är inte samma sak som
    #: ursprung (source_ref): inlärning skriver koncept med en användare
    #: som ägare utan att användarposten var källan.
    OKF_OWNER_MODELS = {
        "res.company": "owner_company_id",
        "res.users": "owner_user_id",
        "ai.coworker": "owner_coworker_id",
    }

    @api.model
    def _okf_action_for_owner(self, model, res_id):
        """Öppna de koncept en post ÄGER (inte de som kom från den).

        Smartknapparna på res.users (Min profil), res.company
        (Företagsinställningar) och ai.coworker använder denna. Skillnaden
        mot `action_okf_show_concepts()` (som följer `source_ref`) är
        avsiktlig: en användares personliga koncept skrivs av inlärningen
        och har användaren som ägare — formulärposten var aldrig källan.

        Generisk med flit: ägarfrågan bor i kärnan, inte i tre modeller.
        Returnerar False för en modell som inte är en OKF-ägare, så
        anroparen kan avstå utan krasch.
        """
        owner_field = self.OKF_OWNER_MODELS.get(model)
        if not owner_field:
            return False
        try:
            res_id = int(res_id)
        except (TypeError, ValueError):
            return False
        if res_id <= 0:
            return False

        domain = [
            (owner_field, "=", res_id),
            ("archived", "=", False),
        ]
        count = self.search_count(domain)
        # `search_default_not_archived` (okf-smart-buttons F4.4): sökvyns
        # standardfilter är "Not Archived" i den globala åtgärden
        # (`action_ai_okf_concept`), men en act_window som returneras härifrån
        # ÄRVER inget context — utan flaggan öppnar knappen en lista där
        # arkiverade koncept syns, dvs. fler rader än räknaren visar.
        # Samma domän, samma filter: knappen och räknaren ska visa samma sak.
        return {
            "type": "ir.actions.act_window",
            "name": _("Odoo Mind: %s,%s") % (model, res_id),
            "res_model": "ai.okf.concept",
            "view_mode": "list,form",
            "domain": domain,
            "context": {
                "create": False,
                "search_default_not_archived": 1,
            },
            "target": "current",
            "help": _(
                "<p>%s concepts are owned by this record.</p>"
                "<p>Concepts are ADD-only and generated by the indexer — "
                "they are not edited by hand.</p>"
            ) % count,
        }
