# -*- coding: utf-8 -*-
"""ai.coworker — standalone, no LangGraph. Uses AgentLoop."""

import json, logging, re, uuid, base64, hashlib
from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError
from odoo import SUPERUSER_ID

_logger = logging.getLogger(__name__)

#: Senast injicerade skills per coworker-id (session-line-dimensions 3.4).
#: `_build_pi_instruction` fyller den, anroparen läser den direkt efter och
#: skriver listan på assistentraden. En dict och inte ett returvärde: varje
#: befintlig anropare förväntar en sträng, och en tuple hade brutit dem.
_INJECTED_SKILLS = {}


def _quest_is_accessible(quest, user):
    """Check if a user can access a quest via the web chat.

    Två vägar till åtkomst (A8):
      * `group_ids` — användaren delar minst en av coworkerns grupper.
      * `user_ids` — användaren är explicit uppräknad på coworkern.

    Tidigare prövades BARA `group_ids`. En coworker som delades med en
    enskild användare via `user_ids` (och saknade grupp) blev därför
    otillgänglig för just den användaren — medan en coworker UTAN både
    grupper och användare var öppen för alla. Båda felen kom från samma
    halva implementation.

    Semantik: tomma båda fälten = öppen för alla inloggade (oförändrat).
    """
    if user.has_group('base.group_system'):
        return True
    quest_groups = set(quest.group_ids.ids) if quest.group_ids else set()
    quest_users = set(quest.user_ids.ids) if quest.user_ids else set()
    if not quest_groups and not quest_users:
        return True
    if user.id in quest_users:
        return True
    # #if VERSION >= "19.0"
    user_grp = set(user.group_ids.ids)
    # #else
    user_grp = set(user.groups_id.ids)
    # #endif
    if quest_groups and (user_grp & quest_groups):
        return True
    return False


INIT_TYPES = [
    ('web_ui', 'Web Chat UI'),
    ('chat', 'Discuss — Private Chat'),
    ('channel', 'Discuss — Team Channel'),
    ('mail', 'Incoming Mail'),
    ('cron', 'Scheduled Action'),
    ('server_action', 'Server Action'),
    ('powerbox', 'Powerbox'),
    ('manual', 'Manual'),
    ('webhook', 'Webhook'),
    ('openai_api', 'External API (/ai/v1)'),
    ('watch', 'Watch — Data Change'),
    ('heartbeat', 'Heartbeat — Proactive'),
]

DEFAULT_AGENT_CREATOR_PROMPT = """You are a creative director designing AI agents for a Swedish workplace.
Create a memorable, slightly playful agent persona for the role: {topic}

Return ONLY a JSON object with these keys:
- name: a catchy Swedish-sounding name (e.g. "Moms-Magnus", "Bokslut-Britta")
- alias_name: short lowercase alias for @mentions (no spaces, e.g. "magnus")
- personality: 1-2 sentences describing character traits
- style: how the agent communicates
- values: guiding principles
- boundaries: what the agent must NOT do
- trigger_words: comma-separated keywords for routing
- avatar_description: visual description for an avatar

Keep it professional but with personality."""


class AICoworker(models.Model):
    _name = 'ai.coworker'
    _description = 'AI Medarbetare'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'sequence asc, name asc'

    name = fields.Char(required=True)
    sequence = fields.Integer(default=10)
    channel_alias = fields.Char(
        'Channel Alias (@mention)',
        help='Short name for @mentions in discuss channels. '
             'E.g. "redovisning" enables @redovisning in channels.',
        compute='_compute_channel_alias', inverse='_inverse_channel_alias',
        store=True)
    description = fields.Text(help='System prompt / medarbetarens syfte')
    sub_description = fields.Char('Short Description')

    # ── Kostnadskontext (session-cost-context, D9) ──────────────────────
    # Inställningar på coworkern: exakta frågan i dialogen + nyckel till
    # en registrerad resolver-strategi (hur res.partner hittas). Generiska
    # (domän-rent); strategierna registreras av bryggor (t.ex.
    # "project_partner" i project_ai). Alla openai_api-sessioner är
    # kostnadsbärande arbete — coworkern begär kontexten en gång per
    # session.
    cost_context_question = fields.Text(
        'Cost Context Question',
        help='The exact question the coworker asks in the dialogue when cost '
             'context is missing, e.g. "Which project does this work belong '
             'to? (or customer if there is no project)". Injected into the '
             'system prompt on openai_api runs.')
    cost_context_partner_strategy = fields.Char(
        'Partner Strategy (cost context)',
        help='Key of a registered resolver strategy that finds the res.partner '
             'for the session, e.g. "project_partner" (registered by '
             'project_ai). Future coworkers on other Odoo models can get '
             'their own strategies without a change in the core.')
    active = fields.Boolean(default=True)
    color = fields.Integer(default=lambda self: __import__('random').randint(1, 11))

    status = fields.Selection([
        ('draft', 'Draft'), ('active', 'Active'), ('done', 'Done'), ('error', 'Error'),
    ], default='draft')

    init_type = fields.Selection(INIT_TYPES, string='Initiation Type (deprecated)',
        compute='_compute_init_type', store=True,
        help='Automatically synced from the first active Initiation Type. '
             'Use init_type_ids for multi-type support.')

    # ── Multi-model binding ──
    model_ids = fields.Many2many('ir.model', 'ai_coworker_model_rel',
        'coworker_id', 'model_id', string='Target Models',
        help='Models this coworker can work with. For the powerbox, the slash '
             'command only appears on records of these models.')
    model_id = fields.Many2one('ir.model', string='Target Model (primary)',
        compute='_compute_model_id', store=True, readonly=False,
        help='First model in the Target Models list. Deprecated in favor of model_ids.')
    model_name = fields.Char(compute='_compute_model_name', store=True)
    filter_domain = fields.Char('Record Filter')

    agent_ids = fields.One2many('ai.coworker.agent', 'coworker_id', string='Agents')
    agent_count = fields.Integer(compute='_compute_agent_count')

    orchestration_mode = fields.Selection([
        ('single', 'Single Agent'),
        ('supervisor', 'Supervisor (Hidden Team)'),
        ('buzz', 'Buzz Workspace (Visible Team)'),
        ('linear', 'Linear Pipeline'),
        ('conference', 'Conference (Best Answer)'),
        ('automation', 'Automation'),
    ], string='Orchestration Mode', default='single',
        help='How multiple agents collaborate in this quest. '
             'Buzz makes agents visible as channel members.')

    orchestration_mode_help = fields.Char(
        'Orchestration Mode — explanation',
        compute='_compute_orchestration_mode_help', store=False, readonly=True,
        help='Short description of the selected orchestration mode (info only).')

    supervisor_model_id = fields.Many2one(
        'ai.model',
        string='Supervisor Model',
        help='Model used by the supervisor/router in Supervisor, Buzz and '
             'Conference modes. Left empty, the first agent model is used.',
    )

    @api.depends('orchestration_mode')
    def _compute_orchestration_mode_help(self):
        help_text = {
            'single': 'One agent does it all — a single assistant or specialist.',
            'supervisor': 'A hidden supervisor delegates to specialists and '
                          'synthesises the answer (invisible team).',
            'buzz': 'A visible team in a Discuss channel — agents with their '
                    'own identities that get @mentioned and cooperate.',
            'linear': 'Sequential pipeline — each agent answer becomes the next '
                      'agent prompt (ordered by sequence).',
            'conference': 'All agents get the same question — the best answer wins '
                          '(majority, confidence or synthesis).',
            'automation': 'Scheduled, headless execution without human '
                          'interaction (AUTO permission).',
        }
        for rec in self:
            rec.orchestration_mode_help = help_text.get(
                rec.orchestration_mode, '')

    conference_mechanism = fields.Selection([
        ('confidence', 'Confidence (highest wins)'),
        ('majority', 'Majority (vote)'),
        ('synthesis', 'Synthesis (LLM merges)'),
    ], string='Conference Mechanism', default='confidence',
        help='How conference mode picks the best answer (change '
             'ai-orchestration-tidy-up 7.3). Can be overridden per call via '
             'the conference_mechanism context key.')

    # ── Minne (agent-memory-governance: runtime-saning) ──
    memory_scopes = fields.Many2many(
        'ai.memory.scope', 'ai_coworker_memory_scope_rel',
        'coworker_id', 'scope_id', string='Memory Scopes',
        help='Which memories (company/personal/coworker) are injected for this '
             'AI Coworker. Seeded from identity on creation.')
    memory_level = fields.Selection([
        ('L0', 'L0 — Summary only'),
        ('L1', 'L1 — Summary + key'),
        ('L2', 'L2 — + strategy'),
        ('L3', 'L3 — Full'),
    ], string='Memory Level', default='L1',
        help='Extent per scope (inherited by links without a value of their own).')
    memory_profile = fields.Selection([
        ('hermes', 'Hermes — learning advisor'),
        ('balanced', 'Balanced'),
        ('session_only', 'Session-only'),
    ], string='Memory Profile', default='balanced',
        help='Quick start: fills in scopes/level. Identity memory_profile seeds '
             'this on creation.')

    # ── Sökstrategi (fas 13, okf-recall-path D7/D12) ────────────────────
    # Fälten styr HUR minnessökningen går till. De är satta på medarbetaren
    # och inte på anropet, eftersom de beskriver en persons 
    # arbetsstil: en detektiv vill ha bredd + hypoteser, en kirurg vill ha
    # fem precisa träffar.
    search_sources = fields.Many2many(
        'ai.search.source', 'ai_coworker_search_source_rel',
        'coworker_id', 'source_id', string='Search Sources',
        help='Which backends the search may query. Empty = none (session only).')
    search_strategy = fields.Selection([
        ('precision', 'Precision — few, safe hits'),
        ('balanced', 'Balanserad'),
        ('recall', 'Recall — broad, allow noise'),
        ('detective', 'Detektiv — brett + hypoteser'),
    ], string='Search Strategy', default='balanced',
        help='Mappar till (min_score, semantic_weight, limit). Se '
             '_search_strategy_weights().')
    hybrid_search = fields.Boolean(
        'Hybrid Search', default=True,
        help='Merge the vector and text signals in ONE query (phase 12). '
             'Off = the text signal only (BM25).')
    hybrid_semantic_weight = fields.Float(
        'Weight: Semantic Signal', default=0.7,
        help='How much the vector signal weighs against the text signal, '
             '0.0-1.0. Forced to 0 in operation when there is no vector — a '
             'weight without a signal only promotes every row equally.')
    graph_enrichment = fields.Boolean(
        'Graph Enrichment', default=False,
        help='Traverse the knowledge graph after concepts are found. Degrades '
             'with a warning if graph.executor does not answer.')
    graph_enrichment_hops = fields.Integer(
        'Graph Depth (hops)', default=1,
        help='Maximum number of hops from a found concept.')
    graph_enrichment_budget = fields.Integer(
        'Graph Budget (characters)', default=1500,
        help='Maximum characters the graph enrichment may add. Truncated '
             'nearest-first.')
    session_graph_enabled = fields.Boolean(
        'Graph in Session', default=False,
        help='Allow the graph to enrich session context too (more expensive).')

    # ── Tid som styrdon (okf-temporal-recall 4.2/5.1) ─────────────────
    #
    # Tiden är ett TREDJE styrdon vid sidan av trösklarna (filtrering) och
    # vikterna (ordning). Den påverkar bara ordningen — aldrig urvalet.
    # Därför är den avstängningsbar per medarbetare: en specialist som vill
    # ha "allt som matchar, oavsett när" ska kunna säga det.
    temporal_default_enabled = fields.Boolean(
        'Time Weighting', default=True,
        help='Let proximity in time influence the ranking. Mail defaults to '
             'the last 7 days and calendar to the next 7. On = hits near in '
             'time rank higher; off = the search behaves as before.')
    temporal_default_days = fields.Integer(
        'Time Window Override (days)', default=0,
        help='Override the artefact type default window with this many days. '
             '0 = use the type default (mail 7 days back, calendar 7 days '
             'forward).')

    # ── Relaterade objekt nära i tiden (okf-temporal-recall D11/D12) ──
    related_enrichment = fields.Boolean(
        'Related in Time', default=True,
        help='After the search, suggest related records (customer, project, '
             'task, note, meeting, mail) whose own date lies in the same '
             'window. Presented as SUGGESTIONS (basis="temporal") — never as '
             'established links, and never in place of the search result.')
    related_enrichment_limit = fields.Integer(
        'Related: max records', default=5,
        help='Maximum number of related records added to the answer context.')
    related_enrichment_budget = fields.Integer(
        'Related: budget (characters)', default=800,
        help='Maximum characters the related-records block may add. It has '
             'its own budget and never eats the memory blocks.')
    learning = fields.Selection([
        ('active', 'Active — learns from conversations'),
        ('passive', 'Passive — injects only, does not learn'),
    ], string='Learning', default='passive',
        help='Whether the coworker writes OKF concepts from conversations '
             '(Hermes learning).')

    memory_learning_direct = fields.Boolean(
        'Write Personal Memory Directly', default=False,
        help='Widens the trust gate: at hitl_threshold="high_risk" the coworker '
             'writes the personal scope DIRECTLY instead of queueing a '
             'proposal for approval. Also requires learning="active" — '
             'learning and write permission are two independent gates. The '
             'company scope always requires approval. Set by the hermes '
             'profile; can be turned off per coworker.')


    # ── Buzz workspace settings ──
    allow_auto_create_agents = fields.Boolean(
        'Auto-create Agents', default=True,
        help='Allow the coworker to proactively create new agents when needed.')
    max_auto_agents = fields.Integer(
        'Max Auto-created Agents', default=5,
        help='Hard limit on agents created automatically by this quest.')
    agent_creator_prompt = fields.Text(
        'Agent Creator Prompt',
        default=DEFAULT_AGENT_CREATOR_PROMPT,
        help='LLM prompt template for generating new agent personas.')

    # ── Buzz LLM routing settings ──
    buzz_use_llm_router = fields.Boolean(
        'Use LLM Router', default=False,
        help='Use AI to route messages in Buzz workspace (in addition to @mention and triggers).')
    buzz_a2a_max_depth = fields.Integer(
        'A2A Max Depth', default=3,
        help='Max agent-to-agent conversation depth in Buzz workspace.')

    # ── Supervisor settings ──
    max_iterations = fields.Integer(
        'Max Iterations', default=3,
        help='Maximum refinement rounds in supervisor task delegation.')
    min_confidence = fields.Float(
        'Min Confidence', default=0.8,
        help='Minimum confidence threshold for supervisor evaluation phase.')

    # ── Linear settings ──
    pass_full_history = fields.Boolean(
        'Pass Full History', default=False,
        help='Pass all previous agent outputs as context to next agent in linear pipeline.')

    # ── Multi-surface shadow session for Buzz workspaces ──
    buzz_channel_session_id = fields.Many2one(
        'ai.coworker.session', string='Buzz Channel Session',
        help='Shared web UI session that mirrors the linked Discuss channel.')

    # ── Orchestration helpers ──

    def _get_effective_orchestration_mode(self):
        """Return effective orchestration mode.

        `orchestration_mode` är den enda sanningen. Det gamla fältet
        `is_supervisor` togs bort 2026-10-29: det var readonly, synkades bara
        av en onchange (som aldrig körde vid dataimport) och läste därför
        alltid False i web-chatten — supervisor-läget aktiverades aldrig.
        """
        self.ensure_one()
        return self.orchestration_mode or 'single'

    def _ensure_orchestration_skill(self):
        """Se till att orchestration.supervisor-skillen är kopplad.

        Change ai-orchestration-tidy-up 6.1: skill-baserad supervisor är
        DEFAULT. Om coworkern är i supervisor-läge utan orchestration-skill
        kopplas standard-skillen automatiskt istället för att falla tillbaka
        till den hårdkodade SupervisorLoop-vägen.

        Returnerar recipe_text för den aktiva skillen ('' om ingen).
        """
        self.ensure_one()
        skill = self.skill_ids.filtered(
            lambda s: s.name and 'orchestration' in (s.name or '').lower())
        if skill:
            return skill[0].recipe_text or skill[0].improvement_guidance or ''
        default = self.env['ai.skill'].sudo().search(
            [('name', '=', 'orchestration.supervisor')], limit=1)
        if default:
            # Konkurrensskydd (2026-08-31): flera parallella körningar
            # (t.ex. webhook-utlösta diagnoser) kan anropa denna metod
            # samtidigt → Odoos transaktioner kolliderar i
            # ai_coworker_skill_rel ("could not serialize access due to
            # concurrent update") och abortar hela körningen. Savepoint +
            # retry gör kopplingen idempotent även under samtidiga anrop.
            import psycopg2
            linked = False
            for attempt in range(3):
                try:
                    with self.env.cr.savepoint():
                        self.sudo().write(
                            {'skill_ids': [(4, default.id, 0)]})
                    linked = True
                    break
                except psycopg2.errors.SerializationFailure:
                    if attempt >= 2:
                        _logger.warning(
                            'Orchestration skill link for %s failed even after '
                            'retries (serialization) — continuing without a '
                            'new link', self.name)
                        break
            _logger.info(
                'Auto-kopplade orchestration.supervisor till coworker %s '
                '(linked=%s)', self.name, linked)
            return default.recipe_text or default.improvement_guidance or ''
        return ''

    # Kanban images (related for efficient kanban display)
    partner_image_128 = fields.Binary(
        related='partner_id.image_128',
        inverse='_inverse_partner_image_128',
        readonly=False,
        string='Partner Image',
        help='Avatar from channel partner. Editable: an uploaded image is '
             'written on to the partner image_1920 (image_128 is '
             'recomputed).')

    # Ansiktslista (org-goal-integrity D8): `many2many_tags_avatar`-widgeten
    # bygger sin bild-URL som /web/image/<relation>/<id>/avatar_128, dvs. den
    # läser fältet `avatar_128` på relationen. `image_128` är syskonfältet
    # som avatar.mixin härleder avatar_128 från. Båda speglar
    # `partner_image_128` ovan (related mot res.partner, som ärver både
    # image.mixin och avatar.mixin). Utan `avatar_128` visar widgeten trasiga
    # bilder i stället för ansikten/initialer.
    image_128 = fields.Binary(related='partner_id.image_128',
                              string='Image 128')
    avatar_128 = fields.Binary(related='partner_id.avatar_128',
                               string='Avatar 128')

    def _inverse_partner_image_128(self):
        """Skriv en uppladdad partnerbild vidare till partnern.

        `partner_image_128` är `related='partner_id.image_128'` och saknade
        inverse — skrivningar fran formuläret accepterades men kastades bort,
        sa en uppladdad bild sparades aldrig. Vi skriver till image_1920
        (originalet); image_128/avatar_128 räknas om av image.mixin/avatar.mixin.
        """
        for rec in self:
            if rec.partner_id:
                rec.partner_id.image_1920 = rec.partner_image_128

    identity_id = fields.Many2one('ai.identity', string='Agent Identity',
        help='Select a template to create a personal copy for this quest. '
             'The copy evolves independently — template changes do NOT affect it.')

    # ── Identity auto-copy on selection ──

    @api.onchange('identity_id')
    def _onchange_identity_id(self):
        """When user selects a template identity, auto-create a copy.

        The copy lives independently — the quest's identity evolves
        separately from the original template. Same pattern as ai.coworker.skill.
        """
        if self.identity_id and self.identity_id.is_template:
            # Create a copy for this quest
            copy = self.identity_id.copy({
                'name': '%s — %s' % (self.identity_id.name, self.name or 'Quest'),
                'is_template': False,
                'template_id': self.identity_id.id,
                'scope': self.identity_id.scope,
            })
            self.identity_id = copy.id
            self._seed_memory_settings()
            return {
                'warning': {
                    'title': 'Identity copied',
                    'message': (
                        'A personal copy of "%s" was created for this quest. '
                        'The copy evolves independently of the original '
                        'template.'
                    ) % self.identity_id.name,
                }
            }

    def _seed_memory_settings(self):
        """Seeda minnesinställningar från identity (agent-memory-governance 2.4).

        - memory_profile + memory_scopes + memory_level från identitetens
          memory_profile
        - kopplingarnas block från agenternas egna identiteter
        Idempotent: skriver bara tomma fält, inga duplikat.
        """
        self.ensure_one()
        identity = self.identity_id
        if not identity:
            return
        scope_model = self.env['ai.memory.scope']
        code_to_scope = {s.code: s for s in scope_model.search([])}

        # memory_profile från identity. Fältet har default 'balanced', så
        # `not self.memory_profile` är alltid False vid create och
        # identitetens profil nådde aldrig fram. Samma fälla som
        # `memory_learning_direct` hade (se create): identitetens profil är
        # den auktoritativa vid skapande, coworkerns eget värde används bara
        # om det avviker från defaulten.
        if identity.memory_profile and (
                not self.memory_profile
                or self.memory_profile == 'balanced'):
            self.memory_profile = identity.memory_profile

        # learning från identity (om tom)
        if self.learning in (False, 'passive') and identity.learning == 'active':
            self.learning = 'active'

        # scopes från profilen
        if not self.memory_scopes:
            if identity.memory_profile == 'hermes':
                codes = ('company', 'personal', 'coworker')
                self.memory_level = self.memory_level or 'L1'
            elif identity.memory_profile == 'balanced':
                codes = ('company', 'coworker')
                self.memory_level = self.memory_level or 'L1'
            else:  # session_only
                codes = ()
                self.memory_level = self.memory_level or 'L0'
            self.memory_scopes = [(6, 0, [
                code_to_scope[c].id for c in codes if c in code_to_scope])]

        # kopplingarnas block från agentidentiteter (om tomma)
        for link in self.agent_ids:
            agent_identity = link.agent_id.identity_id
            if not agent_identity:
                continue
            if agent_identity.memory_profile == 'session_only':
                for scope in ('personal', 'company', 'coworker'):
                    if not getattr(link, 'block_%s' % scope):
                        link.write({'block_%s' % scope: True})
            elif agent_identity.memory_profile == 'balanced':
                if not link.block_personal:
                    link.block_personal = True

    cron_id = fields.Many2one('ir.cron', string='Scheduled Action',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, ondelete='cascade',
        help='Linked ir.cron — created automatically by _ensure_cron when Cron '
             'is ticked.')
    cron_interval_number = fields.Integer('Interval', default=1)
    cron_interval_type = fields.Selection([
        ('minutes', 'Minutes'), ('hours', 'Hours'),
        ('days', 'Days'), ('weeks', 'Weeks'), ('months', 'Months'),
    ], default='hours', string='Interval Unit')
    # Domain-widget för cron-filter (mönster från ai.memory: model_id + model_name)
    cron_model_id = fields.Many2one('ir.model', string='Cron Model',
        help='The model the cron filter (filter_domain) is built against.')
    cron_model_name = fields.Char(
        related='cron_model_id.model', string='Cron Model Name',
        readonly=True, store=True)
    cron_automation_id = fields.Many2one(
        'ir.cron', string='Schedule Action', readonly=True,
        compute='_compute_init_type_fields', store=False,
        help='Auto-created ir.cron for the Cron trigger (readonly).')
    server_action_automation_id = fields.Many2one(
        'ir.actions.server', string='Server Action (automation)', readonly=True,
        compute='_compute_init_type_fields', store=False,
        help='Auto-created ir.actions.server for the Server Action trigger '
             '(readonly).')
    server_action_model_id = fields.Many2one('ir.model', string='Server Action Model',
        help='The model the server action binds to (like cron_model_id).')
    server_action_model_name = fields.Char(
        related='server_action_model_id.model', string='Server Action Model Name',
        readonly=True, store=True)
    server_action_id = fields.Many2one('ir.actions.server', string='Server Action',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, ondelete='cascade',
        help='Linked ir.actions.server — created automatically when Server '
             'Action is ticked.')
    server_action_use_wizard = fields.Boolean('Show Prompt Wizard', default=False)

    channel_id = fields.Many2one('discuss.channel', string='Channel')
    # Ägaren för automatiska körningar (coworker-dispatch-owner D3).
    # Redigerbart med flit: en bot-user ger isolation och är rätt default,
    # men personligt minne tillhör människor — en människa kan sättas när
    # erfarenheten ska tillhöra en person.
    chat_user_id = fields.Many2one(
        'res.users', string='Owner (automatic runs)',
        help='Who owns the coworker automatic runs (cron, mail, watch, '
             'webhook)? The owner gets the session experience written to '
             'their personal memory. The default is the coworker bot user — '
             'it gives isolation. Set a human when the experience should '
             'belong to a person. The system user is never accepted.',
        ondelete='restrict')
    allow_trigger_words = fields.Boolean('Use Activation Words')
    chat_trigger_words = fields.Text('Activation Words')

    response_mode = fields.Selection([
        ('always', 'Always Respond'),
        ('mention', 'Only on @mention'),
        ('trigger', 'Trigger words only'),
    ], default='mention', string='Response Mode')
    channel_reply_mode = fields.Selection([
        ('public', 'Public (in channel)'),
        ('private', 'Private (direct message)'),
        ('thread', 'Thread reply'),
    ], default='public', string='Reply Mode')

    use_chat_history = fields.Boolean(default=True)
    use_company_info = fields.Boolean(default=True)
    use_personal_info = fields.Boolean(default=True)
    use_personal_lang = fields.Boolean(default=True)

    # ── Company Memory Injection ──
    inject_company_memory = fields.Boolean(
        string='Inject Company Memory', default=False,
        help='Include the company\'s shared memories in the system prompt.')
    inject_nudging = fields.Boolean(
        string='Enable Nudging', default=False,
        help='Enable proactive nudges via chatter activities and notifications.')
    company_memory_categories = fields.Many2many(
        'ai.company.memory.category',
        'ai_coworker_company_memory_category_rel',
        'coworker_id', 'category_id',
        string='Company Memory Categories',
        help='Limit company memory to specific categories.\n'
             'Leave empty to include all accessible categories.')
    company_memory_artifact_types = fields.Many2many(
        'ai.artifact.type',
        'ai_coworker_company_memory_artifact_type_rel',
        'coworker_id', 'artifact_type_id',
        string='Company Memory Artifact Types (OKF)',
        help='Limit OKF company memory to specific artifact types.\n'
             'Leave empty to include all accessible types (task 7.2).')
    use_time_context = fields.Boolean(default=True)
    chat_history_limit = fields.Integer(default=10)

    # ── Context Injection (ai-coworker-record-context) ──
    # Inställningarna bor nu på ai.coworker.init_type (en medarbetare kan
    # vara både DM-assistent och kanal-bot med olika behov). Fälten här är
    # related (readonly=False) för bakåtkompatibilitet — de läser/skriver
    # den AKTIVA init-typens värde. Utan aktiv init-typ faller de tillbaka
    # på sina egna defaultvärden.
    #
    # `use_chat_history`/`chat_history_limit` finns på BÅDA nivåerna och
    # läses nu från init-typen med coworkern som fallback (splitten som
    # annars gav tysta avvikelser).
    context_injection_enabled = fields.Boolean(
        'Enable Record Context', default=True)
    context_max_fields = fields.Integer('Max Context Fields', default=100)
    context_include_chatter = fields.Boolean(
        'Include Chatter History', default=True)
    context_chatter_limit = fields.Integer(
        'Chatter Message Limit', default=20)
    context_max_records = fields.Integer(
        'Max Records', default=20,
        help='Maximum number of records on a list view selection.')

    # Init-typens fältnamn → coworkerns motsvarande fältnamn.
    # Namnen skiljer sig: init-typen använder `ai_record_*`, coworkern
    # behåller de äldre `context_*` (bakåtkompatibilitet). Utan
    # mappningen letar uppslaget efter samma namn på båda nivåerna och
    # fallbacken blir alltid None.
    _AI_RECORD_SETTING_MAP = {
        'ai_record_injection_enabled': 'context_injection_enabled',
        'ai_record_max_fields': 'context_max_fields',
        'ai_record_include_chatter': 'context_include_chatter',
        'ai_record_chatter_limit': 'context_chatter_limit',
        'ai_record_max_records': 'context_max_records',
    }

    def _ai_record_setting(self, field_name, default=None):
        """Lös upp en rekordkontext-inställning: init_type → coworker.

        Init-typen vinner (den är per-kanal), coworkern är fallback.
        Returnerar `default` när ingen av dem har ett värde.

        Fältnamnen skiljer sig mellan nivåerna — se
        `_AI_RECORD_SETTING_MAP`. `field_name` anges med init-typens namn.
        """
        self.ensure_one()
        init = self.init_type_ids.filtered(
            lambda it: it.init_type in ('chat', 'channel') and it.enabled)[:1]
        if init and field_name in init._fields:
            val = init[field_name]
            if val not in (None, False, 0):
                return val
        coworker_field = self._AI_RECORD_SETTING_MAP.get(
            field_name, field_name)
        if coworker_field in self._fields:
            val = self[coworker_field]
            if val not in (None, False):
                return val
        return default

    debug = fields.Boolean('Debug Mode')

    company_id = fields.Many2one('res.company', default=lambda self: self.env.company)
    is_favorite = fields.Boolean('Favorite')

    # Access Control (quest-access-control)
    alias_name = fields.Char('Email Alias',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Local part of the email address — synced with the mail trigger')
    alias_display = fields.Char('Email Address', compute='_compute_alias_display',
        store=False, help='Full email address: alias@company-mail-domain')
    # ── Mail trigger-settings (speglar mail-init:en) ──
    mail_action = fields.Selection([
        ('reply', 'Reply to the email'),
        ('create_record', 'Create/update record'),
        ('process', 'Process with skills'),
        ('invoice_ai', 'Vendor Bill (AI)'),
    ], string='Mail Action', default='reply',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    mail_reply_delay = fields.Integer('Reply Delay (min)', default=0,
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    mail_target_model_id = fields.Many2one('ir.model', string='Target Model',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    mail_find_partner = fields.Boolean(
        'Find/create res.partner from sender', default=True,
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    mail_alias_ids = fields.One2many(
        'mail.alias', compute='_compute_mail_aliases', string='Mail-alias',
        store=False)
    manual_call_instructions = fields.Html(
        'Anropsinstruktioner (manual)',
        compute='_compute_manual_call_instructions', store=False)

    @api.depends('alias_name')
    def _compute_alias_display(self):
        # Företagets MAIL-domän — i första hand alias-domänen på själva
        # mail.alias, sedan mail.catchall.domain → company.alias_domain_name
        # → domänen i företagets email (info@example.com → example.com).
        for rec in self:
            mail = rec.init_type_ids.filtered(
                lambda it: it.init_type == 'mail')[:1]
            alias = mail.alias_id if mail else False
            company = rec.company_id or self.env.company
            domain = (
                (alias.alias_domain if alias else False)
                or self.env['ir.config_parameter'].sudo().get_param(
                    'mail.catchall.domain')
                or company.alias_domain_name
                or (company.email or '').split('@')[-1] or ''
            )
            rec.alias_display = (
                f'{rec.alias_name}@{domain}'
                if rec.alias_name and domain else rec.alias_name or False)

    def _compute_mail_aliases(self):
        for rec in self:
            mail = rec.init_type_ids.filtered(
                lambda it: it.init_type == 'mail')[:1]
            rec.mail_alias_ids = mail.alias_id if mail else False

    def _compute_manual_call_instructions(self):
        """Instruktioner för att anropa medarbetaren från kod (init manual)."""
        for rec in self:
            eid = rec.id
            # Föredra external-id (xmlid) — läsbar + stabil; fallback browse(id)
            ref = ''
            try:
                ext = rec.get_external_id().get(rec.id)
                if ext:
                    ref = f"env.ref('{ext}')"
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
            ref = ref or f"env['ai.coworker'].browse({eid})"
            code = (
                '# Example 1 — simple run (a session is created automatically)\n'
                f'result = {ref}.run("Your question here")\n'
                '\n'
                '# Example 2 — with your own session (tracked in Odoo Mind)\n'
                'sess = env["ai.coworker.session"].create({\n'
                f'    "coworker_id": {eid},\n'
                '    "status": "active",\n'
                '    "name": "My Task",\n'
                '})\n'
                f'result = {ref}.run("Your question here", session=sess)\n'
                '\n'
                '# Example 3 — server action code (runs on the selected records)\n'
                f'coworker = {ref}\n'
                'coworker.run("Analyse " + records.display_name, records=records)\n'
                '\n'
                '# NOTE: for tools that write (odoo_create/odoo_write) in automated flows:\n'
                f'result = {ref}.with_context(_ai_auto_approve=True).run("Your question")\n'
            )

            escaped = code.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            rec.manual_call_instructions = (
                '<div style="font-size:13px;line-height:1.5">'
                + f'<p><strong>Call {rec.name} from code</strong> — use one of the examples below:</p>'
                + '<pre style="background:#f5f5f5;padding:8px;border-radius:4px;font-size:12px;overflow:auto"><code>'
                + escaped + '</code></pre>'
                + f'<p><strong>Alternative call path:</strong> generic webhook '
                f'<code>POST /ai/webhook/{eid}</code> with Authorization: Bearer &lt;webhook_secret&gt; and a JSON payload.</p>'
                + '</div>'
            )

    def action_open_mail_alias(self):
        """Öppna mail-aliaset (mail.alias) för denna medarbetare."""
        self.ensure_one()
        mail = self.init_type_ids.filtered(
            lambda it: it.init_type == 'mail')[:1]
        if not mail or not mail.alias_id:
            return {
                'type': 'ir.actions.act_window_close',
            }
        return {
            'name': 'Mail-alias',
            'type': 'ir.actions.act_window',
            'res_model': 'mail.alias',
            'view_mode': 'form',
            'views': [[False, 'form']],
            'res_id': mail.alias_id.id,
            'target': 'new',
        }

    def action_test_mail_flow(self):
        """Öppna .eml-test-wizard:en för att testa mail-flödet med en fil.

        Användaren laddar upp en .eml-fil; wizard:en parsar den, skapar en
        session, lägger bilagor som bilagor + minnen och kör mail_action.
        """
        self.ensure_one()
        mail_it = self.init_type_ids.filtered(
            lambda it: it.init_type == 'mail' and it.enabled)[:1]
        if not mail_it or not mail_it.alias_id:
            raise UserError(
                'The mail trigger has no active alias. Turn on Mail under '
                'Triggers and save.')
        return {
            'name': 'Test the mail flow',
            'type': 'ir.actions.act_window',
            'res_model': 'ai.coworker.mail.test.wizard',
            'view_mode': 'form',
            'views': [[False, 'form']],
            'target': 'new',
            'context': {'default_coworker_id': self.id},
        }
    group_ids = fields.Many2many('res.groups', 'ai_coworker_group_rel', 'coworker_id', 'group_id', string='Access Groups')

    # Explicit användarlista (ai-agent-core-fault-remediation A8/6.3).
    # `group_ids` räcker inte när en coworker ska delas med EN person: att
    # skapa en grupp per person är administrativt orimligt, och utan detta
    # fält blev en coworker som delades via `user_ids` otillgänglig för just
    # den användaren. Tomt båda fälten = öppen för alla inloggade.
    user_ids = fields.Many2many(
        'res.users', 'ai_coworker_user_rel', 'coworker_id', 'user_id',
        string='Access Users',
        help='Users who may use this coworker even without a matching '
             'access group. Empty group_ids AND empty user_ids = open to all.')

    # Core loop migration
    use_core_loop = fields.Boolean('Use Core Loop', default=False)

    session_count = fields.Integer(compute='_compute_session_count')
    session_ids = fields.One2many('ai.coworker.session', 'coworker_id')
    session_object_count = fields.Integer(compute='_compute_session_object_count')

    # ── Odoo Mind (okf-smart-buttons) ──────────────────────────────────
    # Antal DISTINKTA konceptnycklar som denna medarbetare ÄGER (scope
    # `coworker`). Icke-lagrad: ai.okf.concept är ADD-only och skrivs av
    # indexeraren — en lagrad räknare hade krävt invalidering över
    # modellgränsen.
    okf_concept_count = fields.Integer(
        'Odoo Mind', compute='_compute_okf_concept_count',
        help='Number of distinct concept keys owned by this AI Coworker '
             '(scope coworker). Each key counts once — older versions and '
             'archived concepts are not counted.')

    @api.depends()
    def _compute_okf_concept_count(self):
        Concept = self.env['ai.okf.concept']
        for r in self:
            # Distinkta nycklar, inte rader: ett koncept i fem versioner är
            # ETT koncept. `_read_group` trycker DISTINCT ned till SQL.
            groups = Concept._read_group(
                [('owner_coworker_id', '=', r.id),
                 ('archived', '=', False),
                 ],
                ['concept_key'],
                ['__count'],
            )
            r.okf_concept_count = len(groups)

    def action_open_okf_owned_concepts(self):
        # Smartknapp: öppna de koncept medarbetaren ÄGER (scope coworker).
        # Namnet skiljer sig från res_config_settings.action_open_okf_concepts,
        # som öppnar ALLA koncept (Inställningar-blocket) — samma namn på
        # två olika frågor kolliderade i res.users-vyn (mätt 2026-09-28).
        self.ensure_one()
        return self.env['ai.okf.concept']._okf_action_for_owner(
            'ai.coworker', self.id)

    @api.depends('session_ids')
    def _compute_session_object_count(self):
        """Antal objekt sessionerna SKAPADE (session-object-lineage).

        Räknar `operation = 'created'` i `ai.coworker.session.object`. Modellen
        finns alltid i den här modulen — men knappen utelämnas i vyn om
        modellen saknas, så räknaren får aldrig visa en tyst nolla för en
        fråga som inte kan besvaras.
        """
        has_model = 'ai.coworker.session.object' in self.env
        for r in self:
            r.session_object_count = (
                self.env['ai.coworker.session.object'].search_count([
                    ('coworker_id', '=', r.id),
                    ('operation', '=', 'created'),
                ]) if has_model else 0)

    # Systemtoken tracking
    # Direct one2many on the stored `coworker_id` (18.0.1.335) instead of the
    # two-hop related `session_ids.session_line_ids` (coworker-form-performance
    # D2). A related one2many cannot be used as a depends trigger in a way
    # that avoids materialising every line, and it forces a join through the
    # session table. Same records, one hop.
    session_line_ids = fields.One2many(
        'ai.coworker.session.line', 'coworker_id',
        string='Session Lines',
        help='All message lines from all sessions of this coworker')
    session_line_count = fields.Integer(
        'System Tokens (month)', compute='_compute_session_line_count',
        help='System tokens for the current calendar month (1st to now), '
             'exklusive informativa rader.')
    started_mtokens = fields.Integer(
        'Started M Tokens', compute='_compute_started_mtokens',
        help='ceil(session_line_count / 1_000_000) — for billing')

    # All-time totals (for XMLRPC billing)
    #
    # `total_sys_tokens` är ett DERIVAT av raderna (systemtoken-calibration
    # D3). Det var tidigare ett inkrementellt fält som adderades per körning
    # (`self.total_sys_tokens += ...`), vilket gav två sanningar för samma
    # sak: fältet kunde driva iväg från `session_line_count` när en körning
    # passerade flera skrivvägar. Nu räknas det ur `token_sys` på raderna, så
    # det inte kan glida isär.
    # #if VERSION >= "18.0"
    # FÄLLAN (mätt 2026-11-21, T/51421): fältet var Integer (int4, tak
    # 2 147 483 647). "Allmän assistent" passerade 3,3 miljarder
    # systemtokens, så varje recompute skrev ett värde som inte fick plats —
    # "integer out of range" aborterade hela transaktionen och gav 500 även
    # i kanaler som inte rör budgeten. Float räcker: värdet är en summa, inte
    # ett exakt antal.
    total_sys_tokens = fields.Float(
        'Totalt systemtokens', compute='_compute_total_sys_tokens', store=True,
        help='All-time systemtoken consumption — the sum of token_sys over '
             'the coworker\'s session lines. Derived, never incremented.')
    # #else
    total_sys_tokens = fields.Float(
        'Totalt systemtokens', default=0,
        help='All-time systemtoken consumption. Incremented per session line.')
    # #endif
    # Float av samma skäl som total_sys_tokens ovan: en coworker som kör länge
    # passerar int4-taket (2 147 483 647) och då aborterar varje skrivning
    # hela transaktionen. Mätt 2026-11-21: högsta värdet var 70 M, men
    # "Allmän assistent" hade redan 3,4 miljarder systemtokens — samma fälla,
    # bara inte slagen till än. Se T/51421.
    total_input_tokens = fields.Float('Totalt input tokens', default=0)
    total_output_tokens = fields.Float('Totalt output tokens', default=0)

    # Last month (from monthly_summary, for XMLRPC billing)
    last_month_sys_tokens = fields.Integer(
        'Last Month System Tokens',
        compute='_compute_last_month', store=False,
        help='Systemtokens consumed last calendar month')

    # Cap enforcement (Horisont 2) — deterministisk spärr (budget-hard-cap D1)
    monthly_cap_mtokens = fields.Integer(
        'Monthly Cap (M system tokens)', default=0,
        help='0 = unlimited. Cap in millions of systemtokens.')
    daily_cap_mtokens = fields.Integer(
        'Daily Cap (M system tokens)', default=0,
        help='0 = unlimited. Cap in millions of system tokens per calendar day. '
             'Soft stop: the run is stopped but the post is not locked — '
             'the cap opens automatically the next day.')
    monthly_budget_soft = fields.Boolean(
        'Monthly Cap Is Soft', default=False,
        help='True = the monthly cap warns but does not stop runs (the cap '
             'opens automatically in the new month anyway). False = hard '
             'stop before the LLM call — requires a raised cap.')
    budget_warning = fields.Boolean(
        'Budget Warning', compute='_compute_budget_state', store=False,
        help='True when session_line_count >= cap x 0.8 (deterministic, '
             'derived from data).')
    budget_exhausted = fields.Boolean(
        'Budget Exhausted', compute='_compute_budget_state', store=False,
        help='True when session_line_count >= monthly_cap_mtokens x 1M '
             '(deterministic, derived from create_date on session lines — a '
             'new month or a raised budget opens automatically).')
    daily_budget_warning = fields.Boolean(
        'Daily Budget Warning', compute='_compute_budget_state', store=False,
        help='True when today usage >= daily_cap_mtokens x 0.8.')
    daily_budget_exhausted = fields.Boolean(
        'Daily Budget Exhausted', compute='_compute_budget_state', store=False,
        help='True when today usage >= daily_cap_mtokens x 1M. Soft stop — '
             'opens automatically at midnight.')
    daily_budget_used_mtokens = fields.Float(
        'Daily Budget Used (M tokens)',
        compute='_compute_budget_state', store=False,
        help='Sum of system tokens for the current calendar day, in millions.')
    monthly_used_mtokens = fields.Float(
        'Förbrukat denna månad (M systemtokens)',
        compute='_compute_budget_state', store=False,
        help='Σ token_sys på sessionens rader sedan månadens första dag. '
             'Samma summa som monthly_cap_mtokens jämförs mot — använd den '
             'här i texter, aldrig started_mtokens (som är all-time).')
    cap_notified_month = fields.Char(
        'Budget Notified Month (YYYY-MM)',
        help='Month when the budget notice/activity was last sent — once per '
             'month, no reset needed.')
    cap_notified_day = fields.Char(
        'Daily Budget Notified Day (YYYY-MM-DD)',
        help='Day when the daily budget notice was last sent — once per day.')


    # ── Burn rate & prognos (budget-burn-rate) ──
    burn_rate_mtokens_day = fields.Float(
        'Burn rate (M tokens/dag)', compute='_compute_burn_forecast',
        help='Moving average of system token usage per day (last 7 days), '
             'derived from session lines.')
    days_until_budget_empty = fields.Float(
        'Days Left', compute='_compute_burn_forecast',
        help='(monthly_cap_mtokens x 1M - session_line_count) / '
             'burn_rate_mtokens_day.')
    projected_empty_date = fields.Date(
        'Projected Empty Date', compute='_compute_burn_forecast',
        help='Today + days_until_budget_empty.')
    burn_rate_warning = fields.Boolean(
        'Burn Rate Warning', compute='_compute_burn_forecast',
        help='The burn rate would empty the monthly budget in < 20 days.')

    # Autonomi-panel (gap C5/F4, task 8.6) — endast systemtokens som valuta
    # (budget-hard-cap D8: budget_kr_monthly + max_actions_per_day begravda)

    hitl_threshold = fields.Selection([
        ('autonomous', 'Autonomous (no approvals)'),
        ('high_risk', 'Only high-risk actions need approval'),
        ('always', 'Always approval (HITL)'),
    ], string='HITL Threshold', default='high_risk',
        help='The coworker TRUST LEVEL — not the gate itself. The value is read '
             'by mechanisms that need to know how much the coworker may do on '
             'its own initiative: direct memory writes, the delegation '
             'requester trust, and the trust level reported for the '
             'coworker.\n\n'
             'It does NOT change what the permission gate allows — hard stops '
             '(odoo_call_method, odoo_unlink) need a human regardless of the '
             'value.\n\n'
             'The effect applies to UNATTENDED runs (cron, mail, watch, '
             'webhook, heartbeat). On interactive paths (web chat, Discuss, '
             'server action, powerbox, external API) the coworker asks for '
             'approval the same way regardless of this value.')

    # ── Coworker-katalog (gap A1/A3, task 8.7) ──
    example_prompts = fields.Text(
        'Example Prompts',
        help='Examples of how users can ask this coworker for help. Shown in '
             'the coworker catalog (per role).')

    @api.constrains('monthly_cap_mtokens')
    def _check_monthly_cap(self):
        for r in self:
            if r.monthly_cap_mtokens < 0:
                raise UserError(_('The monthly cap cannot be negative'))

    @api.depends('session_line_ids.token_sys',
                 'session_line_ids.create_date',
                 'monthly_cap_mtokens', 'daily_cap_mtokens')
    def _compute_budget_state(self):
        """Deterministisk budgetspärr (budget-hard-cap D1).

        Beräknar Σ token_sys i DATABASEN, inte genom att ladda raderna. Ny
        månad, nytt dygn eller höjd budget öppnar automatiskt — inget
        cron-beroende.

        Månadstaket är ett HÅRT stopp (run() returnerar utan LLM-anrop).
        Dagstaket är ett MJUKT stopp — samma effekt per körning, men det
        öppnas av sig självt vid midnatt utan åtgärd.

        FÄLLAN (mätt 2026-11-21): den tidigare implementationen itererade
        ``r.session_ids.session_line_ids`` och läste ``create_date`` per rad.
        För "Allmän assistent" (373 000 rader) betydde det att varje
        läsning av ett budgetfält laddade hela sessionshistoriken i
        recordset-cachen — MemoryError och 500 i varje kanal. Aggregeringen
        hör hemma i SQL: här laddas aldrig en enda rad.
        """
        from datetime import datetime, time
        import pytz

        # Datumgränser i ANVÄNDARENS tidszon. create_date lagras som
        # "naiv UTC" (timestamp without time zone), så gränserna måste
        # konverteras till naiv UTC innan de jämförs — annars är "idag" fel
        # i en till två timmar kring midnatt.
        tz_name = (self.env.context.get('tz')
                   or self.env.user.tz or 'UTC')
        try:
            tz = pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            tz = pytz.UTC
        today = datetime.now(tz).date()
        month_start = today.replace(day=1)

        def naive_utc(d):
            # Tidszonsmedveten midnatt -> naiv UTC (samma form som kolumnen).
            return tz.localize(datetime.combine(d, time.min)) \
                .astimezone(pytz.UTC).replace(tzinfo=None)

        month_start_utc = naive_utc(month_start)
        day_start_utc = naive_utc(today)

        for r in self:
            r.env.cr.execute(
                """
                SELECT
                    COALESCE(SUM(l.token_sys), 0),
                    COALESCE(SUM(l.token_sys) FILTER (WHERE l.create_date >= %s), 0)
                  FROM ai_coworker_session_line l
                  JOIN ai_coworker_session s ON s.id = l.session_id
                 WHERE s.coworker_id = %s
                   AND l.create_date >= %s
                """,
                (day_start_utc, r.id, month_start_utc),
            )
            # NULL i token_sys räknas som 0 — SUM hoppar över NULL, det är
            # samma sak som ``line.token_sys or 0`` i den gamla loopen.
            month_total, day_total = (int(v or 0) for v in r.env.cr.fetchone())

            month_cap = r.monthly_cap_mtokens * 1_000_000 if r.monthly_cap_mtokens else 0
            day_cap = r.daily_cap_mtokens * 1_000_000 if r.daily_cap_mtokens else 0
            r.budget_warning = bool(month_cap) and month_total >= month_cap * 0.8
            r.budget_exhausted = bool(month_cap) and month_total >= month_cap
            r.daily_budget_warning = bool(day_cap) and day_total >= day_cap * 0.8
            r.daily_budget_exhausted = bool(day_cap) and day_total >= day_cap
            r.monthly_used_mtokens = month_total / 1_000_000.0
            r.daily_budget_used_mtokens = day_total / 1_000_000.0

    def _token_totals_map(self, month_start, day_start, week_start):
        """Token-totaler för alla poster i `self`, cachat per (self, perioder).

        Flera fält på samma formulär frågar samma sak (budget, dagsbudget,
        burn rate, månadstokens). Cachen gör att de delar EN aggregering per
        `self`-recordset — annars skulle varje fält göra om frågan
        (coworker-form-performance: "token-totaler beräknas en gång per
        formulärladdning").
        """
        key = (self._name, tuple(sorted(self.ids)),
               month_start, day_start, week_start)
        cache = self.env.context.get('_ai_token_totals_cache')
        if isinstance(cache, dict) and key in cache:
            return cache[key]
        totals = self.env['ai.coworker.session.line']._token_totals(
            self.ids, month_start, day_start, week_start)
        if isinstance(cache, dict):
            cache[key] = totals
        return totals

    def check_cap(self):
        """Check budget state. Returns (warning, exhausted).

        Bakåtkompatibel wrapper — läser deterministiska compute-fält och
        triggar notiser en gång per period. Hårt stopp vid exhausted.
        """
        self.ensure_one()
        warning = self.budget_warning
        exhausted = self.budget_exhausted
        if warning or exhausted:
            self._notify_budget_once()
        if self.daily_budget_warning or self.daily_budget_exhausted:
            self._notify_daily_budget_once()
        return warning, exhausted

    def check_daily_cap(self):
        """Dagsbudget-läget. Returns (warning, exhausted).

        Mjukt stopp: anropas från körningsvägarna innan LLM-körning.
        Notis en gång per dygn; öppnas automatiskt vid midnatt.
        """
        self.ensure_one()
        warning = self.daily_budget_warning
        exhausted = self.daily_budget_exhausted
        if warning or exhausted:
            self._notify_daily_budget_once()
        return warning, exhausted

    def _notify_daily_budget_once(self):
        """Skicka dagsbudget-notis en gång per dygn.

        Dygnsnycklad via cap_notified_day (YYYY-MM-DD). Ingen aktivitet
        skapas — dagsbudgeten öppnas av sig själv vid midnatt.
        """
        self.ensure_one()
        day = fields.Date.today().isoformat()
        if self.cap_notified_day == day:
            return  # redan notifierad idag
        cap_tokens = self.daily_cap_mtokens * 1_000_000
        if self.daily_budget_exhausted:
            self._notify_cap(
                'daily_exhausted', int(self.daily_budget_used_mtokens * 1_000_000),
                cap_tokens)
        elif self.daily_budget_warning:
            self._notify_cap(
                'daily_warning', int(self.daily_budget_used_mtokens * 1_000_000),
                cap_tokens)
        self.cap_notified_day = day

    def _notify_budget_once(self):
        """Skicka budget-notis + mail.activity en gång per månad (D2/D3).

        Månads-nycklad via cap_notified_month (YYYY-MM). Anropas från
        körningsvägarna (inte från compute — compute får inte skriva).
        """
        self.ensure_one()
        month = fields.Date.today().strftime('%Y-%m')
        if self.cap_notified_month == month:
            return  # redan notifierad denna månad
        cap_tokens = self.monthly_cap_mtokens * 1_000_000
        if self.budget_exhausted:
            self._notify_cap('exhausted', self.session_line_count, cap_tokens)
            self._create_budget_activity()
        elif self.budget_warning:
            self._notify_cap('warning', self.session_line_count, cap_tokens)
        self.cap_notified_month = month

    def _create_budget_activity(self):
        """Skapa mail.activity på ai.coworkern (en öppen åt gången, D3).

        Default-typ todo (mail.mail_activity_data_todo). user_id = ägaren
        (den som kan höja budgeten). Ingen deadline — budgeten öppnas
        automatiskt vid månadsskifte eller höjd budget.
        """
        self.ensure_one()
        todo_type = self.env.ref('mail.mail_activity_data_todo',
                                raise_if_not_found=False)
        existing = self.env['mail.activity'].search([
            ('res_model', '=', 'ai.coworker'),
            ('res_id', '=', self.id),
            ('activity_type_id', '=', todo_type.id if todo_type else False),
            ('active', '=', True),
        ], limit=1)
        if existing:
            return existing
        try:
            return self.activity_schedule(
                'mail.mail_activity_data_todo',
                summary='Budget exhausted: raise the monthly cap for %s' % self.name,
                note=(
                    f'Used {self.started_mtokens}M of '
                    f'{self.monthly_cap_mtokens}M system tokens. The budget '
                    f'opens automatically at the month shift or when the cap '
                    f'is raised.'
                ),
                user_id=self.env.uid or self.create_uid.id,
            )
        except Exception:
            _logger.warning('Budget activity_schedule failed', exc_info=True)

    def _unlock_budget_activities(self):
        """Stäng öppna budget-aktiviteter + nollställ notis-månad (D5).

        Anropas från körningsvägarna innan en körning startar — idempotent.
        Gör inget om budgeten fortfarande är slut.
        """
        self.ensure_one()
        if self.budget_exhausted:
            return
        todo_type = self.env.ref('mail.mail_activity_data_todo',
                                raise_if_not_found=False)
        activities = self.env['mail.activity'].search([
            ('res_model', '=', 'ai.coworker'),
            ('res_id', '=', self.id),
            ('activity_type_id', '=', todo_type.id if todo_type else False),
            ('active', '=', True),
        ])
        if activities:
            activities.action_done()
        if self.cap_notified_month:
            self.cap_notified_month = False
        # Dagsnotisen nollställs när dagsbudgeten är öppen igen (ny dag).
        if self.cap_notified_day and not self.daily_budget_exhausted:
            self.cap_notified_day = False

    def consolidate_memories(self):
        """T9.1-T9.5: Daily memory consolidation.
        
        Groups memories by category, de-duplicates, ranks by importance.
        Updates identity.user_model with consolidated text.
        Auto-archives low-importance memories older than 30 days.
        """
        self.ensure_one()
        if not self.identity_id:
            return 0

        from datetime import date, timedelta
        cutoff = date.today() - timedelta(days=30)

        # Get active memories for this quest
        memories = self.env['ai.memory'].search([
            ('quest_id', '=', self.id),
            ('archived', '=', False),
        ])

        if not memories:
            return 0

        # Auto-archive old low-importance memories
        old_low = memories.filtered(
            lambda m: m.importance == 'low' and
            m.create_date and m.create_date.date() < cutoff
        )
        if old_low:
            old_low.write({'archived': True})
            memories -= old_low

        # Cap active memories at 50
        if len(memories) > 50:
            to_archive = memories.sorted(
                lambda m: {'high': 3, 'medium': 2, 'low': 1}.get(m.importance, 0)
            )[:len(memories) - 50]
            to_archive.write({'archived': True})
            memories -= to_archive

        # Group by category for consolidation
        by_category = {}
        for m in memories:
            cat = m.category or 'fact'
            if cat not in by_category:
                by_category[cat] = []
            by_category[cat].append(m.content[:200])

        # Build consolidated user_model text
        lines = []
        for cat, facts in sorted(by_category.items()):
            # Deduplicate similar facts
            unique = list(set(facts))[:5]
            if unique:
                lines.append(f"## {cat}")
                for f in unique:
                    lines.append(f"- {f}")

        if lines:
            self.identity_id.user_model = '\n'.join(lines)[:4000]

        # Mark consolidated
        memories.write({'consolidated': True})
        _logger.info('Consolidated %d memories for quest %s into %d categories',
                     len(memories), self.name, len(by_category))
        return len(memories)

    def _notify_cap(self, level, used, cap):
        """Post cap notification to quest's discuss channel + Zabbix."""
        self.ensure_one()
        pct = int(used / cap * 100) if cap else 0
        mtokens = self.started_mtokens

        if level == 'daily_warning':
            msg = (
                f'⚠️ **Warning: the AI coworker "{self.name}" has used {pct}% '
                f'of the daily budget.**\n\n'
                f'Used today: {self.daily_budget_used_mtokens:.2f}M of '
                f'{self.daily_cap_mtokens}M system tokens.\n'
                f'The daily budget opens automatically at midnight.'
            )
        elif level == 'daily_exhausted':
            msg = (
                f'🛑 **Daily budget exhausted: the AI coworker "{self.name}" reached '
                f'the daily cap of {self.daily_cap_mtokens}M system tokens.**\n\n'
                f'Runs are softly stopped until midnight — no action needed. '
                f'Raise the daily cap in settings to keep running today.'
            )
        elif level == 'warning':
            msg = (
                f'⚠️ **Warning: the AI coworker "{self.name}" has used {pct}% '
                f'of the monthly cap.**\n\n'
                f'Used: {mtokens}M of {self.monthly_cap_mtokens}M system tokens.\n'
                f'You can raise the cap in the coworker settings.'
            )
        else:
            msg = (
                f'🛑 **Cap exceeded: the AI coworker "{self.name}" reached '
                f'the monthly cap of {self.monthly_cap_mtokens}M system tokens.**\n\n'
                f'The agent is now paused. Raise the cap to reactivate it.'
            )

        # Post via message_post (mail.thread) — markdown → HTML så **fetstil**
        # och tabeller renderas korrekt.
        self.message_post(body=self._md_to_html(msg), message_type='notification')
        _logger.info('Cap %s for quest "%s": %d/%d (%.0f%%)',
                    level, self.name, used, cap, pct)

        # Send Zabbix event (if ai_agent_zabbix is installed)
        if level in ('exhausted', 'daily_exhausted'):
            try:
                zabbix_configs = self.env['ai.zabbix.config'].search(
                    [('active', '=', True)], limit=1)
                if zabbix_configs:
                    zabbix_configs.notify_cap_exceeded(self)
            except Exception as e:
                _logger.warning('Zabbix notification failed (non-critical): %s', e)

    def budget_block_message(self):
        """Returnera (code, message) för det tak som blockerar körning.

        EN källa för alla kanaler (DM/kanal, web-UI, OpenAI-API, powerbox).
        Returnerar (None, None) när inget tak är nått.

        Varför en metod och inte fyra strängar: månadstaket fanns i alla
        kanaler men dagstaket saknades i web-UI och OpenAI-API:t, så de
        svarade tyst. Med en källa kan inte kanalerna glida isär igen.

        Dagsbudgeten har företräde: den öppnar sig själv vid midnatt och
        kräver ingen åtgärd, medan månadstaket kräver att någon höjer det.
        """
        self.ensure_one()
        if self.daily_budget_exhausted:
            used = self.daily_budget_used_mtokens or 0.0
            cap = self.daily_cap_mtokens or 0.0
            return (
                'daily_budget_exhausted',
                'Daily budget exhausted: the AI coworker "%s" used %.2fM of '
                'the daily cap of %.0fM system tokens (%.0f%%).\n\n'
                'Runs resume automatically at midnight — no action needed. '
                'Raise the daily cap in the coworker settings to keep it '
                'running today.'
                % (self.name, used, cap, (used / cap * 100.0) if cap else 0.0),
            )
        if self.budget_exhausted and not self.monthly_budget_soft:
            return (
                'budget_exhausted',
                'Budget exhausted: the AI coworker "%s" reached the monthly cap '
                'of %.0fM system tokens.\n\n'
                'Raise the cap in settings or wait until next month.'
                % (self.name, self.monthly_cap_mtokens or 0.0),
            )
        return (None, None)

    # ── Burn rate warning + push signals (budget-burn-rate) ────────────

    def _burn_rate_warning_message(self):
        """Build the local burn-rate warning text with recommendations."""
        days = self.days_until_budget_empty or 0
        msg = (
            f'⚠️ **Budget draining fast** — at the current rate it runs out in '
            f'{days:.0f} days ({self.projected_empty_date}).\n\n'
            f'Recommendations:\n'
            f'- Switch to a cheaper combo (e.g. frontier -> moderate) to stretch the budget\n'
            f'- Raise monthly_cap_mtokens in settings\n'
            f'- Rate limiting may kick in if the budget runs out (tied to the bifrost guardrails)'
        )
        return msg

    def _notify_burn_rate_warning(self):
        """Post the burn-rate warning locally (chat + log), informational only."""
        self.ensure_one()
        if not self.burn_rate_warning:
            return False
        msg = self._burn_rate_warning_message()
        try:
            self.message_post(body=self._md_to_html(msg), message_type='notification')
        except Exception as e:
            _logger.warning('Burn-rate chat warning failed (non-critical): %s', e)
        _logger.warning('Burn rate for coworker %s: %s M/day, empty in %s days',
                        self.name, self.burn_rate_mtokens_day, self.days_until_budget_empty)
        return True

    def _push_signal(self, signal_type, payload):
        """Push a signal to the bifrost module (POST /bifrost/signal).

        Reads config from odoo.conf (provisioned via Salt):
        - bifrost_signal_url
        - bifrost_signal_key (virtual key name)
        On failure, spools to /var/lib/odoo/bifrost_signal_spool.jsonl and
        retries on the next call (no data loss).
        """
        import json as _json
        icp = self.env['ir.config_parameter'].sudo()
        url = icp.get_param('bifrost.signal_url', '')
        key = icp.get_param('bifrost.signal_key', '')
        if not url or not key:
            return False

        def _send(signal_type, payload):
            import urllib.request
            body = _json.dumps({'signal_type': signal_type, 'payload': payload}).encode()
            req = urllib.request.Request(
                url.rstrip('/') + '/bifrost/signal',
                data=body,
                headers={'Content-Type': 'application/json',
                         'Authorization': 'Bearer ' + key})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status == 200

        try:
            return _send(signal_type, payload)
        except Exception as e:
            _logger.warning('Bifrost push failed (%s) — spooling: %s', signal_type, e)
            try:
                with open('/var/lib/odoo/bifrost_signal_spool.jsonl', 'a') as f:
                    f.write(_json.dumps({'signal_type': signal_type, 'payload': payload}) + '\n')
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
            # Retry spooled signals (best-effort)
            self._flush_signal_spool(_send)
            return False

    def _flush_signal_spool(self, send_fn):
        """Best-effort retry of spooled signals."""
        import json as _json
        spool = '/var/lib/odoo/bifrost_signal_spool.jsonl'
        try:
            with open(spool) as f:
                lines = [l for l in f if l.strip()]
            remaining = []
            for line in lines:
                try:
                    entry = _json.loads(line)
                    send_fn(entry['signal_type'], entry['payload'])
                except Exception:
                    remaining.append(line)
            with open(spool, 'w') as f:
                f.writelines(remaining)
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln

    def _provisioned_bifrost_usage(self):
        """Read the Bifrost usage provisioned back to this minion (via Salt)."""
        import json as _json
        try:
            with open('/var/lib/odoo/bifrost_usage_provisioned.json') as f:
                return _json.load(f)
        except Exception:
            return {}

    def _detect_burn_rate_conflict(self):
        """Compare local session-line burn vs provisioned Bifrost usage."""
        prov = self._provisioned_bifrost_usage()
        prov_burn = prov.get('burn_per_day', 0.0)
        if not prov_burn:
            return False
        local_burn = self.burn_rate_mtokens_day or 0.0
        tolerance = float(self.env['ir.config_parameter'].sudo().get_param(
            'bifrost.conflict_tolerance', '20'))
        if local_burn > 0 and abs(prov_burn - local_burn) / local_burn * 100.0 > tolerance:
            self._push_signal('burn_rate_conflict', {
                'local_burn': local_burn,
                'bifrost_burn': prov_burn,
            })
            return True
        return False

    def _detect_budget_change(self):
        """Push budget_changed when monthly_cap_mtokens changes ≥ threshold (default 50%)."""
        icp = self.env['ir.config_parameter'].sudo()
        threshold = float(icp.get_param('bifrost.budget_change_threshold', '50'))
        key = f'bifrost.cap_snapshot_{self.id}'
        raw = icp.get_param(key, '')
        old = float(raw) if raw else 0.0
        new = self.monthly_cap_mtokens or 0
        if old and new and old != new and abs(new - old) / old * 100.0 >= threshold:
            self._push_signal('budget_changed', {'old_budget': old, 'new_budget': new})
        icp.set_param(key, str(new))
        return new

    @api.model
    def cron_burn_rate_check(self):
        """Periodic: local burn-rate warning + conflict detection + summary."""
        coworkers = self.search([])
        warned = 0
        for c in coworkers:
            if c.burn_rate_warning:
                c._notify_burn_rate_warning()
                warned += 1
            c._detect_burn_rate_conflict()
            c._detect_budget_change()
        _logger.info('Burn rate check: %d coworkers warned', warned)
        return warned

    @api.model
    def cron_budget_summary(self):
        """Periodic budget consolidation pushed to bifrost (cron-configurable)."""
        coworkers = self.search([])
        packages = 0
        for c in coworkers:
            packages += (c.monthly_cap_mtokens or 0)
        self._push_signal('budget_summary', {
            'monthly_packages': packages,
            'coworkers': len(coworkers),
            'generated_at': fields.Datetime.now().isoformat(),
        })
        return packages

    skill_copy_ids = fields.One2many('ai.coworker.skill', 'coworker_id',
        string='Skill Copies',
        help='Quest-specific copies of shared skills')

    # ── Direct quest-level skills (pipeline/orchestration) ──
    skill_ids = fields.Many2many('ai.skill', 'ai_coworker_skill_rel',
        'coworker_id', 'skill_id', string='Quest Skills',
        help='Pipeline and orchestration skills. '
             'Available to ALL agents in this quest. '
             'These provide the overall coordination framework '
             'and take priority over agent-level skills.')

    # ── Coworker EGNA tools (D5) ──
    tool_ids = fields.Many2many('ai.tool', 'ai_coworker_tool_custom_rel',
        'coworker_id', 'tool_id', string='Tools',
        help='Custom ai.tool records available to this coworker in run(). '
             'Linked to coworker_ids on ai.tool.')

    # Serialiseringsläge för förmågor (ai-tool-access-capabilities):
    # flat = individuella verktyg (default, dagens beteende); enum = en Tool
    # per förmåga med operation-enum; namespace = individuella verktyg +
    # förmågans beskrivning i systemprompten. Separat från access (group_ids).
    serialize_capabilities = fields.Selection([
        ('flat', 'Flat (individual tools)'),
        ('enum', 'Enum (capability → one tool with an operation enum)'),
        ('namespace', 'Namespace (tool + the capability description)'),
    ], default='flat', string='Serialize Capabilities',
        help='How ai.tool.capability capabilities are serialized to the LLM. '
             'enum = minimal context (good for small models); namespace = '
             'parallelism + a shared description. Access (group_ids) applies '
             'regardless — filtering happens before serialization.')
    last_run = fields.Datetime()

    # ── Automation / Scheduled Run (OpenWorker-inspired) ──
    last_status = fields.Selection([
        ('ok', 'OK'), ('error', 'Error'), ('skipped', 'Skipped'),
    ], string='Last Run Status',
       help='Result of the last scheduled run')
    run_count = fields.Integer('Run Count', default=0,
                                help='Number of times the coworker has run via cron')
    notify_on_completion = fields.Boolean('Notify on Completion',
                                           help='Send a notification when a scheduled run completes')
    notify_target = fields.Char('Notify Target',
                                 help='Channel or user reference for completion notifications')
    auto_allowed_tools = fields.Text('Auto-Allowed Tools',
                                      help='JSON list of tool→target standing rules. '
                                           'Format: ["tool target", ...] or bare tool names. '
                                           'Applied as auto-approve for scheduled runs.')
    auto_allowed_commands = fields.Text('Auto-Allowed Commands',
                                         help='JSON list of command prefixes. '
                                              'Commands matching these prefixes are auto-approved '
                                              'for scheduled runs without prompting.')

    tag_ids = fields.Many2many('ai.tag', string='Tags')

    # ── Multi-init-type (replaces single init_type) ──
    init_type_ids = fields.One2many('ai.coworker.init_type', 'coworker_id',
        string='Initiation Types',
        help='Several ways the coworker can be triggered.')
    # Computed Many2many for many2many_tags widget in form
    active_init_types = fields.Many2many(
        'ai.coworker.init_type', 'ai_coworker_init_type_active_rel',
        'coworker_id', 'init_type_id',
        string='Active Initiation Types',
        compute='_compute_active_init_types', inverse='_inverse_active_init_types',
        help='Choose how this coworker can be triggered. Each type lights up its '
             'own configuration below.')

    # Computed boolean flags for UI visibility
    has_web_ui = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_chat = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_channel = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_mail = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_cron = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_server_action = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_powerbox = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_controller = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_openai_api = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_webhook = fields.Boolean(compute='_compute_init_type_flags', store=False)
    has_watch = fields.Boolean(compute='_compute_init_type_flags', store=False)
    show_in_chat = fields.Boolean(
        'Visa i Web Chat', default=True,
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False,
        help='Visas i /ai/chat (init_type web_ui).')

    # ── Webhook config ──
    webhook_secret = fields.Char('Webhook Secret',
        readonly=True,
        help='Shared secret for webhook init_type. Auto-generated. '
             'External systems send this in Authorization: Bearer header')
    max_webhook_payload_size = fields.Integer('Max Payload Size (bytes)',
        default=1048576,
        help='Maximum allowed payload size for webhook requests (default 1MB)')
    webhook_url = fields.Char('Webhook URL',
        compute='_compute_webhook_url', store=False, readonly=True,
        help='URL som externa system (t.ex. Zabbix) POST:ar till.')

    # ── Per-typ-konfiguration genom aktiva init_type-rader (watch, mail,
    #    openai_api) — computed + inverse skriver tillbaka till raden. ──
    watch_model_id = fields.Many2one(
        'ir.model', string='Watch Model',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Model to watch for data changes.')
    watch_model_name = fields.Char(
        compute='_compute_init_type_fields', string='Watch Model Name',
        readonly=True, store=False)
    # Speglar base_automation.trigger — samma värden.
    watch_trigger = fields.Selection([
        ('on_stage_set', 'Stage is set to'),
        ('on_user_set', 'User is set'),
        ('on_tag_set', 'Tag is added'),
        ('on_state_set', 'State is set to'),
        ('on_priority_set', 'Priority is set to'),
        ('on_archive', 'On archived'),
        ('on_unarchive', 'On unarchived'),
        ('on_create_or_write', 'On save'),
        ('on_create', 'On creation'),
        ('on_write', 'On update'),
        ('on_unlink', 'On deletion'),
        ('on_change', 'On UI change'),
        ('on_time', 'Based on date field'),
        ('on_time_created', 'After creation'),
        ('on_time_updated', 'After last update'),
        ('on_webhook', 'On webhook'),
    ], string='When updating', default='on_create_or_write',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Which event wakes the coworker.')
    watch_trg_selection_field_id = fields.Many2one(
        'ir.model.fields.selection', string='Trigger Field',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Selection field for on_state_set/on_priority_set.')
    watch_trg_field_ref_model_name = fields.Char(
        string='Trigger Field Model',
        compute='_compute_init_type_fields', store=False,
        readonly=True)
    watch_trg_field_ref = fields.Many2oneReference(
        string='Trigger Reference',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Field reference for on_stage_set/on_tag_set.')
    watch_trg_date_id = fields.Many2one(
        'ir.model.fields', string='Trigger Date',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Date field for the on_time trigger.')
    watch_trg_date_range = fields.Integer(
        string='Delay after trigger date',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    watch_trg_date_range_type = fields.Selection([
        ('minutes', 'Minutes'),
        ('hour', 'Hours'),
        ('day', 'Days'),
        ('month', 'Months'),
    ], string='Delay type',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    watch_trg_date_calendar_id = fields.Many2one(
        'resource.calendar', string='Use Calendar',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    watch_filter_pre_domain = fields.Char(
        string='Before Update Domain',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    watch_filter_domain = fields.Char(
        string='Apply on',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    watch_trigger_field_ids = fields.Many2many(
        'ir.model.fields', string='When updating',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Fields that are watched — empty = all fields.')
    watch_on_change_field_ids = fields.Many2many(
        'ir.model.fields', string='When updating (on change)',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    watch_active = fields.Boolean(
        string='Active',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Unticked = the rule is hidden and does not run.')
    watch_domain = fields.Char('Watch Domain',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False, help='Domain filter for which records trigger, '
             'e.g. [("priority", ">", 5)]')
    base_automation_id = fields.Many2one(
        'base.automation', string='Base Automation', readonly=True,
        compute='_compute_init_type_fields', store=False,
        help='Auto-created base.automation (link).')
    alias_contact = fields.Selection([
        ('everyone', 'Everyone'),
        ('partners', 'Authenticated Partners'),
        ('followers', 'Followers only'),
        ('employees', 'Authenticated Employees'),
    ], default='everyone', string='Accept Emails From',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    rate_limit_rpm = fields.Integer('Rate Limit (req/min)', default=30,
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    rate_limit_tpm = fields.Integer('Rate Limit (tokens/min)', default=100000,
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False)
    # Kontextfönster som annonseras till externa API-klienter (Pi/Cline) via
    # /ai/v1/models. Proxy mot init-typ-raden (openai_api) — samma mönster som
    # rate_limit_*; ingen ny datamodell. 0 = automatisk härledning (minsta
    # context_window bland medarbetarens agentmodeller).
    openai_context_window = fields.Integer(
        'Context Window (tokens)',
        compute='_compute_init_type_fields', inverse='_inverse_init_type_fields',
        store=False,
        help='Context window (tokens) announced to external API clients. '
             '0 = automatic (the smallest among the agent models).')
    openai_context_window_manual = fields.Boolean(
        'Context Window (manual)',
        compute='_compute_init_type_fields', store=False,
        help='True when an explicit value is set above. False = the value is '
             'always derived from the agent models.')

    def _get_active_init(self, itype):
        """Returnera den aktiva init_type-raden för en typ (eller tom recordset)."""
        return self.init_type_ids.filtered(
            lambda it: it.init_type == itype and it.enabled)[:1]

    def _is_web_ui_coworker(self):
        """Ska den här coworkern gå att välja i webbklientens chat?

        EN sanning för frågan, så att väljaren, default-valet och datafilerna
        inte kan ge olika svar. Bakgrund (drift 2026-11-16): `/ai/chat`
        filtrerade på `init_type_ids` (init_type='web_ui' och enabled) medan
        `init_web_ui`-booleans är det som datafilerna och formuläret sätter.
        Två coworkers hade dubblettrader (en enabled=False och en enabled=True)
        och en TOM boolean — `filtered(...)` släppte ändå igenom dem eftersom
        den såg den ena enabled-raden. Resultatet: coworkers som inte är
        markerade för web-UI dök upp i väljaren.

        Regeln är booleans, inte raderna: `init_web_ui` är kryssrutan
        användaren ser, och `_sync_init_types_from_booleans()` speglar den till
        raderna. Rader som glidit isär är ett symtom, inte sanningen.

        Booleans är den ENDA sanningen — ingen fallback till raderna. En rad
        som säger enabled=True utan att kryssrutan är satt är precis den
        divergens som gjorde felet möjligt; att lita på raden vore att
        återinföra buggen. Datafiler som vill ha coworkern i web-UI:t sätter
        `init_web_ui` (se data/default_coworker.xml).
        """
        self.ensure_one()
        return bool(self.init_web_ui)

    # ── Initiering: en Boolean per typ (kryssruta). Vanliga Boolean-fält
    #    gör att invisible på konfig-fälten fungerar direkt i onchange —
    #    mycket pålitligare än many2many_checkboxes + computed has_*.
    init_web_ui = fields.Boolean('Web Chat UI')
    init_chat = fields.Boolean('Discuss — Private Chat')
    init_channel = fields.Boolean('Discuss — Team Channel')
    init_mail = fields.Boolean('Incoming Mail')
    init_cron = fields.Boolean('Scheduled Action')
    init_server_action = fields.Boolean('Server Action')
    init_powerbox = fields.Boolean('Powerbox')
    init_manual = fields.Boolean('Manual')
    init_webhook = fields.Boolean('Webhook')
    init_openai_api = fields.Boolean('External API (/ai/v1)')
    init_watch = fields.Boolean('Watch — Data Change')

    _INIT_BOOLEAN_MAP = [
        ('init_web_ui', 'web_ui'), ('init_chat', 'chat'),
        ('init_channel', 'channel'), ('init_mail', 'mail'),
        ('init_cron', 'cron'), ('init_server_action', 'server_action'),
        ('init_powerbox', 'powerbox'), ('init_manual', 'manual'),
        ('init_webhook', 'webhook'), ('init_openai_api', 'openai_api'),
        ('init_watch', 'watch'),
    ]

    def _set_init_type(self, itype, enabled):
        """Aktivera/deaktivera en init_type-rad; skapa raden om den saknas.

        Konsoliderar duplikatrader för typen om de finns (känd bugg
        2026-09-02) — behåller en rad och återanvänder den.
        Arbetar via One2many-kommandon på self.init_type_ids så att
        cachen hålls synkroniserad med DB (annars ser efterföljande
        _compute_init_booleans en stale cache och skriver tillbaka False,
        vilket ger 'init-typer tar ut varandra'-buggen).
        """
        rows = self.env['ai.coworker.init_type'].search([
            ('coworker_id', '=', self.id),
            ('init_type', '=', itype),
        ])
        if len(rows) > 1:
            active = [r for r in rows if r.enabled]
            keep = active[0] if active else rows[0]
            for r in rows:
                if r.id != keep.id:
                    r.unlink()
            rows = keep
        if enabled:
            if rows:
                if not rows.enabled:
                    rows.enabled = True
            else:
                self.env['ai.coworker.init_type'].create({
                    'coworker_id': self.id,
                    'init_type': itype,
                    'enabled': True,
                })
        elif rows and rows.enabled:
            rows.enabled = False

    @api.depends('init_type_ids', 'init_type_ids.enabled',
                 'init_type_ids.init_type', 'init_type_ids.watch_model_id',
                 'init_type_ids.watch_trigger', 'init_type_ids.watch_domain',
                 'init_type_ids.base_automation_id', 'init_type_ids.alias_contact',
                 'init_type_ids.alias_name', 'init_type_ids.alias_id.alias_name',
                 'init_type_ids.mail_action',
                 'init_type_ids.mail_reply_delay',
                 'init_type_ids.mail_target_model_id',
                 'init_type_ids.mail_find_partner',
                 'init_type_ids.rate_limit_rpm', 'init_type_ids.rate_limit_tpm',
                 'init_type_ids.openai_context_window',
                 'init_type_ids.openai_context_window_manual',
                 'init_type_ids.show_in_chat', 'init_type_ids.cron_id',
                 'init_type_ids.server_action_id',
                 'init_type_ids.watch_trg_selection_field_id',
                 'init_type_ids.watch_trg_field_ref',
                 'init_type_ids.watch_trg_field_ref_model_name',
                 'init_type_ids.watch_trg_date_id',
                 'init_type_ids.watch_trg_date_range',
                 'init_type_ids.watch_trg_date_range_type',
                 'init_type_ids.watch_trg_date_calendar_id',
                 'init_type_ids.watch_filter_pre_domain',
                 'init_type_ids.watch_filter_domain',
                 'init_type_ids.watch_trigger_field_ids',
                 'init_type_ids.watch_on_change_field_ids',
                 'init_type_ids.watch_active')
    def _compute_init_type_fields(self):
        for rec in self:
            watch = rec._get_active_init('watch')
            rec.watch_model_id = watch.watch_model_id if watch else False
            rec.watch_model_name = (
                watch.watch_model_id.model if watch and watch.watch_model_id
                else False)
            rec.watch_trigger = (watch.watch_trigger
                                 if watch else 'on_create_or_write')
            rec.watch_domain = watch.watch_domain if watch else False
            rec.watch_trg_selection_field_id = (
                watch.watch_trg_selection_field_id if watch else False)
            rec.watch_trg_field_ref = watch.watch_trg_field_ref if watch else False
            rec.watch_trg_field_ref_model_name = (
                watch.watch_trg_field_ref_model_name if watch else False)
            rec.watch_trg_date_id = watch.watch_trg_date_id if watch else False
            rec.watch_trg_date_range = (watch.watch_trg_date_range
                                        if watch else False)
            rec.watch_trg_date_range_type = (watch.watch_trg_date_range_type
                                             if watch else False)
            rec.watch_trg_date_calendar_id = (watch.watch_trg_date_calendar_id
                                              if watch else False)
            rec.watch_filter_pre_domain = (watch.watch_filter_pre_domain
                                           if watch else False)
            rec.watch_filter_domain = watch.watch_filter_domain if watch else False
            rec.watch_trigger_field_ids = (watch.watch_trigger_field_ids
                                           if watch else False)
            rec.watch_on_change_field_ids = (watch.watch_on_change_field_ids
                                             if watch else False)
            rec.watch_active = watch.watch_active if watch else True
            # Länkade resurser visas oavsett enabled-status (rader kan finnas
            # även om init-typen är avstängd).
            watch_any = rec.init_type_ids.filtered(
                lambda it: it.init_type == 'watch')[:1]
            rec.base_automation_id = (watch_any.base_automation_id
                                      if watch_any else False)
            cron_any = rec.init_type_ids.filtered(
                lambda it: it.init_type == 'cron')[:1]
            rec.cron_id = cron_any.cron_id if cron_any else False
            rec.cron_automation_id = cron_any.cron_id if cron_any else False
            sa_any = rec.init_type_ids.filtered(
                lambda it: it.init_type == 'server_action')[:1]
            rec.server_action_id = sa_any.server_action_id if sa_any else False
            rec.server_action_automation_id = (sa_any.server_action_id
                                               if sa_any else False)
            mail = rec._get_active_init('mail')
            rec.alias_contact = mail.alias_contact if mail else 'everyone'
            rec.alias_name = False
            if mail:
                rec.alias_name = (mail.alias_name
                                  or (mail.alias_id.alias_name
                                      if mail.alias_id else False)
                                  or False)
            rec.mail_action = mail.mail_action if mail else 'reply'
            rec.mail_reply_delay = mail.mail_reply_delay if mail else 0
            rec.mail_target_model_id = (mail.mail_target_model_id
                                        if mail else False)
            rec.mail_find_partner = mail.mail_find_partner if mail else True
            oa = rec._get_active_init('openai_api')
            rec.rate_limit_rpm = oa.rate_limit_rpm if oa else 30
            rec.rate_limit_tpm = oa.rate_limit_tpm if oa else 100000
            rec.openai_context_window = (
                oa.openai_context_window if oa else 0)
            rec.openai_context_window_manual = (
                oa.openai_context_window_manual if oa else False)
            webui = rec._get_active_init('web_ui')
            rec.show_in_chat = webui.show_in_chat if webui else True

    def _inverse_init_type_fields(self):
        for rec in self:
            watch = rec._get_active_init('watch')
            if watch:
                watch.write({
                    'watch_model_id': rec.watch_model_id.id if rec.watch_model_id else False,
                    'watch_trigger': rec.watch_trigger,
                    'watch_domain': rec.watch_domain,
                    'watch_trg_selection_field_id': rec.watch_trg_selection_field_id.id if rec.watch_trg_selection_field_id else False,
                    'watch_trg_field_ref': rec.watch_trg_field_ref.id if rec.watch_trg_field_ref else False,
                    'watch_trg_date_id': rec.watch_trg_date_id.id if rec.watch_trg_date_id else False,
                    'watch_trg_date_range': rec.watch_trg_date_range,
                    'watch_trg_date_range_type': rec.watch_trg_date_range_type,
                    'watch_trg_date_calendar_id': rec.watch_trg_date_calendar_id.id if rec.watch_trg_date_calendar_id else False,
                    'watch_filter_pre_domain': rec.watch_filter_pre_domain,
                    'watch_filter_domain': rec.watch_filter_domain,
                    'watch_trigger_field_ids': [(6, 0, rec.watch_trigger_field_ids.ids)] if rec.watch_trigger_field_ids else [(5, 0, 0)],
                    'watch_on_change_field_ids': [(6, 0, rec.watch_on_change_field_ids.ids)] if rec.watch_on_change_field_ids else [(5, 0, 0)],
                    'watch_active': rec.watch_active,
                })
                # Skapa/uppdatera base_automation direkt när modellen ändras
                if watch.enabled and rec.watch_model_id:
                    watch._ensure_watch()
            cron = rec._get_active_init('cron')
            if cron:
                cron.cron_id = rec.cron_id
            sa = rec._get_active_init('server_action')
            if sa:
                sa.server_action_id = rec.server_action_id
                # Skapa/uppdatera server action direkt när modellen ändras
                if sa.enabled and (rec.server_action_model_id or rec.model_ids):
                    sa._ensure_server_action()
            mail = rec._get_active_init('mail')
            if mail:
                mail.alias_contact = rec.alias_contact
                mail.mail_action = rec.mail_action
                mail.mail_reply_delay = rec.mail_reply_delay
                mail.mail_target_model_id = (rec.mail_target_model_id.id
                                             if rec.mail_target_model_id else False)
                mail.mail_find_partner = rec.mail_find_partner
                if rec.alias_name:
                    mail.alias_name = rec.alias_name
                    if mail.enabled:
                        mail._ensure_mail_alias()
            oa = rec._get_active_init('openai_api')
            if oa:
                oa.write({
                    'rate_limit_rpm': rec.rate_limit_rpm,
                    'rate_limit_tpm': rec.rate_limit_tpm,
                })
                # Skriv alltid kontextfönstret (0 = tillbaka till auto).
                # Init-typ-radens inverse sätter _manual = bool(värde).
                oa.write({'openai_context_window':
                          rec.openai_context_window or 0})
            webui = rec._get_active_init('web_ui')
            if webui:
                webui.show_in_chat = rec.show_in_chat

    @api.depends()
    def _compute_webhook_url(self):
        for rec in self:
            rec.webhook_url = f'/ai/webhook/{rec.id}' if rec.id else ''

    @api.depends('init_type_ids', 'init_type_ids.enabled', 'init_type_ids.init_type')
    def _compute_active_init_types(self):
        for r in self:
            r.active_init_types = r.init_type_ids.filtered('enabled')

    def _inverse_active_init_types(self):
        for r in self:
            # Get currently active init types
            current_map = {it.init_type: it for it in r.init_type_ids}
            wanted_types = set(it.init_type for it in r.active_init_types)
            current_types = set(current_map.keys())

            # CREATE new init types that don't exist yet
            to_create = wanted_types - current_types
            for itype in to_create:
                self.env['ai.coworker.init_type'].create({
                    'coworker_id': r.id,
                    'init_type': itype,
                    'enabled': True,
                })

            # ACTIVATE existing that should be active
            to_activate = wanted_types & current_types
            for itype in to_activate:
                if itype in current_map and not current_map[itype].enabled:
                    current_map[itype].enabled = True

            # DEACTIVATE existing that should not be active
            to_deactivate = current_types - wanted_types
            for itype in to_deactivate:
                if itype in current_map and current_map[itype].enabled:
                    current_map[itype].enabled = False

    @api.onchange('active_init_types')
    def _onchange_active_init_types(self):
        """Recomputa has_*-flaggorna direkt när användaren kryssar en typ,
        så att Typinställningarna för den typen visas utan sidladdning."""
        if self:
            self._compute_init_type_flags()

    @api.depends('init_type_ids.init_type', 'init_type_ids.enabled')
    def _compute_init_type_flags(self):
        for r in self:
            active_types = set(
                it.init_type for it in r.init_type_ids if it.enabled
            )
            r.has_web_ui = 'web_ui' in active_types
            r.has_chat = 'chat' in active_types
            r.has_channel = 'channel' in active_types
            r.has_mail = 'mail' in active_types
            r.has_cron = 'cron' in active_types
            r.has_server_action = 'server_action' in active_types
            r.has_powerbox = 'powerbox' in active_types
            r.has_controller = 'controller' in active_types
            r.has_webhook = 'webhook' in active_types
            r.has_watch = 'watch' in active_types
            r.has_openai_api = 'openai_api' in active_types

    @api.depends('model_ids')
    def _compute_model_id(self):
        for r in self:
            r.model_id = r.model_ids[0] if r.model_ids else False

    @api.depends('model_id.model')
    def _compute_model_name(self):
        for r in self:
            r.model_name = r.model_id.model if r.model_id else False

    @api.depends('name')
    def _compute_channel_alias(self):
        """Default channel_alias from name (lowercase, no spaces)."""
        import re
        for r in self:
            if not r.name:
                r.channel_alias = ''
            elif not r.channel_alias:
                r.channel_alias = re.sub(r'[^a-z0-9]', '', r.name.lower()[:20])

    def _inverse_channel_alias(self):
        """Allow manual override of channel_alias."""
        pass  # Value is stored directly

    @api.depends('init_type_ids', 'init_type_ids.enabled')
    def _compute_init_type(self):
        """Keep legacy init_type in sync: first enabled init type."""
        for r in self:
            active = r.init_type_ids.filtered('enabled')
            r.init_type = active[0].init_type if active else 'manual'

    def _effective_context_window(self):
        """Minsta context_window bland medarbetarens agenters modeller.

        Minimum (inte maximum) är det säkra värdet: en request kan betjänas av
        vilken som helst av medarbetarens agenter, så taket sätts av den minsta
        modellen i kedjan. Saknas agenter/modeller -> 128000.
        """
        self.ensure_one()
        windows = [
            w for w in self.agent_ids.mapped('agent_id.model_id.context_window')
            if w and w > 0
        ]
        return min(windows) if windows else 128000

    @api.depends('agent_ids')
    def _compute_agent_count(self):
        for r in self:
            r.agent_count = len(r.agent_ids)

    def _compute_session_count(self):
        """Sessioner som STARTADES i innevarande kalendermånad.

        Perioden är månad så att räknaren är jämförbar med månadstaket
        (coworker-form-performance: "Räknarna mäter kalendermånad"). En
        session som startade förra månaden men fortsatte i denna räknas i
        den månad den startade.

        Domänen hämtas ur `_session_domain` — SAMMA definition som det
        förvalda `this_month`-filtret i sessionslistan använder, så att
        siffran och listan aldrig kan visa olika saker
        (coworker-session-smart-button D2).
        """
        Session = self.env['ai.coworker.session']
        for r in self:
            r.session_count = Session.search_count(
                Session._session_domain(r.id, 'this_month'))

    @api.depends('session_line_ids.token_sys', 'session_line_ids.create_date')
    def _compute_session_line_count(self):
        """Sum of systemtokens for the current calendar month."""
        from datetime import date, timedelta
        today = date.today()
        month_start = date(today.year, today.month, 1)
        week_start = today - timedelta(days=7)
        totals = self._token_totals_map(month_start, today, week_start)
        for r in self:
            # informative=True = spårbarhet (per-agent), inte budget
            # (utfall-och-tokenmatning D5/5.1). Filtreringen ligger i
            # `_token_totals` (informative = false).
            r.session_line_count = (totals.get(r.id) or {}).get('month', 0)

    @api.depends('session_line_ids.token_sys', 'session_line_ids.create_date', 'monthly_cap_mtokens')
    def _compute_burn_forecast(self):
        """Burn rate (7-day rolling), forecast and warning — deterministic from session lines."""
        from datetime import date, timedelta
        today = date.today()
        week_ago = today - timedelta(days=7)
        month_start = date(today.year, today.month, 1)
        totals = self._token_totals_map(month_start, today, week_ago)
        for r in self:
            bucket = totals.get(r.id) or {}
            # Token_sys per dag över de senaste 7 dagarna — från samma
            # aggregering som budgeten, ingen egen loop över raderna.
            daily = bucket.get('week_by_day') or {}
            days_with_data = len(daily)
            burn = (sum(daily.values()) / days_with_data / 1_000_000.0) if days_with_data else 0.0
            r.burn_rate_mtokens_day = round(burn, 4)

            cap_tokens = (r.monthly_cap_mtokens or 0) * 1_000_000
            remaining = cap_tokens - bucket.get('month', 0)
            if burn > 0 and remaining > 0 and cap_tokens:
                days = remaining / (burn * 1_000_000.0)
                r.days_until_budget_empty = round(days, 1)
                r.projected_empty_date = today + timedelta(days=days)
                r.burn_rate_warning = days < 20
            else:
                r.days_until_budget_empty = False
                r.projected_empty_date = False
                r.burn_rate_warning = False

    @api.depends('session_line_ids.token_sys')
    def _compute_total_sys_tokens(self):
        """All-time systemtokens — summan av `token_sys` över raderna.

        Derivata, inte ett inkrementellt fält (systemtoken-calibration D3).
        Aggregeringen görs i SQL via `_read_group` — samma lärdom som
        `_token_totals`: en Python-loop över alla rader drar in hela
        tabellen i minnet (620 000 rader i drift).

        Informativa rader räknas INTE: de bär spårbarhet (per-agent-tokens
        från supervisor/konsensus) som redan bokförts på sessionen
        (utfall-och-tokenmatning D5). Samma regel som `_token_totals`.
        """
        if not self:
            return
        groups = self.env['ai.coworker.session.line']._read_group(
            [('coworker_id', 'in', self.ids), ('informative', '=', False)],
            ['coworker_id'],
            ['token_sys:sum'],
        )
        per_coworker = {
            coworker.id: int(total or 0)
            for coworker, total in groups if coworker
        }
        for r in self:
            r.total_sys_tokens = per_coworker.get(r.id, 0)

    @api.depends('session_line_count')
    def _compute_started_mtokens(self):
        """Number of started millions (rounded up)."""
        import math
        for r in self:
            r.started_mtokens = math.ceil(r.session_line_count / 1_000_000) if r.session_line_count else 0

    def _compute_last_month(self):
        """Read last month's total from monthly_summary."""
        from datetime import date, timedelta
        today = date.today()
        first_of_month = date(today.year, today.month, 1)
        last_month_date = first_of_month - timedelta(days=1)
        last_month = last_month_date.strftime('%Y-%m')
        for r in self:
            summary = self.env['ai.coworker.monthly_summary'].search([
                ('coworker_id', '=', r.id),
                ('month', '=', last_month),
            ], limit=1)
            r.last_month_sys_tokens = summary.total_sys_tokens if summary else 0

    def _get_eid(self):
        """Get external ID for this quest, creating one if needed."""
        self.ensure_one()
        if not self.name:
            from odoo.exceptions import ValidationError
            raise ValidationError(_('Set a name for this coworker'))
        eid = list(self.get_external_id().values())[0]
        if not eid:
            import re
            import unidecode
            eid_name = unidecode.unidecode(re.sub(
                r'[^a-zA-Z0-9\s]', '', self.name.lower()
            ).replace(' ', '_'))
            if self.id:
                eid_name += f"_{self.id}"
            eid = self.env['ir.model.data'].search(
                [('name', '=', eid_name)], limit=1)
            if not eid:
                eid = self.env['ir.model.data'].create({
                    'name': eid_name,
                    'module': 'ai_agent_core',
                    'model': 'ai.coworker',
                    'res_id': self.id,
                })
                # eid är nu en record → bygg xmlid
                return eid.complete_name or '%s.%s' % (eid.module, eid.name)
        return eid  # eid är redan en xmlid-sträng från get_external_id()

    def server_action(self, records):
        """Run quest as a server action triggered from Odoo UI.
        
        Called from ir.actions.server when user clicks the quest button
        on a form or selects records in a list.
        """
        self.ensure_one()
        if self._check_quest_error():
            _logger.error('Server Action error: %s', self._check_quest_error())
            raise UserError(self._check_quest_error())
        
        record = records[0] if records else None
        session = self.env['ai.coworker.session'].create({
            'coworker_id': self.id, 'status': 'active',
            'init_type': 'server_action',
            'name': f'Server action: {records._name}'
                    f'{(" " + str(record.display_name)) if record else ""}'[:80],
            'user_id': self.env.user.id,
        })
        # Prompten räknar upp namnen — men bara de första 10, och anger
        # EXPLICIT när fler finns (ai-coworker-record-context R5: tyst
        # trunkering får inte förekomma).
        shown = records[:10]
        listing = ', '.join(str(r.display_name or r.id) for r in shown) or ''
        if len(records) > len(shown):
            listing += f' … (+{len(records) - len(shown)} more, see the id list)'
        prompt = (
            f'You were called as a server action on {records._name}. '
            f'Handle/analyse record(s): {listing}'
        )
        # Rekordkontext (ai-coworker-record-context 4c): hela recordsetet
        # förs vidare — i dag sattes bara den FÖRSTA postens id, så agenten
        # såg namnen men kunde inte agera på mer än en record.
        #
        # OBS (D1b): `_ai_context_model`/`_ai_context_id` betyder "aktuell
        # SESSION" och läses av HITL/NATS/sessionsminnen. Vi sätter dem
        # därför INTE till recorden — den bor på sessionen (ai_record_*).
        try:
            if len(records) > 1:
                session._set_records_context(records)
            elif record:
                session._set_record_context(record)
        except Exception as e:
            _logger.warning(
                'server_action: rekordkontext misslyckades: %s', e)
        result = self.run(prompt=prompt, session=session,
                          records=records, record=record)
        return result

    # ── Mail (init_type='mail') ──

    def mail(self, mail_message, session=None):
        """Handle incoming mail → create session and run AgentLoop.

        Sedan channel-adapter-wiring (4.1–4.5) äger metoden INTE längre sin
        egen loop: den normaliserar mailet med `MailChannelAdapter`, kör den
        gemensamma `process_item()` och låter `MailItemProcessor.dispose()`
        skicka svaret. Beteendet är oförändrat — det bevakas av
        `tests/test_mail_channel_characterization.py`, som skrevs FÖRE
        migreringen.
        """
        self.ensure_one()
        if self._check_quest_error():
            _logger.warning('Mail quest %s has errors, skipping', self.name)
            return None

        from odoo.addons.ai_agent_core.core.channels import (
            MailChannelAdapter, attachments_prompt_section, attachment_texts,
            last_assistant_content, process_mail_item)

        item = MailChannelAdapter().normalize(mail_message)
        if not item.content.strip():
            return None

        if session is None:
            session = self.env['ai.coworker.session'].create({
                'coworker_id': self.id, 'status': 'active',
                'name': f'Mail: {mail_message.subject or "No subject"}',
                'init_type': 'mail',
                'user_id': self.env.ref('base.user_root', raise_if_not_found=False).id or 1,
            })

        # Bilagorna extraheras till prompten (samma format som före
        # migreringen — extraktionen ligger nu i core/channels.py).
        prompt = item.content[:4000] + attachments_prompt_section(
            attachment_texts(mail_message.attachment_ids))
        try:
            result = self.run(prompt=prompt, session=session)
            if result and session:
                # Svaret skickas av processorns dispose() — den behöver
                # sessionen (HITL) och svaret (item.reply_text).
                item.session = session
                item.coworker = self
                item.reply_text = last_assistant_content(session)
                process_mail_item(item)
            return result
        except Exception as e:
            _logger.error('Mail failed for quest %s: %s', self.name, e)
            if session:
                # Fritext hör i error_detail (D3), inte finish_reason.
                session.write({'status': 'error', 'finish_reason': 'error',
                               'error_detail': str(e)[:4000]})
            return None

    # ── Chat / Channel (init_type='chat' | 'channel') ──

    def _chat_record_key(self, channel=None, message=None):
        """Identifiera vilken record en chatt-tur gäller — för cachen.

        Returnerar (model, id) eller None när turen inte gäller en
        specifik record.

        Varför: cache-snabbspåret i chat() matchar frågor på ordöverlapp.
        Utan record-identitet besvarades "berätta om recorden jag har
        framför mig" med ett svar om en HELT ANNAN record (mätt: 0.80
        mot "berätta om record framför mig").

        Källor, i prioritetsordning:
          1. Kanalens vy-kontext (`ai_context_*`) — satt av
             frontend-patchen vid varje DM-tur. En DM är ingen vy, så
             kontexten kommer från användarens AKTUELLA vy.
          2. env.context: `_ai_context_ids`/`active_ids` (list-vy) och
             `active_id` (form-vy).
          3. `_detect_record()` — session/kanal/meddelande-vägarna.
        """
        # 1. Kanalens kontext (DM/kanal-vägen).
        if channel:
            try:
                recs, _vt = channel._get_ai_context_record()
                if len(recs) == 1:
                    return (recs._name, recs.id)
                if len(recs) > 1:
                    return (recs._name, tuple(sorted(recs.ids)))
            except Exception as e:
                self._log_detect_source_error(
                    'channel_view_context (cache-nyckel)', e)
        # 2. Frontend-kontexten (env.context).
        try:
            model = (self.env.context.get('_ai_context_ids_model')
                     or self.env.context.get('active_model'))
            ids = (self.env.context.get('_ai_context_ids')
                   or self.env.context.get('active_ids'))
            if model and ids and model in self.env:
                ids = [int(i) for i in ids]
                if len(ids) == 1:
                    rec = self.env[model].browse(ids[0]).exists()
                    if rec:
                        return (rec._name, rec.id)
                elif len(ids) > 1:
                    # Markering — cachen får inte återanvända ett svar som
                    # gällde en annan uppsättning rader.
                    return (model, tuple(sorted(ids)))
            active_id = self.env.context.get('active_id')
            if model and active_id and model in self.env:
                rec = self.env[model].browse(int(active_id)).exists()
                if rec:
                    return (rec._name, rec.id)
        except Exception as e:
            self._log_detect_source_error(
                'env_context (cache-nyckel)', e)
        # 3. Session/kanal/meddelande-vägarna.
        try:
            rec = self._detect_record({'channel': channel,
                                       'message': message})
            if rec:
                return (rec._name, rec.id)
        except Exception as e:
            self._log_detect_source_error(
                'detect_record (cache-nyckel)', e)
        return None

    def chat(self, message, channel=None, bot_user=None):
        """Handle Discuss message → run AgentLoop and respond."""
        self.ensure_one()
        if self._check_quest_error():
            return None

        # Response mode check (backward compat — _route_message() already filters)
        active_init = self.init_type_ids.filtered(
            lambda it: it.init_type in ('chat', 'channel') and it.enabled)
        if active_init and active_init[0].response_mode == 'trigger':
            trigger_words = active_init[0].chat_trigger_words or ''
            # Inga träfford alls = inget att trigga på. `_route_message()`
            # returnerar None för samma fall; `chat()` får inte glida isär
            # och köra ändå — då svarar boten på allt i trigger-läge.
            if not trigger_words:
                return None
            msg_lower = (message.body or '').lower()
            triggers = [w.strip().lower() for w in trigger_words.split(',')]
            if not any(t in msg_lower for t in triggers):
                return None

        # Chat history context
        history_ctx = ''
        use_hist = active_init and active_init[0].use_chat_history
        hist_limit = active_init[0].chat_history_limit if active_init else 10
        if use_hist and channel:
            prev = self.env['mail.message'].search([
                ('model', '=', 'discuss.channel'), ('res_id', '=', channel.id),
            ], limit=hist_limit, order='create_date asc')
            lines = []
            for m in prev:
                role = 'assistant' if m.author_id == bot_user else 'user'
                text = (m.body or '')[:500]
                if text.strip():
                    lines.append(f'[{role}] {text}')
            if lines:
                history_ctx = '\n'.join(lines[-hist_limit:])

        from odoo.tools.mail import html2plaintext
        try:
            msg_text = html2plaintext(message.body or '')
        except Exception:
            msg_text = message.body or ''

        # Ta bort @mention av botten själv (annars tolkar agenten
        # "@allmän assistent" som en del av frågan)
        try:
            for token in (self.channel_alias or '', self.name or ''):
                if token:
                    msg_text = re.sub(
                        r'@' + re.escape(token), '', msg_text, flags=re.I)
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        # Rensa rester av @mention-HTML/Odoo-länkar ([1] /odoo/res.partner/N)
        msg_text = re.sub(r'\[\d\]\s*/odoo/[^\s]+', '', msg_text)
        msg_text = msg_text.strip()

        if not msg_text.strip():
            return None

        # ── Snabbspår: frågan redan besvarad (samma eller annan session) ──
        # Record-medvetenhet: om turen gäller en record får cachen bara
        # återanvända svar som gällde SAMMA record. Annars besvaras
        # "berätta om recorden framför mig" med en annan records innehåll
        # (mätt: "berätta om record framför mig" fick 0.80 mot
        # "berätta om recorden jag har framför mig").
        record_key = self._chat_record_key(channel=channel, message=message)
        try:
            cached = _find_cached_answer(self, msg_text,
                                         record_key=record_key)
        except Exception:
            cached = None
        if cached:
            answer, source_session_id = cached
            _logger.info('Cache hit: "%s" -> session %s (fast answer)',
                         msg_text[:50], source_session_id)
            # Skapa session-line för spårning + posta svaret direkt
            _sess_vals = {
                'coworker_id': self.id, 'status': 'active',
                'init_type': 'chat',
                'name': f'Chat: {msg_text[:50]}',
                'user_id': bot_user.id if bot_user else 1,
            }
            # Bevara record-identiteten så framtida cache-sökningar kan
            # matcha på SAMMA record (annars tappas kopplingen och nästa
            # liknande fråga kan återigen besvaras med fel records svar).
            if record_key:
                _rk_model, _rk_id = record_key[0], record_key[1]
                _sess_vals['ai_record_model'] = _rk_model
                if isinstance(_rk_id, int):
                    _sess_vals['ai_record_id'] = _rk_id
                else:
                    _sess_vals['ai_record_ids'] = list(_rk_id)
            sess = self.env['ai.coworker.session'].create(_sess_vals)
            self.env['ai.coworker.session.line'].create({
                'session_id': sess.id, 'sequence': 1,
                'role': 'user', 'content': msg_text[:4000],
            })
            self.env['ai.coworker.session.line'].create({
                'session_id': sess.id, 'sequence': 2,
                'role': 'assistant', 'content': answer[:4000],
            })
            sess.status = 'done'
            if channel:
                author_id = (
                    bot_user.partner_id.id
                    if bot_user and bot_user.partner_id
                    else self.partner_id.id)
                body_html = answer[:4000]
                try:
                    import markdown
                    body_html = markdown.markdown(body_html, extensions=['extra'])
                    from markupsafe import Markup
                    body_html = Markup(body_html)
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln
                channel.message_post(
                    body=body_html, author_id=author_id,
                    message_type='comment', subtype_xmlid='mail.mt_comment')
            return answer

        # ── Buzz workspace branch ──
        if self._get_effective_orchestration_mode() == 'buzz':
            return self._buzz_chat(message, channel, msg_text, history_ctx)

        full_system = (
            f"Today is {fields.Date.today().isoformat()}. "
            'Your knowledge has a cutoff — use available tools for current info.\n\n'
            'ANSWER DIRECTLY WITH THE FINAL ANSWER — include NO '
            "narration/inner dialogue (no 'Let me…', 'I will…', "
            "'Compiling…').\n\n"
            + (self.description or '')
        )
        if history_ctx:
            full_system += f'\n\n## Recent conversation\n{history_ctx}'

        session = self.env['ai.coworker.session'].create({
            'coworker_id': self.id, 'status': 'active',
            'init_type': 'chat',
            'name': f'Chat: {msg_text[:50]}',
            'user_id': bot_user.id if bot_user else 1,
        })
        self.env['ai.coworker.session.line'].create({
            'session_id': session.id, 'sequence': 1,
            'role': 'user', 'content': msg_text[:4000],
        })

        # ── Rekordkontext (ai-coworker-record-context) ──────────────────
        # Vilken record — eller markering — gällde denna tur? Två vägar:
        #   plural:  en list-vy med förkryssade rader (active_ids)
        #   singular: en öppen form-vy (active_id)
        #
        # OBS (D1b): vi sätter INTE `_ai_context_model`/`_ai_context_id`.
        # De nycklarna betyder "aktuell SESSION" och läses av HITL,
        # NATS-kontexten och sessionsminnena — att sätta dem till en
        # record kraschar HITL (ValidationError) och tystar minnena.
        # Kanalen skickas i stället som fri parameter till run().
        try:
            marked = self._detect_records({'channel': channel})
            if marked:
                session._set_records_context(
                    marked,
                    max_records=self._ai_record_setting(
                        'ai_record_max_records'),
                    include_chatter=bool(self._ai_record_setting(
                        'ai_record_include_chatter')))
                _logger.info(
                    'chat: markering %s x%d kopplad till session %s',
                    marked._name, len(marked), session.id)
            else:
                rec = self._detect_record({'channel': channel,
                                           'message': message})
                if rec:
                    session._set_record_context(rec)
                    _logger.info(
                        'chat: record %s#%s kopplad till session %s',
                        rec._name, rec.id, session.id)
        except Exception as e:
            # Kontexten får aldrig fälla en chatt-körning.
            _logger.warning('chat: rekordkontext misslyckades: %s', e)

        try:
            # Single-mode: DM/kanal ska svara snabbt — supervisor gör 4+ LLM-
            # anrop (router + specialister + syntes) som fastnar i rate-limit.
            # Kanalen skickas vidare (D1b) så _detect_record() källa 4 får
            # något att läsa — den är annars alltid None här.
            # `full_system` (med `## Recent conversation`) byggdes här
            # men skickades aldrig vidare — `run()` byggde då sin egen
            # systemprompt och historiken tappades. Skicka den explicit.
            result = self.with_context(
                ai_single_agent_run=True).run(
                    prompt=msg_text, session=session, channel=channel,
                    system_prompt=full_system)
            if session and channel:
                # Sista ASSISTANT-raden (sista raden kan vara en tool-rad)
                last_line = session.session_line_ids.filtered(
                    lambda l: l.role == 'assistant'
                ).sorted('sequence', reverse=True)[:1]
                if last_line and last_line.content:
                    # Rensa narrering/inre dialog som läckt ut i svaret
                    reply_text = _strip_narration(last_line.content[:4000])
                    # Posta med BOTENS partner som author — annars blir
                    # svaret författat av människan → routas om → oändlig
                    # recursion. Markdown → HTML (rich text i Odoo).
                    author_id = (
                        bot_user.partner_id.id
                        if bot_user and bot_user.partner_id
                        else self.partner_id.id)
                    body_html = reply_text or last_line.content[:4000]
                    try:
                        import markdown
                        body_html = markdown.markdown(
                            body_html, extensions=['extra'])
                    except Exception:
                        pass  # best-effort: tyst fallback — se etiketteringsregeln
                    # Markup (inte str) → Odoo renderar som HTML, inte escaped
                    try:
                        from markupsafe import Markup
                        body_html = Markup(body_html)
                    except Exception:
                        pass  # best-effort: tyst fallback — se etiketteringsregeln
                    channel.message_post(
                        body=body_html,
                        author_id=author_id,
                        message_type='comment', subtype_xmlid='mail.mt_comment')
            # Personligt lärande (kanal-flödet) — samma pipeline som web-chatten
            try:
                self._maybe_learn_async(session.id)
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
            return result
        except Exception as e:
            _logger.error('Chat failed for quest %s: %s', self.name, e)
            if session:
                # Fritext hör i error_detail (D3), inte finish_reason.
                session.write({'status': 'error', 'finish_reason': 'error',
                               'error_detail': str(e)[:4000]})
            return None

    # ── Cron with filter_domain ──

    def cron(self, records=None):
        """Run quest as cron job, optionally filtered by domain."""
        self.ensure_one()
        if self._check_quest_error():
            self.write({'last_status': 'error', 'last_run': fields.Datetime.now()})
            return None

        cron_init = self.init_type_ids.filtered(
            lambda it: it.init_type == 'cron' and it.enabled)
        if cron_init and cron_init[0].filter_domain:
            try:
                from odoo.tools.safe_eval import safe_eval
                domain = safe_eval(cron_init[0].filter_domain)
                model_name = self.model_ids[0].model if self.model_ids else 'res.partner'
                records = self.env[model_name].search(domain)
            except Exception as e:
                _logger.warning('Invalid filter_domain: %s', e)

        return self.action_run_scheduled()

    # ── Buzz workspace methods ──

    def _buzz_route_message(self, message):
        """Select the best agent in this buzz workspace for a message.

        Priority:
        1. @mention of agent alias
        2. Trigger word match
        3. LLM routing (if enabled and no clear match)
        4. Fallback to first agent / leader
        """
        self.ensure_one()
        if self.orchestration_mode != 'buzz':
            return None

        body = (message.body or '').lower()
        agent_rels = self.agent_ids
        if not agent_rels:
            return None

        # 1. @mention
        for rel in agent_rels:
            alias = (rel.agent_id.alias_name or '').lower()
            if alias and f'@{alias}' in body:
                return rel

        # 2. Trigger words
        for rel in agent_rels:
            triggers = [t.strip().lower() for t in (rel.agent_id.trigger_words or '').split(',') if t.strip()]
            if any(t in body for t in triggers):
                return rel

        # 3. LLM routing (if enabled)
        if self.buzz_use_llm_router and len(agent_rels) > 1:
            try:
                return self._buzz_llm_route(body, agent_rels)
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln

        # 4. Leader / fallback
        leader = agent_rels.filtered(lambda r: r.role == 'leader')
        if leader:
            return leader[0]
        return agent_rels[0]

    def _buzz_llm_route(self, body, agent_rels):
        """Use LLM to select the best agent for a message.

        Change ai-orchestration-tidy-up 7.6: använder coworkerns modell
        (ProviderFactory + shared LLMRouter) — inte hårdkodad gpt-4o.
        """
        import asyncio
        from odoo.addons.ai_agent_core.core.router import LLMRouter
        from odoo.addons.ai_agent_core.core.provider import ProviderFactory

        provider, model = ProviderFactory.from_coworker(self)
        if not provider:
            return None

        agents = [
            {'name': r.agent_id.name,
             'description': r.agent_id.description or r.agent_id.ai_role or '',
             'triggers': []}
            for r in agent_rels
        ]
        router = LLMRouter(provider, model._get_api_name() if model else '')
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _route_and_close():
                    try:
                        return await router.route(
                            body, agents, max_tokens=100)
                    finally:
                        await provider.aclose()
                decision = loop.run_until_complete(_route_and_close())
            finally:
                loop.close()
        except Exception as e:
            _logger.warning('Buzz LLM route failed: %s', e)
            return None

        name = ((decision or {}).get('agent')
                or ((decision or {}).get('agents') or [None])[0])
        for rel in agent_rels:
            if rel.agent_id.name == name:
                return rel
        return None

    def _buzz_run_agent(self, agent_rel, prompt, history_text=''):
        """Run a single agent using its own model/skills/tools (7.5).

        Change ai-orchestration-tidy-up:
          - 7.4: injicerar session summary som kontext
          - 7.5: agentens EGNA tools/skills (via force_agent i run())
          - fix: force_model var inte stött av run() → TypeError
        """
        self.ensure_one()
        agent = agent_rel.agent_id
        system = self.description or ''
        if agent.identity_id:
            system = agent.identity_id.system_prompt or system
        elif agent.ai_backstory:
            system += f"\n\n{agent.ai_backstory}"
        if agent.ai_role:
            system = f"Role: {agent.ai_role}\nGoal: {agent.ai_goal or ''}\n" + system

        # Session summary som kontext (7.4)
        summary_ctx = ''
        if self.buzz_channel_session_id \
                and self.buzz_channel_session_id.summary:
            summary_ctx = (
                "\n\n## Sammanfattning av tidigare konversation\n"
                f"{self.buzz_channel_session_id.summary}")

        # Kopplingens effektiva modell: override → agentens model_id
        # (coworker-agent-model).
        _eff = agent_rel._effective_model()
        model = _eff._get_api_name() if _eff else None
        return self.run(
            prompt, system_prompt=system + summary_ctx,
            force_model=model, force_agent=agent)

    def _buzz_post_as_agent(self, agent, body, channel, internal=False):
        """Post a message to the channel as the agent's partner."""
        self.ensure_one()
        if not agent.partner_id or not channel:
            return None
        # Markdown → HTML (rich text i Odoo). 'extra' ger tabell-stöd.
        body_html = self._md_to_html(body)
        return channel.sudo().with_context(ai_buzz_internal=internal).message_post(
            body=body_html,
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
            author_id=agent.partner_id.id,
        )

    @api.model
    def _md_to_html(self, text):
        """Konvertera markdown → HTML med tabell-stöd (extensions=['extra']).

        Returnerar Markup-objekt så Odoo renderar som HTML (inte escaped).
        Används av chat/buzz/powerbox-vägarna för rik text (fetstil, tabeller).
        """
        text = text or ''
        try:
            import markdown
            text = markdown.markdown(text, extensions=['extra'])
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        try:
            from markupsafe import Markup
            return Markup(text)
        except Exception:
            return text

    def _buzz_auto_agent_count(self):
        """Count auto-created agents in this quest."""
        self.ensure_one()
        return len(self.agent_ids.filtered('is_auto_created'))

    def _buzz_generate_persona(self, topic):
        """Use LLM to generate a JSON persona for a new agent."""
        self.ensure_one()
        prompt_template = self.agent_creator_prompt or DEFAULT_AGENT_CREATOR_PROMPT
        prompt = prompt_template.format(topic=topic)
        try:
            raw = self.with_context(ai_single_agent_run=True).run(
                prompt, system_prompt=prompt_template.split('{topic}')[0])
            # Extract JSON from markdown code block if present
            text = raw or ''
            if '```json' in text:
                text = text.split('```json')[1].split('```')[0]
            elif '```' in text:
                text = text.split('```')[1].split('```')[0]
            return json.loads(text.strip())
        except Exception as e:
            _logger.warning('Buzz persona generation failed: %s', e)
            return {
                'name': f'Specialist: {topic[:30]}',
                'alias_name': topic.lower().replace(' ', '-')[:20],
                'personality': f'Helpful specialist in {topic}.',
                'style': 'Short, clear answers.',
                'values': 'Correctness > speed.',
                'boundaries': 'Do not make legal interpretations.',
                'trigger_words': topic,
                'avatar_description': f'Avatar for {topic} specialist',
            }

    def _buzz_suggest_or_create_agent(self, topic):
        """Create or suggest a new agent for an uncovered topic.

        If allow_auto_create_agents is True and under limit, create directly.
        Otherwise suggest to the user.
        """
        self.ensure_one()
        if self._buzz_auto_agent_count() >= self.max_auto_agents:
            return {
                'created': False,
                'reason': 'limit',
                'message': _('Max %s auto-created agents reached.') % self.max_auto_agents,
            }

        persona = self._buzz_generate_persona(topic)
        identity = self.env['ai.identity'].sudo().create({
            'name': persona['name'],
            'personality': persona.get('personality', ''),
            'style': persona.get('style', ''),
            'values': persona.get('values', ''),
            'boundaries': persona.get('boundaries', ''),
        })
        agent = self.env['ai.agent'].sudo().create({
            'name': persona['name'],
            'alias_name': persona.get('alias_name', topic.lower().replace(' ', '-')[:20]),
            'trigger_words': persona.get('trigger_words', topic),
            'description': persona.get('description', f'Auto-created specialist for {topic}'),
            'identity_id': identity.id,
        })
        self.env['ai.coworker.agent'].sudo().create({
            'coworker_id': self.id,
            'agent_id': agent.id,
            'role': 'member',
            'is_auto_created': True,
        })

        # Generate AI avatar (falls back to default initials if no image model)
        agent._generate_avatar_image(persona.get('avatar_description', ''))

        if self.allow_auto_create_agents:
            return {
                'created': True,
                'agent': agent,
                'message': _('I have called in %s to help with this.') % agent.name,
            }
        return {
            'created': False,
            'suggested': agent,
            'reason': 'manual',
            'message': _('Should I call in %s to help with this?') % agent.name,
        }

    def _buzz_ensure_channel_session(self):
        """Get or create the shared web UI session for this buzz workspace."""
        self.ensure_one()
        if self.buzz_channel_session_id:
            return self.buzz_channel_session_id
        session = self.env['ai.coworker.session'].sudo().create({
            'coworker_id': self.id,
            'init_type': 'chat',
            'name': f'Buzz: {self.name}',
            'status': 'active',
            'user_id': self.env.ref('base.user_root').id,
        })
        self.buzz_channel_session_id = session.id
        return session

    def _next_session_sequence(self, session):
        """Nästa lediga sekvens för en sessionsrad.

        B9/B10 (ai-agent-core-fault-remediation): sekvensen härleddes på TRE
        olika sätt i samma kodbas — `_base_seq`, hårdkodat `+2`, och
        `len(session.session_line_ids) + 1`. Den sista är fel så snart
        sekvenserna inte är kontinuerliga (vilket de inte är: verktygsrader
        och statistikrader hoppar). Med constrainten från B2 blir det ett
        fel; utan den blev ordningen godtycklig.

        EN strategi: högsta befintliga sekvens + 1. Samma som
        `controllers/stream._next_session_sequence` använder — de två får
        inte glida isär.
        """
        last = self.env['ai.coworker.session.line'].sudo().search(
            [('session_id', '=', session.id)],
            order='sequence desc, id desc', limit=1)
        return (last.sequence or 0) + 1

    def _buzz_sync_message_to_session(self, body, role='user', agent=None):
        """Mirror a channel message to the shared web UI session."""
        self.ensure_one()
        if self.orchestration_mode != 'buzz':
            return None
        session = self._buzz_ensure_channel_session()
        seq = self._next_session_sequence(session)
        prefix = ''
        if agent and role == 'assistant':
            prefix = f'[{agent.name}] '
        line = self.env['ai.coworker.session.line'].sudo().create({
            'session_id': session.id,
            'sequence': seq,
            'role': role,
            'content': f'{prefix}{body}'[:4000],
        })
        # Generera sammanfattning vid tröskeln (change 7.4)
        self._buzz_maybe_summarize_session(session)
        return line

    def _buzz_maybe_summarize_session(self, session=None):
        """Skriv sessionens eftermäle (D4, 4.7).

        Tidigare: villkorad på `orchestration_mode == 'buzz'` och en egen
        tröskel (`ai_agent_core.buzz_summary_threshold`, default 50). En
        vanlig chatt fick därför ALDRIG ett eftermäle — och det var den
        enda skrivaren av `session.summary` i hela systemet.

        Nu: ingen lägeskontroll, ingen egen prompt, ingen egen skrivning.
        Anropet går till sessionens enda sammanfattare, som har egen
        idempotens (`summary_message_count`) och egen minsta tröskel.
        Metodnamnet behålls för att inte bryta anropare.
        """
        self.ensure_one()
        session = session or self._buzz_ensure_channel_session()
        if not session:
            return False
        try:
            return bool(session._write_final_summary())
        except Exception as e:
            _logger.warning('Aftermath failed for session %s: %s',
                            session.id, e)
            return False

    def _buzz_chat(self, message, channel, msg_text, history_ctx='', depth=0):
        """Handle a channel message in buzz workspace mode."""
        self.ensure_one()

        # Budgetcheck (budget-hard-cap D4): DM/channel — gul triangel via
        # chatter-notis med felmeddelande i mouseover. Tyst no-op för
        # agent-till-agent-meddelanden (depth > 0) — bara användarmeddelanden
        # får budget-svar.
        if depth == 0:
            self._unlock_budget_activities()
            if self.budget_exhausted and self.monthly_budget_soft:
                # Mjukt månadstak: notera + kör vidare.
                self.check_cap()
                _logger.info('Buzz chat: soft monthly cap for %s — continuing',
                             self.name)
            else:
                # EN källa för budget-texten (budget_block_message) — samma
                # ordval som web-UI och OpenAI-API:t. Tidigare hade varje
                # kanal sin egen formulering, och dagsbudgeten saknades helt
                # i två av dem.
                _budget_code, _budget_msg = self.budget_block_message()
                if _budget_code:
                    if _budget_code == 'daily_budget_exhausted':
                        self.check_daily_cap()
                    else:
                        self.check_cap()
                    _logger.info('Buzz chat skipped for %s: %s',
                                 self.name, _budget_code)
                    if channel:
                        channel.message_post(
                            body=self._md_to_html('⚠️ **%s**' % _budget_msg),
                            message_type='notification',
                            subtype_xmlid='mail.mt_note',
                        )
                    return None

        # Avoid responding to our own agents (prevents loops)
        author_partner = message.author_id
        agent_partners = self.agent_ids.mapped('agent_id.partner_id')
        if author_partner and author_partner in agent_partners:
            return None

        # Skip messages mirrored from the web UI to avoid double-processing
        if self.env.context.get('buzz_web_ui_sync'):
            return None

        # Mirror incoming user/human message to shared web UI session
        is_human = author_partner not in agent_partners
        if is_human:
            self._buzz_sync_message_to_session(msg_text, role='user')

        # Limit consecutive agent turns (configurable)
        max_depth = self.buzz_a2a_max_depth or 3
        if depth >= max_depth:
            _logger.info('Buzz chat max depth reached for quest %s', self.name)
            return None

        # Route to the best agent
        agent_rel = self._buzz_route_message(message)

        if not agent_rel:
            # No agent matched — try proactive creation
            topic = msg_text[:50]
            result = self._buzz_suggest_or_create_agent(topic)
            if result.get('created') and result.get('agent'):
                agent_rel = self.agent_ids.filtered(
                    lambda r: r.agent_id == result['agent'])
                if agent_rel:
                    agent_rel = agent_rel[0]
                # Notify channel about the new agent
                self._buzz_post_as_agent(
                    result['agent'], result['message'], channel)
            else:
                # Post suggestion or limit message as quest (bot_user)
                if channel:
                    channel.message_post(
                        body=self._md_to_html(result["message"]),
                        message_type='comment', subtype_xmlid='mail.mt_comment')
                return None

        if not agent_rel:
            return None

        # Run the selected agent
        try:
            answer = self._buzz_run_agent(agent_rel, msg_text, history_ctx)
            if not answer or not channel:
                return answer

            posted = self._buzz_post_as_agent(
                agent_rel.agent_id, answer, channel, internal=(depth > 0))

            # Mirror agent response to shared web UI session
            self._buzz_sync_message_to_session(answer, role='assistant', agent=agent_rel.agent_id)

            # Agent-to-agent: if answer @mentions another agent, route to them
            next_rel = self._buzz_route_message_from_text(answer, exclude=agent_rel.agent_id)
            if next_rel and depth < max_depth - 1:
                # Build a synthetic message for the next agent
                synthetic = self.env['mail.message'].new({
                    'body': f'<p>{answer}</p>',
                    'model': 'discuss.channel',
                    'res_id': channel.id,
                    'author_id': agent_rel.agent_id.partner_id.id,
                })
                self._buzz_chat(
                    synthetic, channel, answer, history_ctx, depth=depth + 1)

            return answer
        except Exception as e:
            _logger.error('Buzz chat failed for quest %s: %s', self.name, e)
            return None

    def _buzz_route_message_from_text(self, text, exclude=None):
        """Route based on plain text, optionally excluding an agent."""
        self.ensure_one()
        text_lower = (text or '').lower()
        for rel in self.agent_ids:
            agent = rel.agent_id
            if exclude and agent == exclude:
                continue
            alias = (agent.alias_name or '').lower()
            if alias and f'@{alias}' in text_lower:
                return rel
        return None

    # ── Coworker channel integration ──

    partner_id = fields.Many2one(
        'res.partner', string='Channel Partner',
        help='Created automatically when coworker joins a discuss channel.')

    def _ensure_partner(self):
        """Create or return res.partner for this coworker.
        
        Idempotent — does nothing if partner_id already set.
        Created lazily — only when coworker joins a channel.
        """
        self.ensure_one()
        if self.partner_id:
            return self.partner_id
        partner = self.env['res.partner'].sudo().create({
            'name': self.name or 'AI Coworker',
            'email': f'{self.channel_alias or self.name or "coworker"}@coworker.vertel.se',
            'is_company': False,
        })
        self.write({'partner_id': partner.id})
        return partner

    def _route_message(self, message):
        """Route an incoming discuss message to this coworker for AI processing.

        Checks response_mode, then calls chat() to process through AgentLoop
        and post a response.
        Falls back to _buzz_route_message if in buzz mode.
        """
        self.ensure_one()
        if self._get_effective_orchestration_mode() == 'buzz':
            return self._buzz_route_message(message)

        from odoo.tools.mail import html2plaintext

        # Find the active chat/channel init_type for this coworker
        active_init = self.init_type_ids.filtered(
            lambda it: it.init_type in ('chat', 'channel') and it.enabled
        )
        if not active_init:
            _logger.warning(
                "No active chat/channel init_type for coworker %s",
                self.name,
            )
            return None

        init = active_init[0]

        # Check response_mode
        if init.response_mode == 'mention':
            # Already matched by @mention in mail_message.py — proceed
            pass
        elif init.response_mode == 'trigger':
            # Check trigger words
            if not init.chat_trigger_words:
                return None
            msg_text = html2plaintext(message.body or '')
            triggers = [w.strip().lower() for w in init.chat_trigger_words.split(',')]
            if not any(t in msg_text.lower() for t in triggers):
                return None
        # 'always' — no check needed

        # Get channel and bot user
        channel = self.env['discuss.channel'].browse(message.res_id)
        if not channel.exists():
            return None

        # Resolve bot user from chat init_type, or channel partners
        bot_user = None
        if init.init_type == 'chat' and init.chat_user_id:
            bot_user = init.chat_user_id

        # Process via chat() method (creates session, runs AgentLoop, posts response)
        return self.chat(message, channel=channel, bot_user=bot_user)

    @api.model
    def _migrate_init_types(self):
        """Create ai.coworker.init_type records for quests missing them.
        
        Idempotent — safe to call multiple times.
        Called automatically on module upgrade.
        """
        quests = self.search([('init_type_ids', '=', False)])
        created = 0
        for quest in quests:
            old_type = quest.init_type or 'manual'
            vals = {
                'coworker_id': quest.id,
                'init_type': old_type,
                'active': quest.status == 'active',
            }
            if old_type == 'web_ui':
                pass
            elif old_type == 'chat':
                # OBS (coworker-dispatch-owner D1): här kopierades tidigare
                # `quest.chat_user_id` hit — men det fältet skrevs aldrig av
                # någon, så kopian var cirkulär och alltid tom.
                # `_ensure_chat_user()` sätter båda fälten när init-typen
                # aktiveras; den här grenen ska inte försöka igen.
                vals['use_chat_history'] = quest.use_chat_history
                vals['chat_history_limit'] = quest.chat_history_limit
            elif old_type == 'channel':
                vals['channel_id'] = quest.channel_id.id if quest.channel_id else False
            elif old_type == 'mail':
                pass
            elif old_type == 'cron':
                vals['cron_id'] = quest.cron_id.id if quest.cron_id else False
                vals['filter_domain'] = quest.filter_domain
            elif old_type == 'server_action':
                vals['server_action_id'] = quest.server_action_id.id if quest.server_action_id else False

            self.env['ai.coworker.init_type'].create(vals)
            created += 1

        if created:
            _logger.info('Migration: Created %d ai.coworker.init_type records', created)
        # Also seed any missing types for ALL quests
        self._seed_all_init_types()
        return created

    @api.model
    def _seed_all_init_types(self):
        """Seed ALL 9 init_type records for every quest that's missing any.
        
        This ensures all options (web_ui, chat, channel, mail, cron,
        server_action, powerbox, manual, openai_api) are available
        in the many2many_tags widget for every quest.
        """
        quests = self.search([])
        seeded = 0
        for quest in quests:
            existing = set(
                it.init_type for it in quest.init_type_ids
            )
            for itype, _label in INIT_TYPES:
                if itype not in existing:
                    self.env['ai.coworker.init_type'].create({
                        'coworker_id': quest.id,
                        'init_type': itype,
                        'enabled': itype in ('manual', 'web_ui'),
                    })
                    seeded += 1
        if seeded:
            _logger.info('Seeded %d missing init_type records', seeded)
        return seeded

    @api.model
    def _ensure_init_resources(self, records=None):
        """Säkerställ att alla aktiva init-types har sina resurser.

        - watch: base_automation + kopplad server action (kod som anropar
          rätt ai.coworker via _trigger_watch)
        - mail: mail.alias som pekar på ai.coworker.session

        Idempotent — anropas av <function> i data/ensure_init_resources.xml
        vid varje moduluppdatering (checkmodule --init kör inga migrationer).
        """
        watch_count = mail_count = 0
        # Fixa server action-koden på ALLA watch base_automations (även om
        # init-typen är avstängd — automationen kan fortfarande trigga).
        for it in self.env['ai.coworker.init_type'].search([
                ('init_type', '=', 'watch'),
                ('base_automation_id', '!=', False)]):
            try:
                if it.enabled:
                    it._ensure_watch()
                else:
                    it._ensure_watch_action()
                watch_count += 1
            except Exception as e:
                _logger.warning('ensure watch failed for trigger %s: %s',
                                it.id, e)
        for it in self.env['ai.coworker.init_type'].search([
                ('enabled', '=', True), ('init_type', '=', 'mail')]):
            try:
                it._ensure_mail_alias()
                mail_count += 1
            except Exception as e:
                _logger.warning('ensure mail failed for trigger %s: %s',
                                it.id, e)
        _logger.info('ensure_init_resources: watch=%s mail=%s',
                     watch_count, mail_count)
        # Adoption (explicit-agent-tools): seed-agenterna skapades i tidigare
        # versioner utan tool_ids (odoo-verktyg registrerades implicit via
        # builtin_tools()). Nu när verktyg måste anges EXPLICIT fylls
        # saknade verktyg på idempotent för kända xmlid-agenterna.
        try:
            self._adopt_seed_agent_tools()
        except Exception as e:
            _logger.warning('adopt seed agent tools misslyckades: %s', e)
        # sv_SE-vyöversättningsvakt (view-translation-guard): korrigera
        # översatta fältnamn i vyer — skyddar mot felaktig i18n_extra/sv.po
        # (crm) som annars återskapas av --load-language=sv vid uppdatering.
        try:
            if 'ir.ui.view' in self.env:
                self.env['ir.ui.view']._fix_swedish_view_arch()
        except Exception as e:
            _logger.warning('view-translation-guard misslyckades: %s', e)
        return watch_count + mail_count

    def _adopt_seed_agent_tools(self):
        """Fyll på explicita tool_ids på kända seed-agenter (idempotent).

        Gäller agenter skapade i tidigare versioner (data-XML noupdate)
        som saknar tool_ids sedan verktygen blev explicita. Användarnas
        egna anpassningar skrivs aldrig över — bara SAKNADE verktyg läggs till.

        ALLTID via ORM (`agent.write({'tool_ids': [(4, id)]})`) — aldrig mot
        `ai_agent_tool_custom_rel` direkt. Den tabellen är bara ORM:ens
        lagringsbacke för many2many-fältet `tool_ids` på `ai.agent`; den har
        ingen egen modell och inga hooks. En INSERT i den förbigår
        cachen, `create_uid`/`write_date`, eventuella `@api.depends` och
        spårbarheten — och ser ändå ut att ha lyckats.
        """
        tool_by_name = {t.name: t for t in self.env['ai.tool'].search([])}

        def _adopt(xmlid, names):
            agent = self.env.ref(
                'ai_agent_core.' + xmlid, raise_if_not_found=False)
            if not agent:
                return
            recs = self.env['ai.tool'].browse([
                tool_by_name[n].id for n in names
                if n in tool_by_name])
            missing = recs - agent.tool_ids
            if missing:
                agent.write({'tool_ids': [(4, t.id) for t in missing]})
                _logger.info(
                    'Adopted tools on %s: %s',
                    agent.name, missing.mapped('name'))

        _adopt('agent_odoo_business', [
            # `describe_available` (tool-call-quality D4): agenten som söker
            # i Odoo-modeller ska kunna fråga vad som finns INNAN den gissar
            # ett modellnamn. Session 28097 gjorde fem `ir.model`-sökningar
            # för att hitta mail-modellen.
            'describe_available', 'describe_model', 'odoo_search',
            'odoo_create', 'odoo_call_method', 'odoo_write', 'odoo_unlink',
            'okf_search',
        ])
        # Kostnadskontext på ledar-agenten ("Allmän kärna").
        #
        # Verktygen fanns i ai.tool (id 215/216, aktiva) men var kopplade
        # till INGEN agent och INGEN grupp — alltså osynliga. `_session_tool_ids`
        # bygger listan ur settings-default + agenternas tool_ids + coworkerns
        # tool_ids, och ingen av de tre vägarna innehöll dem. Följden i drift:
        # `cost_context_get` nekades med "Unknown or not-allowed tool" och
        # kostnaden kunde inte bokföras på ett projekt.
        #
        # Ledar-agenten är rätt hemvist: kostnadskontext är en
        # sessionsövergripande uppgift, inte en Odoo-affärsmodellfråga
        # (Odoo-specialist) eller en research-uppgift.
        # `graph_query` (del4-kontexttesterna 2026-11-21): grafen är byggd
        # — 12 141 MailMessage, 5 248 OdooPartner, 4 333 SENT_BY — men
        # verktyget låg bara på Mail-triage. Allmän assistent kunde därför
        # inte svara på "vem mailade om det här projektet?". Ledar-agenten
        # är rätt hemvist: graf-frågor är en sessionsövergripande förmåga,
        # inte en mail-specifik.
        _adopt('agent_default_core', [
            'cost_context_get', 'cost_context_set', 'graph_query',
        ])
        _adopt('agent_research', ['odoo_web_search', 'odoo_fetch_url'])
        # Nyhetsbevakaren: `personal_memory` tillkom efter att agenten
        # seedades (news-agent 5.3). Utan den kunde agenten läsa minnet
        # (`okf_search`) men inte SKRIVA ett inlärt antal/källa — skillen
        # instruerade något verktyget inte hade.
        _adopt('agent_news_watcher', [
            'news_fetch', 'news_digest', 'okf_search', 'personal_memory',
        ])
        _adopt('agent_invoice_partner', [
            'describe_model', 'odoo_search', 'odoo_create',
        ])
        _adopt('agent_invoice_analyser', [
            'describe_model', 'odoo_search', 'odoo_create',
            'odoo_call_method', 'odoo_write',
        ])
        # OKF + graf på ALLA agenter som rör data (2026-11-21).
        #
        # Principen: "så fort vi har OKF måste vi använda dem". 29 248
        # personliga koncept och 63 589 company-koncept är bara användbara
        # om agenten kan SÖKA dem — annars är de ett arkiv ingen öppnar.
        #
        # `okf_search`  — sök kunskap (koncept, hybrid vektor + fulltext)
        # `graph_query` — följ relationer (vem hänger ihop med vem)
        #
        # Båda är READ-ONLY. Att lägga dem på alla är en tillgång, inte en
        # risk: de kan inte skriva, och svaret är alltid filtrerat på
        # användarens rättigheter (_resolve_visible_sources).
        _KNOWLEDGE_TOOLS = ['okf_search', 'okf_query', 'graph_query']
        _adopt('agent_odoo_business', _KNOWLEDGE_TOOLS)
        _adopt('agent_research', _KNOWLEDGE_TOOLS)
        _adopt('agent_news_watcher', _KNOWLEDGE_TOOLS)
        _adopt('agent_office_dokument', _KNOWLEDGE_TOOLS)
        _adopt('agent_invoice_partner', _KNOWLEDGE_TOOLS)
        _adopt('agent_invoice_analyser', _KNOWLEDGE_TOOLS)
        _adopt('agent_partner_enrichment', _KNOWLEDGE_TOOLS)

    def _ensure_all_init_types(self):
        """Skapa en komplett init_type-rad-uppsättning (en per INIT_TYPES-typ)
        för medarbetaren om rader saknas. Idempotent.

        Gör att many2many_checkboxes med domain [('coworker_id','=',id)] kan
        visa varje typ som en kryssruta — användaren väljer en av varje,
        rader skapas/aktiveras automatiskt av _inverse_active_init_types.
        """
        for rec in self:
            rec._dedupe_init_types()
            # Sök-baserad (inte bara One2many-cache) — cachen kan vara stale
            # direkt efter create(), vilket annars skapar duplikatrader.
            existing = {
                r.init_type for r in self.env['ai.coworker.init_type'].search(
                    [('coworker_id', '=', rec.id)])
            }
            for itype, _label in INIT_TYPES:
                if itype not in existing:
                    self.env['ai.coworker.init_type'].create({
                        'coworker_id': rec.id,
                        'init_type': itype,
                        # Web-UI och manual aktiva som default; övriga
                        # skapas avstängda men synliga i kryssrute-UI:t.
                        'enabled': itype in ('manual', 'web_ui'),
                        'sequence': 10,
                    })

    def _dedupe_init_types(self):
        """Konsolidera duplikatrader per init_type (behåll en aktiv, radera resten).

        Känd bugg 2026-09-02: `_ensure_all_init_types` kunde skapa en andra rad
        för samma init_type när One2many-cachen var stale (t.ex. coworker 20
        'General Assistant' hade två web_ui-rader: id 152 + 5882). Denna metod
        ser till att det bara finns EN rad per init_type.
        """
        for rec in self:
            by_type = {}
            for it in self.env['ai.coworker.init_type'].search(
                    [('coworker_id', '=', rec.id)]):
                by_type.setdefault(it.init_type, []).append(it)
            for itype, rows in by_type.items():
                if len(rows) <= 1:
                    continue
                active = [r for r in rows if r.enabled]
                keep = active[0] if active else rows[0]
                for r in rows:
                    if r.id != keep.id:
                        r.unlink()
                _logger.warning(
                    'ai.coworker %s: removed %d duplicate rows for init_type=%s (keeping id %d)',
                    rec.id, len(rows) - 1, itype, keep.id)    # ── Record Context Injection (ported from ai_agent_context) ──

    # ── Sökstrategi: mappning och seedning (fas 13.3, 13.4) ──────────────

    @api.model
    # ── Väg 2: separata trösklar per signal (design.md §17.4) ──────────
    #
    # Problemet var aldrig att en tröskel fanns — det var att DET FANNS EN
    # och den jämförde två tal på olika skalor. `min_score` antog att den
    # summerade poängen var en cosine-similaritet (0…1). Den är en summa av
    # en cosine (0…1) och en onormaliserad `ts_rank` (mätt max ~0.061 mot
    # den här korpusen). Att filtrera summan på 0.7 var att be om tomt.
    #
    # Lösningen är inte att hitta "den rätta" siffran. Det finns ingen — de
    # två signalerna har olika enheter. Lösningen är att ge varje signal sin
    # egen tröskel, i sin egen enhet.
    #
    # MÄTT mot `social` 2026-09-14, modell embed-multilingual-v3.0:
    #
    #   fråga                          bästa koncept   rätt topp-1?
    #   Vem är VD?                        0.5139          ✓
    #   vilken roll har användaren        0.4848          ✓
    #   Azure Interior kund               0.7120          ✓
    #   kontaktuppgifter till kunden      0.5359          ✓
    #   zzzznonsense qwerty               0.3586          BRUS
    #   asdfghjkl                         0.3910          BRUS
    #
    #   Verkliga frågor: 0.4848–0.7120.  Brus: 0.3586–0.3910.
    #   → GAP +0.0938. 4/4 rätt topp-1.
    #
    # Cosine-golvet är alltså ~0.39 (under det är allt brus), inte 0.
    # `ts_rank` når samtidigt ~0.061 för en träff och ~1e-20 (golv) för
    # ingen träff — därför är dess användbara tröskel ~0.01, inte 0.15.
    #
    # Trösklarna nedan bor i KOD, inte i fält per coworker. Fälten
    # `min_ts_rank`/`min_cosine` på ai.coworker finns ÄNNU INTE — den här
    # kommentaren påstod det en gång, vilket är exakt §15-mönstret ("ett
    # fält som beskrivs men inte byggts"). Att göra dem sättbara är rätt
    # nästa steg, men tills dess ska texten inte lova mer än koden håller.
    #
    # Det som INTE är sättbart är den enskilt viktigaste begränsningen:
    # en kund med en egen korpus kan inte justera sin tröskel utan en
    # kodändring.
    #
    # `min_score` behålls i signaturen som ett HÄRLETT värde för
    # bakåtkompatibilitet med ai.search.source-kontraktet, men används
    # inte som filter.
    #
    # EN VIKTIG ÄRLIGHET: dessa tal är mätta mot 4 unika koncept i en
    # testkorpus. De är rätt ORDNING och rätt storleksordning, men de måste
    # kalibreras om när korpusen växer — särskilt `min_cosine`, eftersom
    # ett större korpus alltid innehåller något som ligger nära.
    def _search_thresholds(self, strategy=None):
        """Mappa strategi → trösklar PER SIGNAL (väg 2, §17.4).

        Returns:
            dict med min_cosine, min_ts_rank, semantic_weight, limit
            och det härledda min_score (för loggning/bakåtkompatibilitet).
        """
        table = {
            # få, säkra träffar — vektorn får styra hårt
            'precision': {'min_cosine': 0.48, 'min_ts_rank': 0.030,
                          'semantic_weight': 0.8, 'limit': 5},
            'balanced': {'min_cosine': 0.41, 'min_ts_rank': 0.010,
                         'semantic_weight': 0.7, 'limit': 10},
            # brett, tillåt brus — textsignalen får bära
            'recall': {'min_cosine': 0.39, 'min_ts_rank': 0.001,
                       'semantic_weight': 0.5, 'limit': 20},
            'detective': {'min_cosine': 0.39, 'min_ts_rank': 1e-20,
                          'semantic_weight': 0.4, 'limit': 15},
        }
        params = dict(table.get(strategy or 'balanced', table['balanced']))
        # Härlett värde: den gamla ytan. Inte ett filter — en rapport.
        params['min_score'] = params['min_cosine']
        return params

    def _search_strategy_weights(self, strategy=None):
        """Mappa strategi → (min_score, semantic_weight, limit).

        Behålls som namn för bakåtkompatibilitet (anropas från
        `_apply_search_profile` och testerna). Delegerar till
        `_search_thresholds` så att det bara finns EN sanning om
        trösklarna.
        """
        return self._search_thresholds(strategy)

    def _legacy_strategy_weights(self, strategy=None):
        """DEN GAMLA TABELLEN — kvar endast som historik, kopplas INTE in.

        `min_score` antog en gemensam skala för två signaler med olika
        enheter. Se `_search_thresholds` för den mätta ersättaren, och
        design.md §17 för mätningen som fällde den.

        Behålls för att den bär historiken i sig: nästa gång någon vill
        "bara höja tröskeln" ska det synas att det redan provats.
        """
        table = {
            'precision': {'min_score': 0.7, 'semantic_weight': 0.8,
                          'limit': 5},
            'balanced': {'min_score': 0.4, 'semantic_weight': 0.7,
                         'limit': 10},
            'recall': {'min_score': 0.2, 'semantic_weight': 0.5,
                       'limit': 20},
            'detective': {'min_score': 0.15, 'semantic_weight': 0.4,
                          'limit': 15},
        }
        return dict(table.get(strategy or 'balanced', table['balanced']))

    @api.model
    def _search_profile_presets(self, profile):
        """Mappa memory_profile → sökfältens värden (fas 13.3).

        Returnerar bara de nycklar som profilen faktiskt säger något om;
        resten behåller sina defaults. `session_only` sätter medvetet
        `hybrid_search=False` och tomma källor: en session-only-medarbetare
        ska inte söka i ett beständigt minne alls.
        """
        # D5: en profil får bara peka på källor som faktiskt svarar.
        # `is_wired` läses ur katalogen — hårdkoda aldrig listan, för då
        # fortsätter profilen lova en källa som ingen kopplat in (mätt
        # 2026-10-14: 1 av 4 källor wired; både hermes och balanced pekade
        # på `graph`, som har 0 noder). Blir en källa wired följer den med
        # automatiskt, utan att presetet rörs.
        Source = self.env['ai.search.source']

        def _src(codes):
            wired = Source.search([
                ('code', 'in', codes), ('is_wired', '=', True)]).ids
            return [(6, 0, wired)]

        presets = {
            'hermes': {
                'search_sources': _src(
                    ['okf_concept', 'ai_memory', 'graph']),
                'search_strategy': 'detective',
                'hybrid_search': True,
                'graph_enrichment': True,
                'graph_enrichment_hops': 2,
            },
            'balanced': {
                'search_sources': _src(['okf_concept', 'graph']),
                'search_strategy': 'precision',
                'hybrid_search': True,
                'graph_enrichment': True,
                'graph_enrichment_hops': 1,
            },
            'session_only': {
                'search_sources': [(5, 0, 0)],  # rensa
                'search_strategy': 'balanced',
                'hybrid_search': False,
                'graph_enrichment': False,
            },
        }
        return presets.get(profile or 'balanced', presets['balanced'])

    def _apply_search_profile(self, profile=None, force=False):
        """Seed sökfälten från `memory_profile`.

        `force=False` (default) rör bara fält användaren inte satt själv:
        källor töms inte om de redan valts, och en explicit strategi skrivs
        inte över. `force=True` används när profilen byts medvetet i UI:t.
        """
        self.ensure_one()
        profile = profile or self.memory_profile
        vals = self._search_profile_presets(profile)
        if not force:
            if self.search_sources:
                vals.pop('search_sources', None)
            # defaultvärdet 'balanced' betyder "inte vald" — bara ett
            # uttalat val ska skyddas
            if self.search_strategy and self.search_strategy != 'balanced':
                vals.pop('search_strategy', None)
        self.write(vals)
        return vals

    # ── Multi-source recall (fas 13.5–13.9) ──────────────────────────────

    def _search_backends(self):
        """Dispatch-tabell: backend-nyckel → anropbar funktion.

        EN sanning om vilka backends som finns. `ai.search.source.backend`
        valideras mot samma nycklar, så en källa kan inte peka på en
        backend som ingen kan köra.
        """
        Okf = self.env['ai.okf.concept']
        Mem = self.env['ai.memory']

        def _okf(query, scope, owner_id, params, **kw):
            return Okf._okf_search(
                query, scope=scope, owner_id=owner_id,
                limit=params['limit'],
                hybrid=kw.get('hybrid', True),
                # Injiceringsvägen skickar `semantic=False` (D7): anropet
                # är synkront och körs i request-tråden. Utan forwarding
                # här blev grafberikningen en andra blockerande
                # embedding-väg i samma injektion.
                semantic=kw.get('semantic', True),
                semantic_weight=params['semantic_weight'],
                # VÄG 2 (§17.4): trösklarna är per signal och skickas med
                # som de är. `_okf_search` applicerar dem som
                # (cosine >= min_cosine) OR (ts_rank >= min_ts_rank) —
                # ett urval, medan `score` fortfarande bär ordningen.
                min_cosine=params.get('min_cosine'),
                min_ts_rank=params.get('min_ts_rank'))

        def _ai_memory(query, scope, owner_id, params, **kw):
            """Sök i ai.memory — artefaktens egna vektorlager (pgvector).

            Ägandet avgörs av kopplingen, inte av ett fält på artefakten
            (ai-memory-okf-format): en artefakt syns för de agenter som
            kopplat den via ai.agent.memory, för sessionen den skapades i,
            eller för företaget.

            `scope='coworker'` ger den här medarbetarens agenters artefakter;
            `scope='personal'` användarens egna sessioner; `scope='company'`
            det delade lagret.
            """
            limit = params['limit']
            domain = [('archived', '=', False)]

            if scope == 'coworker':
                agent_ids = self.agent_ids.mapped('agent_id').ids
                if not agent_ids:
                    return []
                links = self.env['ai.agent.memory'].search([
                    ('agent_id', 'in', agent_ids),
                    ('active', '=', True),
                ])
                mem_ids = links.mapped('memory_id').ids
                if not mem_ids:
                    return []
                domain.append(('id', 'in', mem_ids))
            elif scope == 'personal':
                domain.append(('session_id.user_id', '=', owner_id))
            elif scope == 'company':
                domain.append(('quest_id.company_id', '=', owner_id))
            else:
                return []

            hits = []
            for mem in Mem.search(domain, limit=limit):
                chunks = mem.faiss_search(query, k=1)
                if not chunks:
                    continue
                # Score: cosine-värdet finns inte kvar efter faiss_search,
                # så vi använder en fast träffpoäng. Det är ärligt —
                # sökningen GJORDE en träff, och ordningen inom artefakten
                # är redan avgjord. Att hitta på ett tal vore värre.
                hits.append((mem, 0.5))
            return hits

        return {'okf_concept': _okf, 'ai_memory': _ai_memory}

    def _recall_from_source(self, source, query, scope, owner_id, params,
                            **kw):
        """Anropa EN backend. Fel isoleras per källa (13.6).

        Returnerar en lista av tupler `(record, score)`. En källa som inte
        är inkopplad returnerar tomt med en `info`-rad — den ska INTE se ut
        som ett fel, men inte heller som en sökning som gav noll träffar.
        """
        backends = self._search_backends()
        if source.backend not in backends:
            _logger.info(
                'Search source %s is not wired in (backend=%s) — skipping.',
                source.code, source.backend)
            return []
        if not source.is_wired:
            _logger.info(
                'Search source %s is a catalog entry without a wiring: %s',
                source.code, source.wired_note or 'ingen anledning angiven')
            return []
        try:
            records = backends[source.backend](query, scope, owner_id,
                                               params, **kw)
        except Exception as e:
            # ALDRIG `pass`. En felande källa måste synas.
            _logger.warning(
                'Search source %s failed (query=%r): %s',
                source.code, query, e, exc_info=True)
            return []
        return [(r, params['min_score']) for r in records]

    def _related_enrich(self, records, window=None, limit=None,
                        budget=None, user=None):
        """Föreslå relaterade poster nära i tiden (okf-temporal-recall D11).

        ETT EGET STEG EFTER SÖKNINGEN. Skälet står i design D11: en nära
        uppgift får inte konkurrera om `limit` med det mail frågan gällde.
        Sökvägen svarar "vilka koncept matchar frågan"; den här metoden
        svarar "vad mer ligger nära det vi hittade".

        VARFÖR INTE GRAFEN: `graph_enrichment` traverserar EXISTERANDE
        kanter. En uppgift som ännu inte är kopplad har ingen kant — och då
        kan grafen inte hitta den. Tidsnärhet finns just för att hitta det
        som inte är kopplat än.

        KANDIDATERNA HITTAS UTAN DOMÄNKUNSKAP: bryggorna registrerar sina
        modeller via `_okf_register_related()`; kärnan itererar listan och
        filtrerar på datum i fönstret och på gemensam part.

        Args:
            records: sökträffar (`[{record, ...}]`) — källan till part och
                tidsfönster.
            window: `(date_from, date_to)` eller None → inget fönster.
            limit: max antal poster (default `related_enrichment_limit`).
            budget: max tecken (default `related_enrichment_budget`).
            user: användaren (för tidszon).

        Returns:
            Text att lägga till kontexten, eller '' — aldrig ett fel.
        """
        self.ensure_one()
        if not self.related_enrichment:
            return ''
        if not window or window[0] is None or window[1] is None:
            return ''
        limit = limit if limit is not None else (
            self.related_enrichment_limit or 5)
        budget = budget if budget is not None else (
            self.related_enrichment_budget or 800)
        if limit <= 0 or budget <= 0:
            return ''
        try:
            return self._related_enrich_impl(records, window, limit, budget)
        except Exception as e:  # noqa: BLE001
            # Degraderar till INGEN berikning — aldrig till ett tomt svar.
            # Samma ärlighetskrav som grafberikningen: ett tystnat block
            # ska synas i loggen, inte se ut som "inget relaterat finns".
            _logger.warning('Related enrichment degraded: %s', e,
                            exc_info=True)
            return ''

    def _okf_hit_partner_ids(self, rec):
        """Part-id:n för en sökträff, lästa ur KÄLLPOSTEN.

        Ett `ai.okf.concept` speglar sin källa. Parten bor där — inte på
        konceptet. Vi slår upp källposten via `source_ref` och läser dess
        partfält. En källa som saknas eller inte går att läsa ger tom
        mängd, aldrig ett fel: en trasig referens får inte sänka
        berikningen.
        """
        source_ref = getattr(rec, 'source_ref', None)
        if not source_ref or ',' not in source_ref:
            return set()
        model, _sep, res_id = source_ref.partition(',')
        model = model.strip()
        try:
            res_id = int(res_id)
        except (TypeError, ValueError):
            return set()
        if model not in self.env:
            return set()
        try:
            source = self.env[model].sudo().browse(res_id)
            if not source.exists():
                return set()
            found = set()
            for fname in ('partner_id', 'partner_ids'):
                if fname in source._fields:
                    val = source[fname]
                    if val:
                        found.update(val.ids)
            return found
        except Exception as e:  # noqa: BLE001
            _logger.debug(
                'Related enrichment: %s could not be read (%s)',
                source_ref, e)
            return set()

    def _related_enrich_impl(self, records, window, limit, budget):
        """Berikningens kropp — hålls separat så felet fångas på ETT ställe."""
        Mixin = self.env['ai.okf.mixin']
        registry = Mixin._okf_related_models() or {}
        if not registry:
            return ''

        date_from, date_to = window
        # Gemensamma parter ur träffarna: det som gör "nära i tiden"
        # meningsfullt. Utan en gemensam kund är alla uppgifter i veckan
        # lika relevanta, dvs. ingen.
        #
        # FYND 2026-11-10: träffarna är `ai.okf.concept` — KONCEPTET har
        # inget `partner_id`. Parten finns på KÄLLPOSTEN som `source_ref`
        # pekar på (`user_mail_ai.mail,42` → mailen → `partner_id`).
        # Att läsa parten ur konceptet gav alltid tom mängd, och
        # berikningen var därför tyst död.
        partner_ids = set()
        for hit in records or []:
            rec = hit.get('record') if isinstance(hit, dict) else hit
            if rec is None:
                continue
            # Direkt på träffen, om modellen bär fältet (t.ex. ai.memory).
            for fname in ('partner_id', 'partner_ids'):
                if fname in getattr(rec, '_fields', {}):
                    val = rec[fname]
                    if val:
                        partner_ids.update(val.ids)
            # Via källposten — den väg som faktiskt gäller för koncept.
            partner_ids.update(self._okf_hit_partner_ids(rec))
        if not partner_ids:
            # Ingen gemensam kund → ingen berikning. Det är det NORMALLA
            # för en fråga som inte rör en kund, inte ett fel.
            _logger.debug(
                'Related enrichment: no shared partner in %s hits',
                len(records or []))
            return ''

        found = []
        for model_name, cfg in registry.items():
            if model_name not in self.env:
                continue
            date_field = cfg.get('date_field')
            partner_field = cfg.get('partner_field')
            if not date_field or not partner_field:
                # Utan datum eller part kan modellen bara nås via en
                # explicit länk — den hör inte i tidsberikningen.
                continue
            Model = self.env[model_name].sudo()
            if date_field not in Model._fields or \
                    partner_field not in Model._fields:
                continue
            # Partfältet kan vara many2one ELLER many2many. Kalendern
            # använder `partner_ids` (many2many); `'in'` fungerar för båda
            # i Odoo-domänen, men fälttypen avgör hur värdet tolkas — en
            # many2one jämförs mot en lista av id:n, en many2many matchar
            # om NÅGON av dess id:n finns i listan. Båda är rätt.
            domain = [
                (partner_field, 'in', list(partner_ids)),
                (date_field, '>=', date_from),
                (date_field, '<=', date_to),
            ]
            if 'active' in Model._fields:
                domain.append(('active', '=', True))
            try:
                recs = Model.search(domain, limit=limit * 2,
                                    order=date_field + ' asc')
            except Exception as e:  # noqa: BLE001
                _logger.info(
                    'Related enrichment: %s skipped (%s)', model_name, e)
                continue
            for rec in recs:
                when = rec[date_field]
                if not when:
                    continue
                found.append({
                    'kind': cfg.get('kind') or model_name,
                    'ref': '%s,%s' % (model_name, rec.id),
                    'label': (rec[cfg.get('label_field') or 'name'] or '')
                    if (cfg.get('label_field') or 'name') in rec._fields
                    else '',
                    'date': when,
                    'distance': abs((when - date_from).total_seconds())
                    if when < date_from
                    else abs((when - date_to).total_seconds())
                    if when > date_to
                    else 0,
                })

        if not found:
            return ''
        # Närmast först, sedan trunkera mot budgeten.
        found.sort(key=lambda d: (d['distance'], d['kind']))
        lines = []
        used = 0
        for item in found[:limit]:
            label = item['label'][:80]
            line = '- %s (%s): %s' % (
                item['ref'],
                item['date'].strftime('%Y-%m-%d'),
                ('"%s"' % label) if label else item['kind'])
            if used + len(line) > budget:
                break
            lines.append(line)
            used += len(line)
        if not lines:
            return ''
        return (
            '\n## Relaterat i tiden (förslag, inte fastställda kopplingar)\n'
            + '\n'.join(lines))

    def _graph_enrich(self, records, budget=None, hops=None):
        """Berika hittade koncept med kunskapsgrafen (13.8, 13.9).

        Returnerar en text som får läggas till injektionen. Degraderar med
        en varning — aldrig tyst — om grafen inte svarar. Grafen är
        read-only: `cypher()` vägrar skrivoperationer.
        """
        if not records:
            return ''
        budget = budget if budget is not None else self.graph_enrichment_budget
        hops = hops if hops is not None else self.graph_enrichment_hops
        # `_multi_source_recall` returnerar numera dictar (blandade modeller),
        # men den här metoden kan också anropas med ett ai.okf.concept-
        # recordset. Normalisera till en lista av record-objekt och filtrera
        # bort allt som inte är ett koncept — grafen har bara koncept som
        # noder.
        objs = []
        for r in records:
            if isinstance(r, dict):
                r = r.get('record')
            if r is not None and getattr(r, '_name', '') == 'ai.okf.concept':
                objs.append(r)
        keys = [r.concept_key for r in objs if r.concept_key][:5]
        if not keys:
            return ''
        try:
            # `graph.executor.cypher()` deklarerar EN resultatkolumn
            # (`AS result (r agtype)`). En Cypher-fråga som RETURNerar två
            # kolumner får "return row and column definition list do not
            # match", och agtype stödjer inte `+`/`coalesce` mot text.
            # Vi RETURNerar därför HELA noden (en kolumn) och plockar ut
            # name/summary i Python ur den parsade mappen.
            Executor = self.env['graph.executor']
            keys_lit = ', '.join(
                "'%s'" % k.replace('\\', '\\\\').replace("'", "\\'")
                for k in keys)
            rows = Executor.cypher(
                "MATCH (n)-[r*1..%d]-(m) WHERE n.name IN [%s] "
                "RETURN m LIMIT 20" % (max(1, int(hops)), keys_lit),
                read_only=True, timeout=5)
        except Exception as e:
            _logger.warning(
                'Grafberikning degraderade (hops=%s): %s', hops, e,
                exc_info=True)
            return ''
        out = []
        used = 0
        for row in rows or []:
            # cypher() parsar agtype-cellen: en nod blir en dict med sina
            # properties (name, summary, ...) — eller en sträng om noden
            # inte har några.
            if isinstance(row, dict):
                name = row.get('name') or '?'
                summary = (row.get('summary') or '')[:200]
            else:
                name, summary = str(row), ''
            line = '- %s: %s' % (name, summary) if summary else '- %s' % name
            # trunkera närmast-först: rader i den ordning grafen gav dem
            if used + len(line) > budget:
                break
            out.append(line)
            used += len(line)
        if not out:
            return ''
        return '\nGRAF-KONTEXT:\n' + '\n'.join(out)

    def _multi_source_recall(self, query, scope=None, owner_id=None,
                             user=None, strategy=None, sources=None,
                             **kw):
        """Sök över flera backends och slå samman resultaten (13.5).

        Dedup sker över KÄLLOR (13.5): samma koncept kan hittas av flera
        backends. Högsta score vinner. Inom en källa görs dedupen redan i
        SQL (fas 12.6).

        Returns:
            (records, diagnostics) där records är dedupnade och sorterade
            på score, och diagnostics är en dict för loggning/diagnos.
        """
        self.ensure_one()
        # Ägaruppslag (odoo-mind-memory-scope-isolation): den publika
        # recall-ytan löser ägaren ur scopet när anroparen inte angett
        # en. Den låga nivån (`_okf_search`) förblir strikt — den
        # kastar hellre än att bredda tyst.
        if owner_id is None and scope:
            if scope == 'company':
                owner_id = self.company_id.id or self.env.company.id
            elif scope == 'personal':
                owner_id = (user or self.env.user).id
            elif scope == 'coworker':
                owner_id = self.id
        strategy = strategy or self.search_strategy or 'balanced'
        params = self._search_strategy_weights(strategy)
        if self.hybrid_semantic_weight:
            params['semantic_weight'] = min(
                1.0, max(0.0, self.hybrid_semantic_weight))
        # Tidsstyrningen (okf-temporal-recall 5.2): avstängd → ingen
        # tidsvikt alls; `days > 0` → överstyr fönstrets bredd för ALLA
        # artefakttyper den här medarbetaren söker. Defaulten bor i
        # bryggornas registrering och rörs inte av detta.
        if not self.temporal_default_enabled:
            kw.setdefault('temporal', False)
        elif self.temporal_default_days and self.temporal_default_days > 0:
            defaults = self.env['ai.okf.mixin']._okf_temporal_defaults()
            overridden = {
                name: {'days': self.temporal_default_days,
                       'direction': cfg.get('direction', 'backward')}
                for name, cfg in (defaults or {}).items()
            }
            if overridden:
                kw.setdefault('temporal_defaults', overridden)
        sources = sources if sources is not None else self.search_sources
        sources = sources.filtered('active')
        if not sources:
            _logger.info(
                'Multi-source recall without active sources (coworker=%s, '
                'strategy=%s) — honestly empty.', self.id, strategy)
            return self.env['ai.okf.concept'].browse(), {
                'strategy': strategy, 'sources': [], 'per_source': {},
                'empty_reason': 'no active sources'}

        # Dedup-nyckeln är (MODELL, id), inte id. Två källor kan returnera
        # olika modeller med samma id — en ai.memory och ett ai.okf.concept
        # kan båda ha id 7. Med enbart `record.id` som nyckel försvann den
        # ena träffen tyst: sökningen såg ut att fungera och tappade
        # hälften (ai-memory-pgvector T5.3).
        best = {}          # (modell, id) → (record, score)
        per_source = {}
        for source in sources:
            hits = self._recall_from_source(
                source, query, scope, owner_id, params,
                hybrid=self.hybrid_search, **kw)
            per_source[source.code] = len(hits)
            for record, score in hits:
                key = (record._name, record.id)
                prev = best.get(key)
                if prev is None or score > prev[1]:
                    best[key] = (record, score)

        ranked = sorted(best.values(), key=lambda t: t[1], reverse=True)
        # Trösklarna tillämpas INNE i `_okf_search`, per signal (väg 2,
        # §17.4) — inte här. Skälet är att bara SQL-lagret ser de två
        # signalerna var för sig: när de väl slagits samman till en
        # viktad summa går cosine och ts_rank inte att skilja åt längre,
        # och då är man tillbaka i att jämföra två enheter mot en siffra.
        #
        # Historik: den här raden var tidigare ett `min_score`-filter som
        # medvetet INTE kopplades in, eftersom trösklarna (0.15–0.7) var
        # formulerade för cosine medan ts_rank når ~0.06 — varje strategi
        # hade blivit TYST TOM, inte svag utan blind. Väg 2 löser det
        # genom att ge varje signal sin egen tröskel i sin egen enhet.
        # `limit` bär fortfarande budgeten.
        ranked = ranked[:params['limit']]
        # Returvärdet får inte vara `ai.okf.concept.browse(...)`: listan kan
        # nu innehålla ai.memory-poster också, och browse skulle tolka deras
        # id:n som koncept-id. Vi returnerar en dict per träff i stället —
        # anroparen (_build_injection_prompt, _graph_enrich) läser `id` och
        # `_name` och behöver ingen gemensam modell.
        records = [
            {'id': r.id, '_name': r._name, 'record': r, 'score': s}
            for r, s in ranked
        ]
        return records, {
            'strategy': strategy,
            'params': params,
            'sources': sources.mapped('code'),
            'per_source': per_source,
            'deduped': len(best),
            'returned': len(records),
        }

    def _build_injection_prompt(self, user=None, agent=None, prompt='',
                                record=None, max_chars=6000):
        """Gemensam injiceringsfunktion (agent-memory-governance 3.x).

        ENDA injiceringskällan (full refaktor): användare → rekordkontext →
        minne (company/personal/coworker) → mission. Respekterar AI
        Medarbetarens memory_scopes + kopplingens hårda block och nivåer.
        Sessionhistorik hanteras av anroparen (history-parametern).

        Args:
            user: Aktuell användare (D2 — subjekt för personligt minne)
            agent: Specifik agent (kopplingens block/level gäller)
            record: Aktuell Odoo-post (powerbox/rekordkontext)
            prompt: aktuell fråga (används som query för L1-sök)
        """
        user = user or self.env.user
        parts = []
        budget = max_chars

        # 2. Aktuell användare — med TYDLIG instruktion så modellen aldrig
        # frågar vem användaren är (antaganden-delen av Agent Identity).
        if user and user.id and user.login and user.login != 'public':
            partner = user.partner_id
            company = user.company_id
            user_parts = [
                f"- Namn: {partner.name if partner else user.login}",
                f"- Inloggning: {user.login}",
                f"- E-post: {partner.email if partner and partner.email else '-'}",
                f"- Company: {company.name if company else '-'}",
            ]
            # Befattning från HR (personal-memory-sources)
            try:
                emp = self.env['hr.employee'].search([
                    ('work_email', '=', user.login),
                ] + ([('company_id', '=', company.id)] if company else []),
                    limit=1)
                if not emp and partner:
                    emp = self.env['hr.employee'].search(
                        [('work_contact_id', '=', partner.id)], limit=1)
                if emp and emp.job_id:
                    user_parts.append(f"- Job title: {emp.job_id.name}")
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
            user_name = partner.name if partner else user.login
            parts.append(
                '## Current user\n'
                f'You are talking to {user_name} ({user.login}). '
                f'Use THIS identity for every question about the user — '
                f'NEVER ask the user who they are.\n'
                + '\n'.join(user_parts)
            )

        # 2b. Tid- och schemakontext (agent-memory-governance D8b)
        # Aktuell tid + användarens möten (calendar.event) + arbetsschema
        # (hr.employee → contract → resource.calendar). Best-effort.
        #
        # Flaggan `use_time_context` styrde tidigare INGENTING — blocket
        # anropades ovillkorligt (ai-coworker-record-context 7.1). Ett fält
        # som ser ut att styra något men inte gör det är värre än inget.
        if self.use_time_context:
            try:
                time_block = self._build_time_schedule_block(user)
                if time_block:
                    parts.append(time_block)
            except Exception as e:
                _logger.warning('Tid/schema-block misslyckades: %s', e)

        # 3. Rekordkontext (L1-L3 från tidigare _extra_context) — aldrig
        # avbryt hela injektionen; rekordkontext är best-effort.
        if self.context_injection_enabled:
            try:
                # Sessionens EGEN rekordkontext är kanonisk (D1): den sattes
                # när turen skapades och bär frontendens osparade fältvärden.
                # Faller tillbaka på detektering för vägar som inte satte den.
                _sess = self._get_context_session()
                if _sess and _sess.ai_record_model:
                    self._inject_session_record(parts, _sess)
                else:
                    ch_ctx = self._get_channel_context()
                    if ch_ctx:
                        parts.append(
                            f"## User Context\n"
                            f"The user is currently viewing: {ch_ctx['model']}"
                            + (f" (record ID: {ch_ctx['record_id']})" if ch_ctx.get('record_id') else "")
                            + (f" in {ch_ctx['view_type']} view.\n" if ch_ctx.get('view_type') else ".\n")
                        )
                    if record is None:
                        record = self._get_ai_context_record() or self._get_session_context_record()
                    if record and record.exists():
                        parts.append(
                            f"## Current Record: {record._name} (ID: {record.id})\n"
                            f"You are interacting within this Odoo record. "
                            f"Use the field data below to answer questions about it.\n"
                        )
                        json_data = record._ai_serialize_fields_data(
                            max_fields=self.context_max_fields)
                        parts.append(f"### Record Fields\n```json\n{json_data}\n```\n")
                        if self.context_include_chatter and hasattr(
                                record, '_ai_serialize_messages_data'):
                            chatter = record._ai_serialize_messages_data()
                            if chatter:
                                clines = chatter.split('\n')
                                if len(clines) > self.context_chatter_limit:
                                    clines = clines[-self.context_chatter_limit:]
                                    chatter = '\n'.join(clines) + \
                                        "\n(older messages omitted)"
                                parts.append(
                                    f"### Chatter History (oldest -> newest)\n{chatter}\n")
            except Exception as e:
                _logger.error('Rekordkontext misslyckades: %s', e)

        # Session-minnen (bilagor/minnen knutna till sessionen — t.ex.
        # .eml-testets bilagor) injiceras så agenterna ser dem.
        sess = self._get_ai_context_record()
        if not sess or sess._name != 'ai.coworker.session':
            sess = False
        if sess and sess.memory_ids:
            mem_parts = []
            for m in sess.memory_ids.filtered(lambda x: not x.archived):
                if m.content:
                    mem_parts.append(
                        f"### {m.name or 'Bilaga/minne'}\n{m.content}")
            if mem_parts:
                parts.append(
                    '## Session attachments/memories (available to you)\n'
                    + '\n\n'.join(mem_parts))

        # Kopplingens block + effektiva nivåer (agent = specifik, annars medarbetarnivå)
        link = None
        if agent:
            link = self.agent_ids.filtered(lambda l: l.agent_id.id == agent.id)[:1]
        scope_codes = set(self.memory_scopes.mapped('code'))

        # 4-6. Minne per scope
        if 'ai.okf.concept' in self.env and scope_codes:
            company_id = self.company_id.id or self.env.company.id
            # Sökstrategin styr L1 (fas 13.10). Vikten kommer från
            # medarbetaren när den är satt, annars från strategin.
            strategy = self.search_strategy or 'balanced'
            s_params = self._search_strategy_weights(strategy)
            if self.hybrid_semantic_weight:
                s_params['semantic_weight'] = min(
                    1.0, max(0.0, self.hybrid_semantic_weight))
            # Semantisk injektion är opt-in (D7). Embedding-anropet är
            # synkront (20 s × 3 försök) och körs i request-tråden — tre
            # scope-loopar per tur ger upp till 180 s blockerad worker.
            # BM25 svarar på millisekunder och räcker för injektionens
            # syfte. Slås på via `ai_agent_core.injection_semantic`.
            injection_semantic = self.env['ir.config_parameter'].sudo() \
                .get_param('ai_agent_core.injection_semantic', 'False') == 'True'
            for scope in ('company', 'personal', 'coworker'):
                if scope not in scope_codes:
                    continue
                if link and getattr(link, 'block_%s' % scope, False):
                    continue  # hårt block
                level = self.memory_level or 'L1'
                if link:
                    level = link._effective_level(scope)
                if scope == 'company':
                    owner_id = company_id
                elif scope == 'personal':
                    owner_id = user.id
                else:
                    owner_id = self.id
                try:
                    block = self.env['ai.okf.concept']._okf_build_system_prompt_block(
                        scope, owner_id, query=prompt or self.description,
                        max_chars=min(budget // 2, 2000),
                        semantic_weight=s_params['semantic_weight'],
                        limit=s_params['limit'],
                        hybrid=self.hybrid_search,
                        injection_level={
                            'L0': 'summary_only',
                            'L1': 'summary_and_key',
                            'L2': 'summary_and_key',
                            'L3': 'full',
                        }.get(level, 'summary_and_key'),
                        semantic=injection_semantic)
                    if block:
                        parts.append(block)
                        budget -= len(block)
                except Exception as e:
                    # `warning` + traceback, inte `debug`: en injektion som
                    # tystnar är exakt mönstret fas 4–6 städade bort.
                    _logger.warning(
                        'Injection block %s misslyckades: %s', scope, e,
                        exc_info=True)

        # 6b. Grafberikning (fas 13.8). Egen signal, eget budgettak —
        # den får inte äta av minnesbudgeten.
        if self.graph_enrichment and 'ai.okf.concept' in self.env:
            try:
                scope = 'company' if 'company' in scope_codes else None
                if scope:
                    owner_id = self.company_id.id or self.env.company.id
                    hits, diag = self._multi_source_recall(
                        prompt or self.description or '', scope=scope,
                        owner_id=owner_id, user=user,
                        sources=self.search_sources.filtered(
                            lambda s: s.backend == 'okf_concept'),
                        semantic=injection_semantic)
                    if hits:
                        graph_text = self._graph_enrich(hits)
                        if graph_text:
                            parts.append(graph_text)
                            budget -= len(graph_text)
            except Exception as e:
                _logger.warning('Grafberikning misslyckades: %s', e,
                                exc_info=True)

        # 6c. Relaterade objekt nära i tiden (okf-temporal-recall D11/D12).
        # ETT EGET STEG EFTER SÖKNINGEN, med egen budget: det får inte äta
        # av minnesbudgeten och inte röra sökningens `limit`. Blocket är
        # märkt "förslag" — LLM:en formulerar svaret, och en temporär träff
        # får aldrig presenteras som en fastställd koppling.
        if self.related_enrichment and 'ai.okf.concept' in self.env:
            try:
                diag = self.env['ai.okf.concept']._okf_temporal_diag()
                window = (diag.get('from'), diag.get('to'))
                if window[0] and window[1]:
                    hits, _diag = self._multi_source_recall(
                        prompt or self.description or '', scope='company',
                        owner_id=self.company_id.id or self.env.company.id,
                        user=user,
                        sources=self.search_sources.filtered(
                            lambda s: s.backend == 'okf_concept'),
                        semantic=False)
                    related_text = self._related_enrich(
                        hits, window=window, user=user)
                    if related_text:
                        parts.append(related_text)
                        # Egen budget: dras INTE från `budget` — annars
                        # hade ett relaterat block kunnat tränga ut ett
                        # minnesblock. Blocket bär sin egen gräns
                        # (`related_enrichment_budget`).
            except Exception as e:
                _logger.warning('Relaterad berikning misslyckades: %s', e,
                                exc_info=True)

        # 6. Mission/values
        if self.use_company_info:
            company = self.env.user.company_id
            cinfo = []
            if company.company_mission:
                cinfo.append(f"## Company Mission\n{company.company_mission}")
            if company.company_values:
                cinfo.append(f"## Company Values\n{company.company_values}")
            if cinfo:
                parts.append("\n\n".join(cinfo))

        return "\n\n".join(parts)

    def _build_time_schedule_block(self, user=None):
        """Tid- och schemakontext (agent-memory-governance D8b).

        Bygger ett kompakt block med:
        - Aktuell tid (datum, veckodag, veckonummer, tidszon)
        - Användarens möten idag (calendar.event via partner_id, max 5)
        - Användarens arbetsschema (hr.employee → hr.contract →
          resource.calendar → attendances)
        - Förfallande todo (mail.activity, max 5)

        Best-effort: tyst no-op vid fel. Returnerar '' om inget att visa.
        """
        self.ensure_one()
        user = user or self.env.user
        if not user or not user.id or user.login == 'public':
            return ''

        from datetime import date, datetime, timedelta
        parts = []

        # ── Aktuell tid ──
        now = datetime.now()
        try:
            tz_name = user.tz or self.env.user.tz or 'Europe/Stockholm'
            from pytz import timezone
            now = datetime.now(timezone(tz_name))
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        weekday_sv = ['Monday', 'tisdag', 'onsdag', 'torsdag',
                      'fredag', 'Saturday', 'Sunday'][now.weekday()]
        iso_week = now.isocalendar()[1]
        time_parts = [
            f'- Nu: {now.strftime("%Y-%m-%d %H:%M")} ({weekday_sv}, v{iso_week})',
        ]

        # ── Möten idag (calendar.event via partner_id) ──
        try:
            if 'calendar.event' in self.env:
                partner = user.partner_id
                if partner:
                    today_start = datetime.combine(now.date(), datetime.min.time())
                    today_end = today_start + timedelta(days=1)
                    # Sök på partner_ids utan datumfilter (calendar.event.start
                    # har tz-konvertering som gör ORM-datumjämförelse opålitlig),
                    # filtrera sedan i Python.
                    events = self.env['calendar.event'].sudo().search([
                        ('partner_ids', 'in', partner.id),
                    ], limit=20)
                    events = events.filtered(
                        lambda ev: ev.start
                        and today_start <= ev.start < today_end)[:5]
                    if events:
                        event_lines = []
                        for ev in events:
                            start_sv = ev.start.strftime('%H:%M') if ev.start else '?'
                            ev_name = ev.name or '(unnamed)'
                            event_lines.append(f'- {start_sv}: {ev_name}')
                        time_parts.append('\nYour meetings today:')
                        time_parts.extend(event_lines)
        except Exception as e:
            _logger.debug('Calendar block failed: %s', e)

        # ── Arbetsschema (hr.employee → contract → resource.calendar) ──
        try:
            if 'hr.employee' in self.env:
                emp = self.env['hr.employee'].sudo().search([
                    ('work_email', '=', user.login),
                ] + ([('company_id', '=', user.company_id.id)]
                     if user.company_id else []),
                    limit=1)
                if not emp and partner:
                    emp = self.env['hr.employee'].sudo().search(
                        [('work_contact_id', '=', partner.id)], limit=1)
                if emp:
                    contract = self.env['hr.contract'].sudo().search([
                        ('employee_id', '=', emp.id),
                        ('active', '=', True),
                        ('state', 'in', ('open', 'draft')),
                    ], limit=1)
                    if contract and contract.resource_calendar_id:
                        cal = contract.resource_calendar_id
                        cal_info = [f'- Schema: {cal.name or "Arbetsschema"}']
                        today_idx = str(now.weekday())
                        attendances = self.env['resource.calendar.attendance'].sudo().search([
                            ('calendar_id', '=', cal.id),
                            ('dayofweek', '=', today_idx),
                            ('display_type', '!=', 'line_section'),
                        ], order='hour_from asc')
                        if attendances:
                            day_times = []
                            for att in attendances:
                                if att.day_period in ('morning', 'afternoon'):
                                    day_times.append(
                                        f'{att.hour_from:.0f}-{att.hour_to:.0f}')
                            if day_times:
                                cal_info.append(
                                    f'- Arbetstid idag: {", ".join(day_times)}')
                        time_parts.append('\n' + '\n'.join(cal_info))
        except Exception as e:
            _logger.debug('Work schedule block failed: %s', e)

        # ── Förfallande todo (mail.activity) ──
        try:
            if 'mail.activity' in self.env:
                today = date.today()
                activities = self.env['mail.activity'].sudo().search([
                    ('user_id', '=', user.id),
                    ('active', '=', True),
                    ('date_deadline', '<=', today),
                ], order='date_deadline asc', limit=5)
                if activities:
                    act_lines = ['\nDina uppgifter (todo):']
                    for act in activities:
                        dl = act.date_deadline
                        dl_str = dl.strftime('%Y-%m-%d') if dl else 'no deadline'
                        summary = act.summary or '(activity)'
                        act_lines.append(f'- ⚠ {summary} (due {dl_str})')
                    time_parts.extend(act_lines)
        except Exception as e:
            _logger.debug('Activity block failed: %s', e)

        if len(time_parts) <= 1:
            return ''  # Bara tiden — inget schema/möten att visa

        return '## Tid och schema\n' + '\n'.join(time_parts)

    def _extra_context(self):
        """Wrapper för bakåtkompatibilitet — ENDA injiceringskällan är
        _build_injection_prompt (full refaktor)."""
        res = super()._extra_context() if hasattr(super(), '_extra_context') else ''
        inj = self._build_injection_prompt(user=self.env.user, prompt='')
        return (res + '\n\n' + inj).strip() if inj else res

    def _inject_session_record(self, parts, sess):
        """Bygg promptblock för sessionens rekordkontext (singular/plural).

        Singular (form-vy): recordens fält + chatter.
        Plural (list-vy): markeringens id:n EXPLICIT + fältprojektion.
        Chatter utesluts för samlingar (R7: 35 x 20 meddelanden spränger
        prompten) om det inte slagits på explicit.

        Id:na exponeras explicit så att agenten kan använda dem i
        verktygsanrop utan att gissa — specen namnger inga verktyg
        (D8: verktygsuppsättningen varierar över tid).
        """
        model = sess.ai_record_model
        ids = sess.ai_record_ids or []
        if ids:
            # ── Plural: markering från list-vy ──
            parts.append(
                f"## Selected Records: {model} ({len(ids)} rows)\n"
                f"The user has these rows selected in a list view. "
                f"Use the ids below when acting on them.\n"
                f"### Record IDs\n```json\n{json.dumps(ids)}\n```\n"
            )
            if sess.ai_records_json:
                parts.append(
                    f"### Record Fields\n```json\n"
                    f"{sess.ai_records_json}\n```\n")
            if sess.ai_record_chatter:
                parts.append(
                    f"### Chatter History (oldest -> newest)\n"
                    f"{sess.ai_record_chatter}\n")
            return
        # ── Singular: en record från form-vy ──
        parts.append(
            f"## Current Record: {model} (ID: {sess.ai_record_id})\n"
            f"You are interacting within this Odoo record. "
            f"Use the field data below to answer questions about it.\n"
        )
        if sess.ai_record_json:
            parts.append(
                f"### Record Fields\n```json\n{sess.ai_record_json}\n```\n")
        if sess.ai_record_chatter:
            chatter = sess.ai_record_chatter
            _limit = self._ai_record_setting(
                'ai_record_chatter_limit', self.context_chatter_limit)
            if _limit:
                clines = chatter.split('\n')
                if len(clines) > _limit:
                    clines = clines[-_limit:]
                    chatter = '\n'.join(clines) + \
                        "\n(older messages omitted)"
            parts.append(
                f"### Chatter History (oldest -> newest)\n{chatter}\n")

    def _log_detect_source_error(self, source, error):
        """Registrera att en kontextkälla KASTADE — inte att den var tom.

        Fallback-kedjorna i `_detect_record()`, `_detect_records()` och
        `_chat_record_key()` prövar källor i prioritetsordning. Att en
        källa faller tillbaka på nästa är normalt; att den kastar är inte
        det. Utan den här raden går de två inte att skilja i efterhand
        (structural-discipline-gates D5).

        Skriver bara när källan kastar — en källa som returnerar tomt är
        ett giltigt svar och ska inte fylla felloggen.
        """
        _logger.warning('context source %s raised: %s', source, error)
        try:
            if 'ai.coworker.error' not in self.env:
                return
            sess = self._get_context_session()
            self.env['ai.coworker.error'].create({
                'session_id': sess.id if sess else False,
                'error_type': 'other',
                'message': 'context source %s raised: %s' % (source, error),
                'context': 'kontext-detektion (fallback-kedja)',
            })
        except Exception as log_err:
            # Får inte fälla turen — men får inte heller vara tyst.
            _logger.warning(
                'could not write ai.coworker.error for %s: %s',
                source, log_err)

    def _detect_record(self, kwargs):
        """Detect context record from available sources.

        Returnerar EN record (singular). För list-vy-markeringar, se
        `_detect_records()` — den returnerar ett recordset.

        Källa 3 (`context_record_model` ur env.context) är avvecklad
        (ai-coworker-record-context D1c): den var en tredje
        namnkonvention för samma sak. Se `_detect_records()` för den
        kanoniska vägen.

        En källa som kastar registreras i `ai.coworker.error` (D5) — en
        källa som returnerar tomt gör det inte. Fallback i sig är normalt.
        """
        # 1. Direct record parameter
        r = kwargs.get('record')
        if r and hasattr(r, 'exists') and r.exists():
            return r
        # 2. First from recordset
        records = kwargs.get('records')
        if records and len(records) > 0:
            return records[0]
        # 3. Sessionens egen rekordkontext (kanonisk bärare, D1)
        sess = self._get_context_session()
        if sess and sess.ai_record_model and sess.ai_record_id:
            try:
                r = self.env[sess.ai_record_model].browse(
                    int(sess.ai_record_id))
                if r.exists():
                    return r
            except Exception as e:
                self._log_detect_source_error('session_record', e)
        # 4. Channel context — den INKOMMANDE kanalen (D1b), inte
        #    self.channel_id.
        #
        #    Två vägar, i prioritetsordning:
        #    a) Kanalens EGEN vy-kontext (ai_context_*), satt av
        #       frontend-patchen vid varje DM-tur. Detta är den kanoniska
        #       vägen för DM/kanal — en DM är ingen vy, så kontexten måste
        #       komma från användarens AKTUELLA vy via meddelandet.
        #    b) Kanalens coworker-koppling → sessionens record (äldre väg).
        ch = kwargs.get('channel')
        if ch:
            try:
                recs, _vt = ch._get_ai_context_record()
                if recs:
                    return recs[0]
            except Exception as e:
                self._log_detect_source_error('channel_view_context', e)
            try:
                ch_sess = self._get_session_for_channel(ch)
                if ch_sess and ch_sess.ai_record_model \
                        and ch_sess.ai_record_id:
                    r = self.env[ch_sess.ai_record_model].browse(
                        int(ch_sess.ai_record_id))
                    if r.exists():
                        return r
            except Exception as e:
                self._log_detect_source_error('channel_session_record', e)
        # 5. Message model/res_id
        msg = kwargs.get('message')
        if msg:
            for src in [msg, getattr(msg, 'parent_id', None)]:
                if not src:
                    continue
                m = getattr(src, 'model', None) or getattr(src, 'res_model', None)
                rid = getattr(src, 'res_id', None)
                if m and rid and m != 'discuss.channel':
                    try:
                        r = self.env[m].browse(rid)
                        if r.exists():
                            return r
                    except Exception as e:
                        self._log_detect_source_error('message_record', e)
        # 6. Session objects
        if ch:
            sess = getattr(ch, 'ai_coworker_session_id', None)
            if sess and hasattr(sess, 'session_object_ids') and sess.session_object_ids:
                obj = sess.session_object_ids[0]
                if hasattr(obj, 'object_id') and obj.object_id:
                    return obj.object_id
        return None

    def _detect_records(self, kwargs):
        """Detect en MARKERING (plural) från list-vy.

        Returnerar ett recordset — eller tomt recordset när turen gällde
        en enskild record (då ansvarar `_detect_record()`).

        Källor, i prioritetsordning:
          1. Kanalens vy-kontext (`ai_context_*`), satt av frontend-patchen
             vid varje DM-tur (en DM är ingen vy — kontexten kommer från
             användarens AKTUELLA vy via meddelandet).
          2. `active_ids`/`_ai_context_ids` ur env.context, satt av
             frontend när användaren står i en list-vy.
        Samma mönster som server actions `records`.

        Vid markering över flera modeller returneras INGET recordset —
        beteendet är explicit (avvisning), aldrig en tyst delmängd (R4).
        """
        empty = self.env[self._name].browse(0)

        # 1. Kanalens kontext (DM/kanal-vägen).
        ch = kwargs.get('channel') if kwargs else None
        if ch:
            try:
                recs, _vt = ch._get_ai_context_record()
                if len(recs) > 1:
                    return recs
            except Exception as e:
                self._log_detect_source_error(
                    'channel_view_context (markering)', e)

        # 2. env.context (server actions, webb-UI).
        model = (self.env.context.get('_ai_context_ids_model')
                 or self.env.context.get('active_model'))
        ids = (self.env.context.get('_ai_context_ids')
               or self.env.context.get('active_ids'))
        if not model or not ids:
            return empty
        if model not in self.env:
            return empty
        try:
            ids = [int(i) for i in ids]
        except (TypeError, ValueError):
            return empty
        if len(ids) < 2:
            # En rad markerad är singular — låt _detect_record() hantera den.
            return empty
        try:
            recs = self.env[model].browse(ids).exists()
        except Exception as e:
            _logger.warning('_detect_records: kunde inte browsa %s: %s',
                            model, e)
            self._log_detect_source_error('env_context_ids', e)
            return empty
        return recs

    def _get_session_for_channel(self, channel):
        """Aktiv session för en kanal — via kanalens coworker-koppling.

        Ersätter den gamla heuristiken (matcha bot-partner mot
        kanalmedlemmar). Returnerar tomt recordset när ingen finns.
        """
        if not channel or not channel.exists():
            return self.env['ai.coworker.session'].browse(0)
        coworkers = channel.ai_coworker_ids | channel.ai_coworker_id
        if not coworkers:
            return self.env['ai.coworker.session'].browse(0)
        return self.env['ai.coworker.session'].search([
            ('coworker_id', 'in', coworkers.ids),
            ('status', '=', 'active'),
        ], limit=1, order='create_date desc')

    def _get_context_session(self):
        """Sessionen ur env.context — det KANONISKA paret (D1b).

        `_ai_context_model`/`_ai_context_id` betyder "aktuell session",
        inte "aktuell record". Nycklarna läses även av HITL, NATS- och
        sessionsminnes-vägarna — att sätta dem till en record kraschar
        HITL och tystar minnena.
        """
        if self.env.context.get('_ai_context_model') \
                != 'ai.coworker.session':
            return self.env['ai.coworker.session'].browse(0)
        sid = self.env.context.get('_ai_context_id') or 0
        if not sid:
            return self.env['ai.coworker.session'].browse(0)
        return self.env['ai.coworker.session'].browse(int(sid)).exists()

    def _get_channel_context(self, channel=None):
        """Get user view context from the INCOMING discuss channel.

        Läser den inkommande kanalen (D1b) — inte `self.channel_id`, som
        är coworkerns LÄNKADE kanal och ofta tom för en DM-assistent.

        Kontexten kommer från kanalens aktiva session (ai_record_*), inte
        från ett `ai_context_model`-fält på kanalen (som inte existerar i
        drift — ai_agent_context är oinstallerad).
        """
        channel = channel or self.channel_id
        if not channel or not channel.exists():
            return None
        sess = self._get_session_for_channel(channel)
        if not sess or not sess.ai_record_model:
            return None
        return {
            'model': sess.ai_record_model,
            'record_id': sess.ai_record_id or False,
            'record_ids': sess.ai_record_ids or False,
            'view_type': 'form' if sess.ai_record_id else 'list',
        }

    def _get_ai_context_record(self):
        """Get record from env.context."""
        m = self.env.context.get('_ai_context_model')
        rid = self.env.context.get('_ai_context_id')
        if m and rid:
            try:
                r = self.env[m].browse(int(rid))
                return r if r.exists() else None
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
        return None

    def _get_session_context_record(self):
        """Get record from active sessions' objects."""
        active = self.session_ids.filtered(lambda x: x.status == 'active')
        for s in active:
            if hasattr(s, 'session_object_ids') and s.session_object_ids:
                obj = s.session_object_ids[0]
                if hasattr(obj, 'object_id') and obj.object_id:
                    return obj.object_id
        return None

    def _ensure_agent(self):
        """Auto-create a default agent (and assignment) when the coworker
        has none.

        Implements the coworker-agent-bridge rule (coworker = shell,
        agent = brain): a coworker in single mode has exactly 1 agent.
        Without an agent the chat/channel/cron runs silently fail
        ('You must assign at least one agent') — this prevents that.
        """
        for rec in self:
            if rec.agent_ids:
                continue
            # Datadrivet modellval (bifrost-client-provisioning D5):
            # default från inställningar → billigaste aktiva modellen.
            # Aldrig hårdkodat record-id — saknas allt är det en felsituation
            # som syns via chat-guarden (ProviderError) + chatter-aktivitet.
            model = rec._resolve_default_model()
            agent = rec.env['ai.agent'].sudo().create({
                'name': rec.name or 'Default Agent',
                'description': f'Default agent for {rec.name or "coworker"}.',
                'model_id': model.id if model else False,
                'status': 'active',
                'sequence': 10,
            })
            rec.env['ai.coworker.agent'].sudo().create({
                'coworker_id': rec.id,
                'agent_id': agent.id,
                'sequence': 10,
                'role': 'member',
            })
            if model:
                rec._activity_check_model_assignment(model)
            _logger.info('Auto-created default agent %s for coworker %s'
                         ' (model=%s)', agent.name, rec.name,
                         model.name if model else 'INGEN')
        return True

    def _resolve_default_model(self):
        """Default-modellen för en coworker utan agent-modell.

        Kedjan (default-coworker-som-provider D3), helt datadrivet:
          1) default-medarbetarens ledande agents model_id
          2) ai_agent_core.default_model_id (ägs av Salt: ai_default_model)
          3) billigaste aktiva modellen (get_cheapest_model)

        VARFÖR medarbetaren först: den är användarens uttryckliga val.
        Parametern är en provisionerings- och reparationsdefault — att låta
        en Salt-skriven parameter slå ut ett medarbetarval vore samma fel
        som den här ändringen rättar (AI-ikonen styrdes av en tyst
        marknadsplats-inställning i stället för av användarens val).

        Returnerar ai.model-record eller tom records.
        """
        self.ensure_one()

        # 1. Default-medarbetarens ledande agent.
        #    Bolagets val (res.company.ai_default_coworker_id) är den enda
        #    uppslagningen — _ai_default_coworker() returnerar None när
        #    valet saknas eller är avaktiverat, och vi gissar inte vidare.
        try:
            company = self.company_id or self.env.company
            default_coworker = company.sudo()._ai_default_coworker()
            if default_coworker and default_coworker.id != self.id:
                # ai.coworker.agent är sorterad 'sequence asc' — första
                # posten är den ledande agenten.
                lead = default_coworker.agent_ids[:1]
                _eff = lead._effective_model() if lead else None
                if _eff:
                    return _eff
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln

        # 2. Den interna parametern (Salt/reparation).
        default_model_id = self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.default_model_id', '')
        if default_model_id and default_model_id.isdigit():
            model = self.env['ai.model'].browse(int(default_model_id))
            if model.exists():
                return model

        # 3. Billigaste aktiva modellen.
        try:
            from odoo.addons.ai_agent_core.core.provider import get_cheapest_model
            model = get_cheapest_model()
            if model:
                return model
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        return self.env['ai.model'].browse()

    def _activity_check_model_assignment(self, model):
        """Skapa chatter-aktivitet (mail.activity, TODO) när modellen
        auto-tilldelades (billigaste) — HITL: någon ska granska valet.

        Idempotent: max en öppen aktivitet per coworker med samma summary.
        """
        self.ensure_one()
        summary = ("Kontrollera modellval — agenten saknade konfigurerad modell, "
                   f"billigaste valdes automatiskt ({model.name}).")
        existing = self.env['mail.activity'].sudo().search_count([
            ('res_model', '=', 'ai.coworker'),
            ('res_id', '=', self.id),
            ('active', '=', True),
            ('summary', '=', summary),
        ])
        if existing:
            return False
        activity_type = self.env.ref('mail.mail_activity_data_todo', raise_if_not_found=False)
        if not activity_type:
            return False
        self.env['mail.activity'].sudo().create({
            'res_model_id': self.env['ir.model']._get('ai.coworker').id,
            'res_id': self.id,
            'activity_type_id': activity_type.id,
            'summary': summary,
            'note': ('The model was assigned automatically because the agent had no '
                     'configured model. Review it and set the right model on '
                     'the agent.'),
        })
        _logger.info('Activity created: model choice for coworker %s (auto-assigned %s)',
                     self.name, model.name)
        return True

    def _visible_models(self, init_type=''):
        """Return tillåtna modeller för en init_type, eller None = alla.

        - chat/channel/web_ui → None (alla modeller)
        - server_action/powerbox → model_ids-bundna modeller + aktuell kontext
        - cron/mail/webhook → coworkerns tool-bindningar (modeller som
          verktygen pekar på; utan bindning → None)
        """
        self.ensure_one()
        if init_type in ('chat', 'channel', 'web_ui'):
            return None
        if init_type in ('server_action', 'powerbox'):
            models = set(self.model_ids.mapped('model'))
            # aktuell rekordkontext läggs till i run/powerbox via env.context
            return models or None
        if init_type in ('cron', 'mail', 'webhook', 'openai_api'):
            models = set()
            for tool in self.sudo().tool_ids.filtered('active'):
                if tool.model_ids:
                    models |= set(tool.model_ids.mapped('model'))
            return models or None
        return None  # manual → alla

    def _ensure_default_coworker(self):
        """Adoptera/skapa default-coworkern "Allmän assistent" (idempotent).

        Anropas som <function> i data/default_coworker.xml vid varje
        datainläsning (install OCH checkmodule --init). Migrations körs inte
        av checkmodule (--init utan --update), så adoption av legacy-poster
        ("Allmän" från hooks/migration 1.8) måste ske här.

        Steg:
        1. Hitta default-coworkern via xmlid (inte via en flagga — default-
           valet bor på res.company sedan autonomy-tab-and-company-default)
        2. Byt namn "Allmän" → "Allmän assistent"
        3. Bind xmlids (coworker, lead-agent, länk) via ir.model.data
        4. Döp om lead-agenten "Allmän assistent" → "Allmän kärna"
        5. Säkerställ web_ui-init aktiverad (chatten kräver enabled)
        6. Sätt bolagets default när den är tom (färsk installation får
           annars ingen default alls — /ai/chat föll tillbaka på "första
           web_ui-coworker", vilket kunde bli en branschcoworker)
        7. Säkerställ sequence lägre än branschcoworkers (tyst tiebreak)
        """
        IrModelData = self.env['ir.model.data'].sudo()
        xmlid = IrModelData.search([
            ('module', '=', 'ai_agent_core'),
            ('name', '=', 'coworker_default_assistent'),
            ('model', '=', 'ai.coworker'),
        ], limit=1)
        keep = self.browse(xmlid.res_id).exists() if xmlid else self.browse()
        if not keep:
            return True  # data-XML skapar på ny installation

        # 2. Byt namn
        if keep.name in ('Allmän', 'General', 'General Assistant'):
            keep.write({'name': 'General Assistant'})
            _logger.info('Renamed default coworker -> General Assistant')

        # 3. Bind xmlids
        def _bind(name, model, res_id):
            existing = IrModelData.search([
                ('module', '=', 'ai_agent_core'), ('name', '=', name),
            ], limit=1)
            if existing:
                if existing.res_id != res_id or existing.model != model:
                    existing.write({'res_id': res_id, 'model': model})
            else:
                IrModelData.create({
                    'module': 'ai_agent_core', 'name': name,
                    'model': model, 'res_id': res_id, 'noupdate': True,
                })

        _bind('coworker_default_assistent', 'ai.coworker', keep.id)

        # 3b. Ordningen i chat-väljaren: default-medarbetaren ska stå först.
        #
        # ai.coworker.sequence har default 10. En branschcoworker som inte
        # sätter fältet hamnar också på 10, och då avgör `name asc` — t.ex.
        # "3-vägsmatcharen" före "Allmän assistent". Sekvensen låser inte
        # defaulten (bolagsfältet gör det, steg 3c), men den tar bort den
        # tysta tiebreak-vägen.
        #
        # Skrivs BARA när värdet är kvar på modellens default: har en
        # användare sorterat om listan medvetet ska den inte tvingas tillbaka.
        if keep.sequence == 10:
            keep.write({'sequence': 1})
            _logger.info(
                'Set default coworker sequence -> 1 (%s)', keep.name)

        # 3c. Bolagets default-medarbetare sätts när den är tom.
        #
        # Färsk installation: data-XML:en skapar posten men ingen kodväg
        # satte res.company.ai_default_coworker_id. Migrationen
        # 18.0.2.0.31 täcker uppgraderingar, inte install. Följden i drift:
        # /ai/chat föll tillbaka på web_ui_quests[0] (sorterad på sequence,
        # name) och /ai/stream utan coworker_id svarade 400.
        #
        # Ett REDAN SATT värde lämnas orört — även om det pekar på en
        # branschcoworker. Det är ett organisationsbeslut, inte ett fel att
        # "rätta". Bara env.company berörs (samma bolag som
        # _ai_default_coworker() läser).
        #
        # try/except: en misslyckad bolagsskrivning får inte fälla
        # data-XML-inläsningen — resten av adoptionen (agenter, kanaler,
        # minne) är viktigare än default-valet.
        try:
            company = self.env.company
            if company and not company.ai_default_coworker_id:
                company.sudo().write({'ai_default_coworker_id': keep.id})
                _logger.info(
                    'Set company default coworker -> %s (company %s)',
                    keep.name, company.name)
        except Exception as exc:  # noqa: BLE001 — adoptionen får inte krascha
            _logger.warning(
                'Could not set company default coworker (non-fatal): %s', exc)

        # 4. Lead-agent + länk
        link = self.env['ai.coworker.agent'].sudo().search([
            ('coworker_id', '=', keep.id),
        ], order='sequence, id asc', limit=1)
        if link:
            agent = link.agent_id
            _bind('coworker_agent_default_core', 'ai.coworker.agent', link.id)
            _bind('agent_default_core', 'ai.agent', agent.id)
            if agent.name == 'General Assistant':
                agent.write({'name': 'General Core'})
                _logger.info('Renamed lead agent -> General Core')

        # 5. Säkerställ att init-typerna speglar data-XML:ens init_*-booleans.
        #
        # Tidigare hårdkodades ENDAST web_ui här, vilket gjorde att
        # default-coworkern aldrig fick chat/channel — trots att den ska nås
        # från alla kanaler. Sanningen bor nu i data/default_coworker.xml
        # (init_web_ui/init_chat/init_channel = True) och speglas hit av
        # _sync_init_types_from_booleans(). Ingen kanal är hårdkodad i Python.
        #
        # Fälten skrivs inte av data-XML:en på en befintlig post (noupdate=1),
        # så vi sätter dem här när de är osatta — annars får uppgraderade
        # installationer aldrig de nya kanalerna.
        _default_channels = ('init_web_ui', 'init_chat', 'init_channel')
        _missing = [f for f in _default_channels if not keep[f]]
        if _missing:
            keep.write({f: True for f in _missing})
            _logger.info(
                'Enabled default channels for %s: %s', keep.name,
                ', '.join(_missing))
        # Spegla booleans → init_type-rader (idempotent). Kör även när inget
        # skrevs, så en post vars rader raderats manuellt repareras.
        #
        # Detta skapar/aktiverar channel-raden, vilket triggar
        # ai.coworker.init_type._after_change() → _ensure_channel() som
        # skapar discuss.channel och kopplar in coworkern i kanalens
        # ai_coworker_ids (krävs för @mention-routing).
        keep._sync_init_types_from_booleans()

        # 5a. Kanalen: init_channel=True utan channel_id ger ingen kanal.
        # _ensure_channel() sätter channel_id på INIT_TYPE-raden, men
        # coworkerns eget channel_id-fält lämnades tomt — så default-
        # medarbetaren saknade kanal trots att init_channel var på.
        # Härleds från init_type-raden (data-driven), inte hårdkodat.
        if keep.init_channel and not keep.channel_id:
            ch_row = keep.init_type_ids.filtered(
                lambda it: it.init_type == 'channel' and it.enabled)[:1]
            channel = (ch_row.channel_ids[:1] or ch_row.channel_id)
            if channel:
                keep.write({'channel_id': channel.id})
                _logger.info(
                    'Kopplade kanal %s till default-coworkern %s',
                    channel.name, keep.name)

        # 5b. Seeda minnesinställningar om tomma (default-coworkern skapades
        # före memory-governance-featuren).
        if not keep.memory_scopes:
            keep._seed_memory_settings()
            if not keep.memory_scopes:
                scope_model = self.env['ai.memory.scope']
                codes = {s.code: s for s in scope_model.search([])}
                keep.memory_scopes = [(6, 0, [
                    codes[c].id for c in ('company', 'personal', 'coworker')
                    if c in codes])]

        # 6. Supervisor-läge med 3 agenter (odoo-model-tools change):
        #    kärna (lead) + Odoo-specialist + Research. Uppgraderar även
        #    legacy-defaults som hamnat i single/linear (test_seed_is_idempotent).
        if not keep.orchestration_mode or keep.orchestration_mode in (
                'single', 'linear'):
            keep.write({'orchestration_mode': 'supervisor'})
            _logger.info('Set default coworker -> supervisor mode')

        Agent = self.env['ai.agent'].sudo()
        CoworkerAgent = self.env['ai.coworker.agent'].sudo()

        def _ensure_agent(xmlid, name, ai_role, description, skills=(), tools=()):
            """Hämta agent via xmlid; skapa om den saknas. Idempotent.

            tools: lista av ai.tool-namn som binds EXPLICIT (explicit-agent-
            tools). Används för att ge Odoo-specialisten/Research sina
            verktyg även vid programmatisk skapelse/adoption.
            """
            existing = IrModelData.search([
                ('module', '=', 'ai_agent_core'), ('name', '=', xmlid),
            ], limit=1)
            if existing and existing.res_id:
                agent = Agent.browse(existing.res_id)
                if agent.exists():
                    # Adoption (explicit-agent-tools): fyll på verktyg om
                    # agenten saknar dem (befintliga installationer).
                    if tools:
                        found_tools = self.env['ai.tool'].sudo().search(
                            [('name', 'in', list(tools))])
                        missing = found_tools - agent.tool_ids
                        if missing:
                            agent.write({'tool_ids': [
                                (4, t.id) for t in missing]})
                    if skills:
                        found = self.env['ai.skill'].sudo().search(
                            [('name', 'in', list(skills))])
                        missing_skills = found - agent.skill_ids
                        if missing_skills:
                            agent.write({'skill_ids': [
                                (4, s.id) for s in missing_skills]})
                    return agent
            agent = Agent.create({
                'name': name,
                'ai_role': ai_role,
                'description': description,
                'status': 'active',
            })
            _bind(xmlid, 'ai.agent', agent.id)
            if skills:
                found = self.env['ai.skill'].sudo().search(
                    [('name', 'in', list(skills))])
                if found:
                    agent.write({'skill_ids': [(6, 0, found.ids)]})
            if tools:
                found_tools = self.env['ai.tool'].sudo().search(
                    [('name', 'in', list(tools))])
                if found_tools:
                    agent.write({'tool_ids': [(6, 0, found_tools.ids)]})
            _logger.info('Skapade agent %s (%s)', name, xmlid)
            return agent

        def _ensure_link(coworker, agent, role='member', sequence=20):
            if not CoworkerAgent.search([
                ('coworker_id', '=', coworker.id),
                ('agent_id', '=', agent.id),
            ], limit=1):
                CoworkerAgent.create({
                    'coworker_id': coworker.id,
                    'agent_id': agent.id,
                    'role': role,
                    'sequence': sequence,
                })
                _logger.info('Linked agent %s -> coworker %s',
                             agent.name, coworker.name)

        # Odoo-specialist — affärsverktyg + odoo-core-skill
        odoo_agent = _ensure_agent(
            'agent_odoo_business', 'Odoo-specialist',
            'Odoo Specialist',
            'Business expert on Odoo models: searches, creates and runs business '
            'flows via the generic model tools, following the odoo-core '
            'skill.',
            skills=('odoo-core',),
            tools=('describe_model', 'odoo_search', 'odoo_create',
                   'odoo_call_method', 'odoo_write', 'odoo_unlink',
                   'okf_search'),
        )
        _ensure_link(keep, odoo_agent, role='member', sequence=20)

        # Research — webb + youtube
        research_agent = _ensure_agent(
            'agent_research', 'Research',
            'Web Research',
            'Research agent: searches the web, fetches pages and processes '
            'YouTube content via the youtube skills.',
            skills=('youtube-transcript', 'youtube-search',
                    'youtube-channels', 'youtube-playlist', 'youtube-full'),
            tools=('odoo_web_search', 'odoo_fetch_url'),
        )
        _ensure_link(keep, research_agent, role='member', sequence=30)

        return True

    def _maybe_learn_async(self, session_id):
        """Trigg personligt lärande i bakgrunden (om learning=active).

        Används av web-chat, kanal och OpenAI API. Tråden skapar EGEN
        DB-cursor/env via _run_learn_in_env (request:ens stängs efter svar).
        """
        try:
            if self.learning != 'active' or not session_id:
                return False
            import threading
            dbname = self._cr.dbname
            threading.Thread(
                target=_run_learn_in_env,
                args=(dbname, self.id, session_id),
                daemon=True,
            ).start()
            return True
        except Exception:
            return False

    def _normalize_concept_key(self, summary, scope, llm_key=None):
        """Normalisera nyckeln för ett lärt koncept (D6, 5.3–5.5).

        Nyckeln avgör om en ny fakta ska ERSÄTTA en tidigare version
        (`UNIQUE(scope, concept_key, version)`) eller bli ett nytt koncept.
        Den är därför det känsligaste fältet i lärandet.

        Tre steg:
          1. LLM:ens semantiska `key` om den finns och är användbar.
          2. Annars: deterministisk hash av det normaliserade kärnfaktumet.
          3. Validering/normalisering mot `UNIQUE(scope, concept_key, version)`.

        ALDRIG längd, index eller tidsstämpel — den gamla nyckeln var
        `len(summary[:40])`, vilket för varje sammanfattning längre än 40
        tecken alltid blev 40. Alla koncept i samma session kollapsade då
        till EN versionskedja och skrev över varandra.
        """
        scope = (scope or 'personal').strip().lower()

        # 1. LLM:ens nyckel — normaliserad och kontrollerad.
        key = self._sanitize_concept_key(llm_key) if llm_key else None
        if key:
            return f'{scope}.{key}'

        # 2. Deterministisk fallback: normaliserad hash av kärnfaktumet.
        #    Identiska fakta ger samma nyckel (dedup), olika fakta olika.
        digest = hashlib.sha1(
            (summary or '').strip().lower().encode('utf-8')).hexdigest()[:12]
        return f'{scope}.fakta.{digest}'

    @staticmethod
    def _sanitize_concept_key(key):
        """Gör en LLM-nyckel till ett giltigt `concept_key`-segment (5.5).

        Returnerar None om inget användbart återstår — då tar hashen vid.
        Kravet är gemener, ASCII och punktseparerade segment.
        """
        if not key or not isinstance(key, str):
            return None
        key = key.strip().lower()
        # Behåll bokstäver, siffror, punkt, bindestreck och understreck.
        key = re.sub(r'[^a-z0-9._-]+', '.', key)
        key = re.sub(r'\.{2,}', '.', key).strip('._-')
        if len(key) < 3:
            return None
        # Undvik att en nyckel blir så lång att den spränger indexet.
        return key[:120]

    def _learning_write_is_direct(self, scope):
        """Trust-grinden för lärande (D1 companion-regel).

        Sant när konceptet får skrivas direkt till OKF utan godkännande:

        - `autonomous` → alla scopes.
        - `high_risk` → `coworker` alltid; `personal` endast för en
          companion (`memory_learning_direct`) med `learning='active'`.
          `company` kräver alltid godkännande.
        - `always` → inget skrivs direkt.

        Lärande och skrivrätt är två oberoende grindar — båda måste vara
        öppna för `personal`.
        """
        self.ensure_one()
        if self.hitl_threshold == 'autonomous':
            return True
        if self.hitl_threshold != 'high_risk':
            return False
        if scope == 'coworker':
            return True
        if scope == 'personal':
            return bool(self.memory_learning_direct
                        and self.learning == 'active')
        return False

    def _learn_from_session(self, session):
        """Hermes-lärande (agent-memory-governance 4.x).

        Vid learning=active: LLM-reflektion över sessionen → 1-3 koncept
        → scope-routing + block → trust-gate → _okf_upsert (ADD-only,
        attribution, lineage).
        """
        import json as _json
        self.ensure_one()
        if self.learning != 'active':
            return 0
        if not session or not session.session_line_ids:
            return 0
        if 'ai.okf.concept' not in self.env:
            return 0

        # Samla underlaget. Eftermälet är sessionens råvara (session-close
        # krav 6): det täcker HELA sessionen, medan ett råfönster av de
        # sista 40 raderna tappar allt som hände i början av en lång
        # session. Saknas eftermälet skrivs ett först — att lära på en
        # tillfällig radsvans vore tyst lärande på fel underlag.
        summary = session.summary or session._write_final_summary()
        lines = session.session_line_ids.sorted('sequence')
        if summary:
            conversation = summary
            # Komplettera med de senaste råraderna endast om eftermälet är
            # kort — annars riskerar de att dominera reflektionen.
            if len(summary) < 400:
                tail = '\n'.join(
                    f"[{l.role}] {l.content[:300]}"
                    for l in lines[-10:] if l.content)
                if tail:
                    conversation = f'{summary}\n\n--- LATEST RAW LINES ---\n{tail}'
        else:
            # Inget eftermäle kunde skrivas (för kort session, eller LLM-fel).
            _logger.info(
                'Learning: session %s has no aftermath — skipping '
                '(does not learn on a raw tail)', session.id)
            return 0
        if not conversation.strip():
            return 0

        # 1. LLM-reflektion
        concepts = self._extract_concepts_from_conversation(conversation)
        if not concepts:
            return 0

        written = 0
        for concept in concepts:
            scope = concept.get('scope', 'personal')
            summary = (concept.get('summary') or '').strip()[:1000]
            if not summary or scope not in ('company', 'personal', 'coworker'):
                continue
            # 2. Scope-routing + block (lead-regeln = medarbetarens scopes)
            scope_codes = set(self.memory_scopes.mapped('code'))
            if scope not in scope_codes:
                _logger.info('Learning: scope %s not active — discarded (%s)',
                             scope, summary[:60])
                self._record_learning_discard(session, scope, summary)
                continue
            # 3. Trust-gate (D1 companion-regel: personal direkt för
            #    companion med aktivt lärande)
            if not self._learning_write_is_direct(scope):
                self._record_learning_proposal(session, scope, summary)
                continue
            # 3b. D4: en återanvändbar PROCEDUR hör i en skill, inte i
            #     minnet (som injiceras varje tur). Proceduren är en
            #     coworker-lärdom — coworkern blir bättre — och skrivs
            #     därför till scope='coworker' med source_user_id satt
            #     (avgränsning per användare enligt befintlig regel).
            if concept.get('kind') == 'procedure':
                try:
                    self._learn_procedure_from_session(
                        session, summary, llm_key=concept.get('key'))
                    written += 1
                except Exception as e:
                    _logger.warning('Procedure learning failed: %s', e)
                continue
            # 4. Skrivning via _okf_upsert
            try:
                if scope == 'company':
                    owner = {'owner_company_id': self.company_id.id or self.env.company.id}
                elif scope == 'personal':
                    owner = {'owner_user_id': (session.user_id.id or self.env.user.id)}
                else:
                    # coworker-scope: ägs av coworkern men avgränsas av
                    # användaren vars session lärde den (scope-isolering).
                    owner = {'owner_coworker_id': self.id,
                             'source_user_id': (session.user_id.id or None)}
                self.env['ai.okf.concept']._okf_upsert(
                    'learning',
                    # 5.3: LLM:ens semantiska nyckel om den finns — annars
                    # deterministisk hash (5.4). Aldrig längd/index.
                    concept_key=self._normalize_concept_key(
                        summary, scope, llm_key=concept.get('key')),
                    summary=summary,
                    title=summary[:80],
                    # 5.6: attributionen pekar på eftermälet (sessionen) — det
                    # är den text konceptet faktiskt hämtades ur. Tidigare
                    # pekade `source_ref` på sessionen medan attribution pekade
                    # på sista raden, vilket gav en rad som inte stod i
                    # förhållande till innehållet.
                    source_ref=f'ai.coworker.session,{session.id}',
                    # Schemat kräver source_ref + int line (se
                    # _validate_attribution). Nyckeln 'source' utan 'line' gav
                    # "Invalid attribution: each attribution item needs an int
                    # line" — felet svaldes av except-grenen nedan och
                    # `_learn_from_session` kunde ALDRIG skriva ett koncept.
                    # Det förklarar F1:s mätning "personal-koncept från
                    # samtal: ~0": inte att modellen inte ville, utan att
                    # varje skrivning kastades.
                    attribution=[{
                        'source_ref': f'ai.coworker.session,{session.id}',
                        'line': 1,
                        'role': 'summary',
                    }],
                    generated_by='learning',
                    **owner,
                )
                written += 1
            except Exception as e:
                _logger.warning('Learning write failed: %s', e)
        if written:
            _logger.info('Learned %d concepts from session %s',
                         written, session.id)
        return written

    def _learn_procedure_from_session(self, session, summary, llm_key=None):
        """D4: skriv en inlärd procedur som `ai.skill`.

        Procedurer injiceras inte varje tur — de läses när de aktiveras
        (progressiv disclosure), precis som Hermes skiljer skill från
        minne. Skrivningen sker till scope='coworker' (coworkern blir
        bättre) och bär `source_user_id` = sessionens användare.

        Dedup: samma namn (normaliserad nyckel) uppdaterar befintlig skill
        i stället för att skapa en ny rad.
        """
        self.ensure_one()
        if 'ai.skill' not in self.env:
            return 0
        Skill = self.env['ai.skill']
        name = (summary or '').strip()[:120]
        if not name:
            return 0
        # Deterministisk nyckel → samma procedur blir samma skill.
        key = self._normalize_concept_key(
            summary, 'coworker', llm_key=llm_key)
        existing = Skill.search([
            ('name', '=', name),
            ('source_type', '=', 'odoo'),
            ('source_locator', '=', 'ai.coworker.session,%s' % key),
        ], limit=1)
        vals = {
            'name': name,
            'description': (summary or '')[:1024],
            'recipe_text': summary,
            'category': 'general',
            'source_type': 'odoo',
            'source_locator': 'ai.coworker.session,%s' % key,
        }
        if existing:
            existing.write({
                'description': vals['description'],
                'recipe_text': vals['recipe_text'],
                'version': (existing.version or 1) + 1,
                'last_improved': fields.Datetime.now(),
            })
            skill = existing
        else:
            skill = Skill.create(vals)
        # Avgränsning per användare: koppla proceduren till coworkern och
        # notera vem som lärde den (samma mönster som coworker-scopet).
        try:
            self.env['ai.okf.concept']._okf_upsert(
                'learning',
                concept_key='procedure.%s' % key,
                summary=summary,
                title=name[:80],
                source_ref='ai.coworker.session,%s' % session.id,
                # Samma schemafel som ovan: 'source' utan 'line' kastade
                # "Invalid attribution" — men här svaldes det på DEBUG-nivå,
                # så procedurens OKF-koncept uteblev helt tyst medan
                # ai.skill-skrivningen lyckades. Det är därför
                # coworker-scopet hade 0 koncept trots fungerande
                # procedur-inlärning (D7).
                attribution=[{
                    'source_ref': 'ai.coworker.session,%s' % session.id,
                    'line': 1,
                    'role': 'summary',
                }],
                generated_by='learning',
                owner_coworker_id=self.id,
                source_user_id=(session.user_id.id or None),
            )
        except Exception as e:
            _logger.debug('Procedur-indexering misslyckades: %s', e)
        _logger.info('Learned procedure "%s" -> skill %s', name[:60], skill.id)
        return 1

    def _extract_concepts_from_conversation(self, conversation):
        """LLM-reflektion: föreslå 1-3 bestående koncept."""
        import json as _json
        import asyncio
        try:
            from odoo.addons.ai_agent_core.core.provider import (
                Message, ProviderFactory, Role, get_default_provider,
                get_default_model_name)

            provider, provider_model = ProviderFactory.from_coworker(self)
            if not provider:
                provider, provider_model = get_default_provider()
            model_name = (provider_model and provider_model._get_api_name()) \
                or get_default_model_name()
            prompt = (
                'Review the conversation and extract 1-3 DURABLE facts '
                'worth remembering (not small talk). Answer with a JSON '
                'list:\n'
                '[{"key": "short.semantic.key", '
                '"summary": "the fact in one sentence", '
                '"scope": "personal|company|coworker", '
                '"kind": "fact|procedure"}]\n\n'
                'DO NOT SAVE:\n'
                '- trivial or self-evident things\n'
                '- facts that are easy to look up again\n'
                '- raw data dumps\n'
                "- task progress ('how far we got') — use session search "
                'instead\n'
                '- logs of completed work\n'
                '- temporary TODO state\n'
                'A reusable PROCEDURE belongs in a skill, not in memory.\n\n'
                'ALWAYS SAVE: a preference, a correction or a goal.'
                '\n\n'
                "Set kind='procedure' for a reusable workflow "
                "('how to do X'), otherwise kind='fact'.\n\n"
                'The key must be a semantic, reusable identifier for the '
                'FACT — not for the wording. The same fact must give the same '
                'key even when described in other words (e.g. '
                "'customer.invoicing.email' or 'project.sprint_length.two_weeks'). "
                'Use lower case and dots as separators. '
                'The key is what decides whether the fact replaces a previous '
                'version or becomes a new concept — do not be sloppy with it.\n\n'
                f'Conversation:\n{conversation}'
            )
            # En enda provider-chat, ingen loop: reflektionen är ett anrop
            # utan verktyg (structural-discipline-gates 3.3).
            async def _run_and_close():
                try:
                    return await provider.chat(
                        model=model_name,
                        messages=[Message(role=Role.USER, content=prompt)],
                        max_tokens=1500)
                finally:
                    # Stäng providerns httpx-klient innan asyncio.run()
                    # stänger event-loopen — annars lämnas en pending
                    # connection-task ("Task was destroyed but it is
                    # pending!", async_generator_athrow) i Odoo-loggen.
                    await provider.aclose()
            result = asyncio.run(_run_and_close())
            text = (result.text or '').strip()
            # Ta bort ev. ```json-omslag
            if '```' in text:
                text = text.split('```')[1] if '```json' in text else text
                text = text.replace('json', '', 1).strip()
            data = _json.loads(text)
            if isinstance(data, dict):
                data = data.get('concepts', data.get('facts', []))
            if not isinstance(data, list):
                return []
            # D4: normalisera `kind` — saknat eller okänt värde blir 'fact'.
            # En felaktig klassning får aldrig skicka en fakta till ai.skill.
            out = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get('kind') or '').strip().lower()
                item['kind'] = kind if kind in ('fact', 'procedure') else 'fact'
                out.append(item)
            return out
        except Exception as e:
            _logger.warning('Reflektion misslyckades: %s', e)
            return []

    def _record_learning_discard(self, session, scope, summary):
        """Blockerat/lärande-område → notera i approval-kön."""
        try:
            if 'workspace.activity.suggestion' not in self.env:
                return
            self.env['workspace.activity.suggestion']._create_suggestion(
                summary=f'Learning discarded (blocked {scope}): {summary[:60]}',
                detail=f'The coworker wanted to learn {summary} but scope {scope} '
                       f'is not active/blocked.',
                source='coworker', coworker_id=self.id, session_id=session.id,
            )
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln

    def _record_learning_proposal(self, session, scope, summary):
        """Trust-gate 'föreslå' → approval-kön."""
        try:
            if 'workspace.activity.suggestion' not in self.env:
                return
            self.env['workspace.activity.suggestion']._create_suggestion(
                summary=f'Suggest learning ({scope}): {summary[:60]}',
                detail=summary,
                suggestion_type='mail.activity', source='coworker',
                coworker_id=self.id, session_id=session.id,
            )
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln

    def _check_quest_error(self):
        """Check quest configuration before running.

        Auto-creates a default agent when the coworker has none so chat /
        channel / cron runs do not silently return None.
        """
        if not self.agent_ids:
            self._ensure_agent()
        if not self.agent_ids:
            return _('You must link at least one agent to the coworker')
        inactive = self.agent_ids.filtered(lambda a: a.agent_id and a.agent_id.status != 'active')
        if inactive:
            return _('Check status on agents: %s') % ', '.join(inactive.mapped('agent_id.name'))
        return False

    def _line_cost_snapshot(self, model_rec=None, usage_reported=True,
                            cached_tokens=0, finish_reason=None,
                            interrupted=False):
        """Ögonblicksbild av modellens priser + osäkerhetsflaggor för en rad.

        (utfall-och-tokenmatning D4/4.1–4.4). Priserna fångas vid radens
        skapande — en historisk rad ska visa vad den faktiskt kostade, inte
        dagens pris. `usage_reported=False` skiljer "inga tokens" från "vi vet
        inte" (annars ser en omätt körning gratis ut).
        """
        vals = {
            'usage_reported': bool(usage_reported),
            'cached_tokens': int(cached_tokens or 0),
        }
        if model_rec:
            vals['cost_input_1k'] = model_rec.cost_input_1k or 0.0
            vals['cost_output_1k'] = model_rec.cost_output_1k or 0.0
        if finish_reason:
            line_fields = self.env['ai.coworker.session.line']._fields
            if finish_reason in dict(line_fields['finish_reason'].selection):
                vals['finish_reason'] = finish_reason
        if interrupted:
            vals['interrupted'] = True
        return vals

    def _persist_outcome(self, response, session=None):
        """Skriv körningens utfall på sessionen (utfall-och-tokenmatning D2).

        Anropas av AgentLoop vid VARJE returväg (via `outcome_callback`).
        Skriver ENDAST metadatafält — `session.line` är append-only och ägs av
        anroparen. Detta är fixen för att cron/mail/channel/watch/powerbox
        tappade utfallet: de släppte `loop.run()`:s returvärde.

        `response` är ett ChatResponse (från run()) eller TokenEvent (från
        run_stream()) — båda bär `finish_reason`. Sessionen binds vid
        `_build_loop()` (partial) så callbacken vet vart den skriver.
        """
        sess = session
        if not sess:
            return
        if not sess.exists():
            return
        reason = (getattr(response, 'finish_reason', '') or '').strip()
        valid = dict(sess._fields['finish_reason'].selection)
        vals = {}
        if reason in valid:
            vals['finish_reason'] = reason
        elif reason:
            # Okänt värde → error, med texten bevarad.
            vals['finish_reason'] = 'error'
            vals['error_detail'] = str(reason)[:4000]
        # Status ur utfallet: en avbruten/felande körning är inte 'done'.
        # OBS: `status`-vokabulären är draft/active/done/error — 'cancelled'
        # är ett finish_reason, inte en status. En avbruten körning blir 'done'
        # (den är avslutad, inte kraschad) men bär finish_reason='cancelled';
        # bara error/timeout blir status='error'.
        if reason in ('error', 'timeout'):
            vals['status'] = 'error'
        elif reason:
            vals['status'] = 'done'
        if vals:
            try:
                sess.sudo().write(vals)
            except Exception:
                _logger.exception(
                    'Could not persist outcome on session %s', sess.id)

    def _build_loop(self, provider, tools, model, system_prompt, max_rounds=None,
                    session=None, init_type=None, web_ui_session=None,
                    discuss_channel=None, discuss_bot_user=None,
                    context_injection=None, commit_checkpoint=None):
        """Build AgentLoop or loop based on orchestration mode.

        Supports: single, supervisor, buzz, linear, conference, automation.
        Returns a callable loop object with a `run(prompt)` async method.

        max_rounds: None → härleds från self.max_iterations (fallback 8).
        Tidigare hårdkodades 10 på anropsplatserna, vilket gjorde att
        medarbetarens Max Iterations-inställning aldrig nådde specialisterna.

        init_type: vilken kanal körningen kom in genom. Styr vilken
        HITL-mekanism loopen får — se `select_interrupt_handler`. `None`
        (default) betyder oförändrat beteende: ingen hanterare sätts här,
        anroparen ansvarar själv (bakåtkompatibelt för de vägar som redan
        sätter den, t.ex. cron).

        VARFÖR HÄR OCH INTE PÅ ANROPAREN: `_build_loop` är den enda
        konstruktionsplatsen för loopar — alla åtta körvägar går genom den.
        Att sätta hanteraren här gör att en ny väg inte kan glömma den, och
        `select_interrupt_handler` blir den enda beslutsplatsen (F3).
        """
        if not max_rounds:
            max_rounds = self.max_iterations or 8
        from odoo.addons.ai_agent_core.core.loop import AgentLoop, AgentConfig
        from odoo.addons.ai_agent_core.core.linear import LinearLoop

        # Priority 1 (context saving): build the tool selector once and hand
        # it to every loop below. It narrows the authorised registry to a
        # task-matched subset before each provider call. None → old behaviour
        # (send everything). Fails open; never widens access.
        tool_selector = self._tool_selector()

        # Supervisor model: explicit fält vinner, annars första agentens modell.
        supervisor_model = (
            self.supervisor_model_id.name
            if self.supervisor_model_id else model)

        # Inject record context into system prompt. `context_injection`
        # (None = the field) lets a caller skip the injection for one run —
        # the OKF summariser summarises one document and does not need the
        # whole injection prompt (mätt 2026-12-16: 130 s of 138 s).
        _inject = (self.context_injection_enabled
                   if context_injection is None else context_injection)
        extra = self._extra_context() if _inject else ''
        if extra:
            system_prompt = (system_prompt or '') + extra

        # Kollegakatalog (coworker-delegation D6): lista kollegor denna
        # coworker får delegera till. Samma mönster som _build_pi_instruction
        # bygger för verktyg/skills. Tom när inga delegeringsbara kollegor
        # finns — då är beteendet oförändrat.
        try:
            colleague_catalog = self._build_colleague_catalog()
            if colleague_catalog:
                system_prompt = (system_prompt or '') + '\n\n' + colleague_catalog
        except Exception as e:
            _logger.warning('Kollegakatalog misslyckades (tyst): %s', e)

        # NATS user context (pi-agent-memory-bridge D5)
        nats_ctx = self._get_nats_user_context()

        # Bifrost-sessionskorrelation (bifrost-session-lankning): byggs EN gång
        # och läggs på varje AgentConfig nedan. Providern cachas per modell, så
        # identiteten måste följa anropet — inte klienten.
        #
        # OBS (CR 2026-12-03): sessionen MÅSTE skickas in explicit. Metodens
        # context-fallback (`_ai_context_id`) sätts bara av kanalvägen
        # (core/channels.py), så cron, server action och web_ui gick ut utan
        # x-bf-session-id — gatewayens logs.session_id var tom för SAMTLIGA
        # 53 818 Odoo-anrop 2026-12-03, och därmed kopplades aldrig
        # bifrost.request.log.session_ref_id (0 av 533 685 rader).
        bifrost_headers = self._bifrost_session_headers(session)

        # Utfalls-callbacken binds till sessionen (utfall-och-tokenmatning 3.6):
        # alla åtta körvägar går genom _build_loop, så en rad täcker dem alla.
        outcome_cb = None
        if session is not None:
            from functools import partial
            outcome_cb = partial(self._persist_outcome, session=session)

        # Transaktionshygien (2026-10-08): samma skäl som outcome-callbacken —
        # de synkrona körvägarna (cron, mejl, webhook, knapp-åtgärd) går genom
        # _build_loop, så en rad täcker dem.
        #
        # Loopen anropar den före varje provider-anrop och när rundans verktyg
        # kört klart (AgentConfig.checkpoint_callback), och vi committar den
        # cursor som ÄGER körningen (self.env.cr). Utan detta höll en
        # schemalagd körning ACCESS SHARE på allt dess verktyg läst i minuter,
        # och en moduluppgradering med schemaändring föll på Odoos 15 s låstak
        # (mätt på ledningssystem: 35–39 s → 0,8 s efter samma fix i
        # streaming-vägarna).
        #
        # SEMANTIK: verktygens skrivningar (och sessionsraderna) blir durable
        # per runda i stället för allt-eller-inget per körning. Det är samma
        # per-handling-semantik som en användare får i UI:t — och det är just
        # det som gör att transaktionen kan släppas.
        def _commit_checkpoint(_label):
            # `commit_checkpoint=False`: anroparen äger transaktionen och
            # en COMMIT skulle riva dess savepoints (OKF-cronen: en
            # `RELEASE SAVEPOINT` på en borttagen savepoint gör
            # transaktionen DÖD och varvet rullas tillbaka).
            if commit_checkpoint is False:
                return
            # I TEST får vi aldrig committa: TransactionCase äger
            # transaktionen och Odoo:s `forbidden()` slår till med
            # "Commit is forbidden in tests". Undantaget kastades inifrån
            # checkpointen och fällde hela setup-kedjan.
            #
            # Checkpointen finns för att släppa lås i DRIFT (mätt: 35–39 s
            # → 0,8 s vid moduluppgradering). Utanför drift fyller den
            # ingen funktion: testtransaktionen rullas ändå tillbaka.
            if getattr(self.env.cr, 'commit', None) is None:
                return
            # Odoo:s TransactionCase classPatch:ar `cr.commit` till en
            # funktion som heter `forbidden` och kastar AssertionError.
            # Namnet är den enda stabila signalen — det finns ingen
            # `in_test`-flagga på cursorn. Att fråga funktionens namn är
            # billigare och säkrare än att låta undantaget fälla setupen.
            if getattr(self.env.cr.commit, '__name__', '') == 'forbidden':
                return
            try:
                self.env.cr.commit()
            except Exception:
                _logger.warning(
                    'checkpoint-commit misslyckades (%s)', _label,
                    exc_info=True)

        checkpoint_cb = _commit_checkpoint

        mode = self._get_effective_orchestration_mode()
        if self.env.context.get('ai_single_agent_run'):
            mode = 'single'

        # ── HITL-hanterare per init-typ (init-type-execution-parity 2.1) ──
        #
        # `select_interrupt_handler` är den ENDA beslutsplatsen. Att sätta
        # hanteraren här — i stället för på varje anropsplats — gör att en ny
        # körväg inte kan glömma den: 9 av 12 init-typer saknade hanterare
        # helt, och `run()` släppte då igenom `needs_user` (fail-open).
        #
        # `init_type=None` lämnar hanteraren orörd. Det är avsiktligt: cron
        # sätter sin egen (`AutoInterruptHandler`) efter `_build_loop`, och
        # web_ui/openai_api skickar in sin till `run()`. Bakåtkompatibelt.
        interrupt_handler = None
        if init_type:
            from odoo.addons.ai_agent_core.core.interrupt import (
                select_interrupt_handler)
            interrupt_handler = select_interrupt_handler(
                init_type,
                hitl_request=self._make_hitl_request(),
                web_ui_session=web_ui_session,
                discuss_channel=discuss_channel,
                discuss_bot_user=discuss_bot_user,
                env=self.env,
            )

        # ── Automation: single + AUTO permission ──
        if mode == 'automation':
            from odoo.addons.ai_agent_core.core.permission import PermissionMode
            return AgentLoop(
                provider=provider, tools=tools,
                env=self.env,
                config=AgentConfig(
                    model=model, system_prompt=system_prompt,
                    max_rounds=max_rounds,
                    permission_mode='auto',
                    nats_user_context=nats_ctx,
                    session_headers=bifrost_headers,
                    outcome_callback=outcome_cb,
                    checkpoint_callback=checkpoint_cb,
                    interrupt_handler=interrupt_handler,
                ),
                tool_selector=tool_selector,
            )

        # ── Linear: sequential pipeline ──
        if mode == 'linear':
            agents = self.agent_ids.sorted('sequence')
            if not agents:
                return AgentLoop(provider=provider, tools=tools,
                    env=self.env,
                    config=AgentConfig(model=model, system_prompt=system_prompt,
                        max_rounds=max_rounds,
                        session_headers=bifrost_headers,
                outcome_callback=outcome_cb,
                checkpoint_callback=checkpoint_cb,
                    interrupt_handler=interrupt_handler))
            # Return a LinearLoop wrapper
            return LinearLoop(
                agents=agents, provider=provider, tools=tools,
                base_model=model, base_system=system_prompt,
                max_rounds=max_rounds,
                session_headers=bifrost_headers,
                outcome_callback=outcome_cb,
                # Transaktionshygien (B3): utan checkpoint håller VARJE steg i
                # pipelinen ACCESS SHARE-lås öppna över provider-väntan —
                # samma buggklass som T/50690 botade för de andra vägarna.
                checkpoint_callback=checkpoint_cb,
                interrupt_handler=interrupt_handler)

        # ── Single agent mode ──
        if mode == 'single' or len(self.agent_ids) <= 1:
            agent_rel = self.agent_ids[:1] if self.agent_ids else None
            # Kopplingens effektiva modell: override → agentens model_id
            # (coworker-agent-model). Tomt → medarbetarens modell.
            _eff = agent_rel._effective_model() if agent_rel else None
            agent_model = _eff._get_api_name() if _eff else model
            return AgentLoop(
                provider=provider, tools=tools,
                config=AgentConfig(
                    model=agent_model, system_prompt=system_prompt,
                    max_rounds=max_rounds,
                    session_headers=bifrost_headers,
                    outcome_callback=outcome_cb,
                    checkpoint_callback=checkpoint_cb,
                    interrupt_handler=interrupt_handler,
                ),
                tool_selector=tool_selector,
            )

        # ── Conference: all agents answer, best answer wins ──
        if mode == 'conference':
            from odoo.addons.ai_agent_core.core.conference import ConferenceLoop
            from odoo.addons.ai_agent_core.core.supervisor import SupervisorConfig

            mechanism = (self.env.context.get('conference_mechanism')
                         or self.conference_mechanism or 'confidence')

            # Be agenterna svara med {answer, confidence} när mekanismen
            # kräver det (confidence/majority) — riktig confidence (7.1)
            conf_suffix = ''
            if mechanism in ('confidence', 'majority'):
                conf_suffix = (
                    '\n\nYou are in conference mode. Answer with JSON: '
                    '{"answer": "...", "confidence": 0.0-1.0}. '
                    'Keep the answer part complete and useful.')
            specialists = self._build_specialists(
                provider, tools, model,
                system_prompt + conf_suffix, max_rounds,
                outcome_callback=outcome_cb,
                checkpoint_callback=checkpoint_cb,
                interrupt_handler=interrupt_handler,
                context_injection=context_injection)
            return ConferenceLoop(
                router_provider=provider, agents=specialists,
                config=SupervisorConfig(router_model=supervisor_model),
                mechanism=mechanism,
            )

        # ── Multi-agent modes (supervisor/buzz) ──
        specialists = self._build_specialists(
            provider, tools, model, system_prompt, max_rounds,
            outcome_callback=outcome_cb,
            checkpoint_callback=checkpoint_cb,
                interrupt_handler=interrupt_handler,
                context_injection=context_injection)

        # Skill-baserad supervisor är DEFAULT (change ai-orchestration-tidy-up
        # 6.1): koppla orchestration.supervisor automatiskt om den saknas.
        skill_recipe = self._ensure_orchestration_skill() if mode == 'supervisor' else ''
        if mode != 'supervisor':
            # Buzz m.fl. — behåll eventuell explicit kopplad orchestration-skill
            for skill in self.skill_ids:
                if skill.name and 'orchestration' in skill.name.lower():
                    skill_recipe = skill.recipe_text or skill.improvement_guidance or ''
                    break

        # Skill-based supervisor: standard AgentLoop with specialist tools
        if skill_recipe:
            from odoo.addons.ai_agent_core.core.tools import specialist_tools
            # Build specialist tools from the specialist loops
            spec_tools = specialist_tools([
                (s.name, s.description, s.loop) for s in specialists
            ])
            for t in spec_tools:
                if t.name not in tools:
                    tools.register(t)
            # Build the supervisor agent prompt from skill recipe + specialist list
            agent_descriptions = '\n'.join(
                f"- **{s.name}**: {s.description}" for s in specialists)
            # Rendera receptets platshållare (wire-orphaned §7.2): recipen
            # är en mall med {agents}, {max_iterations} och {min_confidence}.
            # Utan rendering fick modellen literalerna kvar i prompten.
            # `str.replace` i stället för `.format`: receptet är
            # användarredigerbart och kan innehålla klammerparenteser som
            # `.format` skulle tolka som fält.
            _rendered_recipe = skill_recipe
            for _key, _value in (
                ('{agents}', agent_descriptions),
                ('{max_iterations}', str(max_rounds or self.max_iterations or 3)),
                ('{min_confidence}', str(self.min_confidence or 0.8)),
            ):
                _rendered_recipe = _rendered_recipe.replace(_key, _value)
            supervisor_prompt = (
                f"{_rendered_recipe}\n\n"
                f"Available specialists (call via tools):\n{agent_descriptions}\n"
                f'Delegate tasks by calling the right call_specialist_* tool.\n'
                f'When every part is done, compile a final answer.'
            )
            return AgentLoop(
                provider=provider, tools=tools,
                config=AgentConfig(
                    model=supervisor_model, system_prompt=supervisor_prompt,
                    max_rounds=max_rounds,
                    session_headers=bifrost_headers,
                    outcome_callback=outcome_cb,
                    checkpoint_callback=checkpoint_cb,
                    interrupt_handler=interrupt_handler,
                ),
            )

        # SupervisorLoop är pensionerad (wire-orphaned-core-mechanisms §7):
        # skill-vägen ovan är den enda supervisorn. Att nå hit betyder att
        # ingen orchestration-recipe kunde kopplas — då är en ensam AgentLoop
        # med specialisternas verktyg rätt svar, inte en hårdkodad router.
        _logger.warning(
            'Supervisor mode without an orchestration recipe for %s — running '
            'as a single loop with the specialist tools', self.name)
        from odoo.addons.ai_agent_core.core.tools import specialist_tools
        spec_tools = specialist_tools([
            (s.name, s.description, s.loop) for s in specialists
        ])
        for t in spec_tools:
            if t.name not in tools:
                tools.register(t)
        return AgentLoop(
            provider=provider, tools=tools,
            config=AgentConfig(
                model=supervisor_model, system_prompt=system_prompt,
                max_rounds=max_rounds,
                session_headers=bifrost_headers,
                outcome_callback=outcome_cb,
                checkpoint_callback=checkpoint_cb,
                interrupt_handler=interrupt_handler,
            ),
        )

    def _run_init_type(self, channel=None):
        """Vilken init-typ kör `run()` just nu?

        En coworker kan ha FLERA init-typer (`init_type_ids`), men en
        enskild körning sker genom EN kanal. Den kanalen är det som avgör
        HITL-mekanismen — inte vilka typer coworkern råkar ha aktiva.

        Ordning:
          1. `channel` satt → 'chat' (Discuss/DM; `chat()` skickar den).
          2. Exakt en aktiv init-typ → den typen.
          3. Flera eller ingen → 'manual' (interaktiv, säkraste default:
             pausar i stället för att köra autonomt).

        `manual` som fallback är avsiktligt: hellre en pausad körning än
        en tyst autonom.
        """
        if channel:
            return 'chat'
        try:
            types = [t.init_type for t in self.init_type_ids if t.init_type]
        except Exception:
            types = []
        if len(types) == 1:
            return types[0]
        return 'manual'

    def _run_discuss_bot_user(self):
        """Bot-användaren för Discuss-vägen (krävs av DiscussInterruptHandler)."""
        try:
            return self.user_id or self.env.user
        except Exception:
            return self.env.user

    def _make_hitl_request(self, session=None):
        """Bygg `hitl_request`-callable för record-HITL-vägen.

        `select_interrupt_handler` kräver en callable för de icke-interaktiva
        init-typerna (cron, mail, watch, webhook, heartbeat): den
        materialiserar ett `ai.coworker.hitl`-ärende i godkännandekön i
        stället för att blockera körningen.

        Returnerar `None` när ingen session finns — `AutoInterruptHandler`
        nekar då (den auto-godkänner aldrig utan `hitl_request`, se B4).

        Args:
            session: ai.coworker.session som körningen tillhör. Default:
                `self._resolve_session()` (context-baserad).
        """
        def _hitl_request(tool_name, risk_level, arguments):
            try:
                sess = session or self._resolve_session()
                if not sess:
                    _logger.warning(
                        'HITL: no session for %s (%s) — cannot create an approval '
                        'request', tool_name, risk_level)
                    return None
                return self.with_context(
                    _ai_context_model='ai.coworker.session',
                    _ai_context_id=sess.id,
                )._request_hitl(
                    action_type='tool_approval',
                    summary=(
                        f'Approve {tool_name} for {self.name} '
                        f'({self._get_init_type_label()})'),
                    context={
                        'model': 'ai.coworker.session',
                        'res_id': sess.id,
                        'tool_name': tool_name,
                        'risk_level': risk_level,
                        'arguments': arguments,
                    },
                    risk_level=('destructive'
                                if risk_level == 'destructive'
                                else 'high'),
                    session=sess,
                )
            except Exception as e:  # noqa: BLE001 — HITL får ej krascha
                _logger.warning(
                    'HITL: could not create a request for %s (%s): %s',
                    tool_name, risk_level, e)
                return None

        return _hitl_request

    def _get_init_type_label(self):
        """Läsbar etikett för coworkerns init-typ (för HITL-summeringar)."""
        try:
            return self.init_type or 'unknown channel'
        except Exception:
            return 'unknown channel'

    def _build_pi_instruction(self, session=None, prompt=''):
        """Bygg system_prompt_add för externa klienter (openai_api-vägen).

        Kombinerar:
        1. Statisk instruktion från init_type.pi_instruction (överst)
        2. Coworkerns tillgängliga verktyg (tool_ids → namn + beskrivning)
        3. Skill-KATALOGEN (vilka som finns)
        3b. Skill-INJEKTIONEN (vilka som faktiskt laddas för denna prompt)
        4. Session-kontext (kostnadskontext-status) om session ges

        Returnerar markdown-sträng (eller '' om inget). Tyst no-op vid fel.
        Gäller ENBART init-typen openai_api — andra init-typer orkestrerar
        som förut.

        ── Varför `prompt` (session-line-dimensions 3.4) ────────────────
        `_pi_skills_to_load()` rankade prompten mot skillsens
        trigger_keywords och returnerade topp-3 — men hade INGEN anropare,
        så listan kastades aldrig (den byggdes aldrig). Katalogen nedan
        lovade dessutom "skills aktiveras automatiskt när användarens
        meddelande matchar deras trigger-nyckelord", vilket bara
        `/skill-namn` uppfyllde.

        Nu rankas prompten, de matchande skillsen injiceras som
        instruktioner, och listan sparas på assistentraden — så
        `skill_ids` säger vad som FAKTISKT laddades, inte vad som fanns.

        Anroparen får listan via `self._last_injected_skill_ids` (sätts här,
        läses direkt efter). Ett returvärde som tuple hade brutit varje
        befintlig anropare som förväntar en sträng.
        """
        try:
            self.ensure_one()
            parts = []
            _INJECTED_SKILLS[self.id] = []

            # 1. Statisk instruktion från openai_api-init-typen
            oai = self.init_type_ids.filtered(
                lambda it: it.init_type == 'openai_api' and it.enabled)[:1]
            if oai and oai.pi_instruction:
                parts.append(oai.pi_instruction)

            # 2. Verktygskatalog (vad klienten kan be coworkern göra)
            tools = self.sudo().tool_ids.filtered('active')
            if tools:
                tool_lines = [
                    f"- **{t.name}**: {(t.description or '')[:200]}"
                    for t in tools.sorted('name')
                ]
                parts.append(
                    '## Tools this coworker can use\n'
                    + '\n'.join(tool_lines))

            # 3. Skill-katalog (vilka skills klienten kan ladda)
            skills = self.sudo().skill_ids.filtered('active')
            if skills:
                skill_lines = [
                    f"- **{s.name}**: {(s.description or '')[:200]}"
                    + (f" [triggers: {s.trigger_keywords}]"
                       if s.trigger_keywords else "")
                    for s in skills.sorted('name')
                ]
                parts.append(
                    '## Skills available to this coworker\n'
                    '(Load via /skill:name if pi has them locally, otherwise '
                    'follow the instructions in the answers.)\n'
                    + '\n'.join(skill_lines))

            # 3b. Skill-INJEKTION (session-line-dimensions 3.4): de skills
            #     som prompten faktiskt matchar, med sin recipe_text.
            #     Katalogen ovan säger VILKA som finns; det här säger vilka
            #     som gäller för just den här frågan — och listan sparas på
            #     raden så `skill_ids` blir sann.
            injected = []
            if prompt:
                names = self._pi_skills_to_load(prompt_text=prompt)
                if names:
                    by_name = {s.name: s for s in skills}
                    blocks = []
                    for name in names:
                        skill = by_name.get(name)
                        if not skill:
                            continue
                        injected.append(skill.id)
                        recipe = (skill.recipe_text or '').strip()
                        if recipe:
                            blocks.append(
                                f'### {skill.name}\n{recipe}')
                    if blocks:
                        parts.append(
                            '## Skills loaded for this request\n'
                            + '\n\n'.join(blocks))
            _INJECTED_SKILLS[self.id] = injected

            # 4. Session-kontext
            if session:
                cc = []
                if 'project_id' in session._fields and session.project_id:
                    cc.append(f"projekt: {session.project_id.name}")
                if 'task_id' in session._fields and session.task_id:
                    cc.append(f"uppgift: {session.task_id.name}")
                if session.partner_id:
                    cc.append(f"kund: {session.partner_id.name}")
                confirmed = session.cost_context_confirmed
                if cc or 'cost_context_confirmed' in session._fields:
                    parts.append(
                        "## Aktuell session\n"
                        f"Kontext: {', '.join(cc) if cc else 'ingen (saknas)'}."
                        f' Cost context confirmed: '
                        f"{'yes' if confirmed else 'no'}.")

            return '\n\n'.join(p for p in parts if p)
        except Exception as e:
            _logger.warning('_build_pi_instruction failed: %s', e)
            return ''

    def _pi_skill_to_load(self):
        """Hitta första pi-kompatibla skill som klienten kan ladda.

        Returnerar skill-namn (str) eller '' om ingen lämplig skill finns.
        Pi-kompatibla skills har compatibility pi_python/pi_node/any.
        """
        try:
            self.ensure_one()
            for s in self.sudo().skill_ids.filtered('active').sorted('name'):
                if s.compatibility in ('any', 'pi_python', 'pi_node'):
                    return s.name
        except Exception as e:
            _logger.warning('_pi_skill_to_load failed: %s', e)
        return ''

    def _pi_skills_to_load(self, prompt_text='', limit=3):
        """Ranka pi-kompatibla skills mot prompten, returnera topp-N namn.

        Ersätter det alfabetiska första-träff-valet i `_pi_skill_to_load`.
        Den katalogen lovar att skills aktiveras automatiskt när användarens
        meddelande matchar deras trigger-nyckelord — men bara `/skill-namn`
        var implementerat. Här matchas prompten mot trigger_keywords och de
        bästa träffarna returneras.

        Pi-kompatibla skills har compatibility pi_python/pi_node/any.

        :param prompt_text: användarens meddelande (matchas mot triggers)
        :param limit: max antal skill-namn att returnera
        :return: lista av skill-namn, bästa träff först. Tom om ingen finns.
        """
        try:
            self.ensure_one()
            ptext = (prompt_text or '').lower()
            scored = []
            for s in self.sudo().skill_ids.filtered('active'):
                if s.compatibility not in ('any', 'pi_python', 'pi_node'):
                    continue
                triggers = [
                    t.strip().lower()
                    for t in (s.trigger_keywords or '').split(',')
                    if t.strip()
                ]
                hits = [t for t in triggers if t in ptext] if ptext else []
                # Poäng: antal träffar, sedan namn (stabilt).
                #
                # `s.priority` fanns här fram till 2026-12-11 och kastade
                # AttributeError — fältet finns inte på ai.skill. Felet
                # svaldes av `except` nedan, så metoden returnerade alltid
                # [] och hade därför ingen anropare. Det var orsaken till
                # att skill-attribuering aldrig kunde bli sann.
                scored.append((len(hits), s.name))
            # Skills med träffar först (fallande), sedan namn (stabilitet)
            scored.sort(key=lambda x: (-x[0], x[1]))
            matched = [name for hits, name in scored if hits > 0]
            if matched:
                return matched[:limit]
            # Ingen trigger-träff: behåll gamla beteendet (första pi-kompatibla)
            fallback = self._pi_skill_to_load()
            return [fallback] if fallback else []
        except Exception as e:
            _logger.warning('_pi_skills_to_load failed: %s', e)
            return []

    def _get_nats_user_context(self):
        """Build user context dict for NATS tool execution (pi-agent-memory-bridge D5).

        Returns dict with user_id, company_id, coworker_id, and optionally
        session_id from context. Used by _build_loop to pass to AgentConfig.
        """
        sess_id = self.env.context.get('_ai_context_id')
        sess_model = self.env.context.get('_ai_context_model', '')
        ctx = {
            'user_id': self.env.user.id,
            'company_id': self.env.company.id,
            'coworker_id': self.id,
        }
        if sess_model == 'ai.coworker.session' and sess_id:
            ctx['session_id'] = sess_id
        return ctx

    # ── Bifrost-sessionskorrelation (bifrost-session-lankning) ──

    #: Bifrosts tak för sessions-id. Identiteten är ett UUID (36 tecken),
    #: långt under gränsen — men vi klipper defensivt så ett framtida längre
    #: id aldrig tyst avvisas av gatewayen.
    BIFROST_SESSION_ID_MAX = 64

    # ── B8: signerad AUTO-mode ──────────────────────────────────────────
    # `_ai_auto_approve` i context var en naken flagga: vem som helst som
    # kunde sätta den fick PermissionEngine(mode=AUTO) — dvs. full
    # behörighet utan människa, inklusive odoo_unlink. Flaggan sattes av
    # mail/webhook-vägen, men ingenting band den till DEN sessionen.
    #
    # Nu krävs en HMAC över (session-id, coworker-id) med nyckeln i
    # systemparametern `ai_agent_core.api_secret`. Signaturer kan bara
    # produceras av kod som redan har databasåtkomst — en angripare som
    # bara kan påverka context kan inte längre eskalera.
    #
    # Hårda stopp gäller ÄVEN med giltig signatur: PermissionEngine.evaluate
    # prövar hard stops FÖRE AUTO (core/permission.py:258), så signaturen
    # vidgar inte den gränsen. Se test_hard_stops_still_apply.

    AUTO_APPROVE_PARAM = 'ai_agent_core.api_secret'

    def _auto_approve_signature(self, session=None):
        """Beräkna HMAC-signaturen för (session, coworker)."""
        import hashlib
        import hmac
        secret = self.env['ir.config_parameter'].sudo().get_param(
            self.AUTO_APPROVE_PARAM, '')
        if not secret:
            return None
        payload = '%s|%s' % (
            getattr(session, 'id', 0) or 0, self.id or 0)
        return hmac.new(
            secret.encode('utf-8'), payload.encode('utf-8'),
            hashlib.sha256).hexdigest()

    def _sign_auto_approve(self, session=None):
        """Context-värden som ger AUTO-mode för DENNA session.

        Används av mail/webhook-vägen::

            coworker.with_context(
                **coworker._sign_auto_approve(session)
            ).run(prompt, session=session)
        """
        sig = self._auto_approve_signature(session)
        if not sig:
            # Ingen hemlighet konfigurerad → ingen AUTO. Fail-closed.
            return {}
        return {
            '_ai_auto_approve': True,
            '_ai_auto_approve_sig': sig,
        }

    def _auto_approve_is_signed(self, session=None):
        """True endast om flaggan bär en giltig signatur för sessionen."""
        import hmac as _hmac
        if not self.env.context.get('_ai_auto_approve'):
            return False
        given = self.env.context.get('_ai_auto_approve_sig') or ''
        expected = self._auto_approve_signature(session)
        if not expected or not given:
            return False
        try:
            return _hmac.compare_digest(str(given), str(expected))
        except Exception:  # noqa: BLE001 — jämförelse får ej kasta
            return False

    def _bifrost_session_headers(self, session=None):
        """Bygg per-anrops-headers för gatewayen ur sessionens identitet.

        Returnerar `x-bf-session-id` + expanderade `x-bf-dim-*`-headers, eller
        None när ingen session finns (krav 2.1). Sätts per anrop — providern
        cachas per modell och kan betjäna flera sessioner (krav 2.3).

        `x-bf-session-id` bär sessionens `gateway_session_id` — ett stabilt
        UUID, inte visningsnamnet. Se `ai.coworker.session.gateway_session_id`
        för varför (två olika trunkeringar av samma prompt matchade aldrig).

        Providerns `bifrost_dim_template` styr dimensionerna, t.ex.
        `coworker={coworker};agent={agent};init={init}` (krav 3.2).

        OBS: HTTP-headers är ASCII/latin-1. Coworker- och agentnamn kan bära
        `ä/ö/å` (t.ex. "Allmän assistent") — sådana värden saneras till
        ASCII, annars kastar httpx `'ascii' codec can't encode` och HELA
        anropet fallerar. Dimensionerna är aggregeringsetiketter, inte
        identiteter, så en translitterering är rätt avvägning.
        """
        if session is None:
            sess_id = self.env.context.get('_ai_context_id')
            if self.env.context.get('_ai_context_model') == 'ai.coworker.session' and sess_id:
                session = self.env['ai.coworker.session'].browse(sess_id)
        if not session or not session.exists():
            return None

        def _ascii(value):
            """Gör ett värde säkert som HTTP-header (ASCII, inga kontrolltecken)."""
            import unicodedata
            text = str(value or '')
            # Translitterera å/ä/ö → a/a/o och ta bort övriga diakriter.
            trans = {'å': 'a', 'ä': 'a', 'ö': 'o', 'Å': 'A', 'Ä': 'A', 'Ö': 'O'}
            text = ''.join(trans.get(c, c) for c in text)
            text = unicodedata.normalize('NFKD', text)
            text = text.encode('ascii', 'ignore').decode('ascii')
            return ''.join(c for c in text if c.isprintable() and c not in '\r\n')

        headers = {}
        # Sessionsidentiteten är ett stabilt UUID (gateway-anropseffektivitet
        # D1), inte `session.name`. `name` är en visningsetikett som sätts
        # från prompt/subject och klipps olika på olika ställen — headern
        # klippte den till 64 tecken medan raden sparade 80, så
        # korrelationen mot bifrost.request.log gav alltid noll träffar.
        # Ett UUID är redan ASCII och behöver ingen translitterering; den
        # defensiva klippningen behålls för ett framtida längre id.
        sess_key = (session.gateway_session_id or '').strip()
        if sess_key:
            headers['x-bf-session-id'] = sess_key[:self.BIFROST_SESSION_ID_MAX]
        elif session.name:
            # Bakåtkompatibel fallback: sessioner skapade före D1 saknar
            # gateway_session_id. Vi skickar då inget id hellre än att
            # skicka en prompt-text som ändå aldrig matchar — korrelationen
            # lämnar raden okopplad (krav: ingen gissning, ingen tystnad).
            _logger.info(
                'Session %s saknar gateway_session_id — skickar ingen '
                'x-bf-session-id (kan inte korreleras mot gateway-loggen)',
                session.id)

        # Dimension-mall från providern (om satt).
        template = ''
        try:
            provider = self._resolve_provider_record()
            template = (provider.bifrost_dim_template or '') if provider else ''
        except Exception:
            template = ''
        if template:
            agent = self.agent_ids[:1].agent_id if self.agent_ids else None
            values = {
                'coworker': self.name or '',
                'agent': (agent.name if agent else '') or '',
                'init': session.init_type or '',
            }
            for part in template.split(';'):
                part = part.strip()
                if '=' not in part:
                    continue
                dim, val = part.split('=', 1)
                dim = _ascii(dim).strip()
                val = val.strip()
                for key, repl in values.items():
                    val = val.replace('{' + key + '}', repl)
                val = _ascii(val).strip()
                if dim and val:
                    headers[f'x-bf-dim-{dim}'] = val

        return headers or None

    def _resolve_provider_record(self):
        """Provider-recordet som denna coworker kör mot (för dimension-mallen).

        Speglar ProviderFactory.from_coworker:s uppslagning men returnerar
        recordet i stället för en AIProvider-instans.
        """
        agent_rel = self.agent_ids[:1] if self.agent_ids else None
        _eff = agent_rel._effective_model() if agent_rel else None
        model = _eff if _eff else self.model_id
        return model.provider if model and model.provider else None

    # ── Användarkontext före extern dispatch (external-agent-runtime D5) ──

    # Init-typer där en människa står bakom anropet och env.uid är rätt
    # identitet. Övriga är automatiska och använder konfigurerad användare.
    INTERACTIVE_INIT_TYPES = ('server_action', 'powerbox', 'web_ui',
                              'chat', 'channel', 'openai_api', 'manual')

    def _build_job_prompt(self, task):
        """Bygg prompten ur en uppgift (bevakning-over-tid 2.1).

        Prompten hämtas ur `task.description` (fallback `name`), målkontext
        och beroenden — inte ur `coworker.description` (som beskriver VAD
        coworkern är och hör i systemprompten).

        Kastar ValidationError om uppgiften saknar báde beskrivning och namn —
        en tom prompt ska INTE köas (2.3).
        """
        task.ensure_one()
        body = (task.description or '').strip() or (task.name or '').strip()
        if not body:
            raise ValidationError(
                'Task %s has neither a description nor a name — cannot build a '
                'job prompt.' % (task.id,))
        parts = [body]
        goal = task.goal_id
        if goal:
            parts.append(
                'Goal: "%s"' % goal.name
                + ((' — %s' % goal.specific.strip()) if goal.specific else ''))
        parts.append(
            'Carry out the task and summarise the result briefly when you are done.')
        return '\n\n'.join(parts)

    def _run_job(self, prompt, init_type, session=None):
        """Enhetlig körväg för init_typer UTAN kö (bevakning-over-tid 4.1).

        Skapar sessionen (om ingen given), löser ägaren via
        `_resolve_dispatch_user` (4.3 — aldrig base.user_root) och kör loopen.
        Utfallet registreras av `outcome_callback` (utfall-och-tokenmatning),
        så `finish_reason` kommer från `response` — inte hårdkodat.
        """
        if session is None:
            user = self._resolve_dispatch_user(init_type, None)
            session = self.env['ai.coworker.session'].create({
                'coworker_id': self.id,
                'status': 'active',
                'init_type': init_type,
                'user_id': user.id,
            })
        # Extern dispatch frigör tråden även här (cron-arbetartrad).
        if self._dispatch_or_loop(session, prompt, init_type):
            return session
        return self.run(prompt=prompt, session=session)

    def _dispatch_or_loop(self, session, prompt, init_type):
        """Välj extern dispatch eller in-process loop (cron-arbetartrad D1).

        Automatiska körvägar (cron, heartbeat, watch, mail) blockerade en av
        Odoos två cron-trådar i upp till `llm_timeout` (240 s) per körning.
        Är agenten `runtime='external'` startas den som en `pi-agent`-
        subprocess i stället, och cron-tråden frigörs.

        Returnerar dispatch-mätningen (dict) när agenten är extern, annars
        None — anroparen kör då `run()` som förut.

        Identiteten löses FÖRE spawn (D4): API-nyckeln binds till användaren,
        och systemuser är aldrig tillåtet. Saknad ägare ger ett högljutt fel.
        """
        agent = self.agent_ids[:1].agent_id if self.agent_ids else None
        if not agent or not agent._runtime_is_external():
            return None
        user = self._resolve_dispatch_user(init_type, session)
        return agent._dispatch_external(self, session, user, prompt=prompt)

    def _resolve_dispatch_user(self, init_type=None, session=None):
        """Lös upp `res.users` för en extern dispatch — FÖRE spawn (D5).

        Identiteten måste vara känd innan processen startar, eftersom
        api-nyckeln binds till den. Uppslagningen följer init-typen:

        - interaktiv (server_action, powerbox, web_ui, chat, channel,
          openai_api, manual) → `env.uid` (den som tryckte/skrev)
        - automatisk (cron, mail, watch, webhook) → coworkerns konfigurerade
          användare (`chat_user_id`, annars sessionsradens `user_id`)

        `systemuser` returneras ALDRIG — hellre ett högljutt fel.

        Returns:
            `res.users`-record.

        Raises:
            ValidationError: om ingen giltig användare kan lösas upp.
        """
        self.ensure_one()
        root = self.env.ref('base.user_root')
        init_type = init_type or self.env.context.get('_ai_init_type')

        user = None
        if init_type in self.INTERACTIVE_INIT_TYPES:
            user = self.env.user
        else:
            # Automatisk körning: den KONFIGURERADE användaren, aldrig
            # den som råkade råka köra cron-jobbet.
            user = self.chat_user_id
            if not user and session is not None and session.user_id:
                user = session.user_id
            if not user:
                active = self.init_type_ids.filtered('enabled')[:1]
                if active and active.chat_user_id:
                    user = active.chat_user_id

        if not user:
            raise ValidationError(
                'External run: no user could be resolved for coworker %s '
                '(trigger type %s). Set the field "Owner (automatic runs)" on '
                'the coworker — that is who receives the session experience. '
                'The system user is never used (D5).'
                % (self.display_name, init_type or 'unknown'))
        if user.id == root.id or user.login in ('__system__', 'system'):
            raise ValidationError(
                'An external run may not run as the system user (D5). '
                'Coworker %s (trigger type %s) has no real user — set the '
                'field "Owner (automatic runs)".'
                % (self.display_name, init_type or 'unknown'))
        return user

    @api.model
    def _repair_missing_chat_users(self):
        """Ge aktiva coworkers utan ägare en (coworker-dispatch-owner D4).

        I drift 2026-09-18 saknade 29 av 29 aktiva coworkers
        `chat_user_id`, och 0 bot-users existerade. Orsaken var fyra
        sammanlänkade fel (se design.md D1): fältet skrevs aldrig,
        `_ensure_chat_user()` fyllde ett annat fält, den var gated på
        `enabled` (0 av 29), och därför skapades ingen bot-user.

        Metoden är idempotent: andra körningen reparerar 0.

        Returns:
            int: Antal coworkers som fick en ägare.
        """
        coworkers = self.search([
            ('status', '=', 'active'),
            ('chat_user_id', '=', False),
        ])
        if not coworkers:
            _logger.info(
                'Owner repair: every active coworker already has an owner')
            return 0

        repaired = 0
        for coworker in coworkers:
            try:
                # Skapa/återanvänd bot-usern via init_type-logiken — den
                # sätter nu båda fälten.
                chat_init = coworker.init_type_ids.filtered(
                    lambda r: r.init_type == 'chat')[:1]
                if chat_init:
                    chat_init._ensure_chat_user()

                # Fallback: ingen chat-init_type → skapa bot-usern direkt.
                if not coworker.chat_user_id:
                    login = 'bot_' + coworker.name.lower().replace(' ', '_')
                    user = self.env['res.users'].search(
                        [('login', '=', login)], limit=1)
                    if not user:
                        # BOLAG KRÄVS — se _ensure_chat_user. Utan
                        # company_id/company_ids fäller
                        # res.users._check_company, och här fångas felet
                        # och loggas som "Owner repair failed" — så
                        # coworkern blev tyst utan ägare.
                        partner = coworker.partner_id or (
                            coworker.employee_id.work_contact_id
                            if coworker.employee_id else False)
                        vals = {'name': coworker.name, 'login': login}
                        if partner:
                            vals['partner_id'] = partner.id
                        # VÄLJ ETT BOLAG SOM ÄR TILLÅTET.
                        #
                        # Partnerns company_id kan vara ett bolag som den
                        # körande användaren inte har tillgång till (mätt:
                        # Maja Bergs partner har YourCompany id 1, medan
                        # admin har {1,2,3,4} efter fixen — men i en annan
                        # databas kan listan vara snävare). Att kopiera
                        # partnerns bolag blint flyttar bara felet.
                        allowed = self.env.user.company_ids
                        cand = (partner.company_id if partner else False) \
                            or self.env.company
                        if cand not in allowed:
                            cand = allowed[:1] or cand
                        vals['company_id'] = cand.id
                        vals['company_ids'] = [(6, 0, [cand.id])]
                        user = self.env['res.users'].with_context(
                            no_reset_password=True).create(vals)
                    coworker.sudo().chat_user_id = user.id

                repaired += 1
            except Exception as e:
                _logger.error(
                    'Owner repair failed for coworker %s: %s',
                    coworker.name, e, exc_info=True)

        _logger.info(
            'Owner repair: gave %d of %d coworkers an owner',
            repaired, len(coworkers))
        return repaired

    def _resolve_provider_or_raise(self):
        """Lös upp en LLM-provider — eller avbryt med ett tydligt fel.

        Anropas FÖRE `session.create()` i `run()` (agent-model-resolution
        D2). Skälet är att en körning som inte kan genomföras inte ska
        lämna ett spår: tidigare skapades sessionen först, och felet
        upptäcktes först vid `await provider.aclose()` i ett finally-block.
        Resultatet var en tom session med status='error'.

        Returns:
            tuple: (provider, ai.model) — båda satta.

        Raises:
            ValidationError: om ingen provider kan lösas upp.
        """
        self.ensure_one()
        from odoo.addons.ai_agent_core.core.provider import (
            ProviderFactory, get_default_provider)

        provider = None
        model_rec = None

        # 1. Coworkerns agent-kedja
        try:
            provider, model_rec = ProviderFactory.from_coworker(self)
        except Exception as e:
            _logger.debug(
                'Provider lookup through the agent chain failed for %s: %s',
                self.name, e)

        # 2. Default-modellen
        if not provider:
            provider, model_rec = get_default_provider(self.env)

        if not provider:
            # Namnge orsaken — inte `aclose`.
            missing = self.agent_ids.filtered(
                lambda qa: not qa.agent_id.model_id)
            detail = (
                '%d av %d agenter saknar model_id'
                % (len(missing), len(self.agent_ids))
                if missing else 'no agent is linked'
            )
            raise ValidationError(
                'Coworker "%s" cannot run: no LLM provider could be resolved '
                '(%s). Set the "Model" field on the agent, or set the '
                'ai_agent_core.default_model_id system parameter.'
                % (self.name, detail))

        return provider, model_rec

    @api.model
    def _repair_missing_agent_models(self):
        """Ge agenter utan `model_id` default-modellen (D5).

        I drift 2026-09-18 saknade 20 av 21 agenter en modell. Kedjan
        ai.coworker → agent → ai.model → ai.provider är den enda vägen
        till en LLM, så ingen av dem kunde köra.

        Metoden rör INTE agenter som redan har en modell — ett medvetet
        val ska inte skrivas över. Idempotent.

        Returns:
            int: Antal agenter som fick en modell.
        """
        param = self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.default_model_id')
        if not param:
            _logger.warning(
                'Agent model repair: default_model_id is missing — run '
                'post_init or set the parameter first')
            return 0

        default_model = self.env['ai.model'].sudo().browse(int(param))
        if not default_model.exists():
            _logger.warning(
                'Agent model repair: default_model_id=%s points at a model '
                'that does not exist', param)
            return 0

        agents = self.env['ai.agent'].sudo().search([
            ('model_id', '=', False),
            ('active', '=', True),
        ])
        if not agents:
            _logger.info(
                'Agent-modell-reparation: alla aktiva agenter har en modell')
            return 0

        agents.write({'model_id': default_model.id})
        _logger.info(
            'Agent-modell-reparation: gav %d agenter modellen %s',
            len(agents), default_model.name)
        return len(agents)

    def _build_specialists(self, provider, tools, model, system_prompt,
                           max_rounds=None, outcome_callback=None,
                           checkpoint_callback=None, interrupt_handler=None,
                           context_injection=None):
        """Build list of SpecialistAgent from agent_ids.

        max_rounds: None → härleds från self.max_iterations (fallback 8), så
        att medarbetarens Max Iterations styr även specialisternas rundtak.

        interrupt_handler: HITL-kanalen för körningen. Skickas vidare till
        varje specialist så att en delegerad agent har samma grind som
        orkestreraren (init-type-execution-parity 2.1).
        """
        if not max_rounds:
            max_rounds = self.max_iterations or 8
        from odoo.addons.ai_agent_core.core.loop import AgentLoop, AgentConfig
        from odoo.addons.ai_agent_core.core.supervisor import SpecialistAgent

        quest_skill_context = ''
        if self.skill_ids:
            quest_skill_context = '\n\n## Quest Orchestration Skills\n'
            for skill in self.skill_ids:
                quest_skill_context += f'\n### {skill.name}\n{skill.recipe_text or skill.description or ""}\n'

        specialists = []
        for agent_rel in self.agent_ids:
            agent = agent_rel.agent_id
            # Kopplingens effektiva modell: override → agentens model_id
            # (coworker-agent-model).
            _eff = agent_rel._effective_model()
            agent_model = _eff._get_api_name() if _eff else model
            agent_skills_context = ''
            for skill in agent.skill_ids:
                agent_skills_context += f'\n### Skill: {skill.name}\n{skill.recipe_text or skill.description or ""}\n'
            agent_system = (
                f"Role: {agent.ai_role or agent.name}\n"
                f"Goal: {agent.ai_goal or ''}\n"
                f"{quest_skill_context}"
                f"\n## Agent-Specific Skills\n{agent_skills_context}"
                # Observera: quest-beskrivningen läggs INTE här — annars
                # överstyrs specialistens roll av "Du är en allmän assistent"
                # → specialisterna svarade bara med generiska hälsningar.
                '\nCarry out the task you are given. Answer directly with the '
                "result — no narration ('Let me', 'I will', 'I shall')."
            )
            # Per-agent-injektion (agent-memory-governance 3.6): specialisten
            # får bara de scopen kopplingens block/level tillåter.
            # `context_injection=False` (OKF-sammanfattningen) hoppar över
            # injektionen — den bygger hela L1-sökningen (mätt 2026-12-16:
            # 6,5 s × 13 per LLM-anrop).
            _inject = (self.context_injection_enabled
                       if context_injection is None else context_injection)
            if _inject:
                try:
                    agent_inj = self._build_injection_prompt(
                        user=self.env.user, agent=agent, prompt='')
                    if agent_inj:
                        agent_system = (agent_system + '\n\n' + agent_inj).strip()
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln
            specialists.append(SpecialistAgent(
                name=agent.name,
                description=agent.get_agent_name(),
                loop=AgentLoop(
                    provider=provider, tools=tools,
                    config=AgentConfig(
                        model=agent_model,
                        system_prompt=agent_system,
                        max_rounds=max_rounds,
                        # B3: specialisterna byggdes UTAN callbacks. Varje
                        # specialist är en egen AgentLoop som kör sina egna
                        # rundor — utan checkpoint håller de ACCESS
                        # SHARE-lås öppna över provider-väntan (samma
                        # buggklass som T/50690), och utan outcome tappas
                        # deras mätning helt.
                        outcome_callback=outcome_callback,
                        checkpoint_callback=checkpoint_callback,
                        interrupt_handler=interrupt_handler,
                    ),
                ),
                triggers=[],
            ))
        return specialists

    def _get_quest_memories(self, query: str, k: int = 3) -> str:
        """Sök i medarbetarens artefakter och returnera kontext.

        Anropas när systemprompten byggs. `memory_type='faiss'` är borta
        (ai-memory-pgvector): memory_type bär källan, inte lagringsformatet,
        och alla artefakter söks nu med pgvector.
        """
        self.ensure_one()
        try:
            memories = self.env['ai.memory'].search([
                ('quest_id', '=', self.id),
                ('archived', '=', False),
            ])
            if not memories:
                return ''

            results = []
            for mem in memories:
                chunks = mem.faiss_search(query, k=k)
                if chunks:
                    results.extend(chunks)
        except Exception as e:
            # FÄLLAN (2026-11-08): den här varianten hade inget skydd alls,
            # till skillnad från controllers/stream.py:s motsvarighet. Ett fel
            # i faiss_search fällde därmed hela coworker-turen — medan
            # web-chatten bara tappade kontexten. `faiss_search` returnerade
            # `[]` i tre veckor (2026-11-01 → 2026-11-02) utan att någon
            # request misslyckades; här hade samma fel synts som en död tur
            # utan förklaring.
            #
            # En trasig minnessökning ska degradera kontexten, inte avbryta
            # arbetet. Samma kontrakt som stream.py: tom sträng, ingen raise.
            _logger.warning(
                'quest-memory (relevant memories) misslyckades: %s', e)
            return ''

        if results:
            return '## Relevant memories\n' + '\n---\n'.join(results[:5])
        return ''

    def action_get_agents(self):
        return {
            'name': 'Agents', 'type': 'ir.actions.act_window',
            'res_model': 'ai.agent', 'view_mode': 'kanban,list,form',
            'views': [[False, 'kanban'], [False, 'list'], [False, 'form']],
            'target': 'current',
            'domain': [('id', 'in', self.agent_ids.mapped('agent_id').ids)],
        }

    def action_open_builder(self):
        """Open Quest Builder chat for this quest."""
        self.ensure_one()
        builder = self.env['ai.coworker'].search(
            [('name', '=', 'Quest Builder')], limit=1)
        if not builder:
            return {'type': 'ir.actions.act_url', 'url': '/ai/chat', 'target': 'new'}
        url = f'/ai/chat?coworker_id={builder.id}'
        if self.id:
            url += f'&context_quest={self.id}'
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}

    @api.model
    def action_ask_ai_about_record(self):
        """Open the AI chat with the current record (or selection).

        Bindable server action - can be placed on any model. Reads
        `active_model`/`active_id` (form view) or `active_ids` (list view)
        from the context and forwards them as URL parameters; the chat
        passes them on to /ai/stream, which sets the session's
        ai_record_* fields (ai-coworker-record-context 5.3).

        No record is required: without active_id/active_ids the chat opens
        without context, which is the correct behaviour (empty selection =
        no context).
        """
        model = self.env.context.get('active_model')
        active_id = self.env.context.get('active_id')
        active_ids = self.env.context.get('active_ids') or []
        url = '/ai/chat'
        if model:
            url += '&context_model=' + model
            if len(active_ids) > 1:
                url += '&context_res_ids=' + ','.join(
                    str(i) for i in active_ids)
            elif active_id:
                url += '&context_res_id=' + str(active_id)
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}

    def action_get_sessions(self):
        """Smartknapp: sessioner — månaden som FÖRVALT FILTER, inte som tak.

        Räknaren mäter innevarande kalendermånad (coworker-form-performance).
        Tidigare byggde den här åtgärden samma domän, vilket gjorde månaden
        till en osynlig gräns: en session från september gick inte att nå från
        formuläret, och inget i UI:t sa att något filtrerats bort.

        Nu är domänen bara medarbetaren. Månaden ligger som
        `search_default_this_month` — ett synligt filter i sökfältet som går
        att ta bort med ett klick, varefter hela historiken visas i samma
        lista. Domänen för filtret är samma `_session_domain(id, 'this_month')`
        som räknaren använder, så siffran och listan kan inte glida isär
        (coworker-session-smart-button D1/D2).
        """
        return {
            'name': 'Sessions', 'type': 'ir.actions.act_window',
            'res_model': 'ai.coworker.session', 'view_mode': 'list,form',
            'views': [[False, 'list'], [False, 'form']],
            'search_view_id': self.env.ref(
                'ai_agent_core.view_ai_session_search').id,
            'target': 'current',
            'domain': [('coworker_id', '=', self.id)],
            'context': {'search_default_this_month': 1},
        }

    def action_get_memory(self):
        """Smartknapp: AI Medarbetarens minne (ai.okf.concept).

        Coworker-scope ägt av medarbetaren. Listan visar alla koncept
        (coworker-globala + per användare); filterfliken 'Mina minnen'
        begränsar till den inloggade användarens egna (source_user_id).
        """
        self.ensure_one()
        return {
            'name': 'Minne — %s' % self.name,
            'type': 'ir.actions.act_window',
            'res_model': 'ai.okf.concept',
            'view_mode': 'list,form',
            'views': [[False, 'list'], [False, 'form']],
            'target': 'current',
            'domain': [
                ('scope', '=', 'coworker'),
                ('owner_coworker_id', '=', self.id),
            ],
            'context': {
                'default_scope': 'coworker',
                'default_owner_coworker_id': self.id,
                'search_default_not_archived': 1,
            },
        }

    def action_get_session_lines(self):
        """Smartknapp: medarbetarens meddelanderader för innevarande månad.

        Filtrerar på `coworker_id` (lagrad på raden sedan 18.0.1.335) i
        stället för den tvåleds-join som `session_id.coworker_id` krävde —
        samma domän som `session_line_count` summerar, så knappen och
        räknaren alltid visar samma sak.
        """
        from datetime import date
        month_start = date(date.today().year, date.today().month, 1)
        return {
            'name': 'Session Lines', 'type': 'ir.actions.act_window',
            'res_model': 'ai.coworker.session.line',
            'view_mode': 'list,form,pivot',
            'views': [[False, 'list'], [False, 'form'], [False, 'pivot']],
            'target': 'current',
            'domain': [('coworker_id', '=', self.id),
                       ('informative', '=', False),
                       ('create_date', '>=', month_start)],
        }

    def action_get_session_objects(self):
        """Smartknapp: objekt som medarbetarens sessioner SKAPADE.

        Läser `ai.coworker.session.object` (session-object-lineage) — den
        tabell som verktygslagret skriver. Den gamla `ai.session.object`
        ligger i `ai_agent` (oinstallerad i drift) och saknade
        coworker-koppling.
        """
        if 'ai.coworker.session.object' not in self.env:
            return {'type': 'ir.actions.act_window_close'}
        return {
            'name': 'Objects', 'type': 'ir.actions.act_window',
            'res_model': 'ai.coworker.session.object',
            'view_mode': 'list,form',
            'views': [[False, 'list'], [False, 'form']],
            'target': 'current',
            'domain': [('coworker_id', '=', self.id),
                       ('operation', '=', 'created')],
            'context': {'search_default_group_res_model': 1},
        }

    def get_available_skills(self):
        """Return all skills available to this quest.

        Collects skills from:
        0. Quest-level skills (pipeline/orchestration — HIGHEST priority)
        1. Quest's agents (ai.coworker.agent → ai.agent.skill_ids)
        2. Quest's identity (ai.coworker.identity_id.skill_ids)
        3. Quest-specific skill copies (ai.coworker.skill)

        Returns a list of dicts with name, description, trigger_keywords,
        category, recipe_text, and source.
        """
        self.ensure_one()
        skills = {}  # keyed by name to deduplicate

        # 0. Quest-level skills (pipeline/orchestration — highest priority)
        for skill in self.skill_ids:
            skills[skill.name] = {
                'name': skill.name,
                'description': skill.description or '',
                'trigger_keywords': skill.trigger_keywords or '',
                'category': skill.category or 'general',
                'recipe_text': skill.recipe_text or '',
                'source': 'quest',
                'priority': 'high',
            }

        # 1. Skills from agents
        for rel in self.agent_ids:
            agent = rel.agent_id
            for skill in agent.skill_ids:
                if skill.name not in skills:
                    skills[skill.name] = {
                        'name': skill.name,
                        'description': skill.description or '',
                        'trigger_keywords': skill.trigger_keywords or '',
                        'category': skill.category or 'general',
                        'recipe_text': skill.recipe_text or '',
                        'source': 'agent',
                    }

        # 2. Skills from identity
        if self.identity_id:
            for skill in self.identity_id.skill_ids:
                if skill.name not in skills:
                    skills[skill.name] = {
                        'name': skill.name,
                        'description': skill.description or '',
                        'trigger_keywords': skill.trigger_keywords or '',
                        'category': skill.category or 'general',
                        'recipe_text': skill.recipe_text or '',
                        'source': 'identity',
                    }

        # 3. Quest-specific skill copies (override shared with quest version)
        for copy in self.skill_copy_ids:
            name = copy.name
            skills[name] = {
                'name': name,
                'description': copy.description or '',
                'trigger_keywords': copy.trigger_keywords or '',
                'category': 'quest',
                'recipe_text': copy.recipe_text or '',
                'source': 'quest_copy',
            }

        return list(skills.values())

    def action_monthly_overview(self):
        """Smart button: show this month's session lines with systemtoken breakdown."""
        self.ensure_one()
        from datetime import date
        today = date.today()
        month_start = date(today.year, today.month, 1)
        return {
            'name': f'Usage — {self.name}',
            'type': 'ir.actions.act_window',
            'res_model': 'ai.coworker.session.line',
            'view_mode': 'list,pivot',
            'views': [[False, 'list'], [False, 'pivot']],
            'target': 'current',
            'domain': [
                ('session_id.coworker_id', '=', self.id),
                ('create_date', '>=', month_start.isoformat()),
            ],
            'context': {
                'pivot_measures': ['token_sys', 'token_input', 'token_output'],
                'pivot_column_groupby': ['model_real'],
                'pivot_row_groupby': ['session_id'],
            },
        }

    def get_billing_data(self):
        """Return billing data for external Odoo via XMLRPC.
        
        Returns JSON with active quests, user counts, and per-quest
        systemtoken consumption for the current month.
        """
        self.ensure_one()
        from datetime import date
        today = date.today()
        return {
            'coworker_id': self.id,
            'quest_name': self.name,
            'month': today.strftime('%Y-%m'),
            'started_mtokens': self.started_mtokens,
            'session_line_count': self.session_line_count,
            'monthly_cap_mtokens': self.monthly_cap_mtokens,
            'budget_exhausted': self.budget_exhausted,
            'budget_warning': self.budget_warning,
            'status': self.status,
            # All-time totals
            'total_sys_tokens': self.total_sys_tokens,
            'total_input_tokens': self.total_input_tokens,
            'total_output_tokens': self.total_output_tokens,
            # Last month
            'last_month_sys_tokens': self.last_month_sys_tokens,
        }

    # ── Powerbox (init_type='powerbox') ──

    _POWERBOX_SVG = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 530.06 530.06">'
        '<circle cx="265.03" cy="265.03" r="265.03" fill="#875a7b"/>'
        '<path d="M371.04 159.02H159.02c-14.58 0-26.41 11.83-26.41 26.41'
        'v159.02c0 14.58 11.83 26.41 26.41 26.41h212.02c14.58 0 '
        '26.41-11.83 26.41-26.41V185.43c0-14.58-11.83-26.41-26.41-26.41z'
        'm0 185.43H159.02V185.43h212.02v159.02z" fill="#ffffff"/>'
        '<path d="M212.02 238.43h105.62v26.41H212.02z'
        'M212.02 291.44h105.62v26.41H212.02z" fill="#ffffff"/>'
        '<circle cx="345.04" cy="265.03" r="26.41" fill="#ffffff"/>'
        '</svg>'
    )

    def _filter_watch_records(self, records, watch):
        """Filtrera watch-records: watch_domain + systemkontext-spärr.

        - watch_domain ("Apply on"): Odoo 18 base_automation stödjer inte
          filter_domain för on_create_or_write, så vi filtrerar här (som
          tidigare).
        - Systemkontext-spärr (fix-watch-async): hoppa över records skapade
          av systemet (SUPERUSER — mail-routning/fetchmail, automationer,
          importer). Watch ska reagera på mänsklig dataändring, inte på
          maskin-genererade records — mail-genererade partners var det som
          utlöste 2026-09-01-incidenten.
        """
        filtered = records
        if watch.watch_domain:
            try:
                from odoo.tools.safe_eval import safe_eval
                filtered = filtered.filtered_domain(
                    safe_eval(watch.watch_domain))
            except Exception as e:
                _logger.warning('watch_domain-filtrering misslyckades: %s', e)
        # Systemkontext-spärr: create_uid == SUPERUSER → systemgenererat.
        # fetchmail/message_process skapar partners som root (name_create
        # i cron-kontext), så dessa exkluderas här.
        try:
            if filtered and 'create_uid' in filtered._fields:
                filtered = filtered.filtered(
                    lambda r: r.create_uid.id != SUPERUSER_ID)
        except Exception as e:
            _logger.warning('watch system context guard failed: %s', e)
        return filtered

    def _trigger_watch(self, records):
        """Anropas av base_automation när bevakad data ändras.

        Skapar en session i watch-kön och returnerar DIREKT — kör ALDRIG
        LLM här. Själva AI-körningen sker asynkront i cron
        (_process_watch_sessions) i en egen transaktion per session, så en
        AI-failure kan inte abortera anroparens transaktion (t.ex.
        mail-routning). Före fix-watch-async kördes coworker.run() synkront
        här — det aborterade mail-transaktioner med "current transaction is
        aborted" (2026-09-01-incidenten).
        """
        self.ensure_one()
        if not records:
            return
        watch = self._get_active_init('watch')
        if not watch:
            _logger.warning('_trigger_watch: no active watch trigger for %s',
                            self.name)
            return
        filtered = self._filter_watch_records(records, watch)
        if not filtered:
            return
        # Budget check
        try:
            _warn, exhausted = self.check_cap()
            if exhausted:
                _logger.info('Watch %s skippad: budget slut', self.name)
                return
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        for record in filtered[:3]:
            try:
                self.env['ai.coworker.session'].create({
                    'coworker_id': self.id,
                    'init_type': 'watch',
                    'name': f'Watch: {record._name} {record.id}',
                    'status': 'active',
                    'watch_pending': True,
                    'watch_prompt': (
                        f'A data change was detected on record '
                        f'{record.display_name or record.id} ({record._name}).\n'
                        f'Review the record and act accordingly.\n'
                    ),
                    'watch_model': record._name,
                    'watch_res_id': record.id,
                    'user_id': self.env.ref('base.user_root').id,
                })
            except Exception as e:
                _logger.warning('Watch queue failed: %s', e)

    def _standing_rule_lists(self):
        """Läs coworkerns stående regler (``auto_allowed_tools``/``_commands``).

        Returnerar ``(allowed_tools, allowed_commands)`` — två listor av
        strängar. Ogiltig JSON ger en tom lista och en varning, aldrig ett
        kast: en trasig regel ska göra körningen mindre tillåten, inte
        stoppa den.

        VARFÖR DEN HÄR METODEN FINNS (unattended-standing-rules 1.1):
        parsningen låg tidigare inbäddad i ``action_run_scheduled()``, så
        bara cron läste regeln. Mail-, watch- och heartbeat-vägen byggde en
        ``PermissionEngine(mode=AUTO)`` utan regler och föll tillbaka på
        ``hitl_threshold`` — vilket för en obevakad väg betyder "fråga en
        människa som inte är där". En regel som bara en av fyra vägar ser är
        inte en regel.
        """
        allowed_tools = []
        if self.auto_allowed_tools:
            try:
                allowed_tools = json.loads(self.auto_allowed_tools)
                if not isinstance(allowed_tools, list):
                    allowed_tools = []
            except (json.JSONDecodeError, TypeError):
                _logger.warning(
                    'Invalid auto_allowed_tools JSON for quest %s', self.name)
                allowed_tools = []

        allowed_commands = []
        if self.auto_allowed_commands:
            try:
                allowed_commands = json.loads(self.auto_allowed_commands)
                if not isinstance(allowed_commands, list):
                    allowed_commands = []
            except (json.JSONDecodeError, TypeError):
                _logger.warning(
                    'Invalid auto_allowed_commands JSON for quest %s',
                    self.name)
                allowed_commands = []

        return allowed_tools, allowed_commands

    def _apply_standing_rules(self, permissions):
        """Applicera coworkerns stående regler på en ``PermissionEngine``.

        Reglerna är ADD-only: de kan bara vidga det som redan är
        auktoriserat för coworkern (``_session_tool_ids()``). De kan aldrig
        ge åtkomst till ett verktyg som registret inte släpper igenom, och
        de kan aldrig kringgå ett hårt stopp — hårda stopp prövas före
        stående regler i ``PermissionEngine.evaluate()``.

        Varje obevakad körväg (cron, mail, watch, heartbeat) ska anropa
        denna metod på sin ``PermissionEngine``. Grinden i
        ``tests/test_structural_gates.py`` fallerar om en väg bygger en
        ``PermissionEngine`` utan att göra det.
        """
        allowed_tools, allowed_commands = self._standing_rule_lists()
        for entry in allowed_tools:
            entry = entry.strip()
            if not entry:
                continue
            if ' ' in entry:
                tool_name, target = entry.split(' ', 1)
                permissions.add_task_rule(tool_name.strip(), target.strip())
            else:
                permissions.auto_allow_tools.add(entry)
        for cmd in allowed_commands:
            cmd = cmd.strip()
            if cmd:
                permissions.session_allow_commands.add(cmd)

        # Godkända automationer (unattended-standing-rules 2.1): regler som
        # en människa redan godkänt via `ai.coworker.hitl.standing_rule`.
        # De skrevs tidigare men lästes aldrig — se `_load_standing_rules`.
        for action_type in self._load_standing_rules():
            permissions.standing_rules.setdefault(action_type, set()).add(
                'granted')
        return permissions

    def _load_standing_rules(self):
        """Handlingar som en människa godkänt via HITL (2.1).

        Läser `ai.coworker.hitl`-poster med `standing_rule` satt för DEN
        här coworkerns användare. `_create_standing_rule()` skriver raden
        när ett `auto_proposal` godkänns; utan den här läsningen var
        "godkänn tre gånger → automatisera" en rad som ingen konsumerade.

        Returns:
            set[str] av `action_type` — tom mängd om inget är godkänt.
        """
        if 'ai.coworker.hitl' not in self.env:
            return set()
        try:
            hitls = self.env['ai.coworker.hitl'].sudo().search([
                ('standing_rule', '!=', False),
                ('user_id', '=', self.env.uid),
            ])
        except Exception:
            _logger.warning(
                'Could not read standing_rule records for %s', self.name,
                exc_info=True)
            return set()
        actions = set()
        for hitl in hitls:
            try:
                rule = json.loads(hitl.standing_rule or '{}')
            except (json.JSONDecodeError, TypeError):
                # best-effort: en standing_rule som inte går att tolka ska
                # inte fälla hela körningen — posten hoppas över och de
                # övriga reglerna gäller fortfarande.
                continue
            action = rule.get('action_type')
            if action:
                actions.add(action)
        return actions

    def action_run_scheduled(self):
        """Run this quest as a scheduled automation.

        Called from ir.cron. Uses standing rules (auto_allowed_tools,
        auto_allowed_commands) for auto-approval. Sends completion
        notification if notify_on_completion is set.

        Returns:
            dict with status, result_text, error if any
        """
        self.ensure_one()
        _logger.info('Scheduled run starting for quest: %s (run #%d)',
                     self.name, self.run_count + 1)

        # Stående regler läses av `_apply_standing_rules()` när
        # PermissionEngine byggs nedan — samma delade läsning som mail-,
        # watch- och heartbeat-vägen använder (unattended-standing-rules 1.1).

        # Build system prompt
        system_prompt = self.description or ''
        if self.identity_id:
            system_prompt = self.identity_id.system_prompt or system_prompt

        # Get model from first agent or default
        model = ''
        for agent_rel in self.agent_ids:
            if agent_rel.agent_id.model_id:
                model = agent_rel.agent_id.model_id._get_api_name()
                break
        if not model:
            from odoo.addons.ai_agent_core.core.provider import get_default_model_name
            model = get_default_model_name()

        # Sessionen skapas INUTI try-blocket, men maaste finnas aven i
        # except-grenen: kraschar nagot mellan create() och loop.run()
        # (t.ex. en trasig import i provider.py) lamnas annars en session
        # kvar som 'active' — och idle-cronen stanger den som "fardigpratad"
        # utan att ett enda meddelande skrivits. Det hande 60 ganger i drift
        # (2026-09-15): cron 92 skapade en session, kraschade pa
        # `from tenacity import`, och lamnade en tom session som sag ut som
        # en avslutad konversation. Sessionen ska BÄRA sitt haveri.
        session = None

        try:
            # Create session
            session = self.env['ai.coworker.session'].create({
                'coworker_id': self.id,
                'status': 'active',
                'init_type': 'cron',
                'user_id': self.env.ref('base.user_root').id
                          if self.env.ref('base.user_root', raise_if_not_found=False)
                          else 1,
            })

            import asyncio
            from odoo.addons.ai_agent_core.core.provider import (
                ProviderFactory, get_default_provider)
            from odoo.addons.ai_agent_core.core.tools import (
                planning_tools, TodoList,
            )
            from odoo.addons.ai_agent_core.core.loop import AgentLoop, AgentConfig
            from odoo.addons.ai_agent_core.core.permission import (
                PermissionEngine, PermissionMode,
            )

            # Extern dispatch frigör cron-tråden (cron-arbetartrad 2.1):
            # en `external`-agent startas som subprocess och cron-tråden
            # släpper direkt i stället för att blockera i upp till 240 s.
            _dispatch = self._dispatch_or_loop(session, None, 'cron')
            if _dispatch:
                _logger.info(
                    'Scheduled run for %s dispatched externally (pid=%s, %.2fs)',
                    self.name, _dispatch.get('pid'), _dispatch.get('spawn_time', 0))
                return {'status': 'dispatched', 'session_id': session.id,
                        'pid': _dispatch.get('pid'), 'port': _dispatch.get('port')}

            # Fallback-kedja (default-coworker-som-provider D3.1): coworkerns
            # egen agent → bolagets default-medarbetare → parametern. Ersätter
            # `provider_instance or get_default_provider()[0]`, som tyst föll
            # till en MODELLÖS provider när agenten saknade modell.
            #
            # Importen ligger här och inte i toppen: `core/provider.py` drar in
            # httpx och provider-klienterna, och modulen ska kunna laddas utan
            # dem. Samma mönster som de andra provider-importerna i filen.
            from odoo.addons.ai_agent_core.core.provider import (
                resolve_coworker_or_default)
            # raise_on_error=True: en schemalagd körning är obevakad, så den
            # underliggande orsaken (t.ex. ModuleNotFoundError: tenacity) mår
            # måste bevaras hela vägen till sessionens system-rad. Utan den blir
            # allt som går fel "ingen provider kunde lösas" — och operatören
            # får gissa. Fail-closed: en körning utan provider ska inte skapa
            # en halv session.
            provider, provider_model = resolve_coworker_or_default(
                self, raise_on_error=True)
            if provider is None:
                raise ValueError(
                    'No provider could be resolved for the scheduled run: '
                    f'{self.name} (agent={len(self.agent_ids)} st, '
                    f'modell={provider_model or "saknas"})')
            # explicit-agent-tools: ENDAST settings-default + explicita
            # tool_ids — inga interna builtins registreras implicit.
            tools, tool_access_groups = self._session_tools(session=session)

            # Add planning tools
            todo = TodoList()
            for pt in planning_tools(todo):
                tools.register(pt)

            # Set up permission engine with AUTO mode + standing rules
            permissions = self._apply_standing_rules(
                PermissionEngine(mode=PermissionMode.AUTO))

            # HITL-routing (B6, ai-agent-core-fault-remediation): välj
            # mekanism UTFRÅN INIT-TYPEN via den enda beslutsplatsen
            # `select_interrupt_handler` — inte genom att instansiera
            # AutoInterruptHandler direkt här. Tidigare hade
            # `select_interrupt_handler` NOLL anropare i drift; routing-
            # arkitekturen var ren fiktion och cron fick en handler utan
            # `hitl_request` (→ auto-godkände allt, B4).
            #
            # Cron är en ICKE-interaktiv init-typ: den får record-HITL som
            # skapar ett `ai.coworker.hitl`-ärende och nekar tills vidare.
            # Ärendet hamnar i godkännandekön — människan svarar där.
            def _cron_hitl_request(tool_name, risk_level, arguments):
                """Materialisera ett HITL-ärende för en obevakad körning."""
                try:
                    self.with_context(
                        _ai_context_model='ai.coworker.session',
                        _ai_context_id=session.id,
                    )._request_hitl(
                        action_type='tool_approval',
                        summary=(
                            f'Approve {tool_name} for {self.name} '
                            f'(scheduled run)'),
                        context={
                            'model': 'ai.coworker.session',
                            'res_id': session.id,
                            'tool_name': tool_name,
                            'risk_level': risk_level,
                            'arguments': arguments,
                            'init_type': 'cron',
                        },
                        risk_level=('destructive'
                                    if risk_level == 'destructive'
                                    else 'high'),
                        session=session,
                    )
                except Exception as e:  # noqa: BLE001 — HITL får ej krascha
                    # B5: logga VILKEN körväg som saknade kontext. Utan
                    # detta blev ett ValidationError från _resolve_session
                    # en anonym varning — felsökningen blev gissning.
                    _logger.warning(
                        'Cron (init_type=cron, session=%s): could not '
                        'create a HITL request for %s (%s): %s',
                        getattr(session, 'id', None), tool_name,
                        risk_level, e)

            from odoo.addons.ai_agent_core.core.interrupt import (
                select_interrupt_handler)
            interrupt = select_interrupt_handler(
                'cron', hitl_request=_cron_hitl_request, env=self.env)

            loop = self._build_loop(
                provider=provider, tools=tools,
                model=model, system_prompt=system_prompt,
                session=session,
            )
            loop.interrupt_handler = interrupt
            loop.permission_engine = permissions

            def _record_denial_as_suggestion(tool_name, args, reason):
                """Async-yta (cron): nekade hårda stopp → workspace-approval-kö."""
                try:
                    if 'workspace.activity.suggestion' not in self.env:
                        return
                    target_user = self.user_id or session.user_id
                    self.env['workspace.activity.suggestion']._create_suggestion(
                        summary=f'Approval required: {tool_name}',
                        detail=(
                            f'The coworker {self.name} wanted to run {tool_name} '
                            f'with {args} but was denied ({reason}). '
                            f'Carry out the action manually or through approval.'
                        ),
                        suggestion_type='mail.activity',
                        source='coworker',
                        user=target_user,
                        coworker_id=self.id,
                        session_id=session.id if session else None,
                    )
                    _logger.info(
                        'Recorded the denial of %s as a workspace suggestion for %s',
                        tool_name, self.name)
                except Exception as e:
                    _logger.warning('Denial→suggestion misslyckades: %s', e)

            loop.denial_callback = _record_denial_as_suggestion

            # Prompten byggs HÄR (inte inuti _run) så att den kan sparas som
            # sessionens user-rad. Utan den blir cron-sessionen en ensam
            # assistant-rad — och eftermälet (MIN_SUMMARY_LINES = 4) kan
            # aldrig nås. Se session-memory-bridge D1b.
            cron_prompt = (
                f"You are an automated agent. Your task:\n\n{self.description}"
                if self.description else
                "Execute the scheduled task. Be thorough and complete."
            )

            # User-raden skrivs FÖRE körningen — den är vad som efterfrågades,
            # oavsett om körningen lyckas. Assistant-raden skrivs efter.
            self.env['ai.coworker.session.line'].sudo().create({
                'session_id': session.id,
                'sequence': 1,
                'role': 'user',
                'content': cron_prompt[:4000],
            })

            async def _run():
                try:
                    return await loop.run(cron_prompt)
                finally:
                    await provider.aclose()

            loop_obj = asyncio.new_event_loop()
            asyncio.set_event_loop(loop_obj)
            try:
                response = loop_obj.run_until_complete(_run())
            finally:
                loop_obj.close()

            result_text = response.text if hasattr(response, 'text') else str(response)

            # Update quest stats
            self.write({
                'last_run': fields.Datetime.now(),
                'last_status': 'ok',
                'run_count': self.run_count + 1,
                'status': 'active',
            })

            # Update session. OBS: 'result' finns INTE pa ai.coworker.session
            # (faltet existerar bara pa ai.mail.test.wizard). Den forra koden
            # skrev 'result' har -> ValueError -> fangades av except-grenen
            # nedan -> en LYCKAD korning rapporterades som 'last_status=error'.
            # Texten lagras i stallet som ett meddelande pa sessionen, vilket
            # ocksa gor den sokbar och synlig i UI:t.
            session.write({
                'status': 'done',
                # 'completed' finns inte i fältets selektion
                # (unattended-standing-rules 3.1). En lyckad körning slutar
                # med 'stop' — samma värde som loopen rapporterar.
                'finish_reason': 'stop',
                'end_date': fields.Datetime.now(),
            })
            if result_text:
                self.env['ai.coworker.session.line'].sudo().create({
                    'session_id': session.id,
                    'sequence': 2,   # 1 = user-raden (cron_prompt) skriven ovan
                    'role': 'assistant',
                    'content': result_text[:4000],
                })

            # Send completion notification
            if self.notify_on_completion and self.notify_target:
                self._send_completion_notification(result_text, 'ok')

            _logger.info('Scheduled run completed for quest: %s', self.name)
            return {
                'status': 'ok',
                'result_text': result_text,
                'run_count': self.run_count,
            }

        except Exception as e:
            _logger.error('Scheduled run failed for quest %s: %s', self.name, e,
                         exc_info=True)
            self.write({
                'last_run': fields.Datetime.now(),
                'last_status': 'error',
                'run_count': self.run_count + 1,
            })
            # Stang sessionen SA ATT HAVERIET SYNS I DATA. Utan detta ligger
            # den kvar som 'active' tills idle-cronen stanger den som
            # 'done'/'idle' — en tom session som ser ut som en avslutad
            # konversation. 'setup_failed' gor den urskiljbar.
            if session:
                try:
                    session.sudo().write({
                        'status': 'error',
                        'finish_reason': 'setup_failed',
                        'end_date': fields.Datetime.now(),
                    })
                    self.env['ai.coworker.session.line'].sudo().create({
                        'session_id': session.id,
                        'sequence': self._next_session_sequence(session),
                        'role': 'system',
                        'content': (
                            'Schemalagd korning avbrots innan den borjade: '
                            f'{type(e).__name__}: {e}'
                        )[:4000],
                    })
                except Exception as close_err:
                    _logger.warning(
                        'Kunde inte stanga session %s efter haveri: %s',
                        session.id, close_err)
            if self.notify_on_completion and self.notify_target:
                self._send_completion_notification(str(e), 'error')
            return {
                'status': 'error',
                'error': str(e),
            }

    def _send_completion_notification(self, result_text, status):
        """Send completion notification to the notify_target channel."""
        self.ensure_one()
        if not self.notify_target:
            return
        try:
            icon = '✅' if status == 'ok' else '❌'
            msg = (
                f'{icon} **{self.name}** — scheduled run completed.\n'
                f'Status: {status.upper()}\n'
                f'Run #{self.run_count}\n\n'
                f'{result_text[:1000]}'
            )
            # Try posting to a discuss channel by ID or name
            target = self.notify_target.strip()
            # Markdown → HTML så **fetstil** och tabeller renderas i kanalen.
            msg_html = self._md_to_html(msg)
            if target.isdigit():
                channel = self.env['discuss.channel'].browse(int(target))
                if channel.exists():
                    channel.message_post(
                        body=msg_html, message_type='notification')
            else:
                # Post via quest's own message_post (mail.thread)
                self.message_post(body=msg_html, message_type='notification')
        except Exception as e:
            _logger.warning('Failed to send completion notification: %s', e)

    def _tool_access_group_ids(self, session=None, access_user=None):
        """Effective Odoo group ids that gate tool access (tool-access-groups).

        - access_user explicit → den användarens grupper
        - session med riktig (icke-superuser, icke-public) användare →
          # #if VERSION >= "19.0"
          session.user_id.group_ids
          # #else
          session.user_id.groups_id
          # #endif
        - annars (cron/webhook/mail, sudo-skapade sessioner) → coworkerns
          egna group_ids (icke-interaktiv policy)
        """
        self.ensure_one()
        # Tvinga coworkerns EGNA access-grupper (driftlarm-diagnos, 2026-08-31):
        # när en människa klickar "Run diagnosis" körs loopen som den
        # inloggade användaren, vars grupper saknar de salt/zabbix-verktyg
        # som diagnosen behöver. Med flaggan används coworkerns grupper
        # (Infrastructure Operator) så diagnosen kan utföra sina verktyg
        # oavsett vem som triggar — verktygen är ju coworkerns egna.
        if self.env.context.get('_ai_force_coworker_groups'):
            return self.group_ids.ids
        if access_user:
            # #if VERSION >= "19.0"
            return access_user.group_ids.ids
            # #else
            return access_user.groups_id.ids
            # #endif
        u = session and session.user_id
        if (u and u.id != SUPERUSER_ID
                and (u.has_group('base.group_user')
                     or u.has_group('base.group_portal'))):
            # #if VERSION >= "19.0"
            return u.group_ids.ids
            # #else
            return u.groups_id.ids
            # #endif
        return self.group_ids.ids

    def _session_tool_ids(self, access_groups=None, force_agent=None):
        """Returnera deduplicerade ai.tool-ID:n för en session.

        explicit-agent-tools: ENDAST settings-default + explicita verktyg —
        inga interna builtins per default. Lämplig att anropa i request-
        kontext och fånga som plain values (stream.py körs efter teardown).

        Innehåller:
        1. Settings-default (default_tool_ids — säkra kundverktyg)
        2. Agenternas explicita tool_ids (inkl. identity-bundna) — alla
           kopplade agenter + eventuell force_agent (buzz, 7.5)
        3. Coworkerns explicita tool_ids

        Args:
            access_groups: lista av res.groups-ids för access-filtrering
                (tool-access-groups). None → ingen filtrering.
            force_agent: valfri ai.agent vars egna tool_ids inkluderas.
        """
        self.ensure_one()
        ids = []

        def _add(recs):
            if access_groups is not None:
                recs = recs._filter_by_access_groups(access_groups)
            for t in recs:
                if t.id not in ids:
                    ids.append(t.id)

        # 1. Settings-default (säkra verktyg)
        # sudo-läsning: offentlig chatt-användare har ingen ai.tool-access,
        # men behörighet styrs av access_groups-filtreringen nedan.
        default_names = self.env['ai.agent']._get_default_tool_names()
        if default_names:
            _add(self.env['ai.tool'].sudo().search(
                [('name', 'in', default_names)]))

        # 2. Agenternas explicita tool_ids (alla kopplade agenter + force_agent)
        agent_recs = self.agent_ids.mapped('agent_id')
        if force_agent:
            agent_recs |= force_agent
        for agent in agent_recs:
            _add(agent.sudo().tool_ids.filtered('active'))
            if agent.identity_id and agent.identity_id.tool_ids:
                _add(agent.identity_id.sudo().tool_ids.filtered('active'))

        # 3. Coworkerns explicita tool_ids
        _add(self.sudo().tool_ids.filtered('active'))

        # NATS-verktyg kräver NATS-paketet + en NATS-server (Pi-agentmesh).
        # När NATS inte är tillgängligt exponeras de INTE — annars ser LLM:en
        # verktyg som alltid misslyckas (opålitliga resultat, bortkastade rundor).
        if ids:
            try:
                import nats  # noqa: F401
            except ImportError:
                nats_tool_ids = self.env['ai.tool'].sudo().search(
                    [('executor', '=', 'nats')]).ids
                ids = [i for i in ids if i not in nats_tool_ids]

        return ids

    def _session_tools(self, session=None, force_agent=None):
        """Bygg ToolRegistry för en session (explicit-agent-tools).

        Registrerar ENDAST:
        1. Settings-default-verktyg (default_tool_ids — säkra kundverktyg:
           odoo_calculator, odoo_web_search, odoo_fetch_url)
        2. Agenternas explicita tool_ids (ai.agent.tool_ids — inkl. builtin-
           poster som resolvas till riktiga handlers via builtin_name)
        3. Coworkerns explicita tool_ids (custom tools)

        NOT: registrerar INTE builtin_tools() implicit — inga interna
        förmågor (odoo-verktyg, inventory, builder, NATS) hamnar i en
        kundchatt default. Interna verktyg kräver explicit tool_ids.

        Returns:
            tuple (ToolRegistry, list[int]) — registry + access-grupper
        """
        from odoo.addons.ai_agent_core.core.tools import (
            ToolRegistry, ai_tool_records_to_tools,
        )
        tool_access_groups = self._tool_access_group_ids(session=session)
        tools = ToolRegistry()

        # Explicit-agent-tools: ENDAST settings-default + explicita verktyg.
        # _session_tool_ids() gör deduplicering + access-filtrering.
        tool_ids = self._session_tool_ids(
            access_groups=tool_access_groups, force_agent=force_agent)
        if tool_ids:
            tools.register_many(ai_tool_records_to_tools(
                self.env['ai.tool'].browse(tool_ids), self.env))

        # avveckla-builtin-fallbacken (D5): synlig varning i stället för
        # tystnad. En agent vars tool_ids är tom fick tidigare verktyg via
        # builtin_tools()-fallbacken. Nu får den inga — det är avsiktligt,
        # men det ska synas. Efter migreringen ska denna varning inte
        # förekomma; gör den det är något fel.
        self._warn_agents_without_tools(session=session)

        # Supervisor-kontextoptimering (2026-08): om en explicit whitelist av
        # verktygsnamn sätts i kontexten (_ai_tool_whitelist), reduceras
        # registret till ENDAST dessa. Används av saltstack_ai._start_diagnosis
        # och liknande så LLM:en ser en liten uppgiftsmatchad uppsättning i
        # stället för alla 50+ verktyg (annars sväljer den tool_calls i text).
        wl = self.env.context.get('_ai_tool_whitelist')
        if wl and isinstance(wl, (list, tuple, set)):
            wanted = set(wl)
            names = tools.list()
            tools = ToolRegistry()
            for t in names:
                if t.name in wanted:
                    tools.register(t)
            _logger.info(
                'ai_tool_whitelist: %d/%d verktyg exponerade',
                len(tools), len(names))

        return tools, tool_access_groups

    def _tool_selector(self):
        """Bygg en ToolSelector från konfiguration (priority 1).

        Returnerar None när selektion är avstängd — då skickas hela det
        auktoriserade registret (gammalt beteende). Selektorn ärver INTE
        behörigheter: den filtrerar bara det register som redan byggts av
        _session_tools(), så den kan aldrig vidga åtkomst.

        Konfig (ir.config_parameter):
            ai_agent_core.tool_selection_enabled   'True' | 'False'
            ai_agent_core.tool_selection_top_k     '5'
            ai_agent_core.tool_selection_min_tools '12'
            jev.url / jev.model / jev.timeout
        """
        try:
            from odoo.addons.ai_agent_core.core.tool_select import ToolSelector
            sel = ToolSelector.from_env(self.env)
            return sel if sel.enabled else None
        except Exception as e:
            _logger.info('_tool_selector: selection disabled (%s)', e)
            return None

    def _warn_agents_without_tools(self, session=None):
        """Logga en varning för agenter utan tool_ids (avveckla, D5).

        Motmedel mot tyst degradering: en agent som saknar verktyg ska vara
        ett MEDVETET tillstånd, inte en överraskning. Efter migreringen ska
        ingen varning förekomma.
        """
        empty = self.agent_ids.mapped('agent_id').filtered(
            lambda a: not a.tool_ids)
        if not empty:
            return
        sid = session.id if session else None
        for agent in empty:
            _logger.warning(
                'Agent without tools: %s (id=%s, coworker=%s, session=%s) — '
                'gets no tools (no implicit fallback). Set tool_ids or put '
                'the agent in the settings default.',
                agent.name, agent.id, self.name, sid)

    @api.model
    def _log_tool_attempts(self, session, run):
        """Logga kedjan försök → fel → rättelse → verifiering (4.4).

        Skriver en session-line per försök så kedjan går att läsa ut ur
        sessionen i efterhand (granskningsbart).
        """
        if session is None:
            return
        import json as _json
        base = 0
        try:
            last = self.env['ai.coworker.session.line'].search(
                [('session_id', '=', session.id)],
                order='sequence desc, id desc', limit=1)
            base = (last.sequence or 0) + 1
        except Exception:
            base = 0
        for i, attempt in enumerate(run.chain()):
            try:
                self.env['ai.coworker.session.line'].create({
                    'session_id': session.id,
                    'role': 'system',
                    'content': 'tool-verify %s attempt=%s outcome=%s '
                               'verification=%s error=%s' % (
                                   attempt['tool_name'], attempt['attempt'],
                                   attempt['outcome'],
                                   attempt['verification'] or '-',
                                   (attempt['error'] or '-')[:300]),
                    'sequence': base + i,
                    'debug_info': _json.dumps(attempt, ensure_ascii=False),
                })
            except Exception as e:
                _logger.warning('kunde inte logga tool-attempt: %s', e)

    @staticmethod
    def _contract_needs_source(contract):
        """Behöver avtalet en källa för innehållslig verifiering?

        Sant så snart någon check begär ``source``. Då — och bara då — byggs
        källan (design D1: ingen kostnad när avtalet inte begär den).
        """
        for check in (contract or {}).get('checks') or []:
            if check.get('source'):
                return True
        return False

    def _build_verify_source(self, session=None):
        """Bygg källmaterialet för innehållslig verifiering.

        Källan är sessionens egna rader — den auktoritativa källan för vad
        tråden faktiskt innehöll (samma princip som
        ``_build_history_from_lines``). ``source_urls`` tas med så
        källhänvisningar kan prövas mot faktiska belägg.

        Returnerar en sträng, eller None om ingen session/rader finns.
        """
        if not session:
            return None
        try:
            lines = session.session_line_ids.sorted(
                key=lambda l: (l.sequence or 0, l.id or 0))
        except Exception:  # session utan rader / oväntad form
            return None
        if not lines:
            return None
        chunks = []
        for line in lines:
            if line.content:
                chunks.append(line.content)
            if line.source_urls:
                chunks.append(line.source_urls)
        return '\n'.join(chunks) if chunks else None

    def _run_write_verify(self, tool_results, session=None):
        """Kör write-verify för skrivande verktygsanrop (3.2/3.3).

        För varje verktygsresultat som är JSON med 'ok' och vars ai.tool
        deklarerar ett verifieringsavtal läses posten tillbaka och jämförs.
        Verktyg utan avtal hoppas över utan fel (3.3). Returnerar en lista
        av dicts {tool, result: VerifyResult} för de verktyg som
        verifierades.

        Innehållslig verifiering (innehallsverifiering): när ett avtal begär
        överensstämmelse med en källa skickas sessionens rader med som källa.
        Källan byggs BARA när något avtal faktiskt begär den — annars är
        kostnaden noll (design D1).
        """
        import json as _json
        from odoo.addons.ai_agent_core.core.verify import verify_write_outcome
        outcomes = []
        source_cache = None
        for tool_name, _args, raw in (tool_results or []):
            tool_rec = self.env['ai.tool'].sudo().search(
                [('name', '=', tool_name)], limit=1)
            if not tool_rec:
                continue
            try:
                data = _json.loads(raw) if isinstance(raw, str) else raw
            except (ValueError, TypeError):
                continue  # best-effort: tyst fallback — se etiketteringsregeln
            if not isinstance(data, dict):
                continue
            # Modellen anropet gällde — behövs för modellspecifika avtal
            # (t.ex. document.page, där innehållet bärs av ett beräknat fält).
            model = data.get('model') or ''
            contract = tool_rec.get_verification_contract(model=model)
            if not contract:
                continue  # inget avtal → ingen write-verify (3.3)
            # Källan behövs bara om någon check begär den. Bygg den en gång
            # och återanvänd — sessionens rader kan vara stora.
            source = None
            if self._contract_needs_source(contract):
                if source_cache is None:
                    source_cache = self._build_verify_source(session)
                source = source_cache
            # Åtgärdbart verktygsfel (4.8): grupp 2:s ToolError bär parameter,
            # förväntat format och retryable — exakt vad en korrigering
            # behöver för att rätta ett fältnamn UTAN att gissa. Tidigare
            # hoppades dessa över (inget 'ok'-fält), så halvorna möttes aldrig.
            if data.get('error') and not data.get('ok'):
                if self._handle_tool_error(data, tool_name, session=session):
                    outcomes.append({
                        'tool': tool_name,
                        'error': data.get('error'),
                        'actionable': True,
                    })
                continue
            if not data.get('ok'):
                continue
            result = verify_write_outcome(
                contract, data, env=self.env, source=source)
            outcomes.append({'tool': tool_name, 'result': result})
            # Logga avvikelsen så den syns i kvalitetsloopen/sessionen.
            if result.needs_fix:
                _logger.warning(
                    'write-verify failed for %s: %s', tool_name,
                    [e.message for e in result.all_errors])
                # Självkorrigering (4.2/4.3/4.4): försök göra om anropet med
                # korrigerade parametrar inom ett begränsat antal försök.
                # Utan en redo-anropare (t.ex. i en efterhandsverifiering)
                # registreras bara kedjan och ärendet eskalerar.
                run = self._correct_failed_tool(
                    tool_name, contract, data, result, session=session)
                outcomes[-1]['correction'] = run
                if session is not None:
                    self._log_tool_attempts(session, run)
                try:
                    if session is not None and \
                            'ai.coworker.error' in self.env:
                        self.env['ai.coworker.error'].create({
                            'session_id': session.id,
                            'error_type': 'tool_error',
                            'tool_name': tool_name,
                            'message': 'write-verify: %s' % '; '.join(
                                e.message for e in result.all_errors)[:1000],
                        })
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln
        return outcomes

    # Antal korrigeringsförsök innan eskalering (4.3).
    _TOOL_CORRECTION_MAX_ATTEMPTS = 3

    def _handle_tool_error(self, data, tool_name, session=None):
        """Ta emot ett åtgärdbart verktygsfel och registrera korrigeringen (4.8).

        Felet kommer från grupp 2:s ToolError-serialisering:
        ``{'error', 'parameter', 'expected', 'actual', 'valid_fields',
        'retryable', 'tool_name'}``. Informationen (särskilt valid_fields)
        är precis vad en korrigering behöver för att rätta ett fältnamn i
        stället för att gissa.

        Returnerar True om felet var åtgärdbart (och alltså hanterat),
        annars False.

        Notera: ett åtgärdbart fel betyder att anropet AVVISADES — ingen
        post skapades. Korrigeringen här är därför en registrering av
        kedjan (försök → fel) som anroparen (agentloopen) använder för att
        göra ett korrigerat anrop. Ingen post skapas och inget påhittas.
        """
        if not data.get('retryable'):
            return False
        parameter = data.get('parameter') or ''
        valid_fields = data.get('valid_fields') or []
        error_text = data.get('error') or 'tool error'
        _logger.info(
            'actionable tool error in %s (parameter=%s, valid fields=%d): %s',
            tool_name, parameter or '-', len(valid_fields), error_text[:200])
        if session is None:
            return True
        # Logga försöket så att kedjan går att läsa ur sessionen (4.4/4.8).
        from odoo.addons.ai_agent_core.core.improve import (
            ToolAttempt, ToolSequenceRun)
        run = ToolSequenceRun()
        run.attempts.append(ToolAttempt(
            attempt=0, tool_name=tool_name, outcome='failed',
            error=error_text,
            fix_suggestions=[
                'Use one of the valid fields: %s' % ', '.join(
                    valid_fields[:20])
            ] if valid_fields else [],
        ))
        run.escalated = True
        run.escalation_reason = (
            'The call was rejected with an actionable error — the caller can '
            'correct it and retry (parameter: %s)' % (parameter or '-'))
        self._log_tool_attempts(session, run)
        try:
            if 'ai.coworker.error' in self.env:
                self.env['ai.coworker.error'].create({
                    'session_id': session.id,
                    'error_type': 'tool_error',
                    'tool_name': tool_name,
                    'message': 'actionable tool error: %s' % error_text[:1000],
                })
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        return True

    def _correction_target(self, contract, data):
        """Hitta den BEFINTLIGA post som korrigeringen ska åtgärda (4.7).

        Ett misslyckat write-verify har redan skapat sin post — att köra om
        skapandet ger en dubblett utan att felet försvinner. Korrigeringen
        ska därför skriva till den post som redan finns, och returnerar
        (record, missing_fields).

        missing_fields är de fält vars värde anroparen inte angav. De kan
        korrigeringen INTE fylla i (4.5) — den informationen finns bara hos
        anroparen. Att hitta på ett värde vore att verifiera meningslöshet
        med meningslöst innehåll.
        """
        model = contract.get('model') or ''
        if not model and contract.get('model_path'):
            from odoo.addons.ai_agent_core.core.verify import _resolve_path
            _found, model = _resolve_path(data, contract['model_path'])
            model = model or ''
        if not model or model not in self.env.registry:
            return False, []
        from odoo.addons.ai_agent_core.core.verify import _resolve_path
        id_path = contract.get('id_path') or 'id'
        found, rec_id = _resolve_path(data, id_path)
        if not found or not rec_id:
            return False, []
        rec = self.env[model].browse(int(rec_id))
        if not rec.exists():
            return False, []
        vals = dict((data or {}).get('values') or {})
        missing = [
            c.get('field') for c in (contract.get('checks') or [])
            if c.get('non_empty') and c.get('field')
            and not vals.get(c.get('field'))
        ]
        return rec, missing

    def _correct_failed_tool(self, tool_name, contract, data, verify_result,
                             session=None):
        """Försök korrigera ett misslyckat verktygsanrop (4.2–4.4, 4.7).

        Korrigeringen rättar sådant anroparen angett FEL. Den åtgärdar den
        post som redan skapats — aldrig genom att skapa en ny — och fyller
        aldrig i ett saknat fält med ett påhittat värde (4.5): kan felet
        inte åtgärdas utan anroparens omdöme eskaleras ärendet i stället,
        så anroparen kan fylla i värdet i nästa varv.
        """
        from odoo.addons.ai_agent_core.core.improve import (
            ToolSequenceCorrector)
        from odoo.addons.ai_agent_core.core.verify import verify_write_outcome
        corrector = ToolSequenceCorrector(
            max_attempts=self._TOOL_CORRECTION_MAX_ATTEMPTS)
        first_error = '; '.join(
            e.message for e in verify_result.all_errors)
        first_suggestions = list(verify_result.fix_suggestions or [])

        record, missing_fields = self._correction_target(contract, data)
        if missing_fields:
            # Anroparen angav inte fältet. Korrigeringen har ingen källa för
            # ett korrekt värde — att skriva ett påhittat vore att lura
            # verifieringen. Eskalera med ett åtgärdbart fel i stället (4.5).
            from odoo.addons.ai_agent_core.core.improve import (
                ToolAttempt, ToolSequenceRun)
            run = ToolSequenceRun()
            run.escalated = True
            run.escalation_reason = (
                'Missing value for %s — cannot be corrected without the caller '
                'judgement (no invented value is written)'
                % ', '.join(missing_fields))
            run.attempts.append(ToolAttempt(
                attempt=0, tool_name=tool_name, outcome='escalated',
                error=first_error,
                fix_suggestions=list(first_suggestions) + [
                    'Provide a value for %s' % ', '.join(missing_fields)]))
            _logger.info(
                'ToolSequenceCorrector: %s escalates — missing %s',
                tool_name, missing_fields)
            return run
        if not record:
            # Ingen befintlig post att åtgärda. Att skapa en ny vore en
            # dubblett (4.7) — eskalera i stället.
            from odoo.addons.ai_agent_core.core.improve import (
                ToolAttempt, ToolSequenceRun)
            run = ToolSequenceRun()
            run.escalated = True
            run.escalation_reason = (
                'No existing record to correct — refusing to create a '
                'duplicate (write-verify: %s)' % first_error[:200])
            run.attempts.append(ToolAttempt(
                attempt=0, tool_name=tool_name, outcome='escalated',
                error=first_error, fix_suggestions=list(first_suggestions)))
            _logger.warning(
                'ToolSequenceCorrector: %s escalates — no record to fix',
                tool_name)
            return run

        def _attempt_fn(attempt, fix_suggestions):
            # Åtgärda den BEFINTLIGA posten — skriv inte en ny (4.7).
            # Endast värden anroparen själv angav skrivs (4.5).
            vals = dict((data or {}).get('values') or {})
            writable = {
                f: v for f, v in vals.items()
                if f in record._fields and v not in (None, '', [])
                and not record._fields[f].readonly
                and not record._fields[f].compute
            }
            if not writable:
                return (False, None,
                        'no correctable value given', [])
            try:
                record.write(writable)
            except Exception as e:  # noqa: BLE001
                return (False, None, 'skrivning misslyckades: %s' % e, [])
            payload = {'ok': True, 'id': record.id, 'values': writable}
            return (True, payload, '', [])

        def _verify_fn(payload):
            return verify_write_outcome(contract, payload, env=self.env)

        return corrector.correct(
            tool_name, _attempt_fn, _verify_fn,
            first_error=first_error,
            first_suggestions=first_suggestions)

    def _specialist_agent_lookup(self, tool_name):
        """Resolve vilken ai.agent ett specialist-verktygsanrop tillhör.

        Supervisor-tooldelegation skapar verktyg `call_specialist_<safe>`
        (safe = transkriberat, sänkt agentname). Returnerar (agent, modell-name)
        så den resulterande session-tool-raden kan knytas till rätt agent+
        modell. (agent False om ej specialist- eller ej matchar.)
        """
        prefix = 'call_specialist_'
        if not tool_name or not str(tool_name).startswith(prefix):
            return False, ''
        suffix = str(tool_name)[len(prefix):].strip()
        if not suffix:
            return False, ''
        import unicodedata

        def _normalize(name):
            n = unicodedata.normalize('NFKD', (name or '').strip().lower())
            out = ''.join(c for c in n if not unicodedata.combining(c))
            return out.replace(' ', '_').replace('-', '_')

        for a in self.env['ai.agent'].sudo().search([('active', '=', True)]):
            if _normalize(a.name) == suffix:
                model = ''
                if a.model_id:
                    model = a.model_id.name or a.model_id.api_name or ''
                return a, model
        return False, ''

    def run(self, prompt, system_prompt=None, force_model=None,
            force_agent=None, session=None, history=None,
            interrupt_handler=None, channel=None, records=None,
            record=None, context_injection=None, commit_checkpoint=None):
        """Run quest synchronously and return AI response text.

        Designed for bridge integrations (html_editor, mail, webhook, etc.)
        where a simple prompt→response flow is needed.

        Args:
            prompt: The user prompt to send
            system_prompt: Optional override for system prompt
            force_model: Optional model override (buzz agentens egen modell, 7.5)
            force_agent: Optional ai.agent — kör med agentens EGNA
                         skills + tools (identity-bound ai.tool, 7.5)
            session: Optional existing ai.coworker.session to reuse
                     (webhook flow keeps its own event-tracked session);
                     a new session is created when omitted.
            history: Optional list[core.Message] — full konversationshistorik
                     att köra loopen med (openai_api-vägen, återupptagning).
                     När history ges och prompt är tom appendar loopen ingen
                     extra user-message.
            interrupt_handler: Optional HITL-handler (t.ex.
                     OpenAIInterruptHandler) — pausar loopen vid HITL
                     istället för auto-approve.
            channel: Optional discuss.channel — den INKOMMANDE kanalen.
                     Skickas vidare till _detect_record() (källa 4) så
                     record-detekteringen får något att läsa. Sätts av
                     chat(); är annars None och källan hoppas över.
            records: Optional recordset — en markering (list-vy).
            record: Optional record — en enskild record (form-vy).
            context_injection: Optional bool — styr om kontext-injektionen
                     (`_extra_context` → `_build_injection_prompt` →
                     `_okf_search`) byggs för den här körningen. None =
                     coworkerns fält `context_injection_enabled` (default).
                     False = hoppa över injektionen helt.

                     VARFÖR (mätt 2026-12-16): OKF-sammanfattningen
                     (`_okf_summarize_with_coworker`) anropar `run()` för
                     att sammanfatta ETT dokument. Varje `run()` byggde
                     hela injektionsprompten — och `_okf_search` med
                     hela systemprompten som query tog 6,5 s, 20 gånger
                     per LLM-anrop = 130 s av 138 s. Sammanfattningen
                     behöver inte kontext-injektionen.

        Returns:
            str: AI response text (plain text, no markdown rendering)
        """
        self.ensure_one()

        # ── Rekordkontext (ai-coworker-record-context) ──────────────────
        # Detektera vilken record/markering turen gäller och koppla den
        # till sessionen. Detta låg tidigare bara i ai_agent_context (som
        # är oinstallerad) — därför anropades _detect_record() ALDRIG i
        # drift och ingen record-kontext injicerades.
        #
        # OBS (D1b): vi sätter INTE `_ai_context_model`/`_ai_context_id`.
        # De nycklarna betyder "aktuell SESSION" och läses av HITL,
        # NATS-kontexten och sessionsminnena. Recorden bor i stället på
        # sessionen (ai_record_*).
        if session and not (session.ai_record_model):
            try:
                _marked = records if records is not None \
                    else self._detect_records({'channel': channel})
                if _marked:
                    session._set_records_context(
                        _marked,
                        max_records=self._ai_record_setting(
                            'ai_record_max_records'),
                        include_chatter=bool(self._ai_record_setting(
                            'ai_record_include_chatter')))
                else:
                    _rec = record or self._detect_record(
                        {'channel': channel, 'records': records})
                    if _rec:
                        session._set_record_context(_rec)
            except Exception as e:
                # Kontexten får aldrig fälla en körning.
                _logger.warning(
                    'run: record context failed for session %s: %s',
                    session.id, e)

        # AgentLoopPaused (openai_api-HITL): behövs i except-klausulen.
        from odoo.addons.ai_agent_core.core.interrupt import AgentLoopPaused

        # Nested-loop guard (2026-08-31): om run() anropas inifrån en redan
        # körande asyncio-loop (t.ex. en AI-session via /ai/stream eller en
        # odoo_call_method från ett verktyg) kan run_until_complete inte köras
        # i samma tråd ("Cannot run the event loop while another loop is
        # running"). Kör då hela körningen i en dedikerad tråd med EGEN
        # DB-cursor/env (samma mönster som _run_learn_in_env).
        import asyncio
        try:
            asyncio.get_running_loop()
            _nested_in_loop = True
        except RuntimeError:
            _nested_in_loop = False
        if _nested_in_loop:
            import threading
            _nested_result = {}

            def _run_nested_thread():
                try:
                    _nested_result['value'] = _run_coworker_nested(
                        self._cr.dbname, self.id, prompt,
                        system_prompt=system_prompt,
                        force_model=force_model, force_agent=force_agent,
                        session_id=session.id if session else None,
                        history=history,
                        interrupt_handler=interrupt_handler,
                        uid=self.env.uid,
                        context=dict(self.env.context),
                        context_injection=context_injection,
                        commit_checkpoint=commit_checkpoint)
                except Exception as _e:  # noqa: BLE001
                    _nested_result['error'] = _e

            _nested_thread = threading.Thread(
                target=_run_nested_thread, daemon=True)
            _nested_thread.start()
            _nested_thread.join()
            if 'error' in _nested_result:
                raise _nested_result['error']
            return _nested_result['value']

        # Resolve model — force_model (7.5) → kopplingens effektiva modell
        # (override → agentens model_id) → standard
        from odoo.addons.ai_agent_core.core.provider import get_default_model_name
        model = force_model or get_default_model_name()
        if not force_model:
            for qa in self.agent_ids:
                _eff = qa._effective_model()
                if _eff and _eff.name:
                    model = _eff._get_api_name()
                    break

        # FÖRKONTROLL (agent-model-resolution D2): kan en provider lösas upp?
        #
        # Tidigare skapades sessionen först och providern upptäcktes vara
        # None först vid `await provider.aclose()` i ett finally-block —
        # långt efter att körningen misslyckats. Resultatet var en TOM
        # session med status='error' och felmeddelandet
        # "'NoneType' object has no attribute 'aclose'", som pekade på fel
        # sak. En körning som inte kan genomföras ska inte lämna ett spår.
        # Budgetcheck (budget-hard-cap D4): hårt stopp innan LLM-körning.
        # Ligger FÖRE provider-upplösningen med flit: en medarbetare som nått
        # taket ska få "Budget slut" även om ingen provider är konfigurerad.
        # Låg den efter krävde ett budgetstopp en fungerande provider — och
        # en medarbetare utan modell fick ett provider-fel i stället för det
        # besked användaren behöver.
        self._unlock_budget_activities()
        if self.budget_exhausted and not self.monthly_budget_soft:
            self.check_cap()  # triggar notis en gång per månad
            _logger.info('run() skipped for %s: budget exhausted', self.name)
            return 'Budget exhausted: the AI coworker reached the monthly cap. ' \
                   'Raise the cap in settings or wait until next month.'
        if self.daily_budget_exhausted:
            self.check_daily_cap()  # notis en gång per dygn
            _logger.info('run() skipped for %s: daily budget exhausted (%.2fM/%.0fM)',
                         self.name, self.daily_budget_used_mtokens,
                         self.daily_cap_mtokens)
            return self.budget_block_message()[1]

        self._resolve_provider_or_raise()

        # Build system prompt
        if system_prompt is None:
            system_prompt = (
                f"Today is {fields.Date.today().isoformat()}. "
                "Your knowledge has a cutoff — use available tools for current info.\n\n"
                + (self.description or '')
            )
            if self.identity_id:
                system_prompt = self.identity_id.system_prompt or system_prompt

        # Agentens EGNA skills i systemprompten (7.5)
        if force_agent and force_agent.skill_ids:
            skill_ctx = '\n\n## Agent Skills\n' + '\n'.join(
                f'### {s.name}\n{s.recipe_text or s.description or ""}'
                for s in force_agent.skill_ids)
            system_prompt = (system_prompt or '') + skill_ctx
        # Ingen force_agent (generisk körning — mail, webhook, chat):
        # aggregera medarbetarens egna + teamets agenters + identitetens
        # skills, så kapaciteter lever som skills/instruktioner, INTE som
        # sub-agenter. Identitetens skills bär de inlärda reglerna.
        #
        # Aktivering sker på skillens trigger_keywords (data i ai.skill —
        # redigerbar i UI:t utan deploy). orchestration.* behålls alltid.
        # Ingen träff alls → behåll allt (oförändrat beteende).
        if not force_agent:
            skill_recs = (self.skill_ids
                          | self.agent_ids.agent_id.skill_ids
                          | self.identity_id.skill_ids)
            if skill_recs:
                import re as _re
                _low = (prompt or '')[:4000].lower()

                def _triggered(s):
                    # Helordsmatchning: "read" ska inte plocka upp
                    # "read/write"-larm via delsträng, och "pg" inte matcha
                    # inuti ett annat ord. Kortare/vanligare nyckelord i
                    # ai.skill.trigger_keywords ger fler träffar — det är data
                    # som kan trimmas i UI:t utan deploy.
                    for _k in _re.split(r'[,\n]', s.trigger_keywords or ''):
                        _k = _k.strip().lower()
                        if not _k:
                            continue
                        if _re.search(
                                r'(?<![a-z0-9])' + _re.escape(_k)
                                + r'(?![a-z0-9])', _low):
                            return True
                    return False

                _always = [s for s in skill_recs
                           if (s.name or '').startswith('orchestration')]
                _always_ids = {s.id for s in _always}
                _matched = [s for s in skill_recs
                            if s.id not in _always_ids and _triggered(s)]
                # 2026-12-21: ingen träff → bara orchestration (always), inte alla.
                # Samma fix som stream.py:5187 — fallbacken skickade hela
                # domänkatalogen (~72 600 tok) på varje prompt utan nyckelordsträff.
                _chosen = _always + _matched
                # Räkna användning — billig direkt-UPDATE så att write_date
                # inte churnar på varje körning (use_count är ren statistik).
                #
                # SAVEPOINT (2026-11-24): samma skill-id:n bumpas av varje
                # worker parallellt. Utan savepoint aborterade en förlorad
                # låskollision ("could not serialize access due to concurrent
                # update" / "lock timeout") HELA transaktionen — och då föll
                # varje efterföljande query med "current transaction is
                # aborted", inklusive sessionens persist och verktygssvaret.
                # 133 sådana fel i loggen 2026-11-24.
                #
                # Savepointen rullar tillbaka ENDAST detta inkrement. Ren
                # statistik får aldrig kosta ett helt AI-svar. Mönstret är
                # detsamma som token-ackumuleringen längre ned i filen.
                import psycopg2 as _psycopg2
                _ids = tuple(s.id for s in _chosen)
                if _ids:
                    for _attempt in range(3):
                        try:
                            with self.env.cr.savepoint():
                                self.env.cr.execute(
                                    'UPDATE ai_skill SET use_count = '
                                    'COALESCE(use_count, 0) + 1 '
                                    'WHERE id IN %s',
                                    (_ids,))
                            break
                        except (_psycopg2.errors.TransactionRollbackError,
                                _psycopg2.errors.LockNotAvailable,
                                _psycopg2.OperationalError):
                            if _attempt >= 2:
                                _logger.warning(
                                    'use_count increment failed after 3 '
                                    'attempts (skills %s) — statistic only, '
                                    'continuing', _ids)
                _logger.info('skill-select (run): %d/%d skills (%s)',
                             len(_chosen), len(skill_recs),
                             ','.join(s.name or '?' for s in _chosen)[:200])
                skill_ctx = '\n\n## Skills (follow these when needed)\n' + '\n'.join(
                    f'### {s.name}\n{s.recipe_text or s.description or ""}'
                    for s in _chosen)
                system_prompt = (system_prompt or '') + skill_ctx

        # Create session for tracking (reuse provided session when given)
        session = session or self.env['ai.coworker.session'].create({
            'coworker_id': self.id,
            'status': 'active',
            'init_type': 'web_ui',
            'user_id': self.env.user.id,
            'name': prompt[:80] if prompt else 'Quest run',
        })

        # Mjukt månadstak: varna men kör vidare. (Det hårda stoppet och
        # dagsbudgeten prövas före provider-upplösningen — se ovan.)
        if self.budget_exhausted:
            self.check_cap()
            _logger.info('run(): soft monthly cap for %s (%.2fM used) — '
                         'continuing', self.name, self.started_mtokens)

        try:
            import asyncio
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                from odoo.addons.ai_agent_core.core.provider import (
                ProviderFactory, get_default_provider,
                resolve_coworker_or_default)
                from odoo.addons.ai_agent_core.core.loop import AgentLoop, AgentConfig

                # Fallback-kedja (default-coworker-som-provider D3.1):
                # coworkerns egen agent → bolagets default-medarbetare →
                # parametern. Ersätter det modellösa
                # `provider_instance or get_default_provider()[0]`.
                provider, provider_model = resolve_coworker_or_default(self)
                # explicit-agent-tools: ENDAST settings-default + explicita
                # tool_ids — inga interna builtins registreras implicit.
                tools, tool_access_groups = self._session_tools(
                    session=session, force_agent=force_agent)

                # Förmågeserialisering (spec 3.3/3.4): flat/enum/namespace per
                # coworker. Medlemmarna är redan access-filtrerade (registret
                # innehåller bara tillåtna verktyg) — otillåtna medlemmar
                # saknas både som tool och som operation (spec 3.5).
                cap_prompt_suffix = ''
                if self.serialize_capabilities != 'flat':
                    from odoo.addons.ai_agent_core.core.tools import (
                        apply_capability_serialization, _sanitize_tool_name)
                    cap_recs = self.env['ai.tool.capability'].search([
                        ('active', '=', True)])
                    capabilities = []
                    for cap in cap_recs:
                        member_names = [
                            _sanitize_tool_name(t.name)
                            for t in cap.member_ids
                            if _sanitize_tool_name(t.name) in tools]
                        if member_names:
                            capabilities.append({
                                'name': cap.name,
                                'description': cap.description,
                                'member_names': member_names,
                            })
                    cap_prompt_suffix = apply_capability_serialization(
                        tools, capabilities, self.serialize_capabilities)
                    if cap_prompt_suffix:
                        system_prompt = (system_prompt or '') + cap_prompt_suffix

                # Lineage: gör sessionen känd för OKF-injektionen så att
                # concept_injected-edges loggas (ai_lineage_session_id).
                self = self.with_context(ai_lineage_session_id=session.id)

                loop_obj = self._build_loop(
                    provider=provider, tools=tools,
                    model=model, system_prompt=system_prompt,
                    session=session,
                    init_type=self._run_init_type(channel=channel),
                    discuss_channel=channel,
                    discuss_bot_user=self._run_discuss_bot_user(),
                    context_injection=context_injection,
                    commit_checkpoint=commit_checkpoint,
                )

                # PermissionEngine får användarens grupper (defense-in-depth):
                # anrop på andra vägar till gruppbundna verktyg nekas även om
                # registreringsfiltret missat något (tool-access-groups 1.4).
                if hasattr(loop_obj, 'permissions'):
                    loop_obj.permissions.user_group_ids = set(tool_access_groups)

                # Mail/webhook-flöden (tillitsfulla automatiska kontexter):
                # kör med AUTO-mode så odoo_create/odoo_write/odoo_call_method
                # inte fastnar i HITL-kön.
                #
                # B8 (ai-agent-core-fault-remediation): flaggan var en naken
                # context-nyckel — vem som helst som kunde sätta
                # `_ai_auto_approve=True` i context fick AUTO, dvs. full
                # behörighet utan människa. Nu krävs en HMAC-signatur som
                # binder flaggan till sessionen. Nyckeln är systemparametern
                # `ai_agent_core.api_secret` (samma som /pi/* använder).
                #
                # Cron behöver INTE flaggan — den går genom
                # select_interrupt_handler och får record-HITL. Mail/webhook
                # signerar via `_sign_auto_approve()`.
                if self._auto_approve_is_signed(session):
                    from odoo.addons.ai_agent_core.core.permission import (
                        PermissionEngine, PermissionMode)
                    # Stående regler gäller även här (unattended-standing-rules
                    # 1.2): mail/watch/heartbeat är obevakade precis som cron,
                    # och en AUTO-grind utan regler faller tillbaka på
                    # hitl_threshold — dvs. "fråga en människa som inte är
                    # där". Reglerna vidgar aldrig _session_tool_ids().
                    loop_obj.permissions = self._apply_standing_rules(
                        PermissionEngine(mode=PermissionMode.AUTO))
                    loop_obj.permissions.user_group_ids = set(tool_access_groups)
                elif self.env.context.get('_ai_auto_approve'):
                    _logger.warning(
                        'AUTO mode DENIED: _ai_auto_approve was set without a valid '
                        'signature (session=%s). Continuing with the normal '
                        'permission check.',
                        getattr(session, 'id', None))

                # HITL-handler (openai_api-vägen): pausar loopen vid
                # godkännanden/förtydliganden istället för auto-approve.
                if interrupt_handler is not None:
                    loop_obj.interrupt_handler = interrupt_handler

                # Delegerad tillit (coworker-delegation D4): ett uppdrag som
                # en kollega lagt bär beställarens tillitssteg. Uppdraget
                # utförs under min(beställare, utförare) — grinden kan bara
                # skärpas, aldrig vidgas.
                self._apply_delegated_trust(loop_obj, session)

                async def _run():
                    try:
                        return await loop_obj.run(
                            prompt, history=history or [])
                    finally:
                        # Stäng providerns httpx-klient innan event-loopen
                        # stängs (annars pending task → "Task was destroyed").
                        await provider.aclose()

                response = loop.run_until_complete(_run())
            finally:
                loop.close()

            result_text = response.text if hasattr(response, 'text') else str(response)

            # Save session line with token tracking
            input_t = getattr(response, 'input_tokens', 0)
            output_t = getattr(response, 'output_tokens', 0)
            model_real = getattr(response, 'model', '')
            sys_mult = 1.0
            ai_model = None
            if model_real:
                ai_model = self.env['ai.model']._resolve_from_real(
                    model_real, self)
                if ai_model:
                    sys_mult = ai_model.sys_multiplier

            # Kostnads-ögonblicksbild + utfall för raderna (4.1–4.4).
            _usage_reported = bool(input_t or output_t)
            _cached = int(getattr(response, 'cached_tokens', 0) or 0)
            _finish = (getattr(response, 'finish_reason', '') or '')
            _line_meta = self._line_cost_snapshot(
                model_rec=ai_model, usage_reported=_usage_reported,
                cached_tokens=_cached, finish_reason=_finish)
            # Per-varv (webui-show-work-again 4.1). Loopen sätter dem på
            # svaret; faller tillbaka på dess egen lista om svaret är äldre.
            _rinputs = (getattr(response, 'round_inputs', None)
                        or getattr(loop_obj, '_round_inputs', None) or [])
            _line_meta['rounds'] = int(
                getattr(response, 'rounds', 0) or len(_rinputs) or 0)
            _line_meta['round_inputs'] = ','.join(
                str(int(r or 0)) for r in _rinputs) or False

            # Reasoning + supervisor-/delegationsanalys (d): samla den
            # "gråa" tänketexten (reasoning_log) och rundornas narrering
            # (narration_log — supervisorns undersökning/val) från loopen.
            reasoning_text = ''.join(
                getattr(loop_obj, 'reasoning_log', []) or [])
            narration_text = '\n\n'.join(
                getattr(loop_obj, 'narration_log', []) or [])

            # Determinism (improve-ai-coworker-memory-and-tools 1.1/1.4):
            # appendra efter sessionens högsta sequence i stället för att
            # hårdkoda 1/2 — annars sorterar varje ny körning FÖRE tidigare
            # historik och historiken blir icke-deterministisk vid
            # återupptagning.
            _last_line = self.env['ai.coworker.session.line'].search(
                [('session_id', '=', session.id)],
                order='sequence desc, id desc', limit=1)
            _base_seq = (_last_line.sequence or 0) + 1
            # Normalisera tool_history till (namn, preview, tool_call_id) —
            # äldre poster har bara två värden (se tool_history_triples).
            from odoo.addons.ai_agent_core.core.loop import (
                tool_history_entries)
            from odoo.addons.ai_agent_core.controllers.stream import (
                _openai_tool_call)
            _th = tool_history_entries(
                getattr(loop_obj, 'tool_history', None))

            self.env['ai.coworker.session.line'].create({
                'session_id': session.id,
                'role': 'user',
                'content': prompt[:2000] if prompt else '',
                'sequence': _base_seq,
                # User-raden bokför requestens input-tokens (prompt-kostnad)
                # så varje meddelande visar sin kontextkostnad.
                'token_input': input_t,
                'token_output': 0,
                'sys_multiplier': sys_mult,
                # `rounds` hör till TUREN, inte prompten — bara assistant-
                # raden bär uppdelningen (webui-show-work-again 4.2).
                **{k: v for k, v in _line_meta.items()
                   if k not in ('rounds', 'round_inputs')},
            })
            self.env['ai.coworker.session.line'].create({
                'session_id': session.id,
                'role': 'assistant',
                'content': result_text,
                # Tidsmåtten (kanalprestanda D4): `run()` returnerar ett
                # FÄRDIGT svar — det finns inget första tecken att tidsätta.
                # 0 = "ej tillämpligt", inte "snabb". Att skriva totaltiden
                # här vore en lögn som gör att DM ser ut att ha perfekt TTFT
                # i varje aggregering. Total väggklocka läses ur
                # user-radens create_date → denna rads create_date.
                'first_token_seconds': 0.0,
                'longest_gap_seconds': 0.0,
                'stream_seconds': 0.0,
                # Assistant-raden bokför output; input ligger på user-raden
                # (token_sys per rad = (input|output) × multiplier, summan
                # över raderna = (input+output) × multiplier som förr).
                'token_input': 0,
                'token_output': output_t,
                'model_real': model_real,
                'reasoning': reasoning_text[:12000] or False,
                'sys_multiplier': sys_mult,
                'sequence': _base_seq + 1,
                # Granskningsbar kontext: vilka verktyg anropades och med
                # vilket resultat (preview). OpenAI-format (med id) så
                # tool-raderna kan paras och historiken replayas — annars 422
                # hos strikta providers.
                'tool_calls': json.dumps([
                    _openai_tool_call(n, p, c, a)
                    for n, p, c, a in _th],
                    ensure_ascii=False),
                **_line_meta,
            })
            # Persist tool executions recorded by the loop (observability
            # + lets tests assert expect_tools via session lines)
            # Systemtoken-kostnad per tool-anrop (budget-hard-cap D6):
            # token_input = tool.sys_token_cost, multiplier=1.0 → compute
            # ger token_sys = sys_token_cost direkt.
            for i, (t_name, t_preview, t_call_id, t_args) in enumerate(_th):
                tool_cost = 500  # default (ai.tool.sys_token_cost)
                tool_rec_id = False
                try:
                    tool_rec = self.env['ai.tool'].search(
                        [('name', '=', t_name)], limit=1)
                    if tool_rec:
                        tool_cost = tool_rec.sys_token_cost
                        tool_rec_id = tool_rec.id
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln
                # Specialist-delegation (supervisor): om verktyget är
                # call_specialist_<agent>, knyt raden till rätt ai.agent +
                # specialistens modell, så specialistsvaret kan spåras och
                # summeras per agent/modell.
                spec_agent, spec_model = self._specialist_agent_lookup(t_name)
                line_vals = {
                    'session_id': session.id,
                    'role': 'tool',
                    'tool_name': t_name,
                    'tool_id': tool_rec_id or False,
                    'tool_call_id': t_call_id or False,
                    'content': t_preview,
                    # Argumenten (webui-show-work-again 3.2): raden säger
                    # annars att verktyget kördes men inte vad det gjorde.
                    # Samma tak som `content` — en `odoo_write` med ett stort
                    # fältvärde får inte bli större än resultatet.
                    'tool_calls': (
                        json.dumps(dict(t_args or {}), ensure_ascii=False)[:2000]
                        or False),
                    'sequence': _base_seq + 2 + i,
                    'token_input': tool_cost,
                    'sys_multiplier': 1.0,
                }
                if spec_agent:
                    line_vals['agent_id'] = spec_agent.id
                    if spec_model:
                        line_vals['model_real'] = spec_model
                self.env['ai.coworker.session.line'].create(line_vals)

            # ── Verktygsselektion (priority 1): bokför besparingen i tråden ──
            # En system-rad per tur som visar hur många verktyg som skickades
            # och hur många tokens verktygsblocket kostade. Gör besparingen
            # granskningsbar i sessionen i stället för att bara ligga i loggen.
            try:
                sel_stats = getattr(loop_obj, 'tool_selection_stats', None)
                if sel_stats:
                    real = [s for s in sel_stats if not s.get('skipped')]
                    if real:
                        before = sum(s.get('tokens_before', 0) for s in real)
                        after = sum(s.get('tokens_after', 0) for s in real)
                        n_turns = len(real)
                        backends = sorted({s.get('backend', '?') for s in real})
                        saved = before - after
                        pct = round(100 * saved / before, 1) if before else 0
                        self.env['ai.coworker.session.line'].create({
                            'session_id': session.id,
                            'role': 'system',
                            'content': (
                                f'Verktygsselektion ({n_turns} tur(er), '
                                f'backend={", ".join(backends)}): '
                                f'verktygsblocket ~{before:,} → ~{after:,} '
                                f'tokens (−{pct}%, sparat ~{saved:,}).'),
                            # B9: `_base_seq + 2 + len(tool_history)` antog
                            # att verktygsraderna alltid ligger direkt efter
                            # assistant-raden — men tool_history kan innehålla
                            # poster som inte skrevs (okända verktyg), och då
                            # kolliderar statistikraden med en verktygsrad.
                            'sequence': self._next_session_sequence(session),
                            'token_input': 0,
                            'token_output': 0,
                            'sys_multiplier': 0.0,
                        })
            except Exception as e:
                _logger.info('Could not record selection statistics: %s', e)

            # ── Fel-loggning (ai.coworker.error) ──
            # Skanna verktygshistoriken + resultatet för fel så de kan
            # triageras och lösas vart efter (inte bara narreras bort).
            #
            # A9: tool_history bär sedan 2026-10-08 TRE värden
            # (name, preview, tool_call_id). Direkt tvåvärdes-uppackning gav
            # ValueError vid varje körning med minst ett verktygsanrop — och
            # felet svaldes av except:pass nedan, så den här instrumenteringen
            # var tyst död. Läs alltid via tool_history_triples().
            try:
                if 'ai.coworker.error' in self.env:
                    from odoo.addons.ai_agent_core.core.loop import (
                        tool_history_triples, is_tool_error)
                    err_model = self.env['ai.coworker.error']
                    for t_name, t_preview, _t_call_id in tool_history_triples(
                            getattr(loop_obj, 'tool_history', None)):
                        if is_tool_error(t_preview):
                            etype = ('search_error'
                                     if t_name == 'odoo_web_search'
                                     else 'tool_error')
                            err_model.create({
                                'session_id': session.id,
                                'error_type': etype,
                                'tool_name': t_name,
                                'message': str(t_preview)[:1000],
                            })
                    # Provider/max_rounds-fel ur resultatet
                    res_low = (result_text or '').strip().lower()
                    if res_low.startswith(('error: llm call failed',
                                           '(max rounds',
                                           '(no response',
                                           '(inget svar')):
                        etype = ('max_rounds'
                                 if res_low.startswith('(max rounds')
                                 else 'provider_error')
                        err_model.create({
                            'session_id': session.id,
                            'error_type': etype,
                            'message': str(result_text)[:1000],
                        })
            except Exception as _err_log_err:
                # Får inte fälla turen — men får inte heller vara tyst.
                # A9 var osynlig just för att detta var `pass`.
                _logger.warning(
                    'Fel-loggning (ai.coworker.error) misslyckades: %s',
                    _err_log_err)

            # ── Write-verify (3.2): verifiera skrivande verktygsutfall ──
            # mot verktygets deklarativa avtal. Utan avtal → ingen åtgärd.
            try:
                self._run_write_verify(
                    getattr(loop_obj, 'tool_results', []), session=session)
            except Exception as _wv_err:
                _logger.warning('write-verify failed: %s', _wv_err)

            # ── Per-agent usage (Väg A): spara varje agents meddelande/tokens
            # som egen session-line så tokens kan summeras per modell/agent.
            # Konferens/supervisor bär agent_usage på ChatResponse; här bokförs
            # en rad per agent (informativ — läggs INTE till session-totalen
            # igen eftersom dessa tokens redan ingick i den aggregerade totalen).
            try:
                usage = getattr(response, 'agent_usage', None) or []
                if usage and self.env.get('ai.agent'):
                    # B10: radantalet är inte sekvensen. Räknaren stegas
                    # per rad här — annars får alla agent_usage-rader
                    # samma sekvens (och kolliderar med statistikraden).
                    seq = self._next_session_sequence(session)
                    for u in usage:
                        agent = self.env['ai.agent'].search(
                            [('name', '=', u.get('agent', ''))], limit=1)
                        if not agent:
                            continue
                        _in = int(u.get('input_tokens', 0) or 0)
                        _out = int(u.get('output_tokens', 0) or 0)
                        _model = (u.get('model') or '')
                        self.env['ai.coworker.session.line'].create({
                            'session_id': session.id,
                            'agent_id': agent.id,
                            'role': 'assistant',
                            'content': (f"[{agent.name}] tokens {_in} in / "
                                        f"{_out} out ({_model})"),
                            'sequence': seq,
                            'token_input': _in,
                            'token_output': _out,
                            'model_real': _model,
                            # session-line-dimensions 3.3: skill_id →
                            # skill_ids (M2M). Den här raden är en
                            # per-agent-tokenrad, inte en tur som injicerade
                            # skills — agentens EGNA skills är det närmaste
                            # sanna värdet, och det är flera möjliga.
                            'skill_ids': [(6, 0, agent.skill_ids.ids)],
                            # Spårbarhet, inte budget (utfall-och-tokenmatning
                            # 5.4): tokens ingår redan i den aggregerade
                            # session-totalen — raden får aldrig räknas igen.
                            'informative': True,
                        })
                        seq += 1
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln

            # Supervisor && delegations-analys (b): narreringen (den text som
            # visade vilka skills/agenter supervisorn undersökte/valde innan
            # delegation) sparas som EGET assistant-"meddelande".
            if narration_text:
                try:
                    self.env['ai.coworker.session.line'].create({
                        'session_id': session.id,
                        'role': 'assistant',
                        'agent_id': False,
                        'content': (
                            '[Supervisor investigation/selection]\n'
                            + narration_text[:8000]),
                        'reasoning': reasoning_text[:12000] or False,
                        # B9: hårdkodat 5 kolliderade med _base_seq+2+i så
                        # snart turen hade ≥3 verktygsrader. Härledd sekvens.
                        'sequence': self._next_session_sequence(session),
                    })
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln

            # Update session and quest totals
            #
            # KONKURRENSSKYDD (2026-11-21, T/51421): flera samtidiga körningar
            # mot SAMMA coworker skriver samma ai_coworker-rad (tokenräknarna)
            # och samma ai_coworker_session-rad. Odoo kör SERIALIZABLE, så den
            # ena transaktionen vinner och den andra kastas ut med "could not
            # serialize access due to concurrent update".
            #
            # Mätt i drift: 405 serialiseringsfel på UPDATE ai_coworker och 119
            # på UPDATE ai_coworker_session under en dag. Felet aborterade hela
            # transaktionen — kunden fick 500 och AI-svaret gick förlorat, trots
            # att LLM-anropet redan var betalt.
            #
            # Mönstret (savepoint + retry) är samma som
            # _ensure_orchestration_skill() ovan och
            # stream._persist_session_with_retry(). Savepointen gör att bara
            # DEN HÄR skrivningen rullas tillbaka vid kollision — resten av
            # körningens arbete består.
            import psycopg2
            for _attempt in range(3):
                try:
                    # `flush=False`: `_FlushingSavepoint.__init__` kör
                    # `cr.flush()` INNAN savepointen skapas — och där sker
                    # serialiseringsfelet (`could not serialize access due
                    # to concurrent update` på `ai_coworker`). Utan
                    # savepoint är transaktionen DÖD och hela varvet kastas
                    # (mätt 2026-12-17). Den vanliga `Savepoint` flushar
                    # inte i `__init__`.
                    with self.env.cr.savepoint(flush=False):
                        session.write({
                            'token_input': session.token_input + input_t,
                            'token_output': session.token_output + output_t,
                            'status': 'done',
                        })
                        self.total_input_tokens += input_t
                        self.total_output_tokens += output_t
                        self.total_sys_tokens += int(
                            (input_t + output_t) * sys_mult)
                        # FLUSHA INUTI SAVEPOINTEN. Annars ligger
                        # ORM-skrivningen kvar som pending och flushas av
                        # cron_tick:s `cr.flush()` vid slutet — UTANFÖR
                        # savepointen. Där krockar den med en annan worker
                        # (samma `ai_coworker`-rad) och kastar
                        # serialiseringsfel → transaktionen är DÖD → hela
                        # varvet rullas tillbaka (mätt 2026-12-17:
                        # `remaining` stod still på 157 i timmar).
                        self.env.cr.flush()
                    break
                except psycopg2.errors.TransactionRollbackError:
                    if _attempt >= 2:
                        # Sista försöket föll: svaret finns redan hos klienten
                        # och LLM-anropet är betalt — logga och fortsätt i
                        # stället för att kasta bort hela turen.
                        _logger.warning(
                            'Tokenräkning för %s kunde inte skrivas efter 3 '
                            'försök (serialisering) — svaret levereras ändå',
                            self.name)
                        break
                    # `cr.rollback()` rullar tillbaka HELA transaktionen —
                    # inte bara savepointen. I en OKF-cron-post som äger
                    # varvet kastar det hela varvet (mätt 2026-12-17:
                    # `remaining` stod still på 157 i timmar). Savepointen
                    # är redan stängd av `with cr.savepoint()` ovan (den
                    # rullade tillbaka sig själv) — vi behöver ingen
                    # hel-transaktions-rollback här.

            _logger.info('Quest run completed: %s (%d in / %d out tokens)',
                        self.name, input_t, output_t)

            return result_text

        except AgentLoopPaused:
            # openai_api-vägen: loopen pausad för HITL — propagera till
            # controllern som returnerar tool_calls i OpenAI-svar. Sessionen
            # lämnas aktiv så nästa request kan återuppta.
            raise

        except Exception as e:
            _logger.error('Quest run failed: %s', e, exc_info=True)
            session.write({'status': 'error',
                           'error_detail': str(e)[:4000]})
            return f'Error: {str(e)}'

    def run_with_history(self, prompt, system_prompt=None, history=None,
                         interrupt_handler=None, session=None,
                         force_model=None, force_agent=None):
        """Kör loopen med full historik + HITL-handler (openai_api-vägen).

        Tunn delegator till run() med history + interrupt_handler —
        samma setup (model, system_prompt, skills, session, budget,
        verktyg, permission-engine, session-line-persistens).

        Args:
            prompt: Användarprompten (tom vid ren återupptagning —
                    historiken innehåller redan user-meddelandet)
            system_prompt: Optional override för systemprompt
            history: list[core.Message] — full konversationshistorik
                     (inkl. assistant-tool_calls + tool-resultat som par)
            interrupt_handler: HITL-handler (OpenAIInterruptHandler) som
                     pausar loopen via AgentLoopPaused vid godkännanden
            session: Optional befintlig ai.coworker.session
            force_model: Optional model override
            force_agent: Optional ai.agent

        Returns:
            ChatResponse (ej sträng) — så att openai-controllern kan
            fånga AgentLoopPaused och returnera tool_calls.
        """
        self.ensure_one()
        from odoo.addons.ai_agent_core.core.interrupt import AgentLoopPaused
        try:
            return self.run(
                prompt, system_prompt=system_prompt,
                force_model=force_model, force_agent=force_agent,
                session=session, history=history,
                interrupt_handler=interrupt_handler,
            )
        except AgentLoopPaused:
            # Låt pausen propagera till openai-controllern — den fångar
            # och returnerar tool_calls i OpenAI-svar.
            raise

    def powerbox(self, prompt, res_model=None, res_id=None, record=None):
        """Run quest as a powerbox — triggered from anywhere in Odoo.

        Args:
            prompt: The prompt to send to the AI
            res_model: Model name of the triggering record
            res_id: ID of the triggering record
            record: Optional record object (alternative to res_model+res_id)

        Returns:
            AI response text (markdown)

        Usage from server actions:
            result = quest.powerbox(
                prompt="Summarize this record",
                res_model=record._name,
                res_id=record.id
            )
        """
        self.ensure_one()
        if 'powerbox' not in self.init_type_ids.filtered('enabled').mapped('init_type'):
            _logger.warning('powerbox called on non-powerbox quest %s', self.name)

        # Init-type-scoping (odoo-model-tools change 2.2): powerbox begränsas
        # till model_ids-bundna modeller + aktuell rekordkontext.
        scoped = self._visible_models('powerbox')
        ctx = dict(self.env.context)
        if res_model:
            scoped = set(scoped or ()) | {res_model}
        if scoped:
            ctx['_ai_scoped_models'] = scoped
        self = self.with_context(**ctx)

        # Resolve record
        if record is None and res_model and res_id:
            record = self.env[res_model].browse(int(res_id)).exists()

        # Rekordkontexten sätts på SESSIONEN (ai_record_*), inte som en
        # egen sträng i prompten. Det är den enda vägen till LLM:en —
        # `_build_context_parts()` läser `_inject_session_record()`.
        # Tidigare byggdes här en parallell kontext i full_prompt, medan
        # sessionen lämnades utan `ai_record_*`: felsökningsvyn visade en
        # record-koppling som modellen aldrig såg, och två implementationer
        # av samma sak kunde driva isär (complete-powerbox-transcript 5.2/5.4).
        session = self.env['ai.coworker.session'].create({
            'coworker_id': self.id,
            'status': 'active',
            'init_type': 'powerbox',
            'user_id': self.env.user.id,
        })
        if record:
            try:
                # Singular: powerbox gäller ETT rekord. `_set_records_context`
                # sätter `ai_record_id = False` och `ai_record_ids = [id]`
                # (markering), vilket är fel form här — kärnans
                # `_inject_session_record` läser `ai_record_id`.
                session._set_record_context(record)
            except Exception:
                # best-effort: en record som inte kan serialiseras får inte
                # fälla körningen — prompten fungerar utan kontexten.
                _logger.warning(
                    'powerbox: could not set record context on session %s',
                    session.id, exc_info=True)

        full_prompt = prompt

        # Budgetcheck (budget-hard-cap D4): powerbox returnerar budget slut
        self._unlock_budget_activities()
        if self.budget_exhausted and not self.monthly_budget_soft:
            self.check_cap()
            _logger.info('powerbox skipped for %s: budget exhausted', self.name)
            return 'Budget exhausted: the AI coworker reached the monthly cap. ' \
                   'Raise the cap in settings or wait until next month.'
        if self.budget_exhausted:
            self.check_cap()  # mjukt tak: varna, kör vidare
            _logger.info('powerbox: soft monthly cap for %s — continuing',
                         self.name)
        if self.daily_budget_exhausted:
            self.check_daily_cap()
            _logger.info('powerbox skipped for %s: daily budget exhausted', self.name)
            return self.budget_block_message()[1]

        # Get model from first agent
        from odoo.addons.ai_agent_core.core.provider import get_default_model_name
        model = get_default_model_name()  # default
        system_prompt = self.description or ''
        if self.identity_id:
            system_prompt = self.identity_id.system_prompt or system_prompt

        try:
            import asyncio
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                from odoo.addons.ai_agent_core.core.provider import (
                ProviderFactory, get_default_provider,
                resolve_coworker_or_default)
                from odoo.addons.ai_agent_core.core.loop import AgentLoop, AgentConfig

                # Fallback-kedja (default-coworker-som-provider D3.1):
                # coworkerns egen agent → bolagets default-medarbetare →
                # parametern. Ersätter det modellösa
                # `provider_instance or get_default_provider()[0]`.
                provider, provider_model = resolve_coworker_or_default(self)
                # explicit-agent-tools: ENDAST settings-default + explicita
                # tool_ids — inga interna builtins registreras implicit.
                tools, _tool_access_groups = self._session_tools(session=session)

                loop_obj = self._build_loop(
                    provider=provider, tools=tools,
                    model=model, system_prompt=system_prompt,
                    # None → härleds ur max_iterations (parity 5.2)
                    max_rounds=None,
                    session=session,
                    init_type='powerbox',
                )

                # Nekade hårda stopp ska SYNAS (unattended-standing-rules
                # 3.2). Utan callback försvann nekandet tyst: användaren
                # fick ett svar som såg färdigt ut, utan spår av att ett
                # verktyg stoppats. Skriv raden på sessionen i stället.
                def _record_powerbox_denial(tool_name, args, reason,
                                            _session=session):
                    try:
                        self.env['ai.coworker.session.line'].sudo().create({
                            'session_id': _session.id,
                            'role': 'system',
                            'content': (
                                'Nekat verktygsanrop: %s (%s)'
                                % (tool_name, reason)),
                            'sequence': self.env[
                                'ai.coworker.session']._next_session_sequence(
                                    _session),
                        })
                    except Exception:
                        _logger.warning(
                            'Powerbox: could not save the denial for %s',
                            tool_name, exc_info=True)

                loop_obj.denial_callback = _record_powerbox_denial

                async def _run():
                    try:
                        return await loop_obj.run(full_prompt)
                    finally:
                        await provider.aclose()

                response = loop.run_until_complete(_run())
            finally:
                loop.close()

            # Save session line with token tracking
            if hasattr(response, 'text'):
                input_t = getattr(response, 'input_tokens', 0)
                output_t = getattr(response, 'output_tokens', 0)
                model_real = getattr(response, 'model', '')
                sys_mult = 1.0
                if model_real:
                    ai_model = self.env['ai.model']._resolve_from_real(
                        model_real, self)
                    if ai_model:
                        sys_mult = ai_model.sys_multiplier

                # Sekvensen måste sättas explicit: fältets default är 10,
                # och `UNIQUE(session_id, sequence)` (B2) gör att den andra
                # raden kolliderar med den första. `_next_session_sequence`
                # läser max befintlig sekvens — samma strategi som de övriga
                # skrivvägarna använder.
                _pb_seq = self._next_session_sequence(session)
                self.env['ai.coworker.session.line'].create({
                    'session_id': session.id,
                    'sequence': _pb_seq,
                    'role': 'user',
                    'content': full_prompt[:2000],
                    'token_input': input_t,
                    'token_output': 0,
                    'sys_multiplier': sys_mult,
                })
                self.env['ai.coworker.session.line'].create({
                    'session_id': session.id,
                    'sequence': _pb_seq + 1,
                    'role': 'assistant',
                    'content': response.text,
                    'token_input': 0,
                    'token_output': output_t,
                    'model_real': model_real,
                    'sys_multiplier': sys_mult,
                })

                # Update session and quest totals
                #
                # KONKURRENSSKYDD (2026-11-21, T/51421): samma fälla som i
                # run() ovan — se kommentaren där. Powerbox-vägen skriver samma
                # ai_coworker-rad och kolliderar på samma sätt.
                import psycopg2
                for _attempt in range(3):
                    try:
                        # `flush=False`: se kommentaren vid tokenräkningen
                        # ovan — `_FlushingSavepoint.__init__` flushar
                        # innan savepointen finns.
                        with self.env.cr.savepoint(flush=False):
                            session.token_input += input_t
                            session.token_output += output_t
                            # Utfallet härleds ur körningen (utfall-och-tokenmatning 2.4):
                            # en avbruten powerbox-körning bär finish_reason='cancelled',
                            # inte ett tyst 'done' — men status är fortfarande 'done'
                            # (avslutad, inte kraschad). Bara error/timeout blir 'error'.
                            _pb_finish = (getattr(response, 'finish_reason', '') or 'stop')
                            if _pb_finish in ('error', 'timeout'):
                                session.status = 'error'
                            else:
                                session.status = 'done'
                            if _pb_finish in dict(
                                    session._fields['finish_reason'].selection):
                                session.finish_reason = _pb_finish
                            else:
                                session.finish_reason = 'stop'

                            self.total_input_tokens += input_t
                            self.total_output_tokens += output_t
                            self.total_sys_tokens += int(
                                (input_t + output_t) * sys_mult)
                            # Flusha inuti savepointen — se kommentaren
                            # vid tokenräkningen ovan.
                            self.env.cr.flush()
                        break
                    except psycopg2.errors.TransactionRollbackError:
                        if _attempt >= 2:
                            _logger.warning(
                                'Tokenräkning (powerbox) för %s kunde inte '
                                'skrivas efter 3 försök (serialisering) — '
                                'svaret levereras ändå', self.name)
                            break
                        # `cr.rollback()` rullar tillbaka HELA transaktionen
                        # — inte bara savepointen. I en OKF-cron-post som
                        # äger varvet kastar det hela varvet (mätt
                        # 2026-12-17). Savepointen är redan stängd av
                        # `with cr.savepoint()` ovan.

                import re
                import markdown
                answer = response.text
                answer = re.sub(
                    r'<think>.*?</think>', '', answer, flags=re.DOTALL)
                # 'extra' ger tabell-stöd (konsistent med chat()-vägen)
                return markdown.markdown(
                    answer, extensions=['extra']) if markdown else answer

            # Fallback: return raw text
            return str(response) if response else ''

        except Exception as e:
            session.status = 'error'
            # Fritext hör i error_detail, inte i finish_reason (D3): annars
            # förstörs räknebarheten i utfallsstatistiken.
            session.finish_reason = 'error'
            session.error_detail = str(e)[:4000]
            _logger.error('Powerbox error for quest %s: %s', self.name, e)
            raise UserError(_('Powerbox error: %s') % str(e))


    def _ensure_own_identity(self):
        """Säkerställ att varje medarbetare ÄGER sin identitet (egen kopia).

        onchange-vägen (_onchange_identity_id) körs bara när en människa
        väljer i formuläret — inte vid create/write via ORM, import eller API.
        Denna metod är garantin, och täcker två fall:

          1. Den valda identiteten är en MALL (is_template=True)
          2. Den valda identiteten används redan av en ANNAN medarbetare
             — då skulle inlärda regler läcka mellan dem

        Skyddas av en kontext-flagga så att ompekningen till kopian inte
        triggar en ny kopia (annars oändlig rekursion).
        """
        if self.env.context.get('__ai_identity_copy_guard'):
            return
        for rec in self:
            ident = rec.identity_id
            if not ident:
                continue
            shared = self.env['ai.coworker'].search_count([
                ('identity_id', '=', ident.id), ('id', '!=', rec.id)])
            if not (ident.is_template or shared):
                continue
            try:
                copy = ident.copy_for_coworker(rec)
                rec.with_context(
                    __ai_identity_copy_guard=True).write(
                        {'identity_id': copy.id})
                rec._seed_memory_settings()
            except Exception:
                _logger.warning(
                    'Could not create a custom identity copy for %s',
                    rec.name, exc_info=True)

    # ── Identity links (coworker-access-identity-sync) ──
    #
    # A coworker has three identity links that must point at the same
    # identity: employee_id (hr.employee) -> chat_user_id (res.users) ->
    # partner_id (res.partner). The chain is employee.user_id -> user ->
    # user.partner_id. The sync is BIDIRECTIONAL: both employee_id and
    # chat_user_id act as sources.
    #
    # `source` decides the conflict when both are set and point at
    # different employees: the field the user just changed wins.

    #: Alla identitetsfält — dokumentation och samhörighet.
    _IDENTITY_LINK_FIELDS = ('employee_id', 'chat_user_id', 'partner_id')

    #: De fält som STYR synken. `partner_id` ingår med flit inte:
    # det är ett HÄRLET fält, inte en källa. Skrevs det in i
    # villkoret blev fallbacken `source = 'chat_user_id'`,
    # `_current('chat_user_id')` föll tillbaka på det befintliga
    # värdet och synken skrev tillbaka användarens partner — över
    # det användaren just bad om. Mätt 2026-10-27:
    #
    #     c.write({'partner_id': annan.id})   # ignorerades
    #     c.partner_id                        # oförändrad
    _IDENTITY_SYNC_SOURCES = ('employee_id', 'chat_user_id')

    def _identity_sync_values(self, vals, source):
        """Compute the completed identity values (writes nothing).

        Returns a dict of the fields to write - only fields whose value
        actually changes (idempotency). This helper is the single
        implementation point: both onchange and create/write call it.

        When called on an empty recordset (the create path) there are no
        existing values, so every current value is False.

        :param vals: incoming values (may contain employee_id,
            chat_user_id, partner_id)
        :param source: 'employee_id' or 'chat_user_id' - the field the
            user just changed (authoritative on conflict)
        """
        out = {}
        has_record = bool(self)

        def _current(field):
            """Value the field holds once vals is applied."""
            if field in vals:
                return vals[field] or False
            if not has_record:
                return False
            return self[field].id or False

        def _set(field, value):
            """Set only when the value actually changes."""
            value = value or False
            if _current(field) != value:
                out[field] = value

        employee = self.env['hr.employee'].sudo()
        users = self.env['res.users'].sudo()

        if source == 'employee_id':
            emp_id = _current('employee_id')
            if not emp_id:
                return out
            emp = employee.browse(emp_id)
            if not emp.exists() or not emp.user_id:
                # No user -> touch neither chat_user_id nor partner_id.
                # Never write False over a set chat_user_id
                # (ondelete='restrict').
                return out
            _set('chat_user_id', emp.user_id.id)
            _set('partner_id', emp.user_id.partner_id.id or False)

        elif source == 'chat_user_id':
            user_id = _current('chat_user_id')
            if not user_id:
                return out
            user = users.browse(user_id)
            if not user.exists():
                return out
            _set('partner_id', user.partner_id.id or False)
            # Reverse lookup: which employee points at this user?
            emp = employee.search([('user_id', '=', user.id)], limit=1)
            if emp:
                _set('employee_id', emp.id)

        return out

    def _sync_identity_links(self, vals, source):
        """Synchronise the identity links in vals (writes nothing).

        Returns a new vals dict with the completed values. Logs a conflict
        when the incoming source contradicts the existing counterpart
        (the source wins, the counterpart is updated).
        """
        # The conflict check runs BEFORE the sync: compare the incoming
        # source against the EXISTING counterpart. Otherwise the sync has
        # already reconciled them and the conflict is never visible.
        if self and source in vals:
            incoming = vals[source] or False
            if source == 'employee_id' and incoming and self.chat_user_id:
                emp = self.env['hr.employee'].sudo().browse(incoming)
                if (emp.exists() and emp.user_id
                        and emp.user_id.id != self.chat_user_id.id):
                    _logger.warning(
                        'Identity conflict on ai.coworker %s: employee_id=%s '
                        'points at user %s but chat_user_id=%s - %s wins',
                        self.id, incoming, emp.user_id.id,
                        self.chat_user_id.id, source)
            elif source == 'chat_user_id' and incoming and self.employee_id:
                if (self.employee_id.user_id
                        and self.employee_id.user_id.id != incoming):
                    _logger.warning(
                        'Identity conflict on ai.coworker %s: chat_user_id=%s '
                        'points at a different user than employee_id=%s '
                        '(user %s) - %s wins', self.id, incoming,
                        self.employee_id.id, self.employee_id.user_id.id,
                        source)

        extra = self._identity_sync_values(vals, source)
        if not extra:
            return vals

        merged = dict(vals)
        merged.update(extra)
        return merged

    def write(self, vals):
        # Identity sync (coworker-access-identity-sync): runs BEFORE
        # super() so the create/write path yields the same state as the
        # form. The guard flag (skip_identity_sync) stops our own write
        # from starting another round.
        if (not self.env.context.get('skip_identity_sync')
                and any(k in vals for k in self._IDENTITY_SYNC_SOURCES)):
            source = 'employee_id' if 'employee_id' in vals else 'chat_user_id'
            merged = dict(vals)
            for rec in self:
                merged = rec._sync_identity_links(merged, source)
            # Write the synced value ONCE, guarded against recursion.
            return super(AICoworker, self.with_context(
                skip_identity_sync=True)).write(merged)
        res = super(AICoworker, self).write(vals)
        # Profilbyte → seeda om sökfälten (fas 13.3).
        # OBS: detta måste ligga i DENNA write() — AICoworker har bara en
        # (en tidigare dubblett längre upp i filen skuggades tyst av denna,
        # så en krok där kördes aldrig).
        if 'memory_profile' in vals:
            for rec in self:
                try:
                    rec._apply_search_profile(force=True)
                except Exception as e:
                    _logger.warning(
                        'Could not seed search profile %s on %s: %s',
                        vals.get('memory_profile'), rec.id, e)
        if any(k in vals for k in ('orchestration_mode', 'channel_id')):
            self._sync_buzz_agents_to_channel()
        # Synka init_type_ids från stored init_*-booleans. Stored-fält (ej
        # computed+inverse) är den pålitliga Odoo-vägen — computed+inverse
        # rekomputerar icke-ändrade fält till False och deaktiverar dem
        # ('chat försvinner när jag väljer openai api').
        if any(k in vals for k, _it in self._INIT_BOOLEAN_MAP):
            for rec in self:
                rec._sync_init_types_from_booleans()
        # Varje medarbetare ska äga sin identitet (egen kopia) — annars
        # läcker inlärda regler mellan coworkers som delar identitet.
        if 'identity_id' in vals:
            self._ensure_own_identity()
        return res

    def _sync_init_types_from_booleans(self):
        """Skapa/aktivera/deaktivera init_type-rader från stored init_*-booleans."""
        for field_name, itype in self._INIT_BOOLEAN_MAP:
            wanted = bool(self[field_name])
            rows = self.env['ai.coworker.init_type'].search([
                ('coworker_id', '=', self.id),
                ('init_type', '=', itype),
            ])
            # Konsolidera duplikater (känd bugg 2026-09-02) — behåll en rad.
            if len(rows) > 1:
                active = [r for r in rows if r.enabled]
                keep = active[0] if active else rows[0]
                for r in rows:
                    if r.id != keep.id:
                        r.unlink()
                rows = keep
            if wanted:
                if rows:
                    if not rows.enabled:
                        rows.enabled = True
                else:
                    self.env['ai.coworker.init_type'].create({
                        'coworker_id': self.id,
                        'init_type': itype,
                        'enabled': True,
                    })
            elif rows and rows.enabled:
                rows.enabled = False

    def _sync_buzz_agents_to_channel(self):
        """Sync agent partners to channel when buzz mode or channel changes."""
        for quest in self:
            if quest._get_effective_orchestration_mode() != 'buzz' or not quest.channel_id:
                continue
            quest.channel_id.ai_coworker_id = quest.id
            for rel in quest.agent_ids:
                rel.agent_id._ensure_partner()
            agent_ids = quest.agent_ids.mapped('agent_id').ids
            quest.channel_id.ai_agent_ids = [(6, 0, agent_ids)]
            quest.channel_id._sync_ai_agent_members()

    @api.onchange('employee_id')
    def _onchange_employee_id_identity(self):
        """Sync identity links when an employee is selected.

        NEVER writes via self.write - sets the form values only, so the
        user can undo before saving (design D4).
        """
        for rec in self:
            extra = rec._identity_sync_values(
                {'employee_id': rec.employee_id.id}, 'employee_id')
            if 'chat_user_id' in extra:
                rec.chat_user_id = extra['chat_user_id']
            if 'partner_id' in extra:
                rec.partner_id = extra['partner_id']

    @api.onchange('chat_user_id')
    def _onchange_chat_user_id_identity(self):
        """Sync identity links when a user is selected.

        NEVER writes via self.write - sets the form values only.
        """
        for rec in self:
            extra = rec._identity_sync_values(
                {'chat_user_id': rec.chat_user_id.id}, 'chat_user_id')
            if 'partner_id' in extra:
                rec.partner_id = extra['partner_id']
            if 'employee_id' in extra:
                rec.employee_id = extra['employee_id']

    # ── Org integration fields (ai-org-onboarding) ──

    employee_id = fields.Many2one(
        'hr.employee', string='HR Employee',
        help='The matching hr.employee for this AI Coworker. Makes the AI '
             'visible in the staff view and lets it be a manager.')

    heartbeat_enabled = fields.Boolean(
        'Heartbeat Active', default=True,
        help='When True the coworker wakes regularly to check the budget, '
             'tasks, goals and nudge needs.')

    # Heartbeat-status (schemalagt-arbete 6.1): ett löfte som kan infrias.
    # `heartbeat_enabled=True` utan registrerad väckare är en felsituation som
    # ska SYNAS, inte tigas ihjäl. Orsaken går att utläsa i heartbeat_status.
    heartbeat_operational = fields.Boolean(
        'Heartbeat Operational',
        compute='_compute_heartbeat_status', store=False,
        help='True when heartbeat actually works: enabled, waker registered, '
             'owner set and budget left.')
    heartbeat_status = fields.Char(
        'Heartbeat Status',
        compute='_compute_heartbeat_status', store=False,
        help='Human-readable status — names the obstacle when heartbeat is not '
             'operational (turned off / no waker / no owner / budget '
             'exhausted).')

    @api.depends('heartbeat_enabled', 'active', 'status', 'chat_user_id',
                 'budget_exhausted')
    def _compute_heartbeat_status(self):
        # `budget_exhausted` är store=False (härledd). Den kan därför inte
        # användas som depends-trigger i Odoos strikta mening — men den läses
        # här via `_heartbeat_operational()`, som i sin tur läser fältet
        # färskt. Depends-listan namnger det fält som svaret beror på, så
        # formuläret inte räknar om budgeten indirekt: `_heartbeat_operational`
        # läser `self.budget_exhausted` ur cachen (formuläret har redan läst
        # fältet) i stället för att starta en ny compute.
        for rec in self:
            ok, reason = rec._heartbeat_operational()
            rec.heartbeat_operational = ok
            rec.heartbeat_status = (
                '💓 ' + reason if ok else '⚠ ' + reason)

    department_id = fields.Many2one(
        'hr.department', string='Department',
        help='The department this AI Coworker belongs to.')

    # ── Delegering (coworker-delegation) ──
    #
    # Delegering är ORGANISATION: en coworker får lägga ett uppdrag
    # (ai.org.task) hos en kollega i sin avdelning (sidledes) eller under sig
    # i hr.department-hierarkin (neråt) — aldrig uppåt (det är eskalering),
    # aldrig tvärs över avdelningar utan chefernas länk. Uppdraget bär
    # beställarens tillitssteg och ett delegeringsdjup; mottagaren utför det
    # under min(beställare, utförare). Budgeten är mottagarens (oförändrat);
    # attribution sker via parent_task_id-trädet.

    def _delegation_depth(self):
        """Djupet denna coworker delegerar PÅ (0 = har inget uppdrag)."""
        self.ensure_one()
        sess = self._current_delegation_session()
        if sess and sess.ai_task_id:
            return sess.ai_task_id.delegation_depth or 0
        return 0

    def _current_delegation_session(self):
        """Sessionen som körs just nu (via env.context), eller tomt."""
        self.ensure_one()
        if self.env.context.get('_ai_context_model') == 'ai.coworker.session':
            sess_id = self.env.context.get('_ai_context_id')
            if sess_id:
                return self.env['ai.coworker.session'].browse(int(sess_id))
        return self.env['ai.coworker.session']

    def _is_delegation_ancestor_of(self, target):
        """Är `self` en förfader till `target` i hr.department-hierarkin?"""
        self.ensure_one()
        target.ensure_one()
        if not self.department_id or not target.department_id:
            return False
        node = target.department_id
        seen = set()
        while node and node.id not in seen:
            if node.id == self.department_id.id:
                return True
            seen.add(node.id)
            node = node.parent_id
        return False

    def _delegation_target_allowed(self, target):
        """Riktningsregeln (D3): får `self` delegera till `target`?

        Tillåtet: sidledes (samma avdelning) eller neråt (target:s avdelning
        är en ättling till self:s). Nekat: uppåt, tvärs, eller när någon av
        parterna saknar avdelning (D10 — hårt fel, ingen anonym pool).

        Returnerar (ok, reason).
        """
        self.ensure_one()
        target.ensure_one()
        if self.id == target.id:
            return False, 'A coworker cannot delegate to itself.'
        if not self.department_id:
            return False, (
                'The requester %s has no department — delegation requires the '
                'organisation to be filled in.' % self.name)
        if not target.department_id:
            return False, (
                'The recipient %s has no department — delegation requires the '
                'organisation to be filled in.' % target.name)
        if target.department_id.id == self.department_id.id:
            return True, 'sideways within the department'
        if self._is_delegation_ancestor_of(target):
            return True, 'down the department tree'
        return False, (
            'Delegation to %s denied: it falls outside your delegation '
            'direction (down or sideways within %s). Upward escalation does '
            'not happen through delegation.'
            % (target.name, self.department_id.name))

    def _is_receptive(self, window_minutes=None):
        """Mottagbarhetsgrinden (D5). Returnerar (ok, reason).

        Mottagbar = active ∧ status='active' ∧ heartbeat_enabled
        ∧ ¬budget_exhausted ∧ last_successful_run inom fönstret.
        `last_heartbeat` används INTE (rotationsmarkör, falskt positiv).
        """
        self.ensure_one()
        if not self.active or self.status != 'active':
            return False, '%s is not active.' % self.name
        if not self.heartbeat_enabled:
            return False, (
                '%s has heartbeat turned off and does not wake for assignments.'
                % self.name)
        if self.budget_exhausted:
            return False, '%s has run out of monthly budget.' % self.name
        if window_minutes is None:
            try:
                window_minutes = int(self.env['ir.config_parameter'].sudo()
                    .get_param(
                        'ai_agent_core.delegation_liveness_window_minutes',
                        '30'))
            except Exception:
                window_minutes = 30
        if not self.last_successful_run:
            return False, (
                '%s has no real sign of life (no successful run yet) — the '
                'assignment would rot in the queue.' % self.name)
        from datetime import timedelta
        cutoff = fields.Datetime.now() - timedelta(minutes=window_minutes)
        if self.last_successful_run < cutoff:
            return False, (
                '%s has had no successful run within %d minutes — not '
                'considered alive for work.'
                % (self.name, window_minutes))
        return True, 'receptive'

    def _delegation_candidates(self):
        """Kollegor `self` får delegera till OCH som är mottagbara (D6).

        Samma filter som riktningsregeln + mottagbarhet. Används både av
        verktygets validering och av kollegakatalogen i systemprompten.
        """
        self.ensure_one()
        if not self.department_id:
            return self.env['ai.coworker']
        allowed = self.env['ai.coworker']
        for other in self.env['ai.coworker'].search([
                ('active', '=', True), ('status', '=', 'active')]):
            if other.id == self.id:
                continue
            ok, _reason = self._delegation_target_allowed(other)
            if ok:
                allowed |= other
        return allowed

    def _build_colleague_catalog(self):
        """Kollegakatalog för systemprompten (D6).

        Listar kollegor beställaren får delegera till, med namn, roll och
        kort beskrivning (kapad) — samma mönster som `_build_pi_instruction`
        bygger för verktyg och skills. Tom sträng när inga kollegor finns
        (oförändrat beteende).
        """
        self.ensure_one()
        try:
            candidates = self._delegation_candidates()
            if not candidates:
                return ''
            lines = []
            for c in candidates.sorted('name'):
                role = ''
                if c.employee_id and c.employee_id.job_id:
                    role = c.employee_id.job_id.name
                desc = (c.description or '').strip().replace('\n', ' ')[:200]
                ok, reason = c._is_receptive()
                status = 'mottagbar' if ok else 'EJ mottagbar (%s)' % reason
                entry = '- **%s**' % c.name
                if role:
                    entry += ' (%s)' % role
                if desc:
                    entry += ': %s' % desc
                entry += ' [%s]' % status
                lines.append(entry)
            return (
                '## Colleagues you can delegate to\n'
                'Place an assignment with a colleague using the '
                '`delegate_task` tool when the task is outside your own '
                'ability but within your department (sideways) or below you '
                '(down).\n' + '\n'.join(lines))
        except Exception as e:
            _logger.warning('_build_colleague_catalog failed: %s', e)
            return ''

    def _delegation_quota_used(self, target):
        """Antal uppdrag `self` lagt hos `target` idag (D8)."""
        self.ensure_one()
        target.ensure_one()
        from datetime import date
        today = date.today()
        start = fields.Datetime.to_string(
            fields.Datetime.now().replace(hour=0, minute=0, second=0,
                                          microsecond=0))
        agent = self.agent_ids[:1].agent_id if self.agent_ids else None
        if not agent:
            return 0
        return self.env['ai.org.task'].search_count([
            ('coworker_id', '=', target.id),
            ('beställare_ref', '=', 'ai.agent,%s' % agent.id),
            ('create_date', '>=', start),
        ])

    def _delegate_task_to(self, target, description, name=None,
                          priority='1', goal_id=None):
        """Skapa ett uppdrag hos `target` från denna coworker (D1–D10).

        Validerar riktning, mottagbarhet, djup och kvot. Skapar ai.org.task
        med beställarens tillitssteg och delegeringsdjup, samt uppmärksammar
        mottagaren (aktivitet + notis, D7). Kastar ValidationError med ett
        åtgärdbart fel vid avslag — ingen tyst fallback.

        Returns: den skapade ai.org.task-posten.
        """
        self.ensure_one()
        target.ensure_one()
        description = (description or '').strip()
        if not description:
            raise ValidationError(
                'delegate_task requires a description of the assignment — an '
                'empty task would only rot in the recipient queue.')

        # D3 + D10: riktning och fullständig organisation.
        ok, reason = self._delegation_target_allowed(target)
        if not ok:
            raise ValidationError('Delegation denied: %s' % reason)

        # D5: mottagbarhet.
        ok, reason = target._is_receptive()
        if not ok:
            raise ValidationError(
                'Delegation denied: %s Choose another colleague, or wait until '
                'the recipient is back.' % reason)

        # Heartbeat-operativ (schemalagt-arbete 5.2): en mottagare vars
        # heartbeat inte är operativ får inget uppdrag — det skulle ruttna
        # i en kö som ingen tömmer. Beskedet namnger det KONKRETA hindret
        # (avstängt / ingen väckare / ingen ägare / tömd budget) i stället för
        # att tiga. `_is_receptive` ovan kräver dessutom ett färskt
        # `last_successful_run` — denna kontroll är den förklarande orsaken.
        hb_ok, hb_reason = target._heartbeat_operational()
        if not hb_ok:
            raise ValidationError(
                'Delegation denied: %s The task would sit in a queue nobody '
                'drains. Turn on heartbeat for the coworker (requires write '
                'access), or choose another colleague.' % hb_reason)

        # D2: djup-taket — ny session per steg nollställer annars rundräknare.
        depth = self._delegation_depth() + 1
        try:
            max_depth = int(self.env['ir.config_parameter'].sudo()
                .get_param('ai_agent_core.delegation_max_depth', '3'))
        except Exception:
            max_depth = 3
        if depth > max_depth:
            raise ValidationError(
                'Delegation denied: max depth (%d) reached. The chain would '
                'grow without bound (each step is a new session).' % max_depth)

        # D8: dygnskvot per (beställare, mottagare).
        try:
            quota = int(self.env['ir.config_parameter'].sudo()
                .get_param(
                    'ai_agent_core.delegation_max_per_recipient_per_day',
                    '10'))
        except Exception:
            quota = 10
        if self._delegation_quota_used(target) >= quota:
            raise ValidationError(
                'Delegation denied: the daily quota (%d) against %s is reached. '
                'Try again tomorrow.' % (quota, target.name))

        # D2: beställarens tillitssteg frystes vid skapandet.
        trust = 0
        if self.hitl_threshold == 'high_risk':
            trust = 1
        elif self.hitl_threshold == 'autonomous':
            trust = 2

        agent = self.agent_ids[:1].agent_id if self.agent_ids else None
        parent = None
        sess = self._current_delegation_session()
        if sess and sess.ai_task_id:
            parent = sess.ai_task_id

        task = self.env['ai.org.task'].create({
            'name': (name or description)[:120],
            'description': description,
            'coworker_id': target.id,
            'beställare_ref': 'ai.agent,%s' % agent.id if agent else False,
            'source': 'manual',
            'status': 'todo',
            'priority': priority,
            'goal_id': goal_id or (parent.goal_id.id if parent else False),
            'beställare_trust': trust,
            'delegation_depth': depth,
            'parent_task_id': parent.id if parent else False,
        })

        # D7: uppmärksamma mottagaren (aktivitet + notis). Optimering —
        # heartbeat plockar upp uppgiften ändå.
        try:
            self._notify_delegation(task, target)
        except Exception as e:
            _logger.warning('Delegeringsnotis misslyckades (tyst): %s', e)

        _logger.info(
            'Delegering: %s → %s (task %s, djup %d, tillit %d)',
            self.name, target.name, task.id, depth, trust)
        return task

    def _apply_delegated_trust(self, loop_obj, session):
        """Applicera delegerad tillit på en körnings PermissionEngine (D4).

        När sessionen arbetar på ett DELEGERAT uppdrag (ai_task_id med
        beställare_trust satt) sätts loopens effektiva tröskel till
        min(beställare, utförare): uppdraget utförs under det mest
        restriktiva av de två. Grinden kan bara skärpas — en låg beställare
        kan inte låna utförarens autonomi. Hårda stopp påverkas inte.

        Tyst no-op när uppdraget inte är delegerat (oförändrat beteende).
        """
        if not session or not getattr(session, 'ai_task_id', None):
            return
        task = session.ai_task_id
        if not task:
            return
        # Ett delegerat uppdrag känns igen på att beställaren är en AI-agent
        # (delegate_task sätter beställare_ref = ai.agent). Ett eget uppdrag
        # (beställare = människa eller tomt) är oförändrat.
        if not task.beställare_ref or \
                not task.beställare_ref._name == 'ai.agent':
            return
        try:
            engine = getattr(loop_obj, 'permissions', None)
            if engine is None:
                return
            executor_trust = self._hitl_trust_step()
            requester_trust = task.beställare_trust or 0
            engine.delegated_trust = min(executor_trust, requester_trust)
            _logger.info(
                'Delegated trust: %s performs assignment %s under level %d '
                '(requester %d, executor %d)',
                self.name, task.id, engine.delegated_trust,
                requester_trust, executor_trust)
        except Exception as e:
            _logger.warning('Could not set delegated trust: %s', e)

    def _hitl_trust_step(self):
        """Coworkerns tillitssteg som 0/1/2 (always/high_risk/autonomous)."""
        self.ensure_one()
        if self.hitl_threshold == 'autonomous':
            return 2
        if self.hitl_threshold == 'high_risk':
            return 1
        return 0

    def _notify_delegation(self, task, target):
        """Aktivitetsklocka + notis till mottagarens ägare (D7)."""
        task.ensure_one()
        target.ensure_one()
        owner = target.chat_user_id
        if not owner:
            return
        try:
            task.activity_schedule(
                'mail.mail_activity_data_todo',
                summary='Uppdrag: %s' % (task.name or ''),
                note=(task.description or '')[:1000],
                user_id=owner.id,
            )
        except Exception as e:
            _logger.warning('Delegeringsaktivitet misslyckades: %s', e)
        try:
            task.message_post(
                body=('New assignment from <b>%s</b>: %s'
                      % (self.name, task.name or '')),
                message_type='notification',
                partner_ids=[owner.partner_id.id])
        except Exception as e:
            _logger.warning('Delegeringsnotis misslyckades: %s', e)

    # ── Heartbeat ──

    def _find_heartbeat_goal(self):
        """Välj nästa mål för heartbeat via prioritetsordnad ägarkedja (D4).

        Nivåerna frågas i ordning och första träffen vinner — en enda domän
        med `|`-operatorer skulle inte ge prioritet (en avdelningspost
        kunde slå ut coworkerns eget mål beroende på id-ordning):

          1. coworker_id == self                        (enskild ägare)
          2. self in coworker_ids                       (teammedlem)
          3. coworker_id tomt OCH coworker_ids tomt
             OCH department_id == self.department_id    (ägarlöst avdelningsmål)

        Behåller status='active', progress < 100, limit=1 — ett mål per
        varv. `sequence` styr inom varje nivå (modellens _order).
        """
        self.ensure_one()
        Goal = self.env['ai.org.goal']
        base = [('status', '=', 'active'), ('progress', '<', 100.0)]

        # Nivå 1 — enskild ägare
        goal = Goal.search(base + [('coworker_id', '=', self.id)], limit=1)
        if goal:
            return goal

        # Nivå 2 — teammedlem
        goal = Goal.search(base + [('coworker_ids', 'in', self.id)], limit=1)
        if goal:
            return goal

        # Nivå 3 — ägarlöst mål i coworkerns avdelning
        if self.department_id:
            goal = Goal.search(base + [
                ('coworker_id', '=', False),
                ('coworker_ids', '=', False),
                ('department_id', '=', self.department_id.id),
            ], limit=1)
            if goal:
                return goal

        return Goal

    def _heartbeat(self):
        """Heartbeat-väckaren: skapa sessionen, kör ALDRIG här (D1/5.3).

        Watch-mönstret är bevisat i drift (fix-watch-async): väckaren skapar
        en kö-post och returnerar, processorn (`_process_heartbeat_sessions`)
        kör i en egen transaktion med savepoint per session. Att köra direkt
        här blockerade cron-tråden i upp till 240 s per uppgift.

        Prompten FRYSES på sessionen (job_prompt) — ändras uppgiften efter
        köning körs ändå den prompt som gällde när den köades.
        """
        self.ensure_one()

        # 1. Check budget
        warning, exhausted = self.check_cap()
        if exhausted:
            return  # No budget — sleep

        # 2. Check for pending tasks
        pending_tasks = self.env['ai.org.task'].search([
            ('coworker_id', '=', self.id),
            ('status', '=', 'todo'),
            ('checkout_lock', '=', False),
        ], order='priority desc, create_date asc', limit=1)

        if pending_tasks:
            task = pending_tasks[0]
            _logger.info('Heartbeat %s: queueing task %s', self.name, task.name)
            # Bygg prompten FÖRE utcheckningen så en tom uppgift inte lämnas
            # utcheckad (D5).
            try:
                prompt = self._build_job_prompt(task)
            except ValidationError:
                _logger.warning(
                    'Heartbeat %s: task %s has no prompt — not queued',
                    self.name, task.name)
                return
            try:
                user = self._resolve_dispatch_user('heartbeat', None)
            except ValidationError as e:
                _logger.warning('Heartbeat %s: %s', self.name, e)
                return
            try:
                session = task.action_checkout(
                    init_type='heartbeat', job_prompt=prompt)
                session.write({'user_id': user.id})
            except Exception as e:
                _logger.warning(
                    'Heartbeat %s: kunde inte checka ut %s: %s',
                    self.name, task.name, e)
            return

        # 3. Check goals — proactive work
        active_goals = self._find_heartbeat_goal()

        if active_goals:
            _logger.info('Heartbeat %s: queueing goal %s',
                        self.name, active_goals.name)
            goal_prompt = (
                f'You are working proactively on the goal "{active_goals.name}" '
                f'(progress {active_goals.progress:.0f}%). '
                f'Propose and carry out the next step towards the goal.'
            )
            try:
                user = self._resolve_dispatch_user('heartbeat', None)
                self.env['ai.coworker.session'].create({
                    'coworker_id': self.id,
                    'status': 'active',
                    'init_type': 'heartbeat',
                    'user_id': user.id,
                    'job_prompt': goal_prompt,
                    'heartbeat_pending': True,
                })
            except Exception as e:
                _logger.warning(
                    'Heartbeat %s: could not queue goal %s: %s',
                    self.name, active_goals.name, e, exc_info=True)
            return

        # 4. Nudge? (handled by kaizen/onboard separately)
        # 5. Sleep until next heartbeat

    # ── Dispatchern (schemalagt-arbete D8) ─────────────────────────────

    @api.model
    def _heartbeat_dispatch(self, max_tasks=None, max_seconds=None):
        """Dela ut uppgifter ur den DELADE poolen, en i taget (D8).

        Till skillnad från `_heartbeat()` (som tittar på EN coworkers egen kö)
        tittar dispatchern på uppgiftslistan och delar ut uppgifter till
        uppgiftens coworker, i prioritetsordning.

        Två oberoende tak skyddar cron-tråden:
          - `max_tasks` (default `ai_agent_core.heartbeat_max_tasks_per_tick`)
          - `max_seconds` (default tickens fönster, 5 min)

        Har maxtiden passerat slutar vi dela ut — nästa tick tar resten.
        En uppgift som inte delas ut förblir `todo` och tappas aldrig.

        Uppgifter vars `scheduled_at` ligger i framtiden HOPPAS ÖVER (de väntar
        med avsikt) — de checkas inte ut och får ingen session.

        Samtidiga sessioner per coworker är tillåtna: det finns ingen delad
        resurs som kolliderar (egen PID/port per dispatch). Därför finns
        ingen "ledig coworker"-spärr.

        Returns:
            dict med räknare för loggning och mätning.
        """
        from odoo.addons.ai_agent_core.core import runtime as rt
        import time as _time

        icp = self.env['ir.config_parameter'].sudo()
        if max_tasks is None:
            max_tasks = rt.get_int(
                self.env, 'ai_agent_core.heartbeat_max_tasks_per_tick', 20)
        if max_seconds is None:
            max_seconds = rt.get_int(
                self.env, 'ai_agent_core.heartbeat_max_seconds_per_tick', 300)

        # Systemomfattande avstängning (oförändrat från _heartbeat_all).
        if icp.get_param('ai_agent_core.heartbeat_enabled', 'True') != 'True':
            return {'dispatched': 0, 'skipped': 0, 'reason': 'disabled'}

        now = fields.Datetime.now()
        started = _time.monotonic()

        # 1. Aktuella uppgifter ur poolen. Framtidsatta utesluts i domänen
        #    (D1) — de är inte "försenade", de väntar.
        tasks = self.env['ai.org.task'].search([
            ('status', '=', 'todo'),
            ('checkout_lock', '=', False),
            '|', ('scheduled_at', '=', False),
                 ('scheduled_at', '<=', now),
        ], order='priority desc, create_date asc')

        dispatched = 0
        skipped = 0
        for task in tasks:
            # 2. Tidsgräns: har tickens fönster passerat slutar vi dela ut.
            if _time.monotonic() - started >= max_seconds:
                _logger.info(
                    'Heartbeat dispatcher: the time limit (%ss) reached after %s '
                    'tasks — the rest is taken in the next tick',
                    max_seconds, dispatched)
                break
            # 3. Antalstak.
            if dispatched >= max_tasks:
                _logger.info(
                    'Heartbeat dispatcher: the count cap (%s) reached — the '
                    'rest is taken in the next tick', max_tasks)
                break

            coworker = task.coworker_id
            if not coworker:
                skipped += 1
                continue

            # 4. Körbar? (mottagbarhet — samma predikat som delegering)
            ok, reason = coworker._heartbeat_operational()
            if not ok:
                _logger.info(
                    'Heartbeat dispatcher: task %s at %s skipped: %s',
                    task.name, coworker.name, reason)
                skipped += 1
                continue

            # 5. Bygg prompten FÖRE utcheckningen — en tom uppgift får inte
            #    lämnas utcheckad (bevakning-over-tid D5).
            try:
                prompt = coworker._build_job_prompt(task)
            except ValidationError:
                _logger.warning(
                    'Heartbeat dispatcher: task %s has no prompt — '
                    'not queued', task.name)
                skipped += 1
                continue

            try:
                user = coworker._resolve_dispatch_user('heartbeat', None)
            except ValidationError as e:
                _logger.warning('Heartbeat dispatcher: %s', e)
                skipped += 1
                continue

            # 6. Checka ut atomiskt och köa sessionen.
            try:
                session = task.action_checkout(
                    init_type='heartbeat', job_prompt=prompt)
                session.write({'user_id': user.id})
                dispatched += 1
            except Exception as e:
                # action_checkout frigör uppgiften vid session-fel (D5).
                _logger.warning(
                    'Heartbeat dispatcher: could not check out %s: %s',
                    task.name, e)
                skipped += 1

        if dispatched or skipped:
            _logger.info(
                'Heartbeat dispatcher: %s dispatched, %s skipped '
                '(%.1fs)', dispatched, skipped, _time.monotonic() - started)
        return {'dispatched': dispatched, 'skipped': skipped}

    def _heartbeat_operational(self):
        """Är denna coworkers heartbeat operativ? Returnerar (ok, orsak).

        Kärnan i "löftet som kan infrias" (organization): sant
        `heartbeat_enabled` förutsätter att väckaren finns, att coworkern har
        en ägare och att budgeten inte är tömd.

        Används av dispatchern (för att hoppa över) och av beskedet vid
        köning (för att namnge hindret). Detta är INTE `_is_receptive()` —
        den senare kräver dessutom ett färskt `last_successful_run` och hör
        till delegeringens semantik.
        """
        self.ensure_one()
        if not self.active or self.status != 'active':
            return False, '%s is not active.' % self.name
        if not self.heartbeat_enabled:
            return False, (
                '%s has heartbeat turned off and does not wake.' % self.name)
        if not self._heartbeat_waker_registered():
            return False, (
                '%s has heartbeat on but no waker registered — nothing '
                'hands out tasks.' % self.name)
        if not self.chat_user_id:
            return False, (
                '%s has no owner for automatic runs (chat_user_id) — no '
                'system user fallback exists.' % self.name)
        if self.budget_exhausted:
            return False, (
                '%s has run out of monthly budget and sleeps for the rest of the period.'
                % self.name)
        return True, 'operational'

    def _heartbeat_waker_registered(self):
        """Finns väckaren i schemaläggningsmotorns register och är aktiv?"""
        if 'cron.task' not in self.env:
            return False
        task = self.env['cron.task'].sudo().search([
            ('technical_name', '=', 'ai_heartbeat_dispatch'),
            ('active', '=', True),
        ], limit=1)
        return bool(task)

    def action_enable_heartbeat(self):
        """Slå på heartbeat — behörighetsstyrt (schemalagt-arbete 5.4).

        Kräver skrivrätt på coworkern. Utan rätt nekas åtgärden med ett
        tydligt skäl och ingen ändring sker. Idempotent: en redan operativ
        heartbeat ändras inte och väckaren dubbleras inte.

        Väckaren är en `cron.task` (delad, en för hela systemet) — att slå på
        heartbeat per coworker skapar därför ingen ny cron, bara flaggan.
        Finns ingen väckare alls sägs det tydligt (den kan ha avaktiverats).
        """
        self.ensure_one()
        if not self.env.user.has_access('write'):
            raise ValidationError(
                'You lack write access on AI Coworkers and cannot turn on '
                'heartbeat. Ask an administrator to do it.')

        if not self.active or self.status != 'active':
            raise ValidationError(
                '%s is not active — activate the coworker first.' % self.name)

        if not self._heartbeat_waker_registered():
            raise ValidationError(
                'The waker (cron.task ai_heartbeat_dispatch) is not registered '
                'or is inactive — heartbeat cannot be turned on. Contact an '
                'administrator.')

        # Idempotent: redan operativ → ingen ändring.
        if self.heartbeat_enabled:
            return True
        self.write({'heartbeat_enabled': True})
        _logger.info('Heartbeat enabled for %s by %s',
                     self.name, self.env.user.login)
        return True

    def _notify_task_requester(self, task, session=None):
        """Avisera den som beställde ett schemalagt jobb (push-notification 3.1).

        Mottagaren löses enligt design D5:

        1. `task.beställare_ref` när den pekar på en `res.users`,
        2. annars sessionens `user_id` (beställaren i sista led),
        3. annars ingen — en uppgift utan beställare aviserar ingen.

        Aldrig den coworker som utförde arbetet: en agent har ingen enhet,
        och att skicka notisen till utföraren vore att berätta för
        hantverkaren att jobbet är klart.

        Kastar aldrig. En misslyckad avisering får inte påverka att
        uppgiften redan checkats in.
        """
        self.ensure_one()
        if not task:
            return False
        try:
            if 'web.pwa.push' not in self.env:
                return False
            user = None
            ref = task.beställare_ref
            if ref and ref._name == 'res.users':
                user = ref
            if not user and session is not None and session.user_id:
                user = session.user_id
            if not user:
                return False

            name = task.name or 'Uppgift'
            summary = (task.result_summary or '').strip()
            body = summary[:200] if summary else 'The job is done.'
            queued = self.env['web.pwa.push']._push_user_notification(
                user,
                title='Klart: %s' % name[:60],
                body=body,
                url='/odoo/action-ai_agent_core.action_ai_org_task',
            )
            if not queued:
                _logger.info(
                    'push-notification: task %s is done but the requester '
                    '%s has no devices - no notification', task.id, user.id)
            return queued
        except Exception as e:  # noqa: BLE001
            _logger.warning(
                'push-notification: could not notify the requester for '
                'task %s: %s', getattr(task, 'id', '?'), e, exc_info=True)
            return False

    @api.model
    def _process_heartbeat_sessions(self, batch_size=10):
        """Cron: processa heartbeat-kön (bevakning-over-tid 5.4).

        Som `_process_watch_sessions`: hämtar sessioner med
        `heartbeat_pending=True` och kör coworkern med den FRYSTA prompten.
        Varje session körs i en savepoint så en misslyckad session inte
        påverkar de andra (5.7).
        """
        sessions = self.env['ai.coworker.session'].search([
            ('heartbeat_pending', '=', True),
            ('status', '=', 'active'),
        ], limit=batch_size)
        processed = 0
        for session in sessions:
            coworker = session.coworker_id
            if not coworker or not session.job_prompt:
                session.write({'heartbeat_pending': False})
                continue
            try:
                with self.env.cr.savepoint():
                    # Extern dispatch frigör tråden även i kön (cron-arbetartrad).
                    if coworker._dispatch_or_loop(
                            session, session.job_prompt, 'heartbeat'):
                        session.write({'heartbeat_pending': False})
                        processed += 1
                        continue
                    coworker.with_context(
                        # B8 + F4 (init-type-execution-parity 2.5): heartbeat
                        # är obevakad som mail/watch men saknade signaturen →
                        # INTERACTIVE med handler=None → fail-open.
                        **coworker._sign_auto_approve(session)
                    ).run(session.job_prompt, session=session)
                session.write({'heartbeat_pending': False})
                # Verkligt livstecken (bevakning-over-tid): en LYCKAD körning
                # uppdaterar last_successful_run — till skillnad från
                # last_heartbeat, som cron uppdaterar varje tick även utan
                # arbete (rotationsmarkör). Delegering använder detta för
                # mottagbarhet.
                coworker.write({'last_successful_run': fields.Datetime.now()})
                # Checka in uppgiften med resultatet (5.6).
                if session.ai_task_id:
                    session.ai_task_id.action_checkin(
                        session.summary or '')
                    # Avisera beställaren EFTER incheckningen, så att
                    # result_summary finns med i notisen (push-notification
                    # 3.2, design D5). Kast-säkert — en misslyckad push får
                    # aldrig rulla tillbaka incheckningen.
                    coworker._notify_task_requester(
                        session.ai_task_id, session)
                processed += 1
            except Exception as e:
                _logger.warning('Heartbeat-session %s misslyckades: %s',
                                session.id, e)
                # 5.8: haveriet ska synas i data, inte bara i loggen.
                try:
                    session.write({
                        'heartbeat_pending': False,
                        'status': 'error',
                        'finish_reason': 'error',
                        'error_detail': str(e)[:4000],
                    })
                    if session.ai_task_id:
                        session.ai_task_id.action_release()
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln
        return processed

    @api.model
        # ── Läsaren (bevakning-over-tid D6/7) ────────────────────────────────

    @api.model
    def _cron_measure_runs(self, window_hours=24):
        """Mätande cron: aggregera körningar per init_type och utfall (7.1).

        Läsaren MÄTER — den startar aldrig arbete (7.3). Det gör att den kan
        se sina egna misslyckanden, till skillnad från `_heartbeat_all` som
        både startar och mäter. Måtten skrivs till ir.config_parameter så
        kaizen kan läsa dem (7.4); läsaren skapar inga kaizen-fynd själv.
        """
        from datetime import timedelta
        cutoff = fields.Datetime.now() - timedelta(hours=window_hours)
        sessions = self.env['ai.coworker.session'].search([
            ('create_date', '>=', cutoff),
        ])
        by_init = {}
        for s in sessions:
            key = s.init_type or 'unknown'
            entry = by_init.setdefault(key, {'total': 0, 'outcomes': {}})
            entry['total'] += 1
            fr = s.finish_reason or 'unset'
            entry['outcomes'][fr] = entry['outcomes'].get(fr, 0) + 1

        # Övergivna utcheckningar (7.2): utcheckad längre än förväntad körtid
        # utan avslutad körning → frigör och rapportera.
        from odoo.addons.ai_agent_core.core import runtime as rt
        stale_min = rt.get_int(
            self.env, 'ai_agent_core.checkout_stale_minutes', 60)
        stale_cutoff = fields.Datetime.now() - timedelta(minutes=stale_min)
        stale = self.env['ai.org.task'].search([
            ('checkout_lock', '=', True),
            ('checked_out_at', '!=', False),
            ('checked_out_at', '<', stale_cutoff),
        ])
        released = 0
        for task in stale:
            _logger.warning(
                'The reader: task %s checked out since %s (> %d min) without '
                'a finished run — released',
                task.name, task.checked_out_at, stale_min)
            task.action_release()
            released += 1

        # Task-åldring (coworker-delegation 7.1): uppdrag som legat i
        # todo/in_progress längre än förväntat — så att en delegering som
        # ruttnar (mottagaren dör efter delegering) blir synlig, inte bara
        # tyst. Läsaren frigör dem INTE (de kan fortfarande vara giltiga) —
        # den rapporterar dem så beställaren kan underrättas.
        age_min = rt.get_int(
            self.env, 'ai_agent_core.task_stale_minutes', 1440)  # 24 h
        age_cutoff = fields.Datetime.now() - timedelta(minutes=age_min)
        aged = self.env['ai.org.task'].search([
            ('status', 'in', ('todo', 'in_progress')),
            ('create_date', '<', age_cutoff),
            # En framtidsatt uppgift väntar MED AVSIKT — den är inte åldrad.
            # Utan detta undantag skulle mätaren larma på precis det
            # beteende `scheduled_at` finns för (schemalagt-arbete D6).
            '|', ('scheduled_at', '=', False),
                 ('scheduled_at', '<=', fields.Datetime.now()),
        ])
        stale_tasks = [{
            'id': t.id, 'name': t.name,
            'coworker': t.coworker_id.name or '',
            'delegation_depth': t.delegation_depth,
            'age_hours': round(
                (fields.Datetime.now() - t.create_date).total_seconds()
                / 3600.0, 1),
        } for t in aged]
        if stale_tasks:
            _logger.warning(
                'The reader: %d assignments older than %d min without a '
                'finish (task ageing)', len(stale_tasks), age_min)

        import json as _json
        self.env['ir.config_parameter'].sudo().set_param(
            'ai_agent_core.run_metrics',
            _json.dumps({'window_hours': window_hours,
                         'by_init_type': by_init,
                         'stale_released': released,
                         'stale_tasks': stale_tasks},
                        ensure_ascii=False))
        _logger.info(
            'The reader: %d sessions over %dh, %d abandoned checkouts '
            'released, %d aged assignments',
            len(sessions), window_hours, released, len(stale_tasks))
        return {'sessions': len(sessions), 'by_init_type': by_init,
                'stale_released': released, 'stale_tasks': stale_tasks}

    def _get_promotion_candidates(self):
        """Sessioner som är värda att befordras till eval-fall (2.1).

        Två källor, av olika skäl:

        * `finish_reason` i fel-typen — maskinen vet att det gick fel.
        * `user_rating = 'down'` — människan vet att det gick fel. Detta är
          den billigaste källan som finns: en session som tekniskt lyckades
          (`finish_reason='stop'`) men underkändes av användaren är exakt
          den buggklass maskinen inte kan se.

        Ett fall som redan befordrats filtreras bort via `ai.eval.case`
        (`source_session_id` är UNIQUE), så listan krymper när en människa
        gör sitt jobb och aldrig annars.

        `user_rating='down'` skapar INGET `ai.kaizen.finding` (2.3). Det är
        en kandidatkälla, inte en signal: varje missnöjd användare ska inte
        bli en felrapport.

        Returns:
            ai.coworker.session recordset, nyast först.
        """
        self.ensure_one()
        sessions = self.env['ai.coworker.session'].search([
            ('coworker_id', '=', self.id),
            '|',
            ('finish_reason', 'in',
             self.env['ai.coworker.session'].PROMOTABLE_FINISH_REASONS),
            ('user_rating', '=', 'down'),
        ])
        promoted = self.env['ai.eval.case'].search([
            ('source_session_id', 'in', sessions.ids),
        ]).source_session_id
        return sessions - promoted

    def action_open_promotion_candidates(self):
        """Öppna kandidatlistan för denna medarbetare (2.2).

        Åtgärden returnerar ett act_window med ett explicit id-filter:
        kandidaterna är en beräkning, inte ett lagrat fält, och ett domän-
        uttryck kan inte uttrycka "saknar ett ai.eval.case". Ett tomt id-
        filter (`[('id', 'in', [])]`) ger en tom lista — vilket är rätt
        svar när allt redan befordrats.
        """
        self.ensure_one()
        candidates = self._get_promotion_candidates()
        return {
            'name': _('Promotion Candidates: %(name)s', name=self.name),
            'type': 'ir.actions.act_window',
            'res_model': 'ai.coworker.session',
            'view_mode': 'list,form',
            'views': [[False, 'list'], [False, 'form']],
            'domain': [('id', 'in', candidates.ids)],
            'context': {'create': False},
        }

    # ── Kaizen (kaizen-report-visibility 6.2) ──────────────────────────
    # Antal veckorapporter för medarbetaren. Icke-lagrad av samma skäl som
    # okf_concept_count: rapporten skapas av en cron och en lagrad räknare
    # hade krävt invalidering över modellgränsen.
    kaizen_report_count = fields.Integer(
        'Kaizen', compute='_compute_kaizen_report_count',
        help='Number of weekly kaizen reports for this coworker.')

    @api.depends()
    def _compute_kaizen_report_count(self):
        Report = self.env['ai.kaizen.report']
        for r in self:
            r.kaizen_report_count = Report.search_count(
                [('coworker_id', '=', r.id)])

    def action_open_kaizen_reports(self):
        """Öppna medarbetarens kaizen-rapporter (kaizen-report-visibility 6.1).

        Samma mönster som `action_open_promotion_candidates`: ett explicit
        id-filter i stället för ett domänuttryck. Här finns ingen beräkning
        bakom — men ett id-filter gör att knappen och listan garanterat visar
        samma mängd, och ett tomt filter ger en tom lista (rätt svar för en
        medarbetare som ännu inte har någon rapport) i stället för ett fel.
        """
        self.ensure_one()
        reports = self.env['ai.kaizen.report'].search([
            ('coworker_id', '=', self.id),
        ])
        return {
            'name': _('Kaizen: %(name)s', name=self.name),
            'type': 'ir.actions.act_window',
            'res_model': 'ai.kaizen.report',
            'view_mode': 'list,form',
            'views': [[False, 'list'], [False, 'form']],
            'domain': [('id', 'in', reports.ids)],
            'context': {'create': False},
        }

    @api.model
    def _cron_run_evals(self):
        """cron.task entry point: kör veckans eval-fall per medarbetare.

        Ändring: wire-orphaned-core-mechanisms 5.1–5.5. Detta är den ENDA
        anroparen av `AgentEvaluator`/`EvalRunner` — utan den var
        `core/eval.py` komplett men oanvänd, och kaizen kunde aldrig svara
        på "blev det bättre?".

        Tre grindar innan ett run skapas:

        1. `budget_exhausted` → hoppa över. Eval kostar tokens precis som
           en vanlig körning, och ett tak som gäller chatten måste gälla
           mätningen också (5.2).
        2. `ai_agent_core.eval_max_cases` (default 20) → tak per körning.
           Kostnaden ska vara förutsägbar, inte proportionell mot hur
           många fall som råkar finnas (5.3).
        3. Ingen provider/loop → hoppa över med en varning. En
           felkonfigurerad medarbetare ska inte fälla hela cronen.

        Ett fall utan förväntan körs inte (kaizen-eval-learning-loop 1.1):
        befordran lämnar `expected_contains` tomt med flit, och ett fall som
        aldrig fyllts i skulle alltid ge score 1.0 — det mäter "samma svar
        som förra gången", motsatsen till regressionstest. Sådana fall
        filtreras bort INNAN taket räknas, så `eval_max_cases` gäller fall
        som faktiskt mäter något.

        Returns:
            dict: {'runs': antal skapade run, 'skipped': antal överhoppade,
                   'empty_skipped': antal fall utan förväntan}.
        """
        max_cases = self._eval_max_cases()
        runs_created = 0
        skipped = 0
        empty_skipped = 0

        coworkers = self.search([('status', '=', 'active')])
        for coworker in coworkers:
            candidates = self.env['ai.eval.case'].search([
                ('coworker_id', '=', coworker.id),
                ('active', '=', True),
            ])
            measurable = self._measurable_eval_cases(candidates)
            empty_skipped += len(candidates) - len(measurable)
            cases = measurable[:max_cases]
            if not cases:
                # Logga per medarbetare: annars syns ett fall utan förväntan
                # bara i totalen, och en medarbetare vars alla fall saknar
                # förväntan ser ut som en medarbetare utan fall.
                if candidates:
                    _logger.info(
                        'Eval: %s — %d cases without an expectation skipped',
                        coworker.name, len(candidates))
                continue

            # 5.2 — ett tak som gäller chatten gäller också mätningen.
            if coworker.budget_exhausted:
                _logger.info(
                    'Eval: skipping %s — budget_exhausted', coworker.name)
                skipped += 1
                continue

            try:
                run = coworker._run_eval_cases(cases)
            except Exception:
                # En medarbetare som inte kan köras får inte stoppa de
                # andra. Felet loggas med spår — tystnad här hade gjort
                # en trasig eval-kedja omöjlig att upptäcka.
                _logger.exception(
                    'Eval failed for %s', coworker.name)
                skipped += 1
                continue

            if run:
                runs_created += 1

        # 3.6 — utfallsverifiering EFTER att veckans run skrivits: den mäter
        # mot det run som just skapades. Här, inte i
        # `generate_weekly_report`: mätpunkten är körningen, inte rapporten.
        # Ett fel i verifieringen får inte fälla eval-körningen — runnet är
        # redan sparat och är det som betyder något.
        try:
            self.env['ai.kaizen.finding']._verify_applied_findings()
        except Exception:
            _logger.exception('Eval: the outcome verification failed')

        _logger.info(
            'Eval: %d runs created, %d coworkers skipped, %d cases without '
            'an expectation skipped (cap %d cases)',
            runs_created, skipped, empty_skipped, max_cases)
        return {'runs': runs_created, 'skipped': skipped,
                'empty_skipped': empty_skipped}

    @api.model
    def _measurable_eval_cases(self, cases):
        """Fallen som faktiskt har något att mäta (1.1/1.2).

        Ett fall är mätbart om det har minst en förväntan: något som måste
        finnas (`expected_contains`), något som inte får finnas
        (`expected_not_contains`) eller ett exakt svar (`expected_output`).
        Enbart frånvaro är en giltig förväntan — "svaret får inte hitta på
        ett ordernummer" är ett regressionstest, inte ett tomt fall.

        Ett fall utan alla tre skulle alltid ge score 1.0 (`_evaluate_case`
        har inget att dra av för), vilket gör varje modell- eller
        promptförbättring osynlig i mätningen.
        """
        measurable = self.env['ai.eval.case']
        for case in cases:
            core_case = case._to_eval_case()
            if (core_case.expected_contains
                    or core_case.expected_not_contains
                    or core_case.expected_output):
                measurable |= case
        return measurable

    @api.model
    def _eval_max_cases(self):
        """Tak för antal fall per eval-körning (`eval_max_cases`, 20)."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.eval_max_cases', '20')
        try:
            value = int(raw)
        except (TypeError, ValueError):
            _logger.warning(
                'Eval: ai_agent_core.eval_max_cases="%s" is not a number — '
                'using 20', raw)
            return 20
        return value if value > 0 else 20

    def _run_eval_cases(self, cases):
        """Kör `cases` mot medarbetarens loop och spara ett `ai.eval.run`.

        Loopen byggs av `_build_loop` — samma konstruktionsplats som alla
        andra körvägar — så eval mäter den loop som faktiskt används, inte
        en kopia. Verktygen är medarbetarens auktoriserade register
        (`_session_tools`), av samma skäl.

        Returns:
            ai.eval.run record, eller None om ingen provider kunde lösas.
        """
        import asyncio

        from odoo.addons.ai_agent_core.core.eval import AgentEvaluator
        from odoo.addons.ai_agent_core.core.provider import (
            ProviderFactory, get_default_provider)

        self.ensure_one()
        provider, model_rec = ProviderFactory.from_coworker(self)
        if not provider:
            provider, model_rec = get_default_provider(self.env)
        if not provider:
            _logger.warning(
                'Eval: skipping %s — no provider could be resolved',
                self.name)
            return None

        model_name = (model_rec._get_api_name() if model_rec else '') \
            or 'default'
        system_prompt = (
            f"Today is {fields.Date.today().isoformat()}.\n\n"
            + (self.description or ''))
        if self.identity_id and self.identity_id.system_prompt:
            system_prompt = self.identity_id.system_prompt

        tools, _access_groups = self._session_tools()
        loop = self._build_loop(
            provider=provider, tools=tools, model=model_name,
            system_prompt=system_prompt,
        )

        evaluator = AgentEvaluator()
        runner = evaluator.create_runner(
            loop, model=model_name, agent_name=self.name or 'coworker')
        eval_cases = [case._to_eval_case() for case in cases]

        # Egen event-loop: en cron.task körs synkront, och providerns
        # httpx-klient måste stängas innan loopen stängs (annars lämnas en
        # pending connection-task i Odoo-loggen).
        async def _run_and_close():
            try:
                return await runner.run_eval(eval_cases)
            finally:
                await provider.aclose()

        event_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(event_loop)
        try:
            result = event_loop.run_until_complete(_run_and_close())
        finally:
            event_loop.close()

        run = self.env['ai.eval.run'].create({
            'coworker_id': self.id,
            'run_date': fields.Datetime.now(),
            'accuracy': result.accuracy,
            'passed': result.passed,
            'failed': result.failed,
            'total_cases': result.total_cases,
            'total_cost': result.total_cost,
            'result_ids': [(0, 0, {
                'case_id': case.id,
                'passed': case_result.passed,
                'score': case_result.score,
                'actual_output': case_result.actual_output or '',
                'errors': '\n'.join(case_result.errors) or False,
                'latency_ms': case_result.latency_ms,
                # Tidsmåtten följer med in i resultatet (tool-call-quality
                # D7/7.4): utan dem kan ett befordrat testfall inte bära
                # med sig hur lång tid turen tog, och då går "blev det
                # bättre?" inte att svara på.
                'first_token_seconds': getattr(
                    case_result, 'first_token_seconds', 0.0) or 0.0,
                'longest_gap_seconds': getattr(
                    case_result, 'longest_gap_seconds', 0.0) or 0.0,
                'stream_seconds': getattr(
                    case_result, 'stream_seconds', 0.0) or 0.0,
                'tool_call_count': getattr(
                    case_result, 'tool_call_count', 0) or 0,
            }) for case, case_result in zip(cases, result.results)],
        })
        # 5.5 — accuracy till veckorapporten (trendkällan för kaizen).
        run._write_accuracy_to_kaizen()
        _logger.info(
            'Eval: %s — %d/%d passed (accuracy %.0f%%)',
            self.name, result.passed, result.total_cases,
            result.accuracy * 100)
        return run

    @api.model
    def _cron_consolidate_all(self):
        """cron.task entry point: consolidate memories for every active coworker.

        Converted from an `ir.cron` with an inline loop. A `cron.task`
        calls a model method without arguments, so the loop lives here.
        """
        quests = self.search([
            ('status', '=', 'active'), ('identity_id', '!=', False),
        ])
        for quest in quests:
            try:
                quest.consolidate_memories()
            except Exception:
                _logger.exception(
                    'Memory consolidation failed for coworker %s', quest.name)

    @api.model
    def _cron_run_scheduled(self):
        """cron.task entry point: run every active cron-type coworker.

        Converted from an `ir.cron` with an inline loop.
        """
        coworkers = self.search([
            ('init_type', '=', 'cron'), ('status', '=', 'active'),
        ])
        for coworker in coworkers:
            try:
                coworker.action_run_scheduled()
            except Exception:
                _logger.exception(
                    'Scheduled run failed for coworker %s', coworker.name)

    def _heartbeat_all(self):
        """Global väckare — körs av schemaläggningsmotorn (cron.task, min).

        **Beslut 2 (2026-10-15):** den globala väckaren behålls och startas av
        `cron_tick`. Den är en `cron.task` med `cadence='min'` som anropar
        denna metod; den gamla `cron_ai_heartbeat` avvecklas för heartbeat.

        Metoden delegerar till `_heartbeat_dispatch()` (D8): uppgiftslistan är
        en DELAD pool och uppgifter delas ut en i taget med två tak. Den
        gamla per-coworker-loopen (`_heartbeat()` med `limit=1`) är kvar för
        bakåtkompatibilitet men används inte av denna väg.

        `last_heartbeat` skrivs som rotationsmarkör (oförändrat) — den är
        INTE ett livstecken; det är `last_successful_run`.
        """
        result = self._heartbeat_dispatch()
        if result.get('reason') == 'disabled':
            return result
        # Rotationsmarkör: håll `last_heartbeat` levande för vyerna som
        # fortfarande läser den (byts mot last_successful_run i uppgift 6.2).
        now = fields.Datetime.now()
        active = self.search([
            ('active', '=', True),
            ('status', '=', 'active'),
            ('heartbeat_enabled', '=', True),
        ])
        if active:
            active.write({'last_heartbeat': now})
        return result

    last_heartbeat = fields.Datetime('Last Heartbeat')

    last_successful_run = fields.Datetime(
        'Last Successful Run',
        help='When the coworker last ran SUCCESSFULLY. This is a real sign of '
             'life — unlike `last_heartbeat`, which is updated on every cron '
             'tick even when no run happens (a rotation marker). Delegation '
             'uses it for receptiveness '
             '(bevakning-over-tid / coworker-delegation).')

    # ── Employee link ──

    def _ensure_employee(self):
        """Create or return hr.employee(is_ai=True) for this coworker.

        Called automatically on create if not already linked.
        Ensures AI coworkers appear in hr.employee views
        alongside human employees.
        """
        self.ensure_one()
        if self.employee_id:
            return self.employee_id

        if not self.name:
            return False

        alias = (self.channel_alias or self.name).lower().replace(' ', '-')[:20]
        # Om ingen avdelning angivits — försök gissa en lämplig hr.department
        dept_id = self.department_id.id if self.department_id else \
            self._guess_department()
        if dept_id and not self.department_id:
            self.write({'department_id': dept_id})
        employee = self.env['hr.employee'].create({
            'name': self.name,
            'work_email': f'ai-{alias}-{self.id}@ai.internal',
            'is_ai': True,
            'ai_coworker_id': self.id,
            'department_id': dept_id or False,
        })
        self.write({'employee_id': employee.id})
        _logger.info('Created hr.employee %s for coworker %s',
                    employee.name, self.name)
        return employee

    def _guess_department(self):
        """Försök koppla en lämplig hr.department från namn/beskrivning.

        Prioritet: (1) avdelningsnamnet finns i medarbetarens namn,
        (2) gemensamt nyckelord (ekonomi/faktura, support, drift/IT …).
        """
        try:
            if 'hr.department' not in self.env or not self.env['hr.department'].search_count([]):
                return False
            name_low = (self.name or '').lower()
            desc_low = (self.description or '').lower()
            text = name_low + ' ' + desc_low
            # 1. Direkt: avdelningsnamnet finns i medarbetarens namn
            for dept in self.env['hr.department'].search([]):
                d = (dept.name or '').strip().lower()
                if d and len(d) > 2 and d in name_low:
                    return dept.id
            # 2. Nyckelordskategorier
            categories = [
                (['ekonomi', 'redovisning', 'faktura', 'invoice', 'account', 'vendor bill'],
                 ['ekonomi', 'account', 'redovisning', 'faktura']),
                (['sales', 'sales', 'sales', 'order', 'sales'],
                 ['sales', 'sales', 'sales']),
                (['marknad', 'marketing', 'marketing'],
                 ['marknad', 'marketing']),
                (['support', 'helpdesk', 'kundservice', 'kundsupport', 'service'],
                 ['support', 'helpdesk', 'service']),
                (['drift', 'infrastruktur', 'infrastructure', 'server', 'network', 'teknisk', 'it-', 'it '],
                 ['drift', 'infrastruktur', 'it', 'teknisk', 'teknik']),
                (['ledning', 'management', 'chef', 'executive'],
                 ['ledning', 'management', 'chef']),
                (['utveckling', 'development', 'programmering', 'kod'],
                 ['utveckling', 'development', 'programmering', 'r&d']),
            ]
            for keywords, dept_kws in categories:
                if any(kw in text for kw in keywords):
                    for dept in self.env['hr.department'].search([]):
                        d = (dept.name or '').lower()
                        if any(kw in d for kw in dept_kws):
                            return dept.id
            return False
        except Exception as e:
            _logger.warning('Department-guess misslyckades: %s', e)
            return False

    @api.model_create_multi
    def create(self, vals_list):
        # Identity sync (coworker-access-identity-sync): same rule as in
        # write() so API/import yields the same state as the form. Runs
        # before super() so the value is present at creation.
        synced = []
        for vals in vals_list:
            if any(k in vals for k in self._IDENTITY_SYNC_SOURCES):
                source = ('employee_id' if 'employee_id' in vals
                          else 'chat_user_id')
                vals = self._sync_identity_links(vals, source)
            synced.append(vals)
        vals_list = synced
        records = super(AICoworker, self).create(vals_list)
        for record, vals in zip(records, vals_list):
            # Seed alla init_type-rader (en per typ) så UI:t
            # (many2many_checkboxes) kan visa varje typ som kryssruta.
            try:
                record._ensure_all_init_types()
                # Synka stored init_*-booleans från de seedade raderna
                # (stored-fält-vägen, ej computed+inverse).
                record._sync_init_types_from_booleans()
                record.invalidate_recordset(['init_web_ui', 'init_chat',
                    'init_channel', 'init_mail', 'init_cron',
                    'init_server_action', 'init_powerbox', 'init_manual',
                    'init_webhook', 'init_openai_api', 'init_watch'])
            except Exception as e:
                _logger.warning('Could not seed init types for %s: %s',
                              record.name, e)
            # Auto-create hr.employee for new coworkers (inte default).
            # Default-coworkern känner vi igen på xmlid — flaggan is_default
            # är borta sedan autonomy-tab-and-company-default.
            is_default_coworker = (
                record.get_external_id().get(record.id)
                == 'ai_agent_core.coworker_default_assistent')
            if not vals.get('employee_id') and not is_default_coworker:
                try:
                    record._ensure_employee()
                except Exception as e:
                    _logger.warning('Could not create employee for %s: %s',
                                  record.name, e)
            # Seed sökfälten från memory_profile (fas 13.3). Körs EFTER
            # super().create() eftersom M2M-källor kräver ett id.
            if not record.search_sources:
                try:
                    record._apply_search_profile()
                except Exception as e:
                    _logger.warning(
                        'Could not seed search profile on %s: %s', record.id, e)
            # Varje medarbetare ska äga sin identitet (egen kopia).
            records._ensure_own_identity()
            # Companion-regeln (D1): hermes-profilen får skriva personal-
            # scopet direkt. Seedas ENDAST här (create körs en gång) — inte i
            # _seed_memory_settings, som även körs av backfill och därför
            # skulle kunna återaktivera ett fält en människa stängt av.
            #
            # FYND (test 2026-10-14): `memory_profile` är INTE tom vid
            # create — den har sin default 'balanced'. Att bara läsa
            # `record.memory_profile` såg därför alltid 'balanced' och
            # identitetens 'hermes' nåddes aldrig. Identitetens profil är
            # den auktoritativa vid skapande (den är typens designintent),
            # så den läses först; coworkerns eget värde används bara om
            # anroparen uttryckligen satt ett annat än defaulten.
            if 'memory_learning_direct' not in vals:
                profile = None
                if record.identity_id:
                    profile = record.identity_id.memory_profile
                if not profile:
                    profile = record.memory_profile
                if profile == 'hermes':
                    record.memory_learning_direct = True
            # Minnesinställningarna seedas från identiteten (governance 2.4).
            # Anropet låg tidigare BARA i mall-kopieringsvägen
            # (`_ensure_own_identity`) — en medarbetare skapad med en vanlig
            # (icke-mall) identitet fick därför inga scopes alls:
            # `memory_scopes` var tom, och injektionen läste ingenting.
            # Idempotent: `_seed_memory_settings` skriver bara tomma fält.
            try:
                record._seed_memory_settings()
            except Exception as e:
                _logger.warning(
                    'Could not seed memory settings on %s: %s',
                    record.id, e)
        return records


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------



def _normalize_question(text):
    """Normalisera en fråga för jämförelse (gemener, rensa skräp)."""
    import re
    t = (text or '').lower()
    t = re.sub(r'@[a-zåäö0-9_-]+', '', t)          # @nämningar
    t = re.sub(r'\[\d\]\s*/odoo/[^\s]+', '', t)  # Odoo-mention-länkar
    t = re.sub(r'[^a-zåäö0-9\s]+', ' ', t)          # skiljetecken
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def _question_score(a, b):
    """Likhetspoäng 0-1 mellan två normaliserade frågor."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    wa, wb = set(a.split()), set(b.split())
    if len(wa) >= 3 and len(wb) >= 3:
        return (len(wa & wb) / min(len(wa), len(wb)))
    return 0.0


def _questions_match(a, b):
    """True om två normaliserade frågor är samma/nästan samma (≥50 %)."""
    return _question_score(a, b) >= 0.5


def _is_error_answer(text):
    """True om ett assistant-svar ser ut som ett fel/tomt svar."""
    t = (text or '').strip().lower()
    if not t:
        return True
    return t.startswith(('(max rounds', '(no response', '(inget svar',
                         'error:', 'fetch error:', 'search error:',
                         '(cancelled)'))


def _find_cached_answer(coworker, question, record_key=None):
    """Hitta ett tidigare svar på samma fråga (samma + andra sessioner).

    Går igenom medarbetarens sessioner (senaste först), kopplar varje
    user-fråga till nästa assistant-svar och matchar mot frågan.
    Returnerar (svarstext, session_id) eller None.

    OBS (record-medveten cache): en fråga som "berätta om recorden framför
    mig" betyder olika saker beroende på VILKEN record som var öppen. Utan
    `record_key` returnerade cachen ett svar om en helt annan record — den
    matchade bara orden ("berätta om record framför mig" fick 0.80 mot
    "berätta om recorden jag har framför mig"). När `record_key` ges kräver
    vi att källsessionen gällde SAMMA record (model,id). Frågor som inte
    refererar till en record (record_key=None) cachas som förut.
    """
    q = _normalize_question(question)
    if len(q) < 4:
        return None
    sessions = coworker.env['ai.coworker.session'].search([
        ('coworker_id', '=', coworker.id),
    ], order='create_date desc', limit=30)
    best = None
    best_score = 0.0
    for sess in sessions:
        # Record-medvetenhet: om frågan gäller en record får bara svar från
        # sessioner om SAMMA record användas. Annars besvaras "berätta om
        # recorden framför mig" med en annan records innehåll.
        if record_key is not None:
            _rk_model, _rk_id = record_key[0], record_key[1]
            if isinstance(_rk_id, tuple):
                # Markering (list-vy): jämför hela uppsättningen rader.
                sess_ids = tuple(sorted(sess.ai_record_ids or []))
                sess_key = (sess.ai_record_model or None, sess_ids)
            else:
                sess_key = (sess.ai_record_model or None,
                            sess.ai_record_id or None)
            if sess_key != record_key:
                continue
        lines = sess.session_line_ids.sorted('sequence')
        user_q = None
        for line in lines:
            if line.role == 'user':
                user_q = _normalize_question(line.content or '')
            elif line.role == 'assistant' and user_q and line.content:
                # Hoppa över fel/tomma svar (max rounds, no response, Error:)
                if _is_error_answer(line.content):
                    user_q = None
                    continue
                score = _question_score(user_q, q)
                # Bästa matchningen vinner — inte den nyaste sessionen.
                # (Annars kunde 'vad kostar 3090' matcha en nyare Strix Halo-
                # fråga med lägre poäng.)
                if score >= 0.5 and score > best_score:
                    best_score = score
                    best = (line.content, sess.id)
                user_q = None
    return best


def _strip_narration(text):
    """Ta bort narrering/inre dialog som läckt ut i ett svar.

    Rader som ser ut som process-beskrivning ("Bra fråga!", "Tyvärr kunde
    min webbsökning…", "Låt mig…", "Notering:…") tas bort — kvar blir
    det slutgiltiga svaret. Den inre dialogen finns kvar i sessionen.
    """
    import re
    if not text:
        return text
    lines = text.split('\n')
    # Narreringsmönster: öppningsfraser, process-beskrivningar, meta-noter
    narration_re = re.compile(
        r'^(bra fråga|bra frågor|tack för frågan|intressant fråga|kul fråga|'
        r'tyvärr|jag (har|ska|tänker|vill|fick|kan|vet|tror|hoppas)|'
        r'let me|let\'?s|låt mig|i (got|have|now|will|just|know|think)|'
        r'nu (har|vet|fick)|since (the|my|this|the specialists)|'
        r'because (the|my)|notering:|note:|i\'?ll|this (gives|is)|'
        r'the specialists|därför (hämtade|valde)|jag försökte|i tried|'
        r'i\'?ll synthesize|men jag|här är|här har|svaret på|'
        r'sammanfattning(?:en)?:|kort sagt:|viktigt att notera:|'
        r'min rekommendation:)',
        re.I)
    # Hitta starten på det riktiga svaret: första raden som INTE är narrering
    # och som ser ut som innehåll (rubrik, lista eller substantiell paragraf).
    start = 0
    for i, line in enumerate(lines):
        s = line.strip()
        if not s:
            start = i + 1
            continue
        low = s.lower()
        if narration_re.match(low):
            start = i + 1
            continue
        # Raden är innehåll → börja här
        start = i
        break
    body = '\n'.join(lines[start:]).strip()
    # Ta bort efterföljande meta-not (Notering:/Note:/OBS:/Min rekommendation:)
    body = re.sub(
        r'\n+\s*(?:Notering|Note|OBS|Min rekommendation|Jag försökte|I tried)'
        r'[^\n]*(?:\n[^\n]*){0,4}$',
        '', body, flags=re.I)
    return body.strip() or text.strip()


def _strip_narration(text):
    """Ta bort narrering/inre dialog som läckt ut i ett svar.

    Rader som ser ut som process-beskrivning ("Låt mig…", "I got…",
    "Since the specialists…", "Notering:…") tas bort — kvar blir
    det slutgiltiga svaret. Den inre dialogen finns kvar i sessionen.
    """
    import re
    if not text:
        return text
    lines = text.split('\n')
    narration_re = re.compile(
        r'^(i (got|have|now|will|just|know)|let me|let\'?s|låt mig|'
        r'jag (har|ska|tänker|vill|fick|kan|vet)|nu (har|vet|fick)|'
        r'since (the|my|this|the specialists)|because (the|my)|'
        r'notering:|note:|i\'?ll|this (gives|is)|the specialists|'
        r'därför (hämtade|valde)|jag försökte|i tried|i\'ll synthesize)',
        re.I)
    start = 0
    for i, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        if narration_re.match(s):
            start = i + 1
        else:
            break
    body = '\n'.join(lines[start:]).strip()
    # Ta bort efterföljande meta-not (Notering:/Note:/OBS: …)
    body = re.sub(
        r'\n+\s*(?:Notering|Note|OBS|Jag försökte|I tried)[^\n]*(?:\n[^\n]*){0,4}$',
        '', body, flags=re.I)
    return body.strip() or text.strip()


def _send_mail_reply(mail_message, reply_text, quest):
    """Send AI response as email reply."""
    try:
        if not mail_message.email_from:
            return
        mail_values = {
            'subject': f'Re: {mail_message.subject or "AI Response"}',
            'body_html': f'<pre>{reply_text}</pre>',
            'email_to': mail_message.email_from,
            'email_from': quest.company_id.email or 'ai@vertel.se',
            'reply_to': mail_message.message_id,
        }
        mail = quest.env['mail.mail'].create(mail_values)
        mail.send()
        _logger.info('AI reply sent to %s for quest %s',
                    mail_message.email_from, quest.name)
    except Exception as e:
        _logger.warning('Failed to send AI reply: %s', e)


def _extract_text(filename, content):
    """Extract text from uploaded file. Supports PDF, DOCX, TXT, etc."""
    ext = filename.lower().split('.')[-1] if '.' in filename else ''
    if ext in ('txt', 'md', 'csv', 'py', 'js', 'html', 'xml', 'json', 'yml', 'yaml'):
        try:
            return content.decode('utf-8')
        except UnicodeDecodeError:
            return content.decode('utf-8', errors='replace')
    elif ext == 'pdf':
        try:
            import io, PyPDF2
            reader = PyPDF2.PdfReader(io.BytesIO(content))
            return '\n'.join(p.extract_text() or '' for p in reader.pages)
        except Exception as e:
            return f'[PDF: {e}]'
    elif ext == 'docx':
        try:
            import io, docx
            doc = docx.Document(io.BytesIO(content))
            return '\n'.join(p.text for p in doc.paragraphs if p.text.strip())
        except Exception as e:
            return f'[DOCX: {e}]'
    try:
        return content.decode('utf-8')
    except Exception:
        return f'[Binary: {len(content)} bytes]'


class AICoworkerMonthlySummary(models.Model):
    """Monthly systemtoken summary for billing and reporting (T3.5)."""
    _name = 'ai.coworker.monthly_summary'
    _description = 'Monthly Quest Summary'
    _order = 'month desc, coworker_id asc'
    _rec_name = 'display_name'

    coworker_id = fields.Many2one('ai.coworker', required=True, ondelete='cascade',
                                string='Quest')
    month = fields.Char('Month', required=True,
                         help='YYYY-MM format')
    display_name = fields.Char(compute='_compute_display_name', store=True)

    # Systemtoken consumption
    # Float — se fältkommentaren vid total_sys_tokens ovan (T/51421).
    total_sys_tokens = fields.Float('Systemtokens')
    started_mtokens = fields.Integer('Started M Tokens',
        compute='_compute_started_mtokens', store=True)
    total_input_tokens = fields.Float('Input Tokens')
    total_output_tokens = fields.Float('Output Tokens')
    session_count = fields.Integer('Sessions')

    # Model breakdown (JSON)
    model_breakdown = fields.Text('Per-Model Breakdown',
        help='JSON: {model_real: {tokens, systemtokens, sessions}}')

    # Cap info at time of summary
    monthly_cap_mtokens = fields.Integer('Cap (M tokens)')
    budget_exhausted = fields.Boolean('Budget Slut')
    budget_warning = fields.Boolean('Budgetvarning')

    # Cost
    estimated_cost_usd = fields.Float('Est. Provider Cost (USD)')

    @api.depends('coworker_id.name', 'month')
    def _compute_display_name(self):
        for r in self:
            quest_name = r.coworker_id.name if r.coworker_id else '?'
            r.display_name = f'{quest_name} — {r.month}'

    @api.depends('total_sys_tokens')
    def _compute_started_mtokens(self):
        import math
        for r in self:
            r.started_mtokens = math.ceil(r.total_sys_tokens / 1_000_000) if r.total_sys_tokens else 0

    def generate_monthly_summaries(self, month=None):
        """Cron: create monthly summaries for all active quests.
        
        Called at month rollover. Aggregates session_line data for the
        specified month (default: previous month).

        Returns the contract shape (cron-task-result-ai D5/D6): one object
        row per created summary and `count` = summaries created. A run that
        created nothing returns `count = 0` — a completed run, not an
        absence of measurement.
        """
        from datetime import date, timedelta
        if not month:
            today = date.today()
            first_of_month = date(today.year, today.month, 1)
            last_month = first_of_month - timedelta(days=1)
            month = last_month.strftime('%Y-%m')

        year, m = month.split('-')
        month_start = f'{year}-{m}-01'
        month_end = f'{year}-{int(m)+1}-01' if int(m) < 12 else f'{int(year)+1}-01-01'

        quests = self.env['ai.coworker'].search([('status', '=', 'active')])
        objects = []
        for quest in quests:
            # Check if summary already exists
            existing = self.search([
                ('coworker_id', '=', quest.id),
                ('month', '=', month),
            ], limit=1)
            if existing:
                continue

            # Aggregate session lines for this month
            lines = self.env['ai.coworker.session.line'].search([
                ('session_id.coworker_id', '=', quest.id),
                ('create_date', '>=', month_start),
                ('create_date', '<', month_end),
            ])
            if not lines:
                continue

            # Per-model breakdown
            model_data = {}
            for line in lines:
                model = line.model_real or 'unknown'
                if model not in model_data:
                    model_data[model] = {'tokens': 0, 'systemtokens': 0, 'sessions': set()}
                model_data[model]['tokens'] += (line.token_input + line.token_output)
                model_data[model]['systemtokens'] += (line.token_sys or 0)
                if line.session_id:
                    model_data[model]['sessions'].add(line.session_id.id)

            # Convert sets to counts
            for model in model_data:
                model_data[model]['session_count'] = len(model_data[model]['sessions'])
                del model_data[model]['sessions']

            total_sys = sum(d['systemtokens'] for d in model_data.values())
            total_in = sum(l.token_input for l in lines)
            total_out = sum(l.token_output for l in lines)
            sessions = len(set(l.session_id.id for l in lines))

            summary = self.create({
                'coworker_id': quest.id,
                'month': month,
                'total_sys_tokens': total_sys,
                'total_input_tokens': total_in,
                'total_output_tokens': total_out,
                'session_count': sessions,
                'model_breakdown': json.dumps(model_data),
                'monthly_cap_mtokens': quest.monthly_cap_mtokens,
                'budget_exhausted': quest.budget_exhausted,
            })
            objects.append({
                'model': 'ai.coworker.monthly_summary', 'id': summary.id,
                'role': 'created',
            })

        created = len(objects)
        _logger.info('Monthly summaries generated for %s: %d quests', month, created)
        return {
            'result': {
                'count': created,
                'summary': '%d summaries for %s' % (created, month),
            },
            'objects': objects,
        }

class AICoworkerAgent(models.Model):
    _name = 'ai.coworker.agent'
    _description = 'Quest Agent Assignment'
    _order = 'sequence asc'

    coworker_id = fields.Many2one('ai.coworker', required=True, ondelete='cascade')
    agent_id = fields.Many2one('ai.agent', required=True, string='Agent')
    sequence = fields.Integer(default=10)
    role = fields.Selection([
        ('member', 'Member'),
        ('leader', 'Leader'),
        ('observer', 'Observer'),
        ('on_demand', 'On Demand'),
    ], default='member', string='Role',
        help='Role of this agent within the quest.')
    is_auto_created = fields.Boolean(
        'Auto-created', default=False,
        help='True if this agent was created automatically by the quest.')

    # ── Hårda datablock (agent-memory-governance: per-par) ──
    block_personal = fields.Boolean(
        'Block Personal', default=False,
        help='Hard block: personal memory NEVER reaches this agent (within this '
             'AI Coworker). Not negotiable by the supervisor.')
    block_company = fields.Boolean('Block Company', default=False)
    block_coworker = fields.Boolean('Block Coworker Memory', default=False)
    level_personal = fields.Selection(
        [('L0', 'L0'), ('L1', 'L1'), ('L2', 'L2'), ('L3', 'L3')],
        string='Personal Level', help='Empty = inherit from the AI Coworker.')
    level_company = fields.Selection(
        [('L0', 'L0'), ('L1', 'L1'), ('L2', 'L2'), ('L3', 'L3')],
        string='Company Level', help='Empty = inherit from the AI Coworker.')
    level_coworker = fields.Selection(
        [('L0', 'L0'), ('L1', 'L1'), ('L2', 'L2'), ('L3', 'L3')],
        string='Coworker Level', help='Empty = inherit from the AI Coworker.')

    def _effective_level(self, scope):
        """Kopplingens effektiva nivå för scope (tom = ärv från coworker)."""
        level_field = 'level_%s' % scope
        own = getattr(self, level_field, None)
        if own:
            return own
        return self.coworker_id.memory_level or 'L1'

    def _blocked(self, scope):
        """True om scopen är hårt blockerad för denna koppling."""
        return bool(getattr(self, 'block_%s' % scope, False))
    orchestration_mode = fields.Selection(
        related='coworker_id.orchestration_mode', string='Orchestration Mode',
        store=False, readonly=True,
        help='Inherited from the coworker — to hide the role column in team modes.')

    # Modell-override per koppling (coworker-agent-model). Tomt = ärv
    # agentens model_id. Läses via _effective_model() — aldrig agent.model_id
    # direkt på en uppslagsplats.
    agent_model_id = fields.Many2one(
        'ai.model', string='Model',
        help='Model override for this coworker ↔ agent connection. '
             'Empty = inherit the agent\'s own model_id.')
    agent_tools_display = fields.Char(
        'Tools', compute='_compute_agent_display', store=False,
        help='Comma-separated tool names of the assigned agent.')
    agent_memories_display = fields.Char(
        'Memories', compute='_compute_agent_display', store=False,
        help='Comma-separated memory names of the assigned agent.')

    def _effective_model(self):
        """Kopplingens effektiva modell: override → agentens model_id.

        Tom recordset när varken override eller agentmodell är satt —
        anroparen faller då tillbaka på default-kedjan.
        """
        self.ensure_one()
        return self.agent_model_id or self.agent_id.model_id

    @api.depends('agent_id.tool_ids.name', 'agent_id.memory_ids.memory_id.name')
    def _compute_agent_display(self):
        for rec in self:
            tools = rec.agent_id.tool_ids.mapped('name')
            # `rag_memory_ids` (ai.memory.agent_id) är borta sedan
            # 18.0.2.0.23 — kolumnen lästes av ingen kod och var en andra
            # sanning om samma relation som ai.agent.memory.
            memories = rec.agent_id.memory_ids.mapped('memory_id.name')
            rec.agent_tools_display = ', '.join([t for t in tools if t])
            rec.agent_memories_display = ', '.join(
                [m for m in memories if m])

    @api.model_create_multi
    def create(self, vals_list):
        records = super(AICoworkerAgent, self).create(vals_list)
        for rec in records:
            quest = rec.coworker_id
            if quest._get_effective_orchestration_mode() == 'buzz' and quest.channel_id:
                rec.agent_id._ensure_partner()
                quest.channel_id.ai_agent_ids = [(4, rec.agent_id.id)]
                quest.channel_id._sync_ai_agent_members()
        return records

    def unlink(self):
        for rec in self:
            quest = rec.coworker_id
            agent = rec.agent_id
            if quest.channel_id and agent in quest.channel_id.ai_agent_ids:
                quest.channel_id.ai_agent_ids = [(3, agent.id)]
                # Remove partner from channel members if not used by another buzz quest in same channel
                if agent.partner_id:
                    other_buzz_assignments = self.search([
                        ('agent_id', '=', agent.id),
                        ('coworker_id.channel_id', '=', quest.channel_id.id),
                        ('id', '!=', rec.id),
                    ])
                    if not other_buzz_assignments:
                        member = self.env['discuss.channel.member'].sudo().search([
                            ('channel_id', '=', quest.channel_id.id),
                            ('partner_id', '=', agent.partner_id.id),
                        ], limit=1)
                        if member:
                            member.unlink()
        return super(AICoworkerAgent, self).unlink()

    def action_dismiss_auto_agent(self):
        """Remove an auto-created agent from this quest and delete it if unused."""
        for rec in self:
            if not rec.is_auto_created:
                raise UserError(_('Only auto-created agents can be dismissed.'))
            agent = rec.agent_id
            rec.unlink()
            # Delete agent if it has no other quest assignments
            if not self.env['ai.coworker.agent'].search_count([('agent_id', '=', agent.id)]):
                agent.sudo().unlink()
        return {'type': 'ir.actions.act_window_close'}


def _run_learn_in_env(dbname, quest_id, session_id):
    """Kör _learn_from_session i bakgrunden med EGEN DB-cursor/env.

    stream.py:s tidigare tråd använde requestens recordset efter att
    requesten avslutats → stängd cursor → tyst krasch ('Task was destroyed
    but it is pending'). Här skapas en färsk environment per tråd.
    """
    try:
        from odoo.api import Environment
        from odoo.modules.registry import Registry
        registry = Registry(dbname)
        with registry.cursor() as cr:
            env = Environment(cr, SUPERUSER_ID, {})
            quest = env['ai.coworker'].browse(quest_id)
            session = env['ai.coworker.session'].browse(session_id)
            if quest.exists() and session.exists():
                quest._learn_from_session(session)
    except Exception as e:
        _logger.warning('Background learning failed: %s', e)


def _run_coworker_nested(dbname, coworker_id, prompt, system_prompt=None,
                         force_model=None, force_agent=None, session_id=None,
                         history=None, interrupt_handler=None, uid=None,
                         context=None, context_injection=None,
                         commit_checkpoint=None):
    """Kör coworker.run() i en dedikerad tråd med egen DB-cursor/env.

    Nested-loop guard (2026-08-31): när run() anropas inifrån en redan
    körande asyncio-loop (t.ex. en AI-session via /ai/stream eller en
    odoo_call_method från ett verktyg) kan vi inte starta en ny event loop
    i samma tråd ("Cannot run the event loop while another loop is
    running"). Samma mönster som _run_learn_in_env — tråden skapar en färsk
    Registry-cursor + Environment så verktygen får en giltig env/cursor.
    """
    from odoo.api import Environment
    from odoo.modules.registry import Registry
    registry = Registry(dbname)
    with registry.cursor() as cr:
        env = Environment(cr, uid or SUPERUSER_ID, context or {})
        coworker = env['ai.coworker'].browse(coworker_id)
        session = (env['ai.coworker.session'].browse(session_id)
                   if session_id else None)
        return coworker.run(
            prompt, system_prompt=system_prompt, force_model=force_model,
            force_agent=force_agent, session=session, history=history,
            interrupt_handler=interrupt_handler,
            context_injection=context_injection,
            commit_checkpoint=commit_checkpoint)
