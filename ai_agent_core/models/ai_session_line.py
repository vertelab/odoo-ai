# -*- coding: utf-8 -*-
"""
ai.coworker.session.line — Individual messages within a thread.

Each line represents one message in a conversation thread.
"""
from odoo import models, fields, api
from datetime import timedelta

#: Teckentak för listvyns förhandsvisning (`content_preview`).
#: 120 valdes för att rymmas i en normal listcell — CSS:ens egen
#: `text-truncate` ger annars en andra klippunkt, och två olika
#: klippunkter ser ut som en bugg.
PREVIEW_LENGTH = 120

#: Cache för `_lookup_tool_id`: {(dbname, uid): {tool_name: tool_id|False}}.
#: Per process, nycklad per databas+användare. Se metoden för varför.
_TOOL_ID_CACHE = {}


class AICoworkerSessionLine(models.Model):
    _name = 'ai.coworker.session.line'
    _description = 'Session Message Line'

    # Teckentaket för listvyns förhandsvisning ligger som modulkonstant
    # (PREVIEW_LENGTH nedanför importen), inte som klassattribut: `%`-formen i
    # fältets `help` och compute-metodens kropp läser namnet vid modulnivå.
    _order = 'session_id, sequence asc'

    # Index som Odoo inte kan deklarera på ett fält (sammansatta eller
    # uttrycksbaserade) skapas här (coworker-form-performance D5). Samma väg som
    # ai.okf.concept._auto_init använder för sina SQL-funktioner: `checkmodule
    # --init` kör INTE migrationsfiler, så en färsk databas får annars indexen
    # först vid nästa `--update`. Migration 18.0.1.335 lägger dem på befintliga
    # databaser; båda vägarna är idempotenta (IF NOT EXISTS).
    _PERF_INDEXES = (
        # Månads-/dags-/veckosumman filtrerar på create_date och grupperar på
        # coworker_id. Utan dessa väljer Postgres två-värdes-indexet på
        # `informative` och läser alla rader (mätt: 186 ms, 15 912 bortfiltrerade).
        ('ai_coworker_session_line_coworker_create_idx',
         '(coworker_id, create_date)'),
        ('ai_coworker_session_line_create_date_idx',
         '(create_date)'),
        # Dedup-uppslagningen (pi-message-persist-dedup): session + hash.
        ('ai_coworker_session_line_session_hash_idx',
         '(session_id, content_hash)'),
    )

    def _auto_init(self):
        res = super()._auto_init()
        self._ensure_perf_indexes()
        return res

    @api.model
    def _ensure_perf_indexes(self):
        """Skapa de index som prestandafrågorna kräver (idempotent)."""
        cr = self.env.cr
        for name, columns in self._PERF_INDEXES:
            cr.execute(
                'CREATE INDEX IF NOT EXISTS %s ON %s %s' % (
                    name, self._table, columns))
    # B2: sekvensen är ORDNING, inte identitet — och ordningen måste vara
    # entydig. `_next_session_sequence` läser max och skriver max+1 utan lås,
    # så två samtidiga skrivningar i samma session kunde få samma sekvens
    # (dubblettraden i session 18204). Utan constraint kan historiken inte
    # sorteras deterministiskt, och `_build_history_from_lines` kan para fel
    # assistant-rad med fel verktygsspår.
    #
    # Migrationen i migrations/18.0.1.334 städar befintliga dubbletter FÖRE
    # denna constraint läggs på — annars faller ALTER TABLE och hela
    # uppgraderingen rullas tillbaka.
    _sql_constraints = [
        ('session_sequence_uniq',
         'UNIQUE(session_id, sequence)',
         'The sequence must be unique within a session.'),
    ]

    session_id = fields.Many2one(
        'ai.coworker.session', required=True, ondelete='cascade',
        string='Thread', index=True,
    )
    # Coworker lagras på raden (coworker-form-performance D2) — samma mönster
    # som ai.coworker.error använder sedan tidigare. Utan den här kolumnen
    # måste varje budgetfråga joina sessionen, och depends-kedjan blir två led
    # (`session_ids.session_line_ids`) vilket tvingar Odoo att materialisera
    # varje rad som ORM-objekt innan compute ens börjar.
    coworker_id = fields.Many2one(
        'ai.coworker', string='AI Coworker',
        related='session_id.coworker_id', store=True, index=True)
    # Vilken agent/roll/skill/tool som producerade denna rad — för spårning
    # per agent & modell samt smartknappar från ai.agent/ai.tool/ai.skill.
    agent_id = fields.Many2one('ai.agent', string='Agent', index=True,
        help='The agent that produced this line, when it is KNOWN: on '
             'delegation, or when the coworker has exactly one active agent. '
             'EMPTY means the agent is unknown (e.g. a coworker with several '
             'agents and no delegation) — it is never defaulted to "the '
             'first agent", because that would look like data.')
    skill_ids = fields.Many2many(
        'ai.skill', 'ai_session_line_skill_rel', 'line_id', 'skill_id',
        string='Skills',
        help='The skills that were actually injected into the prompt for this '
             'turn. A turn can carry several (the injection ranks up to 3). '
             'EMPTY means either "no skills were injected" or "this path does '
             'not report them" — never "we picked the first one". On the Pi '
             'path Odoo does not build the prompt and therefore does not know '
             'which skills Pi loaded; the field is left empty rather than '
             'filled with the coworker skill catalogue.')
    tool_id = fields.Many2one('ai.tool', string='Tool', index=True,
        help='The tool that was called, on tool lines. Filled from tool_name '
             'against ai.tool when the line is created, so ai.tool can list '
             'its messages. EMPTY when the tool name is not in the ai.tool '
             'register (e.g. a Pi-local tool) — the line is still written.')
    sequence = fields.Integer('Order', default=10)
    role = fields.Selection([
        ('user', 'User'),
        ('assistant', 'Assistant'),
        ('tool', 'Tool'),
        ('system', 'System'),
    ], required=True, default='user')
    # Innehålls-hash för dedup (pi-message-persist-dedup D1). Pi skickar hela
    # sin messages[] vid varje anrop; samma post får bara ge en rad. Hashen
    # gör uppslagningen till en punktfråga i stället för en genomgång av
    # sessionens alla rader (mätt: 34 866 rader i en session).
    content_hash = fields.Char(
        'Content Hash', size=32, index=True, readonly=True,
        help='md5 of role|tool_call_id|content. Used to dedupe Pi posts — the '
             'same post must yield only one line per session.')
    content = fields.Text('Message Content')
    # Förhandsvisning för LISTVYN (session-line-compact-list):
    # `content` är Text, och Odoo 18:s list-renderare ger text-fält
    # `white-space: pre-wrap` — en rad med 2 000 tecken blir 30-40 visuella
    # rader. Cellens `text-truncate()` biter inte mot `pre-wrap`, så
    # klippningen måste ske i värdet. Första raden, klippt till
    # PREVIEW_LENGTH tecken. Icke-lagrat: `content` är append-only och
    # ändras aldrig, så ett lagrat värde hade bara krävt en migrering.
    # Hela texten finns kvar i `content` och visas i formuläret.
    content_preview = fields.Char(
        'Preview', compute='_compute_content_preview', store=False,
        help='First line of the message, cut at %d characters with an '
             'ellipsis. A list-view projection only — the full text is in '
             '`Message Content` and in the form view.' % PREVIEW_LENGTH)
    reasoning = fields.Text('Reasoning',
        help='The model reasoning text (reasoning_content/reasoning) produced '
             'before this message; kept for review without being shown in '
             'the answer.')
    debug_info = fields.Text('Debug/Reasoning',
        help='The agent reasoning/narration (not shown in the answer to the '
             'user, but stored here for review).')
    source_urls = fields.Text('Source URLs',
        help='URLs the agent used (one per line).')
    tool_calls = fields.Text('Tool Calls (JSON)')
    tool_name = fields.Char('Tool Name')
    tool_call_id = fields.Char('Tool Call ID', index=True,
        help="OpenAI's tool_call_id for tool lines. Paired with the assistant "
             "line's tool_calls[].id so the history can be sent back to the "
             'provider in a valid format. Without it, strict providers (e.g. '
             'deepseek) reject the whole call with 422 "missing field '
             'tool_call_id".')
    token_input = fields.Integer('Input Tokens', default=0)
    token_output = fields.Integer('Output Tokens', default=0)
    # ── Per-varv-räkning (webui-show-work-again 4.1) ────────────────────
    # En tur som gör flera verktygsrundor skickar HELA historiken igen vid
    # varje varv, så `token_input` är en summa över varv — inte en enda
    # prompt. Åtta rundor à ~13k ger ~104k, vilket ser orimligt ut som ett
    # ensamt tal (mätt: session 27953, `token_input = 104 437`).
    #
    # Siffran är korrekt som debiteringsunderlag och rörs inte. Dessa två
    # fält bär UPPDELNINGEN, så talet går att förstå: hur många varv turen
    # gjorde och vad varje varv kostade i input.
    rounds = fields.Integer('Rounds', default=0,
        help='Number of LLM rounds in the turn. 1 = answered directly without '
             'tools. Each round resends the whole history, so token_input is '
             'the sum over those rounds.')
    round_inputs = fields.Text('Input per varv',
        help='Comma-separated input tokens per round, in order. The sum equals '
             'token_input. Empty for lines written before 2026-11-06.')

    # ── Per-turn timing (form fields the view already referenced) ────────
    # views/ai_session_views.xml has referenced these three since ac42d816
    # while no field existed on the model, so every `-u ai_agent_core`
    # aborted with:
    #     ParseError: Field "first_token_seconds" does not exist
    # Adding the fields is the smaller change: the view is the interface the
    # numbers are meant to be read through, and 0 means "not measured" — the
    # view hides the row when the value is 0, so an unmeasured turn does not
    # look like a fast one.
    first_token_seconds = fields.Float(
        'First Token (s)', digits=(12, 3), default=0.0,
        help='Seconds from the request until the first streamed token. '
             '0 = not measured.')
    longest_gap_seconds = fields.Float(
        'Longest Gap (s)', digits=(12, 3), default=0.0,
        help='Longest pause between two streamed tokens in the turn. '
             '0 = not measured.')
    stream_seconds = fields.Float(
        'Stream Duration (s)', digits=(12, 3), default=0.0,
        help='Total streaming duration of the turn, in seconds. '
             '0 = not measured.')

    # Systemtoken tracking
    model_real = fields.Char('Model Used',
        help='The actual model name returned by the provider (e.g. claude-sonnet-4-20250514)')
    sys_multiplier = fields.Float('System Token Multiplier', default=1.0,
        help='Multiplier from ai.model at the time this line was created')
    token_sys = fields.Integer('Systemtokens', compute='_compute_token_sys', store=True,
        help='BILLING BASIS: (token_input + token_output) x sys_multiplier. '
             'Includes the Vertel margin — this is what the customer is '
             'charged, NOT a cost. The actual cost in USD sits on the line '
             'cost_usd. The two are never merged.')

    # ── Utfall per rad (utfall-och-tokenmatning) ────────────────────────
    # Radens eget utfall. `TokenEvent`/`ChatResponse` bär redan
    # `finish_reason` — det nådde tidigare aldrig raden. `interrupted`
    # markerar en tur som avbröts mitt i strömmen (prefixet bevaras).
    finish_reason = fields.Selection([
        ('stop', 'Stop'),
        ('length', 'Length'),
        ('tool_calls', 'Tool Calls'),
        ('content_filter', 'Content Filter'),
        ('refusal', 'Refusal'),
        ('max_rounds', 'Max Rounds'),
        ('max_tokens', 'Max Tokens'),
        ('timeout', 'Timeout'),
        ('cancelled', 'Cancelled'),
        ('error', 'Error'),
        ('idle', 'Idle'),
        ('closed', 'Closed'),
        ('interrupted', 'Interrupted'),
        ('new_session', 'New Session'),
    ], string='Finish Reason',
        help='Why this line turn/step ended. Same vocabulary as the session '
             'finish_reason.')
    interrupted = fields.Boolean('Interrupted', default=False,
        help='True when the turn was interrupted mid-stream and the delivered '
             'prefix was preserved.')

    # ── Kostnad och osäkerhet (utfall-och-tokenmatning) ────────────────
    # Ögonblicksbilder från ai.model vid radens skapande — samma mönster
    # som sys_multiplier. `token_sys` är DEBITERINGSGRUND (inkl. marginal);
    # `cost_usd` är FAKTISK kostnad. De slås aldrig ihop.
    cost_input_1k = fields.Float('Input Cost per 1K', digits=(12, 8),
        help='Modellens input-pris per 1K tokens vid radens skapande.')
    cost_output_1k = fields.Float('Output Cost per 1K', digits=(12, 8),
        help='Modellens output-pris per 1K tokens vid radens skapande.')
    cached_tokens = fields.Integer('Cached Tokens', default=0,
        help='Number of input tokens that were cache hits (cheaper).')
    usage_reported = fields.Boolean('Usage Reported', default=True,
        help='False when the provider did not report token usage. Separates '
             '"no tokens" from "we do not know" — an unmeasured line must not '
             'look free.')
    cost_usd = fields.Float('Cost (USD)', compute='_compute_cost_usd',
        store=True, digits=(16, 8),
        help='Actual cost in USD: (in - cached)/1000 x cost_input_1k '
             '+ out/1000 x cost_output_1k. Unmeasured (0) when '
             'usage_reported=False.')

    def _compute_content_preview(self):
        """Första raden av `content`, klippt till PREVIEW_LENGTH tecken.

        Ordningen är viktig: FÖRST första raden, SEDAN teckentaket. Ett
        flerradigt meddelande ska inte bli "första 120 tecken inklusive
        radbrytningar" — det läses som en mening som slutar mitt i.

        En rad som bara innehåller blanksteg ger tom sträng: ett tomt
        meddelande ska se tomt ut, inte som ett mellanslag. Aldrig ett
        undantag — en listcell får inte fälla vyn.
        """
        for r in self:
            text = (r.content or '').strip()
            first_line = text.split('\n', 1)[0].strip()
            if len(first_line) > PREVIEW_LENGTH:
                r.content_preview = first_line[:PREVIEW_LENGTH - 1] + '…'
            else:
                r.content_preview = first_line

    @api.depends('token_input', 'token_output', 'cached_tokens',
                 'cost_input_1k', 'cost_output_1k', 'usage_reported')
    def _compute_cost_usd(self):
        for line in self:
            if not line.usage_reported:
                # Omätt är inte 0 — lämna utan värde så aggregat kan skilja dem.
                line.cost_usd = 0.0
                continue
            billed_input = max((line.token_input or 0) - (line.cached_tokens or 0), 0)
            line.cost_usd = (
                billed_input / 1000.0 * (line.cost_input_1k or 0.0)
                + (line.token_output or 0) / 1000.0 * (line.cost_output_1k or 0.0)
            )

    # ── Tidsmått per tur (kanalprestanda D1) ────────────────────────────
    # Måtten bor på assistentraden — den enda raden som skapas exakt en gång
    # per tur i ALLA kanaler. På sessionen skulle varje tur skriva över
    # föregående (precis vad `end_date` redan gör).
    #
    # `0` betyder EJ TILLÄMPLIGT/INTE MÄTT — inte "snabb". En synkron kanal
    # (DM, webhook, cron) har inget första tecken att tidsätta och skriver 0;
    # att skriva den totala tiden i TTFT-fältet vore en lögn som gör att DM
    # ser ut att ha perfekt TTFT i varje aggregering (kanalprestanda D4).
    # Aggregeringar som vill ha strömdata filtrerar på `> 0`.
    #
    # Total väggklocka kräver inget fält: user-radens `create_date` →
    # assistentradens `create_date` (båda `_log_access`, indexerade).
    first_token_seconds = fields.Float(
        'Time to first token (s)', readonly=True, default=0.0,
        digits=(12, 3),
        help='Seconds from the turn starting to the first content event — '
             'INCLUDING reasoning. A thinking model therefore looks fast here '
             'while the user is still waiting. Use first_visible_token_seconds '
             'for what the user actually saw. 0 = not applicable (the '
             'channel does not stream) or not measured. An upper bound: '
             'the stamp is taken when the chunk consumer sees the event, '
             'which is what the user waits for.')
    # Tiden användaren upplever som "inget händer" innan agenten börjar
    # arbeta. `first_token` fångar den INTE: en tur som resonerar i 45 s och
    # sedan anropar ett verktyg har samma TTFT som en som svarar direkt,
    # medan hela väntan hamnar i `longest_gap` utan förklaring (mätt:
    # session 28674 — 37,6 s gap, 2,7 s TTFT). 0 = inget verktygsanrop i
    # turen (inte "snabbt").
    first_visible_token_seconds = fields.Float(
        'Time to first visible token (s)', readonly=True, default=0.0,
        digits=(12, 3),
        help='Seconds from the turn starting to the first TOKEN event — the '
             'first thing the user actually sees. Differs from '
             'first_token_seconds when the model reasons before answering '
             '(session 28674: 2.7 s to the first event, ~40 s to the first '
             'visible character). 0 = the turn produced no visible answer '
             '(reasoning only) or was not measured.')
    first_tool_seconds = fields.Float(
        'Time to first tool call (s)', readonly=True, default=0.0,
        digits=(12, 3),
        help='Seconds from the turn starting to the model declaring its '
             'first tool call. 0 = the turn made no tool call, or the '
             'channel does not stream.')
    longest_gap_seconds = fields.Float(
        'Longest gap (s)', readonly=True, default=0.0,
        digits=(12, 3),
        help='The longest continuous silence between two consecutive '
             'content events during the turn. 0 = not applicable or not '
             'measured.')
    stream_seconds = fields.Float(
        'Streaming time (s)', readonly=True, default=0.0,
        digits=(12, 3),
        help='Seconds from the first to the last content event. 0 = not '
             'applicable (the channel does not stream) or not measured.')

    # ── Informativa rader (utfall-och-tokenmatning) ────────────────────
    # Rader som bär spårbarhet men INTE ska räknas i budgeten (t.ex.
    # per-agent-tokens från supervisor/konsensus, där den aggregerade
    # totalen redan bokförts på sessionen). Utan denna flagga dubbelräknar
    # _compute_session_line_count dessa rader.
    # NOT NULL med default false (coworker-form-performance D4): flaggan bär
    # ingen tredje betydelse. Historiskt fanns NULL-rader som Python räknade
    # som false men SQL exkluderade — två semantiker för samma fråga.
    # Migration 18.0.1.335 backfillar dem; create()/write() normaliserar
    # None → False så inget nytt NULL kan uppstå.
    informative = fields.Boolean('Informative', default=False, index=True,
        help='True = the line is traceability but is NOT counted in the budget '
             'or burn rate.')

    @api.depends('token_input', 'token_output', 'sys_multiplier')
    def _compute_token_sys(self):
        for line in self:
            line.token_sys = int((line.token_input + line.token_output) * line.sys_multiplier)

    # ── Append-only (improve-ai-coworker-memory-and-tools 1.5) ──────────
    # Sessionsrader är granskningsbara och får inte skrivas över eller
    # raderas under sessionens livstid. Endast rena lifecycle-/metadatafält
    # får uppdateras (t.ex. agent_id/tool_id som kan fyllas i efteråt vid
    # specialist-delegation). Innehåll och roll är immutabla.
    #
    # Utfalls-/kostnadsfälten (finish_reason, interrupted, cost_*, cached_tokens,
    # usage_reported, informative) är metadata och får uppdateras — de tillhör
    # livscykeln, inte innehållet.
    _IMMUTABLE_FIELDS = frozenset({
        'session_id', 'role', 'content', 'tool_calls', 'tool_name',
        'sequence', 'token_input', 'token_output', 'model_real',
        'sys_multiplier', 'reasoning', 'debug_info', 'source_urls',
    })

    # PostgreSQL kan inte lagra NUL (0x00) i text — hela INSERT:en faller på
    # "A string literal cannot contain NUL (0x00) characters".
    # _persist_pi_messages sväljer felet med en varning, så symptomet blev
    # tyst: sessionshistoriken tappades (ledningssystem 2026-10-07, 180 ggr).
    # Verktygsutdata (binära filhuvuden, terminalfångst) kan innehålla NUL.
    # Sanera därför ALLA strängvärden, inte bara `content` — annars återkommer
    # felet på nästa textfält.
    @api.model
    def _strip_nul(self, vals):
        cleaned = None
        for fname, value in vals.items():
            if isinstance(value, str) and '\x00' in value:
                if cleaned is None:
                    cleaned = dict(vals)
                cleaned[fname] = value.replace('\x00', '')
        return cleaned if cleaned is not None else vals

    @api.model
    def _normalize_informative(self, vals):
        """`informative=None` lagras som False (kolumnen är NOT NULL)."""
        if vals.get('informative', False) is None:
            vals = dict(vals, informative=False)
        return vals

    @api.model
    def _content_hash(self, vals):
        """md5 av role|tool_call_id|content — dedup-nyckeln (D1)."""
        import hashlib
        raw = '|'.join([
            str(vals.get('role') or ''),
            str(vals.get('tool_call_id') or ''),
            str(vals.get('content') or ''),
        ])
        return hashlib.md5(raw.encode('utf-8')).hexdigest()

    @api.model
    def _with_content_hash(self, vals):
        """Sätt content_hash om det inte redan är satt."""
        if vals.get('content_hash'):
            return vals
        return dict(vals, content_hash=self._content_hash(vals))

    # ── Attribuering (session-line-dimensions 1.1/1.2) ─────────────────
    # `tool_id` fylls här, inte i de tre anropsställena: en plats fångar
    # alla vägar, även framtida (design D3). Fältet är metadata — det
    # påverkar ingen budget (se specen utfall-och-tokenmatning).
    #
    # Uppslaget cachas per request: `create()` är het väg (mätt: 34 866
    # rader i en session), och en fråga per verktygsrad hade varit en
    # N+1 mot en tabell som ändras en gång i veckan.
    @api.model
    def _lookup_tool_id(self, tool_name):
        """Slå upp `ai.tool` på namn. False när verktyget inte är känt.

        Ett okänt verktyg (Pi-lokalt, tredjepart) är inte ett fel: raden
        skrivs ändå, med tomt `tool_id`. Att gissa vore värre än tomt.

        Cachen är per `env` (dvs per transaktion/request) och nycklas på
        `env.cr.dbname + env.uid` så två samtidiga användare inte delar
        uppslag. `ai.tool` ändras när en modul installeras, inte under en
        turs skrivning — en request-livstid är rätt fönster.
        """
        name = (tool_name or '').strip()
        if not name:
            return False
        key = (self.env.cr.dbname, self.env.uid)
        cache = _TOOL_ID_CACHE.get(key)
        if cache is None:
            cache = {}
            _TOOL_ID_CACHE[key] = cache
        if name not in cache:
            try:
                tool = self.env['ai.tool'].sudo().search(
                    [('name', '=', name)], limit=1)
                cache[name] = tool.id or False
            except Exception:
                # Uppslaget får aldrig fälla turen.
                return False
        return cache[name]

    @api.model
    def _with_tool_id(self, vals):
        """Sätt `tool_id` på verktygsrader när det inte redan är satt."""
        if vals.get('role') != 'tool' or vals.get('tool_id'):
            return vals
        tool_id = self._lookup_tool_id(vals.get('tool_name'))
        if not tool_id:
            return vals
        return dict(vals, tool_id=tool_id)

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([
            self._with_tool_id(
                self._with_content_hash(
                    self._strip_nul(self._normalize_informative(v))))
            for v in vals_list])

    def write(self, vals):
        """Tillåt endast metadatafält — innehållet är append-only."""
        blocked = set(vals) & self._IMMUTABLE_FIELDS
        if blocked:
            from odoo.exceptions import UserError
            raise UserError(
                'Session lines are append-only; cannot modify %s. '
                'Create a new line instead.' % sorted(blocked))
        return super().write(
            self._strip_nul(self._normalize_informative(vals)))

    def _enrich_from_client(self, vals):
        """Berika en server-skriven rad med klientens metadata.

        Enda legitima vägen runt append-only-skyddet (webui-show-work-again
        5.3): servern skriver turens rad först (content, reasoning, tokens),
        och klientens POST får fylla på de fält servern inte hade —
        `debug_info`, `source_urls`, `tool_calls`.

        Skyddet finns för att INNEHÅLLET inte får skrivas om: `content`,
        `role`, tokens. Den här metoden rör bara metadata, och bara fält som
        är tomma på raden — den kan därför aldrig skriva över något servern
        redan satt, och aldrig nolla något.

        Anropas av `ai.coworker.session._save_client_response`. Använd den
        inte för att ändra innehåll; då är `create()` rätt väg.
        """
        allowed = {'debug_info', 'source_urls', 'tool_calls'}
        safe = {}
        for fname, value in (vals or {}).items():
            if fname not in allowed:
                continue
            if not value:
                continue
            if (getattr(self, fname) or '').strip():
                continue  # serverns värde vinner — aldrig överskrivning
            safe[fname] = value
        if not safe:
            return False
        return super(AICoworkerSessionLine, self).write(
            self._strip_nul(safe))

    def unlink(self):
        """Sessionsrader får inte raderas (append-only, granskningsbart)."""
        from odoo.exceptions import UserError
        raise UserError(
            'Session lines are append-only and cannot be deleted.')

    # ── Spåret på raden (session-observability) ─────────────────────────
    # Konversationen säger VAD som sades; dessa två samlingar säger VAD SOM
    # GJORDES. De är One2many (inte related) eftersom en rad kan ha flera
    # körningar och flera verktygsanrop, och de skrivs av spår-vägen
    # (`_trace_tool_calls` / `_write_agent_run`) — inte av `line.create`.
    #
    # ⚠ De påverkar INGEN budget: `informative`-regeln och
    # `_token_totals` läser bara radens egna tokenfält.
    agent_run_ids = fields.One2many(
        'ai.coworker.session.agent_run', 'line_id',
        string='Agent Runs', readonly=True)
    tool_call_ids = fields.One2many(
        'ai.coworker.session.tool_call', 'line_id',
        string='Tool Calls', readonly=True)
    # Gateway-måtten bor på sessionen men nås från meddelandet (Gateway-
    # fliken). `related` här är rätt plats: vyn kan då läsa dem som vanliga
    # fält på raden, och de är alltid i synk med sessionen.
    gateway_session_id = fields.Char(
        related='session_id.gateway_session_id', string='Gateway Session ID',
        readonly=True)
    bifrost_cost = fields.Float(
        related='session_id.bifrost_cost', string='Gateway Cost (USD)',
        readonly=True)
    bifrost_retries = fields.Integer(
        related='session_id.bifrost_retries', string='Gateway Retries',
        readonly=True)
    bifrost_fallbacks = fields.Integer(
        related='session_id.bifrost_fallbacks', string='Gateway Fallbacks',
        readonly=True)
    bifrost_synced_at = fields.Datetime(
        related='session_id.bifrost_synced_at', string='Gateway Synced',
        readonly=True)

    # ── Token-totaler (coworker-form-performance D1) ─────────────────────
    # EN grupperad fråga för alla perioder som formuläret frågar efter.
    # Tidigare hade fyra computes var sin Python-loop över alla rader, vilket
    # gjorde formulärladdningen 27 s för en medarbetare med 225 774 rader.

    @api.model
    def _token_totals(self, coworker_ids, month_start, day_start, week_start):
        """Σ token_sys per medarbetare och period, ur en `_read_group`.

        Returnerar ``{coworker_id: {'month': int, 'day': int,
        'week_by_day': {date: int}}}``.

        * ``month``      — summan från ``month_start`` (kalendermånad)
        * ``day``        — summan för ``day_start`` (kalenderdag)
        * ``week_by_day`` — per dag från ``week_start`` (burn rate)

        Endast icke-informativa rader räknas (utfall-och-tokenmatning).
        ``informative`` är NOT NULL sedan 18.0.1.335, så ``= false`` täcker
        även de historiska rader som tidigare var NULL — samma summa som den
        gamla Python-loopen gav.

        Datumgränserna jämförs på Python-datum. Odoos ``create_date:day``
        grupperar i användarens tidszon, medan den gamla loopen läste
        ``create_date.date()`` (UTC). Samma dag som nuvarande kod räknar.
        """
        ids = [int(c) for c in (coworker_ids or []) if c]
        totals = {
            cid: {'month': 0, 'day': 0, 'week_by_day': {}}
            for cid in ids
        }
        if not ids:
            return totals
        groups = self._read_group(
            [('coworker_id', 'in', ids),
             ('informative', '=', False),
             ('create_date', '>=', week_start)],
            ['coworker_id', 'create_date:day'],
            ['token_sys:sum'],
        )
        for coworker, day, token_sys in groups:
            if not coworker or not day:
                continue
            # `create_date:day` ger en datetime (midnatt) — jämför på datum,
            # samma som den gamla loopen gjorde med `create_date.date()`.
            day = day.date() if hasattr(day, 'date') else day
            bucket = totals.setdefault(
                coworker.id,
                {'month': 0, 'day': 0, 'week_by_day': {}})
            amount = int(token_sys or 0)
            bucket['week_by_day'][day] = (
                bucket['week_by_day'].get(day, 0) + amount)
            if day >= month_start:
                bucket['month'] += amount
            if day >= day_start:
                bucket['day'] += amount
        return totals

    @api.model
    def _tokens_since(self, days=30, extra=(), create_field='create_date'):
        """Summa token_input+token_output för rader yngre än `days`, som valfritt
        matchar `extra`-domänvillkor. Används av smartknappar på ai.model/
        ai.agent/ai.tool/ai.skill för att visa senaste månadens tokenförbrukning.
        """
        since = fields.Datetime.now() - timedelta(days=max(days, 1))
        domain = [(create_field, '>=', since)] + list(extra)
        rows = self.search(domain)
        return sum((r.token_input or 0) + (r.token_output or 0) for r in rows)

    @api.model
    def _tokens_this_month(self, extra=(), create_field='create_date'):
        """Summa token_input+token_output för innevarande KALENDERmånad (1:a → nu),
        som valfritt matchar `extra`. Matchar budget-semantiken (monthly_cap).
        """
        from datetime import datetime as _dt
        now = _dt.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        domain = [(create_field, '>=', month_start)] + list(extra)
        rows = self.search(domain)
        return sum((r.token_input or 0) + (r.token_output or 0) for r in rows)
