# -*- coding: utf-8 -*-
"""
SSE Streaming Controller for AI.Quest responses.

Token-by-token streaming via Server-Sent Events.
Uses real AIProvider + StreamingAgentLoop (no mock).
"""

import asyncio
import base64
import json
import logging
import re
import threading
import time
from html import escape

# Keepalive-tröskel för SSE-strömmen (webui-stream-feedback 4.1).
#
# Under en lång verktygskörning sänder loopen ingenting på flera sekunder —
# mätt 2026-11-05 tog sju webbsökningar 7–20 s. Utan livstecken ger klienten
# upp och visar "Anslutningen till AI-servern bröts" trots att servern
# arbetar. 10 s ligger under de idle-timeouts webbläsare och Caddy har.
KEEPALIVE_THRESHOLD = 10

from odoo import http, fields, api
from odoo.http import request, Response

# DSML-parser (DeepSeek kan skriva tool-anrop som text i content).
# Modulniva: anvands inuti nastlade generatorer, sa lokala importer i
# generate()/_stream() ar kansliga for anropsordning (UnboundLocalError).
from odoo.addons.ai_agent_core.core.dsml import (  # noqa: E402
    contains_dsml, parse_dsml, strip_dsml,
)

# ToolError: verktygen RETURNERAR den (i stallet for att kasta) — se
# _run_one i /ai/v1/tools/run. Vi behover klassen for att kunna kanna igen
# ett verktygsfel och satta is_error ratt.
from odoo.addons.ai_agent_core.core.tools import ToolError  # noqa: E402

# tool_history_triples: normaliserar (name, preview[, call_id])-poster fran
# AgentLoop. Importeras modulniva av samma skal som dsml ovan — den anvands
# inuti nastlade generatorer dar en lokal import ar kanslig.
from odoo.addons.ai_agent_core.core.loop import (  # noqa: E402
    tool_history_triples,
)

# Loggern måste finnas FÖRE import-blocken nedan: de loggar sina egna
# misslyckanden (A5), och en sen definition gav NameError vid import.
_logger = logging.getLogger(__name__)

# Import access control helper (quest-access-control change)
# Fånga ALLA undantag: vid tidig import (stream.py → ai_coworker → models)
# kan AssertionError uppstå (base_sparse_field ej laddad), vilket annars
# dödar hela controllers-paketet (openai_api/webhook/stream = /ai/* 404).
try:
    from odoo.addons.ai_agent_core.models.ai_coworker import _quest_is_accessible
except Exception as _qia_err:  # noqa: BLE001 — vid tidig import kan
    # base_sparse_field saknas (AssertionError), vilket annars dödar hela
    # controllers-paketet. Men utfallet måste synas: utan loggen blev A5
    # (TypeError → 500 i stället för 403) osynligt.
    _logger.warning(
        'Could not import _quest_is_accessible (%s: %s) — the quest access check is OFF until the module is fully loaded. /ai/stream answers 403 for quest-bound sessions.',
        type(_qia_err).__name__, _qia_err)
    _quest_is_accessible = None

# Import providers at module level so every handler (SSE stream, OpenAI API,
# webhook) can construct AIProvider without NameError.
try:
    from odoo.addons.ai_agent_core.core.provider import (
        ProviderFactory, get_default_provider, resolve_coworker_or_default)
except Exception:
    ProviderFactory = get_default_provider = None
    resolve_coworker_or_default = None


def _content_to_text(content):
    """Normalisera OpenAI content till ren text.

    Pi och andra OpenAI-klienter skickar content antingen som sträng
    eller som multimodal array (t.ex. [{'type': 'text', 'text': '...'}]).
    Session-lines och prompt-bygge kräver ren text — annars sparas
    dict-formatet som strängrepresentation i DB (bugg: content ser ut
    som "[{'type': 'text', 'text': '...'}]").
    """
    if isinstance(content, list):
        texts = [
            c.get('text', '') for c in content if c.get('type') == 'text'
        ]
        return '\n'.join(texts)
    return content or ''


# Rollmarkörer som Pi/opencode kan bädda in i ett user-meddelande när en
# (del)konversation skickas som kontext. Används av _clean_user_message
# för att plocka ut "det faktiska användarmeddelandet" ur svepet. Vi
# klipper vid ASSISTANT/system/tool-markörer (inte vid [User] — den tas
# bort separat i steg 3).
_ROLE_MARKER_RE = re.compile(
    r'\n?\s*\[\s*(?:Assistant tool calls|Assistant|System)\s*\]\s*:?\s*',
    re.IGNORECASE)


# #if VERSION <= "19.0"
# Spårningen (session-observability) finns bara på 18.0/19.0.
# 20.0-porten är en tidig kopia som aldrig fick den. Att ta bort den
# där eller villkora den är ett porteringsbeslut — p-filen bär
# skillnaden tills beslutet är taget.
def _trace_tool_calls(sess, tool_calls, results, agent_run=None,
                      executor='odoo', line=None, status='done'):
    """Skriv en `tool_call`-rad per exekverat verktyg (session-observability).

    EN källa för spårningen, delad av `/ai/v1/tools/run` (kör Odoo-verktyg)
    och `pi_trace`-persisteringen (Pi:s lokala verktyg) — annars kan de två
    vägarna glida isär i vilka fält de fyller.

    `tool_calls` är anropen som de kom in (OpenAI-format: `id`, `name`,
    `arguments`); `results` är svaren i samma ordning (`name`, `result`,
    `is_error` och eventuellt `_duration_ms`/`_args` från tools_run).

    Dedup på `tool_call_id`: samma anrop två gånger ger en rad (Pi skickar
    hela historiken varje tur). Rader utan id får ingen dedup-nyckel och
    skrivs därför bara när de bär ett id — annars skulle en tom sträng
    kollidera med sig själv i UNIQUE-constrainten.

    `status` (session-trace-durability): `'started'` när raden skrivs innan
    verktyget körs (`/tools/begin`), annars den slutstatus som resultatet
    ger. Skrivningen är en UPSERT med statusrank: en rad som redan nått ett
    slut får aldrig nedgraderas av en sen startrad.

    Returnerar antalet skapade rader. Kastar vid fel; anroparen fångar.
    """
    Trace = sess.env['ai.coworker.session.tool_call'].sudo()
    results = results or []
    created = 0
    for i, tc in enumerate(tool_calls or []):
        call_id = (tc.get('id') or tc.get('tool_call_id') or '').strip()
        name = tc.get('name') or ''
        if not name:
            continue
        res = results[i] if i < len(results) else {}
        if not isinstance(res, dict):
            res = {'result': str(res), 'is_error': False}
        # Två former av samma post:
        #   * `/ai/v1/tools/run`  → `result` + `is_error` + `_duration_ms`/`_args`
        #   * Pi:s `pi_trace.tools[]` → `result_preview` + `is_error` +
        #     `duration_ms` + `args` direkt på posten
        # Läs båda, annars tappas duration/args från Pi-vägen (de hamnade på 0
        # i drift: `_duration_ms` fanns bara i tools_run-formen).
        args = res.get('_args')
        if args is None:
            args = res.get('args')
        if args is None:
            raw_args = tc.get('arguments')
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args)
                except Exception:
                    args = {'raw': raw_args[:500]}
            else:
                args = raw_args if isinstance(raw_args, dict) else {}
        preview = res.get('result_preview')
        if preview is None:
            preview = res.get('result')
        duration = res.get('_duration_ms')
        if duration is None:
            duration = res.get('duration_ms')
        parent = (tc.get('parent_tool_call_id')
                  or res.get('parent_tool_call_id') or False)
        is_error = bool(res.get('is_error'))
        row_status = 'started' if status == 'started' else (
            'error' if is_error else 'done')
        now = fields.Datetime.now()
        vals = {
            'session_id': sess.id,
            'agent_run_id': agent_run.id if agent_run else False,
            'line_id': line.id if line else False,
            'tool_name': name,
            'tool_call_id': call_id or False,
            'parent_tool_call_id': parent or False,
            'executor': res.get('executor') or executor,
            'args': args or {},
            'result_preview': str(preview or '')[:2000],
            'is_error': is_error,
            'duration_ms': int(duration or 0),
            'status': row_status,
            # `started_at` är när anropet BÖRJADE, inte när raden skrevs.
            # En startrad som anländer efter sin slutrad får därför inte
            # flytta den (se `_upsert_trace`).
            'started_at': now,
            'finished_at': now if row_status != 'started' else False,
        }
        outcome = Trace._upsert_trace(vals)
        if outcome == 'created':
            created += 1
    return created
# #endif

def _to_message_list(raw_messages):
    """Konvertera en OpenAI-format meddelandelista till `Message`-objekt.

    Behöver HELA historiken (inkl. `role:'tool'`, `tool_calls`,
    `tool_call_id`) så att klientens loop kan fortsätta korrekt.

    ⚠ Pi:s roll heter `toolResult` i Pi:s egen session, men serialiseras till
    `role:"tool"` i OpenAI-formatet (verifierat i Pi:s
    openai-completions-adapter). Skickar en klient den interna vokabulären
    rakt igenom blir `Role('toolResult')` ett ValueError och posten kastas
    TYST — verktygsresultatet når då aldrig LLM:en, som tappar kopplingen
    mellan `tool_calls` och deras svar. Normaliseringen bor i
    `normalize_role_name` (core/provider.py) så att den är SAMMA som
    persisteringens (`_persist_pi_messages._norm_role`).

    Modulnivå (inte en closure) så att beteendet kan testas direkt.
    """
    from odoo.addons.ai_agent_core.core.provider import (
        Message, Role, normalize_role_name)
    out = []
    for m in raw_messages:
        role = normalize_role_name(m.get('role') or '')
        try:
            role_enum = Role(role)
        except ValueError:
            continue  # best-effort: tyst fallback — se etiketteringsregeln
        content = _content_to_text(m.get('content'))
        tool_call_id = m.get('tool_call_id')
        name = m.get('name')
        tool_calls = m.get('tool_calls') or None
        if role == 'tool' and not tool_call_id:
            # OpenAI kräver tool_call_id på tool-roles
            continue
        out.append(Message(
            role=role_enum, content=content,
            tool_call_id=tool_call_id, tool_calls=tool_calls,
            name=name,
        ))
    return out


def _clean_user_message(text):
    """Extrahera användarens faktiska meddelande ur en ev. inbakad konversation.

    Pi/opencode kan skicka ett user-meddelande som är HELA konversationen
    (supervisor-delegering), inramad som:
        <conversation>
        [User]: <användarens fråga>...
        [Assistant]: ...
        [Assistant tool calls]: ...

    För sessionens namn + den första trådraden vill vi bara ha själva
    användartexten — inte ramverket/rollmarkörerna. Funktionen:
      1. tar bort en inledande <conversation>-tagg,
      2. klipper bort allt efter första [Assistant]/[Assistant tool calls]
         (dvs. behåller bara användarens eget meddelande),
      3. tar bort en eventuell [User]:/[User]-rollmarkör.
    Oigenkänd/ren text returneras oförändrad (fallback).
    """
    t = (text or '').strip()
    if not t:
        return ''
    lower = t.lower()
    # 1. Inledande <conversation>-tagg (eventuellt med radbrytning efter).
    if lower.startswith('<conversation>'):
        t = t[len('<conversation>'):].lstrip('\n')
    # 2. Klipp vid första rollmarkör som inte är användarens egen.
    t = _ROLE_MARKER_RE.split(t, maxsplit=1)[0]
    # 3. Ta bort en inledande [User]: / [User]-markör.
    t = re.sub(r'^\s*\[\s*User\s*\]\s*:?\s*', '', t, flags=re.IGNORECASE)
    return t.strip()


def _clean_machine(value):
    """Normalisera klientens `machine` (session-machine).

    Pi skickar Pi-processens hostname i request-body:n. Värdet trimmas,
    lowercasas och kapas till 64 tecken — samma normalisering i båda
    routes (`sessions/lookup` och `chat/completions`). Ett värde som inte
    är en sträng IGNORERAS med en varning: fältet får aldrig fälla en
    request (samma tolerans som `pi_trace`). Tomt värde → `''`, och
    modellen sätter då `Odoo`.
    """
    if value is None:
        return ''
    if not isinstance(value, str):
        _logger.warning('machine is not a string (%s) — ignored',
                        type(value).__name__)
        return ''
    return value.strip().lower()[:64]


def _hoist_agent_skills(skills):
    """Frys en specialists skills till vanliga värden (SSE-hoist).

    `agent.skill_ids` är en recordset bunden till request-cursorn. SSE-
    generatorn kör EFTER request-teardown, så att läsa `s.name` på den där
    kastar `InterfaceError: Cursor already closed` och hela turen svarar
    "(inget svar)" (session 31841, 2027-01-01 08:44).

    Extrahera namn + recept här, i request-fasen, och låt generatorn läsa
    dictarna. En ren funktion (ingen env, ingen cursor, ingen ORM) så att
    den kan testas direkt — se openspec/changes/stream-specialist-skills-hoist.

    Args:
        skills: recordset (eller lista) av `ai.skill`.

    Returns:
        lista av `{'name': str, 'recipe_text': str}` — tom lista om inga.
    """
    if not skills:
        return []
    return [
        {
            'name': s.name or '',
            'recipe_text': s.recipe_text or s.description or '',
        }
        for s in skills
    ]


# ---------------------------------------------------------------------------
# SSE Controller
# ---------------------------------------------------------------------------


# A6: tak för hur länge `/ai/interrupt/poll` får hålla en WSGI-worker.
# Utan tak blockerade loopen en worker för evigt när inget interrupt kom.
INTERRUPT_POLL_TIMEOUT = 30.0


def _looks_like_tool_error(text):
    """Ser en verktygs-JSON ut som ett fel?

    Verktygen svarar med HTTP 200 aven nar de misslyckas, och lagger felet i
    ett 'error'-falt i JSON:en (core/tools.py). Utan denna kontroll satte
    /ai/v1/tools/run is_error: False pa ett misslyckat anrop — felet sag ut
    som framgang hela vagen upp till agenten.

    Vi letar bara efter en 'error'-nyckel i ett JSON-objekt pa toppniva, sa
    ett verktyg som legitimt returnerar {'error': ...} som DATA (t.ex. en
    logg-lasning) far is_error: True. Det ar avsiktligt: hellre en falsk
    positiv an att tysta ett verktygsfel.
    """
    if not isinstance(text, str) or not text.startswith('{'):
        return False
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and bool(parsed.get('error'))


def _thread_usage_block(session):
    """Sessionens token-/kostnadsaggregat för WebUI (2.1).

    Klienten får ALDRIG summera `messages[].token_sys` själv: den ser inte
    `informative`-flaggan och skulle därför drifta från
    `_compute_session_line_count` (som utesluter informativa rader,
    utfall-och-tokenmatning D5/5.1 → dubbelräknade supervisor-/konsensus-
    rader). Servern äger summan; klienten renderar den.

    `token_sys` är DEBITERINGSGRUND (inkl. marginal) och `cost_usd` är
    FAKTISK kostnad — de slås aldrig ihop. `unmeasured_lines` skiljer
    "inga tokens" från "vi vet inte": omätt är inte noll.

    Utdragen till en egen funktion så den kan testas utan HTTP-lager
    (tests/test_webui_token_usage.py 6.1).
    """
    lines = session.session_line_ids
    billed_lines = [l for l in lines if not l.informative]
    return {
        'token_input': sum(l.token_input or 0 for l in billed_lines),
        'token_output': sum(l.token_output or 0 for l in billed_lines),
        'token_sys': sum(l.token_sys or 0 for l in billed_lines),
        'cost_usd': round(
            sum(l.cost_usd or 0.0 for l in billed_lines), 8),
        'lines': len(billed_lines),
        'unmeasured_lines': len([
            l for l in billed_lines if not l.usage_reported]),
    }


def _require_session_owner(session_id):
    """Slå upp en session och kräv att anroparen äger den.

    Returnerar `(session, None)` när anroparen får agera på sessionen, annars
    `(None, Response)` med 403/404.

    A4: de publika /ai/*-rutterna (`thread_get`, `thread_rename`,
    `thread_delete`, `memory_archive`, `session_documents`, `upload_document`)
    slog upp sessionen med `sudo()` och gjorde ingen ägarkontroll. Vem som
    helst som kunde gissa ett id kunde läsa, byta namn på, radera eller
    ladda upp dokument till någon annans tråd.

    Uppslaget sker UTAN `sudo()` — det är själva poängen. Med `sudo()` hade
    vi fått posten oavsett ACL och sedan behövt lita på en manuell
    jämförelse; utan `sudo()` gäller Odoos record rules, och den explicita
    jämförelsen blir ett andra lager.

    `thread_list` och `thread_search` var redan korrekta (`user_id`-domän)
    och är mallen för den här funktionen.
    """
    Sess = request.env['ai.coworker.session']
    session = Sess.browse(int(session_id or 0))
    if not session.exists():
        return None, Response(
            json.dumps({'error': 'Not found'}),
            status=404, content_type='application/json')

    user = request.env.user
    is_admin = (user.id == request.env.ref('base.user_admin').id
                or user.has_group('base.group_system'))
    if is_admin or session.user_id.id == user.id:
        return session, None

    _logger.warning(
        'Owner check denied: uid %s tried to reach session %s owned by uid %s',
        user.id, session.id, session.user_id.id)
    return None, Response(
        json.dumps({'error': 'Forbidden'}),
        status=403, content_type='application/json')


def _powerbox_composer_coworker(env, model):
    """Resolve the powerbox action through `ai.composer`, if it is installed.

    `ai.composer` (ai_agent_transcript) is the DECLARATIVE mapping from an
    interface point to a coworker; the coworker fallback in
    `powerbox_lookup` is DERIVED (any coworker with `init_type=powerbox`).
    Intent goes before derivation, so the composer wins when one matches.

    Args:
        env: the request env (the model is looked up with sudo).
        model: technical model name, or '' when the frontend does not know
            the model of the field it is invoked from.

    Returns:
        ai.coworker recordset (possibly empty). Empty means "no composer
        matched" — the caller then uses the coworker fallback.

    The model is optional in core: an installation without
    `ai_agent_transcript` must behave exactly as before, so a missing model
    is a silent skip, not an error.
    """
    if 'ai.composer' not in env:
        return env['ai.coworker'].browse()
    composer = env['ai.composer'].sudo().find_composer(
        'powerbox_chat', model or None)
    if not composer:
        return env['ai.coworker'].browse()
    coworker = composer.coworker_id.sudo()
    if not coworker or coworker.status != 'active' or not coworker.active:
        return env['ai.coworker'].browse()
    return coworker


# ── API-nyckel-validering (delad) ──────────────────────────────────
# Flyttad hit ur AIOpenAIAPI: AIStreamController.interrupt_respond
# anropade self._check_api_key(), som inte finns på den klassen →
# AttributeError på VARJE godkännande via /ai/interrupt/respond.
# Fixad i källan 2026-12-07 (stream.py genereras härifrån).
def _check_api_key_request():
    """Validera API-nyckel ur Authorization-header (Bearer)."""
    """Validate API key from Authorization header using Odoo's built-in
    res.users.apikeys. Maps the key to a user and sets request.uid
    so the AI runs with that user's permissions.
    """
    auth = request.httprequest.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return None
    key = auth[7:]

    try:
        user_id = request.env['res.users.apikeys'].sudo()._check_credentials(
            scope='rpc', key=key)
        if user_id:
            request.update_env(user=user_id)
            return request.env.user
    except Exception:
        pass  # best-effort: tyst fallback — se etiketteringsregeln

    return None


class AIStreamController(http.Controller):
    """Server-Sent Events endpoint for streaming AI responses."""

    @staticmethod
    def _sse_error(message, code=None):
        """Skicka ett fel som en SSE-event med HTTP 200.

        Varför inte HTTP 402/500: web-UI:t lyssnar med EventSource, och
        EventSource kan INTE läsa svarskroppen när status != 200. Allt annat
        än 200 blir "Anslutningen till AI-servern bröts — försök igen." —
        användaren får ett intetsägande fel i stället för det verkliga
        (drift 2026-10-27: dagsbudget slut visades som "anslutningen bröts").

        Frontendens handleStreamEvent har `case 'error':` som renderar
        e.message, så beskedet når fram den vägen.
        """
        payload = {'type': 'error', 'message': message}
        if code:
            payload['code'] = code
        body = 'data: %s\n\n' % json.dumps(payload)
        return Response(body, status=200, content_type='text/event-stream')

    @http.route('/ai/ping', type='http', auth='none', cors='*', sitemap=False)
    def ping(self):
        return request.make_response('pong', [('Content-Type', 'text/plain')])

    @http.route('/ai/stream', type='http', auth='public', cors='*', sitemap=False)
    def stream(self, coworker_id=None, prompt=None, session_id=None, **kw):
        """Stream AI response via SSE. Supports session persistence."""
        if not prompt:
            return Response(
                json.dumps({"error": "Missing prompt parameter"}),
                status=400,
                content_type='application/json',
            )

        # Resolve quest configuration — frontend skickar quest_id (alias för coworker_id)
        from odoo.addons.ai_agent_core.core.provider import get_default_model_name
        system_prompt = ""
        quest = None
        if not coworker_id:
            coworker_id = kw.get('quest_id')

        # Default-medarbetaren när ingen anges (default-coworker-som-provider
        # D4). Den modellösa direktvägen — `model = get_default_model_name()`
        # satt FÖRE coworker-uppslagningen, med `quest = None` — körde utan
        # verktyg, skills och identitet. AI-ikonen betedde sig därför olika
        # beroende på om coworker_id skickades med. En väg är lättare att
        # resonera om: utan medarbetare → default-medarbetaren, annars ett
        # tydligt fel.
        if not coworker_id:
            try:
                _default = request.env.company.sudo()._ai_default_coworker()
            except Exception:
                _default = None
            if not _default:
                _logger.info(
                    '/ai/stream: ingen coworker_id och ingen '
                    'default-medarbetare — nekar anropet')
                return Response(
                    json.dumps({
                        "error": "No AI Coworker selected. Pass coworker_id, or set a Default AI Coworker in Settings → AI Agents."
                    }),
                    status=400,
                    content_type='application/json',
                )
            coworker_id = _default.id

        model = get_default_model_name()

        if coworker_id:
            try:
                quest = request.env['ai.coworker'].sudo().browse(int(coworker_id))
                if quest.exists():
                    # Access check
                    # A5: `_quest_is_accessible` kan vara None om importen
                    # misslyckades (modulnivå except → None). Att anropa None
                    # gav TypeError → HTTP 500 i stället för 403, vilket såg
                    # ut som en serverkrasch. Fail-closed: neka med orsak.
                    if _quest_is_accessible is None:
                        _logger.error(
                            '/ai/stream: _quest_is_accessible is None (import error) — denying the call')
                        return Response(
                            json.dumps({"error": "Quest access check unavailable"}),
                            status=403,
                            content_type='application/json',
                        )
                    if request.env.user and not _quest_is_accessible(quest, request.env.user):
                        return Response(
                            json.dumps({"error": "Quest not accessible"}),
                            status=403,
                            content_type='application/json',
                        )
                    # Budgetcheck (budget-hard-cap D4): web-UI visar budget slut.
                    # Dagsbudgeten kontrollerades tidigare INTE här — bara
                    # månadstaket — så när dagstaket slog till fick användaren
                    # tyst ingenting. budget_block_message() är EN källa för
                    # alla kanaler.
                    quest._unlock_budget_activities()
                    _budget_code, _budget_msg = quest.budget_block_message()
                    if _budget_code:
                        if _budget_code == 'daily_budget_exhausted':
                            quest.check_daily_cap()
                        else:
                            quest.check_cap()
                        _logger.info(
                            'stream: %s for %s', _budget_code, quest.name)
                        # SSE, inte HTTP 402. Frontend använder EventSource,
                        # som inte kan läsa svarskroppen vid felstatus — ett
                        # 402 blev "Anslutningen till AI-servern bröts" och
                        # vårt meddelande kastades bort. Frontend har ett
                        # `case 'error':` som visar e.message, så vi skickar
                        # beskedet som en error-event med HTTP 200.
                        return self._sse_error(_budget_msg, _budget_code)
                    if quest.description:
                        system_prompt = quest.description
                    # Inject skill context for Skill Builder (sudo needed — public users can't read ai.skill)
                    context_skill = kw.get('context_skill')
                    if context_skill:
                        skill = request.env['ai.skill'].sudo().browse(int(context_skill))
                        if skill.exists():
                            skill_context = (
                                f"\n\n## SKILL TO IMPROVE (always remember this context)\n"
                                f"Name: {skill.name}\n"
                                f"Category: {skill.category or 'general'}\n"
                                f"Triggers: {skill.trigger_keywords or ''}\n"
                                f"Description: {skill.description or ''}\n"
                                f"Recipe:\n{skill.recipe_text or '(empty)'}\n"
                            )
                            system_prompt = system_prompt + skill_context
                            _logger.info('Injected skill #%s into system prompt for Skill Builder', context_skill)
                    # Inject quest context for Quest Builder — otherwise the
                    # builder doesn't know WHICH quest "Study this quest" means
                    context_quest = kw.get('context_quest')
                    if context_quest:
                        cq = request.env['ai.coworker'].sudo().browse(int(context_quest))
                        if cq.exists():
                            agents_desc = ", ".join(
                                f"{rel.agent_id.name} ({rel.agent_id.model_id.name if rel.agent_id.model_id else '?'})"
                                for rel in cq.agent_ids) or "(inga agenter)"
                            quest_context = (
                                f"\n\n## QUEST TO STUDY/IMPROVE (always remember this context — this is 'the quest' the user refers to)\n"
                                f"Name: {cq.name}\n"
                                f"Status: {cq.status}\n"
                                f"Init type: {cq.init_type}\n"
                                f"Description: {(cq.description or '')[:800]}\n"
                                f"Agents: {agents_desc}\n"
                            )
                            system_prompt = system_prompt + quest_context
                            _logger.info('Injected quest #%s into system prompt for Quest Builder', context_quest)
                    # Get model from quest's agents (ai_agent_core fields)
                    for qa in quest.agent_ids:
                        agent = qa.agent_id
                        if agent.model_id:
                            model = agent.model_id._get_api_name()
                            break
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln

        # session-history-relevance 3.1: cacha skill-katalogen per request.
        # get_available_skills() är dyr och anropades tidigare tre gånger i
        # samma request (slash-, katalog- och auto-aktiveringsvägen). Cachen
        # är request-lokal (stängd över anropen nedan) — ingen delning mellan
        # anrop, så den kan inte bli stale.
        _skills_cache = {}

        def _available_skills():
            if 'v' not in _skills_cache:
                _skills_cache['v'] = (
                    quest.get_available_skills()
                    if quest and quest.exists() else [])
            return _skills_cache['v']

        # -- Slash command detection (Hermes-inspired) --
        user_instruction = prompt
        # Pattern: /skill-name rest of prompt
        if prompt and prompt.startswith('/') and '/' not in prompt.split()[0][1:]:
            parts = prompt.split(None, 1)
            skill_name = parts[0][1:]  # Strip leading /
            user_instruction = parts[1] if len(parts) > 1 else ''

            if quest and quest.exists():
                # Look up skill from quest
                available = _available_skills()
                matched = [s for s in available if s['name'] == skill_name]
                if matched:
                    skill = matched[0]
                    # Inject skill recipe as system context
                    skill_context = (
                        f"[SKILL ACTIVATED: {skill['name']}]\n"
                        f"The user has explicitly invoked this skill with /{skill['name']}.\n"
                        f"Follow the recipe below for this task:\n\n"
                        f"{skill['recipe_text']}\n\n"
                        f"[END SKILL: {skill['name']}]\n\n"
                    )
                    if user_instruction:
                        skill_context += (
                            f"User instruction accompanying the skill invocation:\n"
                            f"{user_instruction}\n"
                        )
                    system_prompt = skill_context + (system_prompt or '')
                    _logger.info(
                        "Slash skill activated: /%s (quest=%s)",
                        skill_name, quest.name,
                    )

        # -- Inject available skills catalog into system prompt --
        if quest and quest.exists() and not (prompt and prompt.startswith('/')):
            skills = _available_skills()
            if skills:
                skill_lines = ["\n## Available Skills",
                    "(Activate explicitly with /skill-name. Skills also activate "
                    "automatically when user's message matches trigger keywords.)\n"]
                for s in skills:
                    trigger_info = ""
                    if s.get('trigger_keywords'):
                        trigger_info = f" [triggers: {s['trigger_keywords']}]"
                    skill_lines.append(
                        f"- **{s['name']}**: {s.get('description', '')[:200]}{trigger_info}"
                    )
                system_prompt = (system_prompt or '') + '\n'.join(skill_lines)

        # -- Automatisk skill-aktivering via trigger-nyckelord ──────────
        # Katalogen ovan LOVAR modellen att skills "also activate
        # automatically when user's message matches trigger keywords" —
        # men bara /skill-name var implementerat. Har matchar vi prompten
        # mot skillsens triggers och injicerar receptet for de basta
        # traffarna. Litet antal (MAX_AUTO_SKILLS) sa prompten inte svaller
        # — samma lardom som for verktygsvalet.
        # Två spår (2026-10-29):
        #
        #   A. COWORKER-NIVÅ (source='quest' / 'quest_copy') — laddas ALLTID.
        #      En skill som är kopplad direkt på coworkern är ett medvetet
        #      val av den som byggde assistenten: den ska gälla, inte gissas
        #      fram ur en trigger-fras. Saknar den trigger_keywords fanns
        #      tidigare ingen väg in alls — receptet kunde aldrig aktiveras.
        #
        #   B. AGENT-NIVÅ (source='agent' / 'identity') — aktiveras via
        #      trigger-nyckelord. Här är katalogen stor och delad mellan
        #      flera agenter, så en matchning behövs för att inte svälla
        #      prompten. MAX_AUTO_SKILLS begränsar antalet per tur.
        MAX_AUTO_SKILLS = 2
        _explicit_skill = bool(
            prompt and prompt.startswith('/') and
            '/' not in prompt.split()[0][1:])
        if quest and quest.exists() and not _explicit_skill:
            try:
                _always, _auto = [], []
                _ptext = (prompt or '').lower()
                for _s in _available_skills():
                    _recipe = (_s.get('recipe_text') or '').strip()
                    if not _recipe:
                        continue
                    if _s.get('source') in ('quest', 'quest_copy'):
                        _always.append(_s)
                        continue
                    if not _ptext:
                        continue
                    _trig = [
                        t.strip().lower()
                        for t in (_s.get('trigger_keywords') or '').split(',')
                        if t.strip()
                    ]
                    if not _trig:
                        continue
                    _hits = [t for t in _trig if t in _ptext]
                    if _hits:
                        _auto.append((len(_hits), _hits, _s))

                # B först (längst ned i prompten), A sist → coworker-skills
                # hamnar närmast användarens fråga och vinner vid konflikt.
                _auto.sort(key=lambda x: -x[0])
                for _n, _hits, _s in _auto[:MAX_AUTO_SKILLS]:
                    system_prompt = (
                        f"[SKILL AUTO-ACTIVATED: {_s['name']}]\n"
                        f"Matched triggers: {', '.join(_hits)}\n"
                        f"Follow the recipe below for this task:\n\n"
                        f"{_s['recipe_text']}\n\n"
                        f"[END SKILL: {_s['name']}]\n\n"
                    ) + (system_prompt or '')
                    _logger.info(
                        'Auto-skill aktiverad: %s (triggers=%s)',
                        _s['name'], _hits)

                for _s in _always:
                    system_prompt = (
                        f"[SKILL ACTIVE: {_s['name']}]\n"
                        f"This skill is attached to the coworker and always "
                        f"applies. Follow the recipe below:\n\n"
                        f"{_s['recipe_text']}\n\n"
                        f"[END SKILL: {_s['name']}]\n\n"
                    ) + (system_prompt or '')
                    _logger.info(
                        'Coworker-skill alltid aktiv: %s', _s['name'])
            except Exception as e:
                _logger.warning('Skill-aktivering misslyckades: %s', e)

        # Aktuell användare + minne via gemensam injiceringsfunktion
        # (agent-memory-governance 3.x — D1/D2)
        if quest and quest.exists():
            try:
                inj = quest._build_injection_prompt(
                    user=request.env.user, prompt=prompt)
                if inj:
                    system_prompt = (system_prompt + '\n\n' + inj).strip()
            except Exception as e:
                _logger.warning('Injektion misslyckades: %s', e)

        # Aktuellt datum — LLM:en har kunskaps-cutoff och behöver veta "idag"
        # för tidssensitiv information (priser, release-datum, valuta, …).
        from datetime import date as _date
        # Språket kommer från användarens inställning, inte från en gissning.
        _lang_rules = ''
        try:
            _lang_rules = _language_instruction(request.env.user)
        except Exception as e:
            _logger.warning('language instruction failed: %s', e)
        system_prompt = (
            f"Today is {_date.today().isoformat()}. "
            "Your knowledge has a cutoff — use web_search/fetch_url for "
            "current, up-to-date information.\n\n"
            + _lang_rules
            + (system_prompt or '')
        ).strip()

        # Load thread history if session_id provided
        session = None
        history_messages = []
        if session_id:
            try:
                session = request.env['ai.coworker.session'].sudo().browse(int(session_id))
                if session.exists():
                    # ── Rekordkontext (ai-coworker-record-context 5.1) ────
                    # Frontend skickar vilken record (eller markering)
                    # användaren hade öppen. Sätts på sessionen — den
                    # kanoniska bäraren (D1). Sätts BARA när sessionen
                    # saknar kontext, så en följdfråga i samma tråd inte
                    # skriver över recorden med en tom vy.
                    if not session.ai_record_model:
                        try:
                            _ctx_model = kw.get('context_model')
                            _ctx_ids = kw.get('context_res_ids')
                            _ctx_id = kw.get('context_res_id')
                            if _ctx_model and _ctx_model in request.env:
                                if _ctx_ids:
                                    _ids = [int(i) for i in str(_ctx_ids).split(',') if i.strip()]
                                    if len(_ids) > 1:
                                        session._set_records_context(
                                            request.env[_ctx_model].sudo().browse(_ids),
                                            max_records=quest._ai_record_setting(
                                                'ai_record_max_records') if quest else None,
                                            include_chatter=bool(quest._ai_record_setting(
                                                'ai_record_include_chatter')) if quest else False)
                                elif _ctx_id:
                                    session._set_record_context(
                                        request.env[_ctx_model].sudo().browse(int(_ctx_id)))
                        except Exception as e:
                            _logger.warning('stream: rekordkontext misslyckades: %s', e)

                    # Inject quest + session memories into system prompt
                    if quest:
                        memories_text = _get_quest_memories(
                            quest, session_id=session.id, query=prompt
                        )
                        if memories_text:
                            system_prompt = (system_prompt + '\n\n' + memories_text).strip()

                    # Load history from session lines via the SHARED mechanism
                    # (web-ui-session-kontext D1): sessionens rader är den
                    # auktoritativa källan, och samma funktion används av
                    # coworker-vägen. En egen loop här tappade tool_calls, så
                    # modellen kunde inte relatera till vad den redan gjort.
                    #
                    # session-history-relevance 1.1: behåll Message-objekten
                    # (inkl. tool_calls + tool-rader) hela vägen till AgentLoop.
                    # Att serialisera till dictar här och bygga om i _stream()
                    # kastade bort verktygsspåret.
                    lines = session.session_line_ids.sorted('sequence')
                    from odoo.addons.ai_agent_core.core.provider import (
                        Message as _HMsg, Role as _HRole)
                    history_messages = list(
                        session._build_history_from_lines())
                    # Auto-summarize if too many messages
                    if len(lines) > 50:
                        summary = _summarize_history(session, lines)
                        # session-history-relevance 2.2: relevansurval mot
                        # frågan i stället för att blint ta de sista 20.
                        # Senaste turen behålls alltid; äldre rankas mot prompt.
                        _sel = session._select_history_for_query(
                            history_messages, prompt, keep_last=1, budget=40)
                        if summary:
                            history_messages = (
                                [_HMsg(role=_HRole.SYSTEM, content=summary)]
                                + _sel)
                        else:
                            history_messages = _sel

                    # Save user message as session line (T7.4). Sekvensen
                    # härleds från sessionens HÖGSTA värde — inte radantalet,
                    # som kolliderar så snart verktygsrader skrivits direkt
                    # (web-ui-session-kontext D3).
                    next_seq = _next_session_sequence(request.env, session.id)
                    request.env['ai.coworker.session.line'].sudo().create({
                        'session_id': session.id,
                        'sequence': next_seq,
                        'role': 'user',
                        'content': prompt,
                    })
                    session.write_date = fields.Datetime.now()

                    # Multi-surface: mirror user message to channel for buzz workspaces
                    if quest and quest.orchestration_mode == 'buzz' and quest.channel_id:
                        try:
                            author = request.env.user.partner_id
                            if not author:
                                author = request.env.ref('base.partner_root')
                            quest.channel_id.sudo().with_context(
                                buzz_web_ui_sync=True
                            ).message_post(
                                body=f'<p>{escape(prompt)}</p>',
                                message_type='comment',
                                subtype_xmlid='mail.mt_comment',
                                author_id=author.id,
                            )
                        except Exception:
                            _logger.warning('Failed to mirror web UI message to channel', exc_info=True)
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln

        # -- Hoist recordset reads for the SSE generator --
        # Werkzeug iterates the generator AFTER Odoo has torn down the
        # request context, so `request` and recordsets are unbound inside
        # generate(). Extract everything needed into plain values here.
        gen_is_supervisor = False
        gen_agents = []  # [{'name', 'description', 'model'}]
        # Resolved provider + model for the post-teardown generator
        gen_provider = None
        gen_provider_model = None  # model name string for non-supervisor mode
        # DB identity for the post-teardown cursor (tool execution needs an
        # env, but `request.env` is unbound inside the SSE generator)
        gen_dbname = request.env.cr.dbname
        gen_uid = request.env.uid
        gen_context = dict(request.env.context)
        # Konversationshistorik (session lines) — hoistas som plain values
        gen_history = history_messages
        # Custom tools (ai.tool via coworker.tool_ids) — fångas som plain
        # values och laddas in i _stream() via gen_env. Access-filtreras mot
        # den inloggade användarens grupper (tool-access-groups): LLM:en ser
        # aldrig verktyg vars res.groups användaren saknar.
        gen_coworker_id = quest.id if quest and quest.exists() else None
        # Max varv för den här körningen (fix-stream-max-rounds-none).
        # Fångas här som ett plain värde eftersom generatorn körs efter
        # request-teardown. Samma regel som `_build_loop` använder:
        # medarbetarens `max_iterations`, fallback 8.
        #
        # VARFÖR INTE `None`: de tre AgentConfig-konstruktionerna i
        # `_stream()` skickade tidigare `max_rounds=None` med kommentaren
        # "härleds ur max_iterations" — men ingen härledning skedde, och
        # `while round_num < self.config.max_rounds` kastade TypeError på
        # första varvet. Hela webbchatten svarade "Anslutningen till
        # AI-servern bröts".
        gen_max_rounds = (quest.max_iterations or 8) \
            if quest and quest.exists() else 8
        # explicit-agent-tools: ENDAST settings-default + explicita verktyg
        # (agent.tool_ids + coworker.tool_ids) — inga interna builtins per
        # default. Fångas som plain values (generatorn körs efter teardown).
        gen_tool_ids = list(
            quest._session_tool_ids(
                access_groups=request.env.user.groups_id.ids)
        ) if quest and quest.exists() else []
        # Användarens grupper för PermissionEngine (defense-in-depth)
        gen_user_group_ids = tuple(request.env.user.groups_id.ids)
        # NATS executor config (tool-executor-nats)
        nats_api_secret = request.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.api_secret', '')
        nats_max_retries = int(request.env['ir.config_parameter'].sudo().get_param(
            'pi.nats.max_retries', '3'))
        if quest and quest.exists():
            try:
                gen_is_supervisor = (
                    quest._get_effective_orchestration_mode() == 'supervisor')
                if gen_is_supervisor and len(quest.agent_ids) > 1:
                    for agent_rel in quest.agent_ids:
                        agent = agent_rel.agent_id
                        # Routern väljer specialist på denna sträng. Den MÅSTE
                        # börja med agentens eget ansvarsområde — annars är två
                        # agenter med samma ai_role/ai_goal oskiljbara och
                        # routern gissar (t.ex. Vera svarar på lastbilsfrågor).
                        # get_agent_name() är kompletterande metadata (verktyg,
                        # minnen, modell) och får aldrig ensam beskriva agenten.
                        _desc = (agent.description or '').strip()
                        _meta = agent.get_agent_name()
                        if _desc:
                            _meta = _meta.replace(
                                'Goal: ' + (agent.ai_goal or '')[:100],
                                'Goal: ' + (agent.ai_goal or '')[:400])
                            gen_agents.append({
                                'name': agent.name,
                                'description': _desc + '\n' + _meta,
                                'model': (agent.model_id._get_api_name()
                                          if agent.model_id else model),
                                # Hoistad i request-fasen: generatorn kör efter
                                # request-teardown och får inte läsa en
                                # recordset (session 31841).
                                'skills': _hoist_agent_skills(agent.skill_ids),
                            })
                        else:
                            gen_agents.append({
                                'name': agent.name,
                                'description': _meta,
                                'model': (agent.model_id._get_api_name()
                                          if agent.model_id else model),
                                'skills': _hoist_agent_skills(agent.skill_ids),
                            })
                # Resolve provider from quest's agent chain.
                # Coworker = skal, agent = hjärna: en coworker utan agent
                # (eller agent utan modell) ger ingen provider → chatten
                # kraschade med 'NoneType' ... chat_stream. Auto-skapa
                # default-agenten (samma som _check_quest_error/_ensure_agent
                # gör i andra kanaler) och fallbacka till default-providern.
                from odoo.addons.ai_agent_core.core.provider import (
                    ProviderFactory, get_default_provider)
                if not quest.agent_ids:
                    try:
                        quest._ensure_agent()
                    except Exception:
                        _logger.exception('Failed to auto-create default agent')
                provider_instance, provider_model = ProviderFactory.from_coworker(quest)
                if provider_instance:
                    gen_provider = provider_instance
                    if provider_model:
                        gen_provider_model = provider_model._get_api_name()
                else:
                    # Fallback till default-provider MÅSTE fångas här (innan
                    # teardown). get_default_provider() inuti generatorn
                    # returnerar alltid (None, None) — `request` är borta
                    # då, vilket gav 'NoneType' ... chat_stream.
                    try:
                        default_provider, default_model = get_default_provider()
                        if default_provider:
                            gen_provider = default_provider
                            if default_model and not gen_provider_model:
                                gen_provider_model = default_model._get_api_name()
                    except Exception:
                        _logger.exception('Failed to resolve default provider')
            except Exception:
                _logger.exception('Failed to extract quest data for streaming')

        def generate():
            """SSE event generator — runs async loop in sync context.

            NOTE: runs after request teardown — no `request`, no recordsets,
            no DB cursor. Only plain values captured above.
            """
            full_response = []
            # Avslutsmetadata för finaliseringen. Initieras HÄR i
            # generate()-scopet (inte längre ned) så att finally kan lita på
            # den även när ett fel inträffar innan strömmen ens startat
            # (2026-10-12: state sattes först på rad ~752 och ett avbrott
            # dessförinnan gav NameError i finally).
            # Käll- och debugsamlare på SERVERN (webui-show-work-again 5.1).
            # De sparades tidigare bara via klientens POST — stängdes fliken
            # eller blev svaret tomt tappades de, och en misslyckad tur gick
            # inte att granska i efterhand. Servern är garanten, samma
            # princip som web-ui-stream-turn-persistens 2.1 införde för
            # själva svarstexten.
            state = {'loop_obj': None,
                     'sources': [],
                     'debug_text': []}
            # Keepalive (webui-stream-feedback 4.1): när inget event sänts på
            # KEEPALIVE_THRESHOLD sekunder skickas ett livstecken. Utan det
            # ger klienten upp under en lång verktygskörning och visar
            # "Anslutningen till AI-servern bröts" — trots att servern
            # arbetar. Mätt 2026-11-05: sju webbsökningar tog 7–20 s, och
            # chatten bröt mitt i.
            #
            # Tidsstämpeln mäts i SÄNDNINGSVÄGEN (inte med en timer): en
            # timer som skriver till en stängd kö efter att klienten kopplat
            # ner är en kraschkälla.
            _last_send = {'t': time.time()}
            # session-history-relevance 3.5: tråd-handtag så att finally kan
            # säkerställa att streaming-tråden är klar innan loopen rörs.
            _thread_holder = {'thread': None}
            # ── Transaktionshygien (punkt 5) ────────────────────────────────
            # Loopen committar sin transaktion vid varje runda-gräns
            # (checkpoint_callback) så att inga lås hålls över LLM-väntan.
            # gen_cr skapas först längre ned, så callbacken läser ur en
            # hållare som fylls då.
            # Utan detta höll en tur AccessShareLock på allt dess verktyg
            # läst i tiotals sekunder → moduluppgraderingar med DDL föll på
            # Odoos 15 s låstak.
            #
            # OBS: hållaren MÅSTE skapas här i generate()-scopet, inte inuti
            # _stream(). `_stream` är en nästlad funktion; en variabel som
            # tilldelas där blir lokal för _stream och osynlig för den
            # `_cr_holder['cr'] = gen_cr` som körs i generate() längre ned
            # (rad ~761). Python löser då _cr_holder som en global i
            # generate() → NameError vid varje streaming-anrop.
            # Terminal-garantin (punkt 5): sätts när ett done/error faktiskt
            # skickats till klienten, så vi inte skickar ett syntetiskt done
            # efter ett riktigt. Initieras här i generate()-scopet —
            # `_stream()` är nästlad och en tilldelning där hade blivit lokal.
            _terminal_sent = {'value': False}
            _cr_holder = {'cr': None}
            # Loopen skapas inuti try; initiera till None så att finally kan
            # guarda (ett fel i new_event_loop gav annars NameError i finally).
            loop = None
            # Strömmens handler-nyckel (D3). `session_uuid` skapas inne i
            # `_stream()`, men avregistreringen måste ske i generate():s
            # `finally` — klienten kan koppla ner vid vilket `yield` som
            # helst, och då kastas GeneratorExit förbi allt efter loopen.
            # Hållaren fylls i _stream() och läses i finally.
            _handler_key = {'session_uuid': None}
            try:
                _logger.info("SSE stream starting — prompt: %s...", prompt[:50])
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    async def _stream(gen_env):
                        import uuid as _uuid_mod
                        from odoo.addons.ai_agent_core.core.tools import ToolRegistry, ai_tool_records_to_tools
                        from odoo.addons.ai_agent_core.core.loop import StreamingAgentLoop, AgentConfig
                        from odoo.addons.ai_agent_core.core.supervisor import SpecialistAgent
                        from odoo.addons.ai_agent_core.core.interrupt import WebUIInterruptHandler

                        # Konversationshistorik (session-history-relevance 1.2):
                        # gen_history är redan Message-objekt från sessionens
                        # auktoritativa historikfunktion — inkl. assistant-
                        # tool_calls och tool-rader parade. Ingen ombyggnad här:
                        # den tidigare lokala loopen filtrerade bort tool-rader
                        # och tappade verktygsspåret.
                        history = list(gen_history or [])
                        # HITL: registrera WebUI-interrupt-handler för denna
                        # stream så att godkännanden (odoo_call_method,
                        # odoo_write, odoo_unlink …) når användaren i chatten.
                        session_uuid = str(_uuid_mod.uuid4())
                        handler = WebUIInterruptHandler(session_uuid, env=gen_env)
                        _register_webui_handler(session_uuid, handler)
                        # Låt finally se nyckeln — avregistreringen hör dit.
                        _handler_key['session_uuid'] = session_uuid
                        # ── Tidsmätning (kanalprestanda 2.1) ──────────────
                        # Stämpeln tas vid KONSUMTION i den här generatorn,
                        # inte i _drive_stream-tråden: det är här hela
                        # händelseserien ses i tidsordning, och den tid som
                        # mäts är den användaren väntar. core/loop.py lämnas
                        # orörd — den är kanal-blind (D2).
                        _turn_started = time.perf_counter()
                        _timing_marks = []
                        # Dela starttid + stämpelserien med finaliseringen:
                        # kopplar klienten ner mitt i strömmen når _stream()
                        # aldrig sin sista rad, och då är det HÄRIFRÅN
                        # finally räknar de mått som hann mätas (kravet
                        # "avbruten strömning tappar inte måtten").
                        state['timing_started'] = _turn_started
                        state['timing_marks'] = _timing_marks
                        yield f"data: {json.dumps({'type': 'session', 'session_uuid': session_uuid})}\n\n"

                        provider = gen_provider
                        if provider is None:
                            # Defense-in-depth: fallbacken fångades i
                            # request-kontexten ovan. Här inne (efter
                            # teardown) finns inget `request` att fallbacka
                            # med — ge ett tydligt fel istället för
                            # AttributeError.
                            _logger.error(
                                'No AI provider resolvable for quest %s',
                                gen_coworker_id)
                            yield ("data: " + json.dumps({
                                'type': 'error',
                                'message': ('No AI provider configured '
                                            'for this coworker. Check the agent '
                                            'model or '
                                            'ai_agent_core.default_model_id.'),
                            }) + "\n\n")
                            return
                        # explicit-agent-tools: ENDAST settings-default +
                        # explicita verktyg (gen_tool_ids). Inga builtins.
                        tools = ToolRegistry()
                        if gen_tool_ids:
                            # sudo-läsning: offentlig chatt-användare saknar
                            # ai.tool-access; gruppfiltreringen av gen_tool_ids
                            # skedde redan (access-gating).
                            tool_recs = gen_env['ai.tool'].sudo().browse(
                                gen_tool_ids)
                            if tool_recs:
                                tools.register_many(ai_tool_records_to_tools(
                                    tool_recs, gen_env))

                        # ── Transaktionshygien (punkt 5) ────────────────────
                        # _cr_holder skapas i generate()-scopet (se ovan) så
                        # att både denna callback och `_cr_holder['cr'] =
                        # gen_cr` i generate() ser samma dict. Definiera den
                        # INTE här — då blir den lokal för _stream.
                        def _checkpoint(_label, _h=_cr_holder):
                            _cr = _h.get('cr')
                            if _cr is not None and not _cr.closed:
                                _cr.commit()

                        def _make_loop(**kw):
                            """Bygg StreamingAgentLoop med interrupt-handler."""
                            cfg = dict(
                                provider=provider, tools=tools,
                                interrupt_handler=handler,
                            )
                            cfg.update(kw)
                            return StreamingAgentLoop(**cfg)

                        if gen_is_supervisor and len(gen_agents) > 1:
                            # Build supervisor with streaming
                            specialists = []
                            for a in gen_agents:
                                # 2026-12-21: specialisternas EGNA skills i
                                # systemprompten. Samma mönster som chat-vägen
                                # (ai_coworker.py force_agent). Utan detta fick
                                # en delegerad specialist förälderns prompt men
                                # inte sina egna recept — och domänskillen som
                                # bara finns på agenten blev oanvändbar i Pi-vägen.
                                _a_skills = a.get('skills')
                                _a_prompt = system_prompt
                                if _a_skills:
                                    # `_a_skills` är redan hoistad i
                                    # request-fasen (`_hoist_agent_skills`) —
                                    # en lista av dictar, ingen recordset. Att
                                    # läsa `s.name` på en recordset här kastar
                                    # InterfaceError: Cursor already closed
                                    # (session 31841).
                                    _a_prompt = (system_prompt or '') + (
                                        '\n\n## Agent Skills\n' + '\n'.join(
                                            f'### {s["name"]}\n'
                                            f'{s["recipe_text"]}'
                                            for s in _a_skills))
                                specialists.append(SpecialistAgent(
                                    name=a['name'],
                                    description=a['description'],
                                    loop=_make_loop(
                                        config=AgentConfig(
                                            model=a['model'],
                                            system_prompt=_a_prompt,
                                            # Härlett ur medarbetarens
                                            # max_iterations (fallback 8),
                                            # inte None — se gen_max_rounds
                                            # (fix-stream-max-rounds-none).
                                            max_rounds=gen_max_rounds,
                                            checkpoint_callback=_checkpoint,
                                            # Långa tool-resultat (YouTube-transkript ≈ 24k tecken) får plats
                                            max_tool_result_chars=40000,
                                            nats_api_secret=nats_api_secret,
                                            nats_max_retries=nats_max_retries,
                                            user_group_ids=gen_user_group_ids,
                                        ),
                                    ),
                                ))
                            # StreamingSupervisorLoop är pensionerad
                            # (wire-orphaned-core-mechanisms §7). Skill-vägen
                            # använder en vanlig StreamingAgentLoop med
                            # specialisternas verktyg — samma väg som
                            # single-läget, och därmed samma grind.
                            _register_specialist_tools(tools, specialists)
                            loop_obj = _make_loop(
                                config=AgentConfig(
                                    model=model,
                                    system_prompt=system_prompt,
                                    max_rounds=gen_max_rounds,
                                    checkpoint_callback=_checkpoint,
                                ),
                            )
                        else:
                            loop_obj = _make_loop(
                                config=AgentConfig(
                                    model=model,
                                    system_prompt=system_prompt,
                                    # Härlett ur medarbetarens max_iterations
                                    # (fallback 8) — inte None
                                    # (fix-stream-max-rounds-none).
                                    max_rounds=gen_max_rounds,
                                    checkpoint_callback=_checkpoint,
                                    # Långa tool-resultat (YouTube-transkript ≈ 24k tecken) får plats
                                    max_tool_result_chars=40000,
                                    nats_api_secret=nats_api_secret,
                                    nats_max_retries=nats_max_retries,
                                    user_group_ids=gen_user_group_ids,
                                ),
                            )
                        state['loop_obj'] = loop_obj
                        # Modellreferensen som bokförs på turens rad om
                        # providern inte rapporterar något eget modellnamn
                        # (TokenEvent bär ingen `model`).
                        state.setdefault('model_real', model or '')

                        async for event in loop_obj.run_stream(prompt, history=history):
                            # Vidarebefordra pending HITL-interrupts som SSE
                            pending = handler.get_pending()
                            if pending:
                                yield (f"data: {json.dumps({
                                    'type': pending['type'],
                                    **pending['data'],
                                    'session_uuid': session_uuid,
                                })}\n\n")
                            data = {"type": event.type}
                            if event.type in ("token", "thinking"):
                                # Innehållshändelse — underlag för TTFT, längsta
                                # uppehåll och strömningstid (kanalprestanda
                                # 2.1). Bara en tidsstämpel per händelse: ingen
                                # allokering utöver tupeln.
                                _timing_marks.append(
                                    (event.type, time.perf_counter()))
                            if event.type == "token":
                                data["token"] = event.token
                                full_response.append(event.token)
                            elif event.type == "thinking":
                                # Modellens reasoning — sänd som egen SSE-händelse
                                # så web-UI:t kan visa en hopfällbar tänksektion.
                                data["token"] = event.token
                                # Samla ÄVEN på serversidan (punkt 3,
                                # 2026-11-10). Tidigare nådde resonemanget
                                # bara klienten: kopplade den ner (eller
                                # dog strömmen) fanns det ingenstans —
                                # `reasoning` på raden skrevs från
                                # `loop_obj.reasoning_log`, som är tom när
                                # loopen aldrig hann avsluta. Nu bär
                                # `state` det som faktiskt strömmades.
                                if event.token:
                                    state.setdefault('thinking_text', []).append(
                                        event.token)
                            elif event.type in ("debug", "source", "tool_progress"):
                                data["token"] = event.token
                                # Samla på serversidan så raden får dem även
                                # utan klientens POST (5.1).
                                if event.type == "source" and event.token:
                                    if event.token not in state['sources']:
                                        state['sources'].append(event.token)
                                elif event.type == "debug" and event.token:
                                    state['debug_text'].append(event.token)
                            elif event.type == "needs_approval":
                                # Ett nekande från grinden (init-type-execution-
                                # parity 3.3). Klienten måste få veta VARFÖR
                                # inget hände — annars ser webb-användaren
                                # bara att verktyget inte kördes.
                                data["token"] = event.token
                                try:
                                    _denial = json.loads(event.token or '{}')
                                except (ValueError, TypeError):
                                    _denial = {}
                                data["tool"] = _denial.get("tool", "")
                                data["reason"] = _denial.get("reason", "")
                            elif event.type == "tool_call_start":
                                # Första verktygsanropet (webui-thinking-and-
                                # turn-metrics 4.1): `first_tool_seconds`
                                # fanns på modellen men stämplades aldrig —
                                # 0 på samtliga rader i drift. En stämpel per
                                # anrop räcker; _compute_turn_timing tar den
                                # första.
                                _timing_marks.append(
                                    ('tool', time.perf_counter()))
                                if event.tool_call:
                                    data["tool_call"] = {
                                        "id": event.tool_call.id,
                                        "name": event.tool_call.name,
                                    }
                            elif event.type == "retry":
                                # provider-transient-retry D5: synligt försök.
                                # Innehåller aldrig svarstext — web-UI:t visar
                                # "försöker igen (n/m)" i stället för att
                                # strömmen ser död ut under väntan.
                                data["attempt"] = getattr(event, 'attempt', 0)
                                data["reason"] = getattr(event, 'reason', '')
                            elif event.type in ("done", "error"):
                                # Terminal-händelse från loopen: klienten får
                                # sitt avslut, så garantin nedan ska inte
                                # lägga till ett syntetiskt done efteråt.
                                _terminal_sent['value'] = True
                                data["finish_reason"] = event.finish_reason
                                if event.type == "done":
                                    # Verklig token-usage från loopen —
                                    # frontend bokför per meddelande.
                                    data["input_tokens"] = getattr(
                                        event, 'input_tokens', 0) or 0
                                    data["output_tokens"] = getattr(
                                        event, 'output_tokens', 0) or 0
                                    # Bevara avslutsmetadata för serverns
                                    # persistens (2.1/2.3): avslutsorsak +
                                    # ev. fel från max_rounds-avslutet.
                                    state['finish_reason'] = event.finish_reason
                                    # Verklig usage till serverns egen
                                    # persistens (restore-webui-token-usage
                                    # 3.1). Utan den skrevs assistant-raden
                                    # med 0/0 och `usage_reported=True` →
                                    # raden SÅG mätt ut men cost_usd blev
                                    # strukturellt 0. Klientens POST kunde
                                    # inte rädda det: den nås inte vid tomt
                                    # svar, och den bokför på en annan rad.
                                    state['input_tokens'] = data["input_tokens"]
                                    state['output_tokens'] = data["output_tokens"]
                                    # Per-varv-uppdelning (webui-show-work-again
                                    # 4.1): input_tokens är summan över varv.
                                    # Utan den här får raden ett sexsiffrigt
                                    # tal utan förklaring.
                                    state['rounds'] = getattr(event, 'rounds', 0) or 0
                                    state['round_inputs'] = list(
                                        getattr(event, 'round_inputs', None) or [])
                                    # TokenEvent bär ingen cached/model — de
                                    # fylls av _finalize_stream_turn via
                                    # _persist_stream_answer (modell ur
                                    # state['model_real'] satt nedan, eller ur
                                    # sessionens coworker).
                                    ev_err = getattr(event, 'error', '') or ''
                                    if ev_err:
                                        state['error'] = ev_err
                            yield f"data: {json.dumps(data)}\n\n"
                        pending = handler.get_pending()
                        if pending:
                            yield (f"data: {json.dumps({
                                'type': pending['type'],
                                **pending['data'],
                                'session_uuid': session_uuid,
                            })}\n\n")
                        # Avregistreringen sker i generate():s finally (D3) —
                        # den här raden är kvar som snabbväg på den lyckliga
                        # vägen, men den är inte längre garanten. `pop(key,
                        # None)` är idempotent, så dubbleringen är ofarlig.

                        # Tidsmåtten bärs i `state` (D3) — samma väg som
                        # finish_reason och tokens. Sätts även när serien är
                        # tom (alla nollor): en tur utan innehållshändelser
                        # ska skriva 0, inte lämna fälten oskrivna.
                        state['timing'] = _compute_turn_timing(
                            _timing_marks, _turn_started)

                    # Fresh cursor + env for the post-teardown phase:
                    # tool handlers run ORM calls while streaming.
                    from odoo import api as _api
                    from odoo.modules.registry import Registry as _Registry
                    # state initierades i generate()-scopets början (se ovan)
                    # så att finally alltid har den. loop_obj fylls här.
                    state['loop_obj'] = None
                    # ── ÄKTA STREAMING (session-history-relevance 3.4) ──
                    # Tidigare samlades HELA strömmen i en lista
                    # (`_collect(_stream(...))`) och yieldades först efteråt
                    # → klienten såg ingenting förrän hela svaret var klart
                    # (mätt: första SSE-händelse efter 2,41 s, totaltid 2,41 s).
                    # Nu driver en bakgrundstråd async-generatorn och lägger
                    # chunks i en kö som yieldas direkt — samma mönster som
                    # /ai/v1/chat/completions använder.
                    import queue as _queue
                    import threading as _threading
                    _chunk_q = _queue.Queue(maxsize=256)
                    _SENTINEL = object()
                    _stream_err = {'exc': None}
                    _loop_holder = {'loop': loop}

                    with _Registry(gen_dbname).cursor() as gen_cr:
                        gen_env = _api.Environment(gen_cr, gen_uid, gen_context)
                        # Nu finns cursorn — låt loopens checkpoint callback
                        # committa den vid varje runda-gräns.
                        _cr_holder['cr'] = gen_cr

                        def _drive_stream():
                            """Kör async-generatorn i egen loop, putta chunks."""
                            asyncio.set_event_loop(loop)
                            try:
                                async def _run(agen):
                                    try:
                                        async for chunk in agen:
                                            _chunk_q.put(chunk)
                                    finally:
                                        try:
                                            await agen.aclose()
                                        except Exception:
                                            pass  # best-effort: tyst fallback — se etiketteringsregeln

                                _agen = _stream(gen_env)
                                loop.run_until_complete(_run(_agen))
                            except Exception as _e:
                                _stream_err['exc'] = _e
                            finally:
                                _chunk_q.put(_SENTINEL)

                        _thread = _threading.Thread(
                            target=_drive_stream, daemon=True)
                        _thread_holder['thread'] = _thread
                        _thread.start()

                        # Yielda direkt medan tråden producerar.
                        #
                        # Keepalive (webui-stream-feedback 4.1): `get` väntar
                        # här medan tråden arbetar. Under en lång
                        # verktygskörning kommer inget event alls — och utan
                        # livstecken ger klienten upp och visar
                        # "Anslutningen till AI-servern bröts" trots att
                        # servern arbetar. Mätt 2026-11-05: sju webbsökningar
                        # tog 7–20 s och chatten bröt mitt i.
                        #
                        # Timeouten sätts till KEEPALIVE_THRESHOLD (inte 300)
                        # så vi vaknar i tid och kan skicka ett livstecken.
                        # `_queue.Empty` betyder "ingen chunk än", inte
                        # "streamen är död" — den distinktionen fanns inte
                        # förut (300 s timeout behandlade tystnad som fel).
                        while True:
                            try:
                                _item = _chunk_q.get(
                                    timeout=KEEPALIVE_THRESHOLD)
                            except _queue.Empty:
                                yield 'data: {"type": "keepalive"}\n\n'
                                continue
                            if _item is _SENTINEL:
                                break
                            yield _item

                        _thread.join(timeout=30)

                        # Strömfel fångas upp och persisteras INNAN det
                        # kastas vidare (2026-10-08).
                        #
                        # Tidigare stod `raise _stream_err['exc']` FÖRE
                        # persistensen nedan. Ett providerfel (t.ex. 400 från
                        # en uttömd combo-provider) propagerade då förbi både
                        # verktygsraderna och assistantsvaret och hamnade
                        # direkt i except-grenen längst ned. Följden: turen
                        # lämnades med enbart en user-rad — tråden såg
                        # "stannad" ut och användaren fick inget svar alls
                        # (session 23584, fråga 2).
                        #
                        # Nu persisteras turen alltid, oavsett om strömmen
                        # lyckades: _persist_stream_answer är idempotent och
                        # skriver en assistant-rad med felet i
                        # sessionsmetadata (error_detail). Därefter kastas
                        # felet vidare så klienten fortfarande får sitt
                        # error-event.
                        _stream_exc = _stream_err['exc']
                        if _stream_exc is not None:
                            state.setdefault(
                                'error',
                                '%s: %s' % (type(_stream_exc).__name__,
                                            _stream_exc))
                            # Markera avslutsorsaken som 'error' så sessionen
                            # skiljer ett avbrutet anrop från en normal
                            # avslutning (2.3). Sätts bara om loopen inte
                            # redan hunnit rapportera en egen orsak.
                            if not state.get('finish_reason'):
                                state['finish_reason'] = 'error'

                        # ── TERMINAL-GARANTI (punkt 5, 2026-11-10) ──────
                        # Här har kön tömts och tråden är klar. Har INGET
                        # done/error sänts till klienten vet den inte att
                        # turen är slut — och `EventSource` ger upp med
                        # "Anslutningen till AI-servern bröts". Det var
                        # precis vad som hände session 28076 (2026-11-10
                        # 13:27): AgentLoop brände `max_rounds`, det sista
                        # sammanfattningsanropet tog 12 s extra, och när
                        # generatorn stängdes efter sista `yield` fanns
                        # ingen terminal-händelse kvar. Användaren fick ett
                        # felmeddelande om nätverket — för en tidsgräns i
                        # modellen.
                        #
                        # Vi skickar ett syntetiskt `done` med den
                        # finish_reason vi har. Klienten stänger strömmen
                        # själv på done, visar det som redan streamats och
                        # slipper felrutan. `state` bär redan det som ska
                        # persisteras — det här eventet är det sista
                        # användaren ser, inte det sista vi sparar.
                        if not _terminal_sent['value']:
                            _reason = state.get('finish_reason') or 'done'
                            _payload = {
                                'type': 'done',
                                'finish_reason': _reason,
                                'input_tokens': state.get('input_tokens', 0) or 0,
                                'output_tokens': state.get('output_tokens', 0) or 0,
                                'rounds': state.get('rounds', 0) or 0,
                            }
                            if state.get('error'):
                                _payload['error'] = state['error']
                            _terminal_sent['value'] = True
                            _logger.info(
                                'stream: emitting synthetic done (%s) — the '
                                'loop ended without a terminal event '
                                '(session %s)', _reason, session_id)
                            yield f"data: {json.dumps(_payload)}\n\n"

                        # Efter streamen: persistera turen (verktygsrader +
                        # avslutande assistantsvar). Servern är garanten (2.1).
                        #
                        # Anropet sker via _finalize_stream_turn så att
                        # EXAKT samma väg kan köras från finally när klienten
                        # kopplar ner mitt i strömmen. Funktionen är
                        # idempotent — den i finally blir en no-op härifrån.
                        #
                        # Tidigare stod _persist_stream_tool_lines,
                        # _persist_stream_answer och gen_cr.commit() inline
                        # HÄR. Ett GeneratorExit vid `yield` ovan hoppade då
                        # över alltihop (session 23801: fyra user-rader, noll
                        # assistantsvar, sessionen kvar som 'active').
                        _finalize_ok = _finalize_stream_turn(
                            gen_dbname, gen_uid, gen_context, session_id,
                            full_response, state)
                        if not _finalize_ok:
                            # Faller igenom till finally, som försöker igen.
                            _logger.warning(
                                'stream turn finalize missed in try-phase; '
                                'retrying in finally (session %s)',
                                session_id)

                        # Först nu — turen är persisterad — kastas strömfelet
                        # vidare till except-grenen och blir ett error-event.
                        if _stream_exc is not None:
                            raise _stream_exc
                finally:
                    # D3: avregistrera WebUI-handlern — ALLTID, inte bara på
                    # den lyckliga vägen (se _unregister_webui_handler_safely).
                    _unregister_webui_handler_safely(_handler_key)
                    # session-history-relevance 3.5: låt streaming-tråden bli
                    # klar först — annars kan finally röra loopen medan tråden
                    # fortfarande kör den (drain/aclose/close kolliderar).
                    #
                    # HELA städningen är kast-säker (2026-10-12): om klienten
                    # kopplade ner är vi här via GeneratorExit, och en
                    # generator får inte kasta ut något annat under stängning
                    # — då blir det 'generator ignored GeneratorExit' och
                    # generatorn kan aldrig stängas.
                    try:
                        # SERVERNS GARANTI (2.1) — körs ÄVEN när klienten
                        # kopplat ner mitt i strömmen. Utan detta lämnades
                        # turen med enbart en user-rad (session 23801).
                        # Idempotent: no-op om try-fasen redan persisterade.
                        _finalize_stream_turn(
                            gen_dbname, gen_uid, gen_context, session_id,
                            full_response, state)
                    except Exception:
                        _logger.warning(
                            'stream turn finalize in finally failed',
                            exc_info=True)
                    try:
                        _th = _thread_holder.get('thread')
                        if _th is not None and _th.is_alive():
                            _th.join(timeout=30)
                    except Exception:
                        _logger.warning(
                            'stream thread join failed', exc_info=True)
                    # Stäng providerns httpx-klient innan loopen stängs —
                    # annars lämnas httpx's interna task pending (asyncio
                    # 'Task was destroyed but it is pending!').
                    import asyncio as _sdbg
                    try:
                        # Drain pending async_generator_athrow-tasks (från
                        # GC:ade inre generatorer) innan loopen stängs.
                        # Tidsbegränsad (4.1): en hängande uppstädning fick
                        # annars worker-tråden att leva till limit_time_real
                        # (session 20286: 21 min → tvingad reload).
                        if loop is not None:
                            _drain_tasks_with_timeout(loop, timeout=5.0)
                    except Exception:
                        pass  # best-effort: tyst fallback — se etiketteringsregeln
                    try:
                        if loop is not None and gen_provider is not None:
                            loop.run_until_complete(gen_provider.aclose())
                    except Exception:
                        _logger.warning(
                            'provider aclose failed', exc_info=True)
                    # loop.close() var OSKYDDAD och kastade 'Cannot close a
                    # running event loop' när loopen var upptagen. Inuti
                    # finally under GeneratorExit förvandlade det
                    # BrokenPipeError till 'generator ignored GeneratorExit'
                    # — generatorn kunde inte stängas och inget efter den
                    # kördes (2026-10-12).
                    try:
                        if loop is not None:
                            loop.close()
                    except Exception:
                        _logger.warning(
                            'event loop close failed', exc_info=True)
            except Exception as e:
                # provider-transient-retry 6.2: ett uttömt retry ska nå
                # användaren som ett BEGRIPLIGT fel — inte som ett brutet
                # anslutningsfel. Felet bär antal försök och sista orsak, så
                # "rate limit, 3 försök" går att skilja från "modellen finns
                # inte".
                from odoo.addons.ai_agent_core.core.provider import (
                    ProviderRetriesExhausted, GatewayRejection)
                if isinstance(e, ProviderRetriesExhausted):
                    _logger.warning(
                        'provider gave up after %s attempts (%s) — the stream ends with an error', e.attempts, e.last_reason)
                    # Begripligt meddelande i stället för klassnamnet
                    # (punkt 3, 2026-11-10). Utan detta visade web-UI:t
                    # "Anslutningen till AI-servern bröts" för en uttömd
                    # kvot — användaren fick leta i loggen för att förstå
                    # att det var rate limit. Orsaken översätts här, en
                    # gång, för alla kanaler.
                    _msg = _humanize_provider_error(e)
                elif isinstance(e, GatewayRejection):
                    _logger.warning(
                        'gateway rejected model %s: %s', e.model, e.reason)
                    _msg = _humanize_provider_error(e)
                else:
                    _logger.error("SSE stream error: %s", e, exc_info=True)
                    _msg = str(e)
                # Terminal-händelse skickad — garantin ska inte lägga till
                # ett syntetiskt done ovanpå felet.
                _terminal_sent['value'] = True
                # Spara felet i state så att finaliseringen skriver det på
                # sessionen (error_detail) — annars går en misslyckad tur
                # inte att granska i efterhand.
                state['error'] = _msg
                if not state.get('finish_reason'):
                    state['finish_reason'] = 'error'
                try:
                    yield f"data: {json.dumps({'type': 'error', 'message': _msg})}\n\n"
                except (BrokenPipeError, GeneratorExit):
                    # Klienten har redan kopplat ner. Vi kan inte skicka
                    # något — men felet är redan sparat i `state`, och
                    # finally persisterar det. Att kasta vidare här hade
                    # blivit 'generator ignored GeneratorExit'.
                    _logger.info(
                        'stream: client gone before the error event could '
                        'be sent (%s) — persisting it on the session instead',
                        _msg[:120])

        return request.make_response(
            generate(),
            headers={
                'Content-Type': 'text/event-stream',
                'Cache-Control': 'no-cache',
                'Connection': 'keep-alive',
                'X-Accel-Buffering': 'no',
            }
        )

    @http.route('/ai/chat', type='http', auth='public', sitemap=False)
    def chat_ui(self, **kw):
        """Render standalone AI chat interface with threads, theme, and responsive design."""
        user = request.env.user

        # Load quests that have a web_ui init type (filtered by access).
        # Only ACTIVE coworkers (soft-delete flag) with status='active' —
        # otherwise archived/duplicate coworkers leak into the selector.
        quests = request.env['ai.coworker'].sudo().search(
            [('status', '=', 'active'), ('active', '=', True)],
            order='sequence asc, name asc',
        )
        accessible_quests = []
        for q in quests:
            # Check access via _quest_is_accessible or fallback
            if _quest_is_accessible and user:
                if not _quest_is_accessible(q, user):
                    continue
                accessible_quests.append(q)
            else:
                if q.show_in_chat and not q.group_ids and not q.user_ids:
                    accessible_quests.append(q)

        # Filter to only quests with an active web_ui init type
        web_ui_quests = []
        for q in accessible_quests:
            web_ui_init = q.init_type_ids.filtered(
                lambda it: it.init_type == 'web_ui' and it.enabled
            )
            if web_ui_init:
                web_ui_quests.append(q)

        # Default AI-medarbetare: bolagets val (res.company), annars första
        # tillgängliga web_ui-coworker. Default-valet är ett bolagsbeslut —
        # det låg tidigare som en flagga på coworkern.
        company_default = request.env.company.sudo()._ai_default_coworker()
        default_quest = next(
            (q for q in web_ui_quests if company_default and q.id == company_default.id),
            web_ui_quests[0] if web_ui_quests else None,
        )

        default_option = ''
        quest_items = ''
        if default_quest:
            default_option = (
                f'<option value="{default_quest.id}" '
                f'data-name="{escape(default_quest.name)}" selected>'
                f'{escape(default_quest.name)}</option>'
            )
        for q in web_ui_quests:
            if default_quest and q.id == default_quest.id:
                continue
            quest_items += (
                f'<option value="{q.id}" data-name="{escape(q.name)}">{escape(q.name)}</option>'
            )

        default_qid = str(default_quest.id) if default_quest else ''
        default_qname = escape(default_quest.name) if default_quest else 'General Assistant'

        # Load user's threads (most recent 50)
        thread_items = ''
        if user and user.id:
            sessions = request.env['ai.coworker.session'].sudo().search([
                ('user_id', '=', user.id),
                ('active', '=', True),
            ], order='write_date desc', limit=50)
            for s in sessions:
                name = s.name or 'Thread'
                thread_items += (
                    f'<div class="thread-item" data-id="{s.id}" data-name="{escape(name)}">'
                    f'<span class="thread-icon">📝</span>'
                    f'<span class="thread-name">{escape(name)}</span>'
                    f'<span class="thread-delete" title="Radera">×</span>'
                    f'</div>'
                )

        html = (_CHAT_HTML_v3
                .replace('<!-- DEFAULT_OPTION -->', default_option)
                .replace('<!-- QUEST_OPTIONS -->', quest_items)
                .replace('<!-- WELCOME_TITLE -->', default_qname)
                .replace('<!-- DEFAULT_QUEST_ID -->', default_qid)
                .replace('<!-- DEFAULT_QUEST_NAME -->', default_qname)
                .replace('<!-- THREAD_ITEMS -->', thread_items)
                .replace('<!-- USER_AUTH_FLAG -->',
                         'true' if (user and not user._is_public()) else 'false'))
        # no-store: chat_template.html is inline JS — a cached page keeps
        # running stale frontend code after deploys (bit us in production)
        return Response(html, headers=[
            ('Content-Type', 'text/html; charset=utf-8'),
            ('Cache-Control', 'no-store, must-revalidate'),
        ])

    # === Skills API (slash commands) ===

    @http.route('/ai/quest/skills', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def quest_skills(self, coworker_id=None, **kw):
        """Return available skills for a quest as JSON.

        Used by the web chat UI to populate the slash-command
        dropdown. Returns skills from the quest's agents,
        identity, and quest-specific copies.
        """
        skills = []
        if coworker_id:
            try:
                quest = request.env['ai.coworker'].sudo().browse(int(coworker_id))
                if quest.exists():
                    available = quest.get_available_skills()
                    for s in available:
                        skills.append({
                            'name': s['name'],
                            'description': s['description'][:200],
                            'trigger_keywords': s['trigger_keywords'],
                            'category': s['category'],
                        })
            except Exception as e:
                _logger.warning('quest_skills error: %s', e)

        return Response(
            json.dumps({'skills': skills}),
            content_type='application/json',
        )

    @http.route('/ai/skill/<int:skill_id>', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def skill_get(self, skill_id, **kw):
        """Return full skill data as JSON for auto-init context."""
        try:
            skill = request.env['ai.skill'].sudo().browse(skill_id)
            if not skill.exists():
                return Response(json.dumps({'error': 'Skill not found'}),
                              status=404, content_type='application/json')
            # A4: `recipe_text` är skillens hela instruktionsrecept. En
            # gruppbunden skill får inte läcka den till en användare utan
            # gruppen — rutten är publik och gjorde ingen prövning alls.
            if skill.group_ids:
                user_groups = set(request.env.user.groups_id.ids)
                if not (user_groups & set(skill.group_ids.ids)):
                    _logger.warning(
                        'skill_get denied: uid %s lacks the group for skill %s',
                        request.env.user.id, skill.id)
                    return Response(json.dumps({'error': 'Forbidden'}),
                                  status=403,
                                  content_type='application/json')
            return Response(json.dumps({
                'id': skill.id,
                'name': skill.name,
                'description': skill.description or '',
                'category': skill.category or 'general',
                'trigger_keywords': skill.trigger_keywords or '',
                'recipe_text': skill.recipe_text or '',
            }), content_type='application/json')
        except Exception as e:
            return Response(json.dumps({'error': str(e)}),
                          status=500, content_type='application/json')

    # === Model API (quest model selector) ===

    @http.route('/ai/quest/models', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def quest_models(self, coworker_id=None, **kw):
        """Return available models for a quest's agents with is_vision flag.

        Uses ai_agent_core fields only: agent_ids → agent_id.model_id → ai.model.
        """
        models = []
        seen = set()
        if coworker_id:
            try:
                quest = request.env['ai.coworker'].sudo().browse(int(coworker_id))
                if quest.exists():
                    for qa in quest.agent_ids:
                        agent = qa.agent_id
                        if not agent.model_id:
                            continue
                        ai_model = agent.model_id
                        model_name = ai_model.name
                        if ai_model.id in seen:
                            continue
                        seen.add(ai_model.id)
                        models.append({
                            'name': model_name,
                            'display_name': ai_model.display_name or model_name,
                            'is_vision': bool(ai_model.is_vision),
                            'agent_name': agent.name,
                            'model_id': ai_model.id,
                        })
            except Exception as e:
                _logger.warning('quest_models error: %s', e)

        return Response(
            json.dumps({'models': models}),
            content_type='application/json',
        )

    @http.route('/ai/interrupt/poll', type='http', auth='public', cors='*', sitemap=False)
    def interrupt_poll(self, session_uuid=None, **kw):
        """SSE endpoint for interrupt events (needs_input, needs_approval)."""
        if not session_uuid:
            return Response(
                json.dumps({"error": "Missing session_uuid"}),
                status=400, content_type='application/json',
            )

        def generate():
            handler = _handler_for_uuid(session_uuid)
            if not handler:
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                return

            # Väntande godkännanden (tools-run-approval-channel): en begäran
            # som `/ai/v1/tools/run` registrerat levereras FÖRE eventuella
            # SSE-händelser. Den ligger kvar tills den besvaras — att poll:a
            # om ska inte tappa frågan.
            approvals = handler.get_approvals()
            if approvals:
                yield f"data: {json.dumps(approvals[0].to_dict())}\n\n"
                return

            # A6: loopen hade ingen tidsgräns. `while True: ... sleep(0.5)` i
            # en WSGI-tråd blockerar EN worker tills ett interrupt dyker upp
            # — eller för alltid om inget kommer. Med ett fåtal samtidiga
            # webbsessioner tog poll-rutterna slut på worker-poolen och HELA
            # Odoo slutade svara, inte bara AI-vyn.
            #
            # 30 s räcker gott: klienten poll:ar om efter `done`, och ett
            # interrupt som dröjer längre än så levereras på nästa poll.
            # Tidsgränsen är ett tak för hur länge en worker får hållas, inte
            # en garanti att interruptet kommer inom 30 s.
            deadline = time.monotonic() + INTERRUPT_POLL_TIMEOUT
            while time.monotonic() < deadline:
                pending = handler.get_pending()
                if pending:
                    yield f"data: {json.dumps(pending)}\n\n"
                    return
                time.sleep(0.5)

            # Tidsgränsen nådd — säg `done` så klienten kan poll:a om.
            yield f"data: {json.dumps({'type': 'done', 'reason': 'poll_timeout'})}\n\n"

        return request.make_response(
            generate(),
            headers={
                'Content-Type': 'text/event-stream',
                'Cache-Control': 'no-cache',
            }
        )

    @http.route('/ai/interrupt/respond', type='json', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def interrupt_respond(self, session_uuid=None, response=None, **kw):
        """POST endpoint for human response to interrupt."""
        if not session_uuid or not response:
            return {"error": "Missing session_uuid or response"}

        handler = _handler_for_uuid(session_uuid)
        if not handler:
            return {"error": "No pending interrupt for this session"}

        # Godkännandesvar (tools-run-approval-channel 3.x): klienten svarar
        # på en begäran med `request_id` + `approved`. Formen skiljs från
        # det vanliga `ask`-svaret (en sträng) så att de två kanalerna inte
        # blandas ihop.
        #
        # AUTENTISERING (4.1): ett godkännande är en behörighetshandling och
        # får inte kunna lämnas av en anonym anropare. Samma API-nyckel som
        # `/ai/v1/tools/run` kräver. `ask`-svaret (en sträng) lämnas orört —
        # det är web-UI:ts egen kanal och har sin egen auth-modell.
        if isinstance(response, dict) and response.get('request_id'):
            if not _check_api_key_request():
                return {"error": "Unauthorized"}
            request_id = str(response['request_id'])
            approved = response.get('approved') is True
            reason = str(response.get('reason') or '')
            # Avtrycket (hitl-hard-stop-pi-channel D3): klienten ekar
            # tillbaka begärans `args_digest`. Stämmer det inte avvisas
            # svaret och begäran ligger kvar — ett godkännande får inte
            # flyttas till ett anrop med andra argument.
            digest = response.get('args_digest')
            if not handler.answer_approval(
                    request_id, approved, reason, args_digest=digest):
                return {"error": "No pending approval with that request_id "
                                 "and args_digest"}
            return {"status": "ok", "request_id": request_id,
                    "approved": approved}

        handler.set_response(response)
        return {"status": "ok"}

    # === Thread API (web-chat-threads-memory change) ===

    @http.route('/ai/threads', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def thread_list(self, **kw):
        """List user's threads — filtrerat på vald coworker (coworker_id)."""
        user = request.env.user
        if not user or not user.id:
            return Response(json.dumps({"threads": []}), content_type='application/json')
        domain = [
            ('user_id', '=', user.id),
            ('active', '=', True),
        ]
        cw_id = kw.get('coworker_id')
        if cw_id:
            try:
                domain.append(('coworker_id', '=', int(cw_id)))
            except (ValueError, TypeError):
                pass  # best-effort: tyst fallback — se etiketteringsregeln
        sessions = request.env['ai.coworker.session'].sudo().search(
            domain, order='write_date desc', limit=50)
        return Response(json.dumps({
            "threads": [{
                "id": s.id,
                "name": s.name or 'Thread',
                "coworker_id": s.coworker_id.id if s.coworker_id else None,
                "skill_id": s.skill_id.id if s.skill_id else None,
                "last_activity": str(s.write_date) if s.write_date else None,
                "message_count": s.line_count,
            } for s in sessions]
        }), content_type='application/json')

    @http.route('/ai/threads', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def thread_create(self, **kw):
        """Create a new thread.

        När en NY tråd skapas (web-UI:ets "/new" skapar tråden lazy vid
        första meddelandet) markeras användarens tidigare AKTIVA sessioner
        som done (finish_reason='new_session') — den gamla konversationen är
        "klar" tills den öppnas igen (då förblir den done; återupptagning
        sker via selectThread → thread_get, inte via status).
        """
        user = request.env.user
        # Parse JSON body for type='http' POST
        body = json.loads(request.httprequest.data or '{}')
        name = body.get('name', 'New Thread')
        # Clean name: remove newlines, collapse spaces, trim, limit length
        name = ' '.join(str(name).split())[:50]
        coworker_id = body.get('coworker_id') or body.get('quest_id')
        skill_id = body.get('skill_id')
        # Builder context: the auto-init prompt ("Study this quest…") makes a
        # useless thread name — name the thread after the subject quest instead
        context_quest = body.get('context_quest')
        if context_quest:
            try:
                cq = request.env['ai.coworker'].sudo().browse(int(context_quest))
                if cq.exists():
                    name = cq.name[:50]
            except (ValueError, TypeError):
                pass  # best-effort: tyst fallback — se etiketteringsregeln
        vals = {
            'name': name,
            'user_id': user.id if user.id else None,
            'status': 'active',
            'init_type': 'web_ui',
        }
        if coworker_id:
            vals['coworker_id'] = int(coworker_id)
        if skill_id:
            vals['skill_id'] = int(skill_id)
        session = request.env['ai.coworker.session'].sudo().create(vals)

        # /new-semantik: stäng användarens övriga aktiva sessioner.
        if user and user.id:
            try:
                request.env['ai.coworker.session'].sudo().search([
                    ('user_id', '=', user.id),
                    ('status', '=', 'active'),
                    ('id', '!=', session.id),
                ]).write({
                    'status': 'done',
                    'finish_reason': 'new_session',
                    'end_date': fields.Datetime.now(),
                })
            except Exception:
                _logger.warning('thread_create: close previous sessions failed',
                                exc_info=True)

        return Response(json.dumps({"id": session.id, "name": session.name}),
                       content_type='application/json')

    @http.route('/ai/threads/<int:thread_id>/close', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def thread_close(self, thread_id, **kw):
        """Stäng en tråd (anropas av web-UI:et när användaren klickar /new).

        Markerar sessionen done med finish_reason='closed' så att statusen
        speglar att konversationen är avslutad. Idempotent: en redan done/
        error-session rörs inte.
        """
        session = request.env['ai.coworker.session'].sudo().browse(thread_id)
        if session.exists() and session.status == 'active':
            session.write({
                'status': 'done',
                'finish_reason': 'closed',
                'end_date': fields.Datetime.now(),
            })
        return Response(json.dumps({"status": "ok"}), content_type='application/json')

    @http.route('/ai/threads/<int:thread_id>', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def thread_get(self, thread_id, **kw):
        """Get thread with messages."""
        # A4: ägarkontroll — annars läste vem som helst någon annans tråd.
        session, _denied = _require_session_owner(thread_id)
        if _denied:
            return _denied
        lines = session.session_line_ids.sorted('sequence')
        # Konversationsrader (user/assistant/system) visas i UI:t;
        # tool-rader är granskningsdata och exponeras separat som tool_lines
        # så de inte renderas som AI-meddelanden i trådvyn.
        conv_lines = [l for l in lines if l.role != 'tool']
        tool_lines = [l for l in lines if l.role == 'tool']
        # Sessionsaggregat (restore-webui-token-usage 2.1) — se
        # `_thread_usage_block` för varför klienten inte får summera själv.
        usage = _thread_usage_block(session)
        return Response(json.dumps({
            "id": session.id,
            "name": session.name or '',
            "coworker_id": session.coworker_id.id if session.coworker_id else None,
            "coworker_name": session.coworker_id.name if session.coworker_id else None,
            "status": session.status,
            "finish_reason": session.finish_reason,
            "messages": [{
                "role": l.role,
                "content": l.content or '',
                "tool_name": l.tool_name,
                "debug_info": l.debug_info or '',
                # `reasoning` sparades redan på raden men utelämnades i svaret,
                # så en omladdad tråd tappade modellens tänketext
                # (webui-show-work-again 2.1). Klienten får allt sparat
                # arbete i ett svar — samma skäl som `usage`-blocket.
                "reasoning": l.reasoning or '',
                "tool_calls": l.tool_calls or '',
                # Källorna sparades på raden (source_urls, en URL per rad)
                # men nådde aldrig svaret — klienten kunde därför inte
                # rendera dem vid omladdning (webui-show-work-again).
                "source_urls": l.source_urls or '',
                "model_real": l.model_real or '',
                "token_input": l.token_input or 0,
                "token_output": l.token_output or 0,
                "token_sys": l.token_sys or 0,
            } for l in conv_lines],
            "tool_lines": [{
                "tool_name": l.tool_name or '',
                "content": (l.content or '')[:500],
                "token_sys": l.token_sys or 0,
            } for l in tool_lines],
            "usage": usage,
        }), content_type='application/json')

    @http.route('/ai/threads/<int:thread_id>', type='http', auth='public',
                methods=['PUT'], csrf=False, sitemap=False)
    def thread_rename(self, thread_id, **kw):
        """Rename a thread."""
        session, _denied = _require_session_owner(thread_id)
        if _denied:
            return _denied
        body = json.loads(request.httprequest.data or '{}')
        name = body.get('name', '')
        session.name = name[:200]
        return Response(json.dumps({"status": "ok"}), content_type='application/json')

    @http.route('/ai/threads/<int:thread_id>', type='http', auth='public',
                methods=['DELETE'], csrf=False, sitemap=False)
    def thread_delete(self, thread_id, **kw):
        """Delete a thread (soft-delete by setting active=False)."""
        session, _denied = _require_session_owner(thread_id)
        if _denied:
            return _denied
        session.active = False
        return Response(json.dumps({"status": "ok"}), content_type='application/json')

    @http.route('/ai/threads/<int:thread_id>/respond', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def thread_save_response(self, thread_id, **kw):
        """Save an assistant response to a thread (called by frontend after streaming).

        Accepts token tracking fields: token_input, token_output, model_real
        (riktig usage från SSE done-händelsen, annars frontend-estimat).
        Bokföring per meddelande:
          - user-raden (senaste) får requestens input-tokens
          - assistant-raden får output-tokens + debug/källor/tool_calls
        Detta gör att token_sys per rad = (input|output) × sys_multiplier och
        session.token_sys = Σ rader ≈ (input+output) × multiplier (som förr).
        """
        body = json.loads(request.httprequest.data or '{}')
        content = body.get('content', '')
        role = body.get('role', 'assistant')
        model_real = body.get('model_real', '')
        token_input = body.get('token_input', 0)
        token_output = body.get('token_output', 0)
        debug_info = body.get('debug', '')
        sources = body.get('sources') or []
        tool_calls = body.get('tool_calls') or ''
        if not content.strip():
            return Response(json.dumps({"status": "ok"}), content_type='application/json')
        session = request.env['ai.coworker.session'].sudo().browse(thread_id)
        quest = session.coworker_id if session else None
        if session.exists():
            # Resolve sys_multiplier from ai.model if model_real is provided.
            # Kanal-medvetet via _resolve_from_real (record-id/coworker-agenter).
            sys_mult = 1.0
            if model_real:
                ai_model = request.env['ai.model']._resolve_from_real(
                    model_real, quest)
                if ai_model:
                    sys_mult = ai_model.sys_multiplier

            # tool_calls: lista (frontend) eller redan serialiserad sträng.
            tool_calls_json = (
                tool_calls if isinstance(tool_calls, str) else json.dumps(
                    tool_calls, ensure_ascii=False))

            # Idempotent (3.1): servern har redan persisterat turens
            # assistantsvar — ett identiskt klient-svar ska inte dubbleras.
            session._save_client_response(
                content=content,
                role=role,
                model_real=model_real,
                token_input=0,
                token_output=token_output,
                debug_info=debug_info,
                source_urls='\n'.join(
                    str(s) for s in sources if str(s).startswith('http')),
                tool_calls=tool_calls_json,
                sys_multiplier=sys_mult,
            )

            # ── "En rad bokförs en gång" (3.4) ───────────────────────
            # Servern bokför numera turens verkliga usage själv
            # (_persist_stream_answer → assistant-raden). Klientens POST
            # får berika (debug/källor/tool_calls), men INTE lägga samma
            # tokens en gång till: då dubbelräknas sessionens token_sys
            # och därmed budgettaket. Vi bokför därför bara det som
            # servern inte redan skrivit.
            #
            # OBS: ai.coworker.session.line är APPEND-ONLY. `sys_multiplier`,
            # `token_input` och `token_output` står i `_IMMUTABLE_FIELDS`
            # (models/ai_session_line.py) — att skriva dem på en redan
            # bokförd rad kastar UserError → HTTP 400 → SSE-avbrott →
            # "Anslutningen till AI-servern bröts" i webb-UI:t (2026-10-28).
            # Skrivningen nedan sker därför bara när `usage_reported` är
            # False, dvs. när raden ännu inte bokförts.
            booked_input = 0
            booked_output = 0
            user_lines = session.session_line_ids.filtered(
                lambda l: l.role == 'user').sorted('sequence', reverse=True)
            _u = user_lines[:1] if user_lines else None
            if _u:
                booked_input = _u.token_input or 0
                # Senaste user-raden får requestens input-tokens (riktig
                # usage eller estimat) så varje meddelande visar sin
                # prompt-kostnad — men bara om den inte redan är bokförd.
                # ⚠ 0 sätts ALDRIG över ett befintligt värde: en
                # upprepad POST med tom usage nollade tidigare den
                # riktiga siffran.
                if token_input and not booked_input:
                    _u.write({
                        'token_input': token_input,
                        'token_output': 0,
                        'sys_multiplier': sys_mult,
                        'usage_reported': True,
                    })
                    booked_input = token_input
                elif booked_input and not _u.usage_reported:
                    _u.write({'usage_reported': True})
            # Assistant-raden: räkna in den bara om den inte redan är
            # mätt. `_save_client_response` skriver 0/0 när servern äger
            # siffrorna, så ett värde här betyder att den inte gjorde det.
            if role == 'assistant':
                a_lines = session.session_line_ids.filtered(
                    lambda l: l.role == 'assistant').sorted(
                        'sequence', reverse=True)
                _a = a_lines[:1] if a_lines else None
                if _a and not _a.usage_reported:
                    booked_output = _a.token_output or 0
                    if _a.token_input:
                        booked_input = _a.token_input

            # Also update session totals
            session.token_input += booked_input
            session.token_output += booked_output
            session.write_date = fields.Datetime.now()

            # Increment quest all-time totals
            if session.coworker_id:
                quest = session.coworker_id
                quest.total_input_tokens += booked_input
                quest.total_output_tokens += booked_output
                # `total_sys_tokens` is a DERIVATIVE of the rows and must not
                # be incremented (see ai_coworker.p.py). This write path forced
                # an UPDATE on the ai_coworker row per answer and collided with
                # the other agents' writes (serialization failure).
                # Trigger cap check
                if quest.monthly_cap_mtokens:
                    quest.check_cap()

                # Hermes-lärande (agent-memory-governance 4.x): LLM-reflektion
                # i bakgrunden när medarbetaren är aktivt lärande. Tråden
                # skapar EGEN DB-cursor/env (requestens stängs efter svar).
                if quest and quest.learning == 'active' and role == 'assistant':
                    try:
                        quest._maybe_learn_async(session.id)
                    except Exception:
                        pass  # best-effort: tyst fallback — se etiketteringsregeln

                # Proactive company mission evolution (Hole 9)
                try:
                    if quest.use_company_info and role == 'assistant' and len(session.session_line_ids) >= 4:
                        company = request.env.user.company_id
                        if company.company_mission and request.env.user.has_group('base.group_system'):
                            # Check thresholds
                            config = request.env['ir.config_parameter'].sudo()
                            interval = int(config.get_param('company.mission_review_interval_days', '30'))
                            confidence_threshold = float(config.get_param('company.mission_confidence_threshold', '0.7'))
                            last_review = company.company_mission_last_review or company.company_values_last_review
                            if not last_review or (fields.Datetime.now() - last_review).days >= interval:
                                # Thread the detection — don't block the response
                                import threading
                                threading.Thread(
                                    target=_detect_and_suggest_mission,
                                    args=(session.id, content, company.id, confidence_threshold),
                                    daemon=True,
                                ).start()
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln

            _logger.info(
                "Saved response to session %s: booked %d in/%d out "
                "tokens (POST offered %d/%d), model=%s",
                thread_id, booked_input, booked_output, token_input,
                token_output, model_real or 'unknown')

            # Multi-surface: mirror assistant response to channel for buzz workspaces
            if quest and quest.orchestration_mode == 'buzz' and quest.channel_id and role == 'assistant':
                try:
                    # Post as the first agent, or fallback to root
                    agent = quest.agent_ids[:1].agent_id if quest.agent_ids else None
                    author = agent.partner_id if agent and agent.partner_id else request.env.ref('base.partner_root')
                    quest.channel_id.sudo().with_context(
                        buzz_web_ui_sync=True
                    ).message_post(
                        body=f'<p>{escape(content)}</p>',
                        message_type='comment',
                        subtype_xmlid='mail.mt_comment',
                        author_id=author.id,
                    )
                except Exception:
                    _logger.warning('Failed to mirror assistant response to channel', exc_info=True)

        return Response(json.dumps({"status": "ok"}), content_type='application/json')

    @http.route('/ai/thread/search', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def thread_search(self, q='', **kw):
        """Search threads by message content."""
        user = request.env.user
        if not q or len(q) < 2 or not user or not user.id:
            return Response(json.dumps({"threads": []}), content_type='application/json')
        lines = request.env['ai.coworker.session.line'].sudo().search([
            ('content', 'ilike', q),
            ('session_id.user_id', '=', user.id),
            ('session_id.active', '=', True),
        ], limit=50)
        thread_ids = list(set(lines.mapped('session_id.id')))
        sessions = request.env['ai.coworker.session'].sudo().browse(thread_ids)
        return Response(json.dumps({
            "threads": [{
                "id": s.id,
                "name": s.name or 'Thread',
                "last_activity": str(s.write_date) if s.write_date else None,
            } for s in sessions]
        }), content_type='application/json')

    # === Powerbox API (slash command) ===

    @http.route('/ai/powerbox/lookup', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def powerbox_lookup(self, model=None, res_id=None, **kw):
        """Return powerbox quests available for a given model/record.

        Called by the frontend slash-command widget when user types '/'.
        Returns quests filtered by the record's model.

        Fix 2026-09-03: tom/None modell får INTE returnera tom lista — då
        försvinner alla coworkers. Frontend kan anropa med model='' när
        det aktuella fältet inte har en känd modell; då visas de
        obegränsade (model_ids=False = tillgängliga överallt).

        Composer först (complete-powerbox-transcript 4.1): när
        `ai_agent_transcript` är installerad och en `ai.composer` matchar
        interface-punkten returneras dess coworker som ENDA svar. Annars
        används coworker-fallbacken nedan oförändrad — de befintliga
        powerbox-coworkrarna svarar exakt som före ändringen.
        """
        model = (model or '').strip()

        # Avsikt före härledning: en konfigurerad composer vinner.
        composer_coworker = _powerbox_composer_coworker(request.env, model)
        if composer_coworker:
            quests = composer_coworker
        else:
            quests = self._powerbox_coworker_fallback(model)

        return Response(json.dumps({
            "quests": [{
                "id": q.id,
                "name": q.name,
                "sub_description": q.sub_description or '',
                "icon": q._POWERBOX_SVG if hasattr(q, '_POWERBOX_SVG') else '',
                "color": q.color,
            } for q in quests]
        }), content_type='application/json')

    @staticmethod
    def _powerbox_coworker_fallback(model):
        """Coworkers with `init_type=powerbox` matching the model.

        This is the pre-composer behaviour, kept verbatim so the 11
        existing powerbox coworkers answer unchanged when no composer
        matches (4.2).
        """
        domain = [
            ('status', '=', 'active'),
            ('active', '=', True),
            ('init_type_ids.init_type', '=', 'powerbox'),
            ('init_type_ids.enabled', '=', True),
        ]
        if model:
            domain += ['|',
                       ('model_ids.model', '=', model),
                       ('model_ids', '=', False)]
        else:
            # Ingen känd modell — visa de obegränsade (inga modellkrav).
            domain += [('model_ids', '=', False)]

        return request.env['ai.coworker'].sudo().search(
            domain, order='sequence asc, name asc')

    @http.route('/ai/powerbox/run', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def powerbox_run(self, **kw):
        """Run a powerbox quest with text content from a field.

        POST body: {coworker_id, text, model, res_id}
        Returns AI-processed text.
        """
        body = json.loads(request.httprequest.data or '{}')
        # Frontend (powerbox.js) skickar quest_id — alias för coworker_id.
        coworker_id = body.get('coworker_id') or body.get('quest_id')
        text = body.get('text', '').strip()
        model = body.get('model', '')
        res_id = body.get('res_id')

        if not coworker_id or not text:
            return Response(json.dumps({"error": "Missing coworker_id or text"}),
                          content_type='application/json', status=400)

        quest = request.env['ai.coworker'].sudo().browse(int(coworker_id))
        if not quest.exists():
            return Response(json.dumps({"error": "Quest not found"}),
                          content_type='application/json', status=404)
        # A4: pröva åtkomst INNAN någon LLM-körning startas — annars kunde
        # vem som helst bränna en coworker's budget genom att gissa ett id.
        if _quest_is_accessible is None:
            _logger.error(
                'powerbox_run: _quest_is_accessible is None (import error) — denying the call instead of running unprotected')
            return Response(json.dumps({"error": "Forbidden"}),
                          content_type='application/json', status=403)
        if not _quest_is_accessible(quest, request.env.user):
            _logger.warning(
                'powerbox_run denied: uid %s has no access to coworker %s',
                request.env.user.id, quest.id)
            return Response(json.dumps({"error": "Forbidden"}),
                          content_type='application/json', status=403)
        if 'powerbox' not in quest.init_type_ids.filtered('enabled').mapped('init_type'):
            return Response(json.dumps({"error": "Quest not configured as powerbox"}),
                          content_type='application/json', status=404)

        try:
            result = quest.powerbox(
                prompt=text,
                res_model=model,
                res_id=int(res_id) if res_id else None,
            )
            return Response(json.dumps({
                "status": "ok",
                "result": result,
                "quest_name": quest.name,
            }), content_type='application/json')
        except Exception as e:
            _logger.error('Powerbox run error: %s', e)
            return Response(json.dumps({
                "error": str(e),
            }), content_type='application/json', status=500)

    # === Improvement & Upload ===

    @http.route('/ai/learn', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def learn_command(self, **kw):
        """/learn command — update personal companion identity (Hole 3)."""
        user = request.env.user
        body = json.loads(request.httprequest.data or '{}')
        learning = body.get('learning', '').strip()
        coworker_id = body.get('coworker_id')

        if not learning:
            return Response(json.dumps({"error": "Empty learning"}),
                          content_type='application/json', status=400)

        # Find the quest (personal companion or specified)
        quest = None
        if coworker_id:
            # A4: `/learn` skriver till en coworkers identitet. Ett godtyckligt
            # coworker_id lät vem som helst ändra någon annans companion.
            # Bind till användarens EGEN companion: antingen den angivna om
            # den är användarens personal_coworker, eller användarens egen.
            candidate = request.env['ai.coworker'].sudo().browse(
                int(coworker_id))
            own = user.personal_coworker_id
            if not candidate.exists() or not own or candidate.id != own.id:
                _logger.warning(
                    '/learn denied: uid %s tried to write to coworker %s (own companion: %s)',
                    user.id, coworker_id, own.id if own else None)
                return Response(json.dumps({
                    "error": "You can only teach your own companion"
                }), content_type='application/json', status=403)
            quest = candidate
        elif user.personal_coworker_id:
            quest = user.personal_coworker_id

        if not quest or not quest.exists():
            return Response(json.dumps({
                "error": "No personal companion found. Enable it in Settings first."
            }), content_type='application/json', status=404)

        identity = quest.identity_id
        if not identity:
            return Response(json.dumps({
                "error": "Quest has no identity to update"
            }), content_type='application/json', status=400)

        # Determine what to update based on learning content
        learning_lower = learning.lower()
        if any(kw in learning_lower for kw in ('prefers', 'prefer', 'gillar', 'like', 'korta svar', 'short answer', 'stil', 'style')):
            identity.style = (identity.style or '') + f'\n- {learning}'
            field_updated = 'style'
        elif any(kw in learning_lower for kw in ('jobbar med', 'work with', 'arbetar', 'fokus', 'focus', 'domain')):
            identity.user_model = (identity.user_model or '') + f'\n- {learning}'
            field_updated = 'user_model'
        else:
            identity.user_model = (identity.user_model or '') + f'\n- {learning}'
            field_updated = 'user_model'

        _logger.info('/learn: updated %s.%s for quest %s: %s',
                    identity.name, field_updated, quest.name, learning[:80])

        return Response(json.dumps({
            "status": "ok",
            "message": f"Jag har noterat: '{learning[:100]}' (uppdaterade {field_updated}).",
            "field": field_updated,
        }), content_type='application/json')

    # === Session document API ===

    @http.route('/ai/session/<int:session_id>/record_context',
                type='json', auth='user', methods=['POST'], csrf=False,
                sitemap=False)
    def session_record_context(self, session_id, model=None, res_id=None,
                               res_ids=None, **kw):
        """Koppla en record (eller markering) till en session.

        Anropas av formulär-/list-vyns "Fråga AI om denna post"-åtgärd.
        Sätter sessionens ai_record_*-fält — den kanoniska bäraren (D1).

        Body: {session_id, model, res_id}     — singular (form-vy)
              {session_id, model, res_ids:[…]} — plural (list-vy)

        OBS (D1b): `_ai_context_model`/`_ai_context_id` sätts ALDRIG här.
        De betyder "aktuell session" och läses av HITL, NATS-kontexten och
        sessionsminnena.
        """
        session = request.env['ai.coworker.session'].browse(int(session_id))
        if not session.exists():
            return {'success': False, 'error': 'Session not found'}
        if not model or model not in request.env:
            return {'success': False, 'error': 'Unknown model: %s' % model}
        coworker = session.coworker_id
        try:
            if res_ids:
                ids = [int(i) for i in res_ids]
                session._set_records_context(
                    request.env[model].browse(ids),
                    max_records=coworker._ai_record_setting(
                        'ai_record_max_records') if coworker else None,
                    include_chatter=bool(coworker._ai_record_setting(
                        'ai_record_include_chatter')) if coworker else False)
                return {'success': True, 'count': len(ids)}
            if res_id:
                session._set_record_context(
                    request.env[model].browse(int(res_id)))
                return {'success': True, 'count': 1}
            return {'success': False, 'error': 'res_id or res_ids is required'}
        except Exception as e:
            _logger.warning('record_context: misslyckades: %s', e)
            return {'success': False, 'error': str(e)}

    @http.route('/ai/session/<int:session_id>/documents', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def session_documents(self, session_id, **kw):
        """List uploaded documents for a session."""
        session, _denied = _require_session_owner(session_id)
        if _denied:
            return _denied

        memories = request.env['ai.memory'].sudo().search([
            ('session_id', '=', session.id),
            ('archived', '=', False),
        ])

        def _doc(m):
            att = m.source_attachment_id
            if not att and m.faiss_attachment_id:
                # legacy rows: the FAISS index attachment is not the source
                # file, but it is the only attachment we know about.
                att = m.faiss_attachment_id
            url = ''
            if att:
                if not att.access_token:
                    att.generate_access_token()
                url = '/web/content/%d?access_token=%s&download=true' % (
                    att.id, att.access_token)
            return {
                "id": m.id,
                "name": m.name or 'Dokument',
                "content_preview": (m.content or '')[:200],
                "memory_type": m.memory_type,
                "tags": m.tags or '',
                "can_remove": True,
                "attachment_id": att.id if att else None,
                "url": url,
            }

        return Response(json.dumps({
            "documents": [_doc(m) for m in memories]
        }), content_type='application/json')

    @http.route('/ai/memory/<int:memory_id>/archive', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def memory_archive(self, memory_id, **kw):
        """Archive a memory (soft delete)."""
        memory = request.env['ai.memory'].sudo().browse(memory_id)
        if not memory.exists():
            return Response(json.dumps({"status": "ok"}),
                          content_type='application/json')
        # A4: minnet kan höra till en session — då gäller sessionens ägare.
        # Minnen utan session (globala/companion) kräver admin, eftersom det
        # inte finns någon ägare att pröva mot.
        if memory.session_id:
            _sess, _denied = _require_session_owner(memory.session_id.id)
            if _denied:
                return _denied
        else:
            user = request.env.user
            if not (user.id == request.env.ref('base.user_admin').id
                    or user.has_group('base.group_system')):
                _logger.warning(
                    'memory_archive denied: uid %s against sessionless memory %s',
                    user.id, memory.id)
                return Response(json.dumps({"error": "Forbidden"}),
                              status=403, content_type='application/json')
        memory.archived = True
        return Response(json.dumps({"status": "ok"}),
                      content_type='application/json')

    @http.route('/ai/improve', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def improve_quest(self, **kw):
        """Förbättra-kommando: uppdatera quest med feedback."""
        user = request.env.user
        body = json.loads(request.httprequest.data or '{}')
        coworker_id = body.get('coworker_id')
        guidance_text = body.get('guidance', '')
        if not guidance_text.strip():
            return Response(json.dumps({"error": "Empty improvement text"}),
                          content_type='application/json', status=400)
        quest = request.env['ai.coworker'].sudo().browse(int(coworker_id)) if coworker_id else None
        if not quest or not quest.exists():
            return Response(json.dumps({"error": "Quest ej hittad"}),
                          content_type='application/json', status=404)
        is_admin = user.has_group('base.group_system')
        is_owner = quest.user_id and quest.user_id.id == user.id
        if not (is_admin or is_owner):
            return Response(json.dumps({"error": "Missing permission"}),
                          content_type='application/json', status=403)
        memory = request.env['ai.memory'].sudo().create({
            'name': f'Forbattring: {guidance_text[:80]}',
            'content': guidance_text,
            'coworker_id': quest.id,
            'category': 'feedback',
            'importance': 'high',
        })
        if quest.identity_id:
            existing = quest.identity_id.user_model or ''
            new_entry = f"\n- Forbattring ({fields.Datetime.now()}): {guidance_text[:200]}"
            quest.identity_id.user_model = (existing + new_entry)[:4000]
        _logger.info("Improvement on quest %s: %s", quest.name, guidance_text[:100])
        return Response(json.dumps({
            "status": "ok", "memory_id": memory.id,
            "message": f"Forbattring sparad for '{quest.name}'.",
        }), content_type='application/json')

    @http.route('/ai/upload', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def upload_document(self, **kw):
        """Ladda upp dokument → RAG-minne (text eller FAISS).

        Accepts optional session_id to bind memory to a specific session.
        Stores the original file as ir.attachment linked to the session.
        """
        # Frontend (chat_template.html) skickar quest_id - alias for
        # coworker_id (samma monster som /ai/powerbox/run m.fl.).
        coworker_id = kw.get('coworker_id') or kw.get('quest_id')
        session_id = kw.get('session_id')
        memory_type = kw.get('memory_type', 'text')
        file_obj = request.httprequest.files.get('file')
        if not file_obj:
            return Response(json.dumps({"error": "Ingen fil"}),
                          content_type='application/json', status=400)
        filename = file_obj.filename
        content = file_obj.read()
        text = _extract_text(filename, content)
        if not text or not text.strip():
            return Response(json.dumps({"error": "Kunde ej extrahera text"}),
                          content_type='application/json', status=400)
        quest = request.env['ai.coworker'].sudo().browse(int(coworker_id)) if coworker_id else None
        session = None
        if session_id:
            # A4: uppladdning till någon annans session nekas. Rutten var en
            # oautentiserad filläsare som skapade ir.attachment med sudo()
            # kopplad till ett valfritt session_id — vem som helst kunde
            # därmed plantera filer i en annan användares tråd.
            session, _denied = _require_session_owner(session_id)
            if _denied:
                return _denied

        # Store original file as ir.attachment linked to session
        attachment = None
        if session:
            # NOTE: ir.attachment.datas expects BASE64 text; passing raw
            # bytes makes Odoo base64.b64decode() the file content, which
            # silently corrupts it (T/11520). Use 'raw' for raw bytes.
            attachment = request.env['ir.attachment'].sudo().create({
                'name': filename,
                'raw': content,
                'res_model': 'ai.coworker.session',
                'res_id': session.id,
                'mimetype': file_obj.content_type or 'application/octet-stream',
            })
            # The chat UI runs as the public user, which has no read ACL
            # on ir.attachment. Generate an access token so the tokenised
            # /web/content/<id>?access_token=... link works without
            # making the file public.
            attachment.generate_access_token()

        if memory_type == 'faiss':
            # Create FAISS memory from uploaded document
            try:
                from langchain_core.documents import Document
                doc = Document(page_content=text, metadata={'source': filename})
                memory = request.env['ai.memory'].sudo().create({
                    'name': f'FAISS: {filename}',
                    'content': text[:2000],
                    'quest_id': quest.id if quest else None,
                    'session_id': session.id if session else None,
                    'agent_id': quest.agent_ids[0].agent_id.id if quest and quest.agent_ids else None,
                    'category': 'fact',
                    'importance': 'medium',
                    'memory_type': 'faiss',
                    'tags': f'uploaded,faiss,{filename}',
                    'source_attachment_id': attachment.id if attachment else None,
                })
                chunk_count = memory.create_vector([doc])
                return Response(json.dumps({
                    'status': 'ok', 'filename': filename,
                    'chars': len(text), 'chunks': chunk_count,
                    'memory_id': memory.id,
                    'attachment_id': attachment.id if attachment else None,
                    'message': f"'{filename}' indexerat som FAISS ({chunk_count} chunks).",
                }), content_type='application/json')
            except Exception as e:
                _logger.warning('FAISS upload failed, falling back to text: %s', e)
                # Fall through to text mode

        # Plain text upload (existing behavior)
        chunks = _chunk_text(text, 2000)
        memories = []
        for i, chunk in enumerate(chunks):
            m = request.env['ai.memory'].sudo().create({
                'name': f'{filename} (del {i+1})' if len(chunks) > 1 else filename,
                'content': chunk,
                'quest_id': quest.id if quest else None,
                'session_id': session.id if session else None,
                'category': 'fact',
                'importance': 'medium',
                'tags': f'uploaded,{filename}',
                'source_attachment_id': attachment.id if attachment else None,
            })
            memories.append(m.id)
        _logger.info("Upload: %s (%d chars, %d chunks)", filename, len(text), len(chunks))
        return Response(json.dumps({
            "status": "ok", "filename": filename,
            "chars": len(text), "chunks": len(chunks),
            "memory_ids": memories,
            "message": f"'{filename}' uppladdat ({len(chunks)} minnesposter).",
        }), content_type='application/json')


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

# Forward reference only. WebUIInterruptHandler is imported lazily inside
# generate() (to avoid a circular import at module load), so the name is not
# bound at module level. The annotation is a string and is never evaluated.
#
# KÄND BEGRÄNSNING (A7): denna dict är IN-PROCESS. `/ai/interrupt/poll` och
# `/ai/interrupt/respond` fungerar därför bara om båda träffar samma
# worker-process. Med flera workers (eller efter en omstart) svarar
# respond "No pending interrupt for this session" trots att ett interrupt
# väntar i en annan process. Se docs/failures.md.
_webui_handlers: dict[str, 'WebUIInterruptHandler'] = {}  # noqa: F821


def _start_title_thread(session):
    """Starta namngivningstråden (steg B) EFTER att turen committats.

    Tråden öppnar en egen cursor och skriver samma session-rad. Startas den
    medan requestens transaktion ännu är öppen kolliderar den med radlåset
    och dör på "could not serialize access due to concurrent update" — det
    såg ut som att steg B aldrig körde. Därför anropas denna först efter
    commit; den får aldrig fälla en körning.
    """
    try:
        session._maybe_update_title_async()
    except Exception as _title_err:  # noqa: BLE001 — får aldrig fälla en körning
        _logger.warning(
            'Title update failed for session %s: %s',
            getattr(session, 'id', '?'), _title_err)


# ── Godkännandekanal för /ai/v1/tools/run (tools-run-approval-channel) ──
#
# `/tools/run` har ingen SSE-ström, så det finns ingen `session_uuid` att
# slå upp en handler på. Vi registrerar därför en handler per Odoo-session
# i samma in-process-dict som stream-vägen använder, med en deterministisk
# nyckel. Klienten får nyckeln i svaret och poll:ar `/ai/interrupt/poll`
# med den.
#
# KÄNT: samma begränsning som A7 ovan — dicten är in-process. Med flera
# workers måste poll och respond träffa samma process. Det är samma
# villkor som stream-vägen redan lever under.

APPROVAL_TIMEOUT = 60.0
"""Time a /tools/run call waits for a human answer (seconds)."""


def _approval_key(sess):
    """Deterministisk handler-nyckel för en Odoo-session."""
    return 'tools-run-%s' % (getattr(sess, 'id', 0) or 0)


#: Verktyg som Pi-vägen (`/tools/run`) släpper igenom UTAN ett extra
#: godkännande när coworkern saknar egna `auto_allowed_tools`.
#:
#: VARFÖR: en Pi-agent är en människa som delegerat arbetet — hon startade
#: sessionen, ser varje anrop i terminalen och kan avbryta. Ett "ja" per
#: skrivning gör agenten obrukbar för det hon bad om.
#:
#: VAD SOM INTE INGÅR: `odoo_call_method` och `odoo_unlink`. De är hårda
#: stopp, prövas före den här listan i `PermissionEngine.evaluate()` och
#: nekas alltid på den här ytan. Klienten kan välja bort listan helt med
#: `permission_defaults: 'ask'`.
_TOOLS_RUN_DEFAULT_ALLOW = frozenset({
    'odoo_create',
    'odoo_write',
    'task_update_fields',
    'task_set_status',
    'prd_module_design',
    'note_create',
    'note_create_from_conversation',
    'note_create_from_record',
})


def _approval_handler_for(sess):
    """Handler för sessionen — skapas vid behov.

    Returns:
        WebUIInterruptHandler eller None om sessionen inte finns.
    """
    if not sess or not sess.exists():
        return None
    from odoo.addons.ai_agent_core.core.interrupt import WebUIInterruptHandler
    key = _approval_key(sess)
    handler = _get_webui_handler(key)
    if handler is None:
        handler = WebUIInterruptHandler(key, env=sess.env)
        _register_webui_handler(key, handler)
    return handler


def _register_approval(handler, tool_name, args, decision, tool=None):
    """Registrera en väntande begäran. Returnerar ApprovalRequest."""
    import uuid as _uuid
    from odoo.addons.ai_agent_core.core.interrupt import (
        ApprovalRequest, args_digest)
    req = ApprovalRequest(
        request_id=str(_uuid.uuid4()),
        tool_name=tool_name,
        # ENDAST nycklar — aldrig värden (2.2).
        arg_keys=sorted(args.keys()) if isinstance(args, dict) else [],
        # `Decision` bär ingen riskklass — härled den ur verktyget.
        risk_class=str(getattr(tool, 'risk_level', '') or ''),
        reason=str(getattr(decision, 'reason', '') or ''),
        # Avtryck av argumenten (hitl-hard-stop-pi-channel D3): binder
        # godkännandet till exakt det anrop människan såg, utan att värdena
        # lagras. Beräknas på de REDAN normaliserade argumenten.
        args_digest=args_digest(args),
    )
    handler.register_approval(req)
    return req


async def _wait_for_approval(handler, request_id, timeout=None):
    """Vänta på svar. None = ingen svar inom tidsgränsen.

    Svaret kan komma till en ANNAN worker än den som väntar (Odoo kör med
    flera processer och `/ai/interrupt/respond` landar där klienten råkar
    träffa). Därför läses beslutet också ur DB-posten (`take_db_decision`) —
    den väntande processen kan inte se det i sitt eget minne.
    """
    timeout = APPROVAL_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + timeout
    poll = 0
    while time.monotonic() < deadline:
        answer = handler.take_approval_response(request_id)
        if answer is not None:
            return answer
        # DB-läsningen öppnar en egen cursor per gång — läs var 5:e varv
        # (1 s), inte 5 gånger i sekunden.
        if poll % 5 == 0:
            try:
                decided = handler.take_db_decision(request_id)
            except Exception:  # noqa: BLE001 — DB-läsning får aldrig fälla väntan
                decided = None
            if decided is not None:
                return decided
        poll += 1
        await asyncio.sleep(0.2)
    try:
        handler.expire_approval(request_id)
    except Exception:  # noqa: BLE001
        pass
    return None


def _log_approval(sess, tool_name, request_id, args):
    """Logga ett godkännande — utan argumentvärden (4.2)."""
    _logger.info(
        'tools/run APPROVED: tool=%s session=%s request=%s user=%s arg_keys=%s',
        tool_name, getattr(sess, 'id', 0), request_id,
        getattr(request.env.user, 'id', 0) if request else '-',
        sorted(args.keys()) if isinstance(args, dict) else [])


def _log_denial(sess, tool_name, request_id, reason):
    """Logga ett nekande (4.3)."""
    _logger.warning(
        'tools/run NEKAT: tool=%s session=%s request=%s reason=%s',
        tool_name, getattr(sess, 'id', 0), request_id or '-', reason)


def _register_specialist_tools(tools, specialists):
    """Registrera specialisternas verktyg på ett ToolRegistry.

    Bryts ut ur `stream()` så att den funktionen inte växer över
    komplexitetsgränsen i .ruff.toml (C901 = 113). Samma tre rader användes
    på två ställen när SupervisorLoop pensionerades.
    """
    from odoo.addons.ai_agent_core.core.tools import specialist_tools
    for spec_tool in specialist_tools([
            (s.name, s.description, s.loop) for s in specialists]):
        if spec_tool.name not in tools:
            tools.register(spec_tool)


def _get_webui_handler(session_uuid: str):
    return _webui_handlers.get(session_uuid)

def _handler_for_uuid(session_uuid: str):
    """Hämta handlern — skapa den om den inte finns i DENNA worker.

    VARFÖR (HITL-B, 2026-12-07): `_webui_handlers` är in-process. Med 8
    workers registrerar `/ai/v1/tools/run` begäran i worker A medan
    `/ai/interrupt/poll` landar i worker B. B hade ingen handler alls och
    svarade `done` direkt — anropet timade ut trots att ärendet fanns i
    databasen. Handlern är numera bara ett tunt skal över DB, så den kan
    skapas på begäran utan att något går förlorat.
    """
    handler = _get_webui_handler(session_uuid)
    if handler is not None:
        return handler
    from odoo.addons.ai_agent_core.core.interrupt import WebUIInterruptHandler
    try:
        handler = WebUIInterruptHandler(session_uuid, env=request.env)
    except Exception:  # noqa: BLE001 — poll ska aldrig krascha på detta
        return None
    _register_webui_handler(session_uuid, handler)
    return handler


def _register_webui_handler(session_uuid: str, handler):
    _webui_handlers[session_uuid] = handler

def _unregister_webui_handler(session_uuid: str):
    _webui_handlers.pop(session_uuid, None)


def _unregister_webui_handler_safely(handler_key: dict):
    """Avregistrera strömmens handler från en `finally` (D3).

    `generate()` är en generator. Klienten kan koppla ner vid vilket
    `yield` som helst; då kastas GeneratorExit förbi raden efter loopen och
    handlern blev kvar i `_webui_handlers` för evigt — en per avbruten
    stream. `finally` körs alltid.

    Kast-säkert: en generator får inte kasta annat än GeneratorExit under
    stängning. `pop(key, None)` är redan idempotent, så ett andra anrop
    (lycklig väg + finally) är ofarligt.

    Args:
        handler_key: dict med nyckeln 'session_uuid' (None innan strömmen
            hunnit registrera sin handler).
    """
    try:
        session_uuid = handler_key.get('session_uuid')
        if session_uuid:
            _unregister_webui_handler(session_uuid)
    except Exception:  # noqa: BLE001 — städning får ej kasta
        _logger.warning('webui handler unregister failed', exc_info=True)


def _get_quest_memories(quest, session_id=None, query=None) -> str:
    """Get consolidated + FAISS + session memories for quest's system prompt.

    Args:
        quest: ai.coworker record
        session_id: Optional session ID for session-level memories
        query: Optional search query for FAISS vector search
    """
    parts = []
    try:
        # 1. Consolidated text memories
        memories = request.env['ai.memory'].sudo().search([
            ('quest_id', '=', quest.id),
            ('consolidated', '=', True),
            ('archived', '=', False),
        ], limit=20)
        if memories:
            items = [f"- {m.content}" for m in memories]
            parts.append("## Learned about this coworker\n" + "\n".join(items))
    except Exception as e:
        _logger.warning('quest-memory (consolidated) misslyckades: %s', e)

    try:
        # 2. Agent-artefakter — via KOPPLINGEN, inte via ai.memory.agent_id
        # (ai-memory-okf-format). Den gamla envägsvägen kunde bara se
        # artefakter som ägdes av en enda agent; nu ser varje agent de
        # artefakter som kopplats till den, oavsett vem som skapade dem.
        #
        # `memory_type='faiss'` är borta: memory_type bär KÄLLAN, inte
        # lagringsformatet, och alla artefakter söks nu med pgvector.
        if query:
            agent_ids = quest.agent_ids.mapped('agent_id').ids
            if agent_ids:
                links = request.env['ai.agent.memory'].sudo().search([
                    ('agent_id', 'in', agent_ids),
                    ('active', '=', True),
                    ('role', '=', 'knowledge'),
                ])
                today = fields.Date.context_today(links)
                current = links.filtered(lambda l: l._is_current(today))
                for mem in current.mapped('memory_id').filtered(
                        lambda m: not m.archived):
                    chunks = mem.faiss_search(query, k=3)
                    if chunks:
                        parts.append(
                            "## Agent Knowledge\n" + '\n---\n'.join(chunks[:3]))
    except Exception as e:
        _logger.warning('quest-memory (agent knowledge) misslyckades: %s', e)

    try:
        # 3. Session-level memories (uploaded documents)
        if session_id:
            session_memories = request.env['ai.memory'].sudo().search([
                ('session_id', '=', int(session_id)),
                ('archived', '=', False),
                ('memory_type', '=', 'faiss'),
            ])
            for mem in session_memories:
                if query:
                    chunks = mem.faiss_search(query, k=3)
                else:
                    chunks = [mem.content[:500]] if mem.content else []
                if chunks:
                    parts.append("## Uploaded Documents\n" + '\n---\n'.join(chunks[:3]))
    except Exception as e:
        _logger.warning('quest-memory (uploaded documents) misslyckades: %s', e)

    return "\n\n".join(parts) if parts else ""


async def _collect(agen):
    """Collect all items from an async generator into a list.

    Always closes the async generator (even on exception / early exit) so no
    pending task is left behind when the owning event loop is closed — which
    otherwise triggers asyncio's ``Task was destroyed but it is pending!``
    warning (``async_generator_athrow``) and spams the Odoo log.
    """
    result = []
    try:
        async for item in agen:
            result.append(item)
    finally:
        # Ensure the generator (and its httpx/streaming under-generators) is
        # torn down before loop.close() in the caller. aclose() is idempotent —
        # safe even after a normal (exhausted) iteration.
        try:
            await agen.aclose()
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
    return result


def _compute_turn_timing(marks, started=None):
    """Räkna tidsmåtten ur en serie stämpelpar (kanalprestanda 2.2).

    Indata: ``marks`` — lista av ``(kind, t)`` där ``kind`` är ``'token'``,
    ``'thinking'`` eller ``'tool'`` och ``t`` är ``time.perf_counter()``.
    ``started`` — när turen började behandlas; saknas den används första
    stämpeln.

    Utdata: ``{'first_token': s, 'first_visible_token': s, 'first_tool': s,
    'longest_gap': s, 'stream': s}`` i sekunder med tre decimaler.

    Skillnaden mellan ``first_token`` och ``first_visible_token``
    (webui-thinking-and-turn-metrics 3.1): ``first_token`` är den FÖRSTA
    innehållshändelsen oavsett typ — för en resonerande modell är det
    resonemanget, som användaren inte ser. ``first_visible_token`` räknar
    bara ``'token'``, dvs. det som faktiskt ritas. Session 28674: 2,676 s
    till första händelsen, ~40 s till första synliga tecknet. Ett enda fält
    gjorde att turen såg snabb ut medan användaren väntade en minut.

    ``first_tool`` (3.1/4.1): första ``'tool'``-stämpeln, 0 om turen aldrig
    anropade ett verktyg. Fältet ``first_tool_seconds`` fanns på modellen men
    fylldes aldrig — noll på samtliga rader i drift.

    Gränsfallen (2.2):
    * tom serie → alla 0 (inget att mäta — inte "snabb").
    * en enda händelse → gap 0, stream 0, first_token = t − started.
    * bara ``'thinking'`` → ``first_visible_token`` = 0, INTE ``first_token``
      och inte ``None``: användaren fick inget synligt svar.
    * ett långt uppehåll → gap = det LÄNGSTA enskilda intervallet, inte
      summan av alla.

    ``first_token`` är en övre gräns: stämpeln tas när chunk-konsumenten ser
    händelsen, vilket är den tid användaren faktiskt väntar (kön är kort —
    en ``Queue.get`` per chunk).
    """
    if not marks:
        return {'first_token': 0.0, 'first_visible_token': 0.0,
                'first_tool': 0.0, 'longest_gap': 0.0, 'stream': 0.0}
    first_t = marks[0][1]
    last_t = marks[-1][1]
    base = started if started is not None else first_t
    first_visible_t = next((t for kind, t in marks if kind == 'token'), None)
    first_tool_t = next((t for kind, t in marks if kind == 'tool'), None)
    longest_gap = 0.0
    for (_kind_a, t_a), (_kind_b, t_b) in zip(marks, marks[1:]):
        gap = t_b - t_a
        if gap > longest_gap:
            longest_gap = gap
    return {
        'first_token': round(max(first_t - base, 0.0), 3),
        'first_visible_token': (
            round(max(first_visible_t - base, 0.0), 3)
            if first_visible_t is not None else 0.0),
        'first_tool': (
            round(max(first_tool_t - base, 0.0), 3)
            if first_tool_t is not None else 0.0),
        'longest_gap': round(max(longest_gap, 0.0), 3),
        'stream': round(max(last_t - first_t, 0.0), 3),
    }



def _openai_tool_call(name, preview, call_id, arguments=None):
    """Bygg ett OpenAI-format tool_call för assistant-radens tool_calls.

    OpenAI-formatet kräver {'id', 'type': 'function', 'function': {'name',
    'arguments'}} — det är ENDA formatet där tool-raden kan paras med sin
    assistant-rad via tool_call_id. Preview-texten behålls i arguments så
    att historiken fortfarande är läsbar för modellen.

    Saknas call_id (gamla poster) genereras ett stabilt id från namn+innehåll
    så att paret ändå hänger ihop inom turen.
    """
    cid = (call_id or '').strip()
    if not cid:
        cid = 'call_%s_%s' % (
            re.sub(r'[^A-Za-z0-9_]', '_', str(name or 'tool')),
            abs(hash((name, str(preview)[:80]))) % 100000)
    # Argumenten är det som gör raden granskningsbar (webui-show-work-again
    # 3.1). Tidigare bara `preview` — radens resultat — vilket inte säger vad
    # verktyget anropades med. `preview` behålls som fält så historiken
    # fortfarande är läsbar för modellen.
    args = dict(arguments or {})
    args['preview'] = str(preview)[:200]
    return {
        'id': cid,
        'type': 'function',
        'function': {
            'name': str(name or ''),
            'arguments': json.dumps(args, ensure_ascii=False),
        },
    }


def _next_session_sequence(env, session_id):
    """Nästa lediga sekvensvärde för en sessionsrad.

    Härleds från sessionens HÖGSTA befintliga sekvens — inte från antalet
    rader. Radantalet motsvarar inte sekvensvärdet så snart verktygsrader
    skrivits direkt, och då kolliderar två rader (web-ui-session-kontext D3;
    samma bugg gav en dubblerad user-rad i session 18204).

    Samma mönster som `ai_coworker.py` använder.
    """
    last = env['ai.coworker.session.line'].sudo().search(
        [('session_id', '=', session_id)],
        order='sequence desc, id desc', limit=1)
    return (last.sequence or 0) + 1


def _persist_stream_tool_lines(env, session_id, loop_obj):
    """Persistera verktygsanrop från en web-chat-stream som tool-rader.

    Körs efter att SSE-generatorn strömmat klart (egen cursor). loop_obj.
    tool_history = [(tool_name, preview, tool_call_id), ...] fylls av
    AgentLoop. Idempotent: rader som redan finns för sessionen hoppas över,
    så en retry/återkörning inte duplicerar.

    B1: idempotensen nycklas på `tool_call_id`, inte på `tool_name`. Att
    nyckla på namnet tappade alla upprepade anrop av samma verktyg — en tur
    som gjorde `odoo_search` två gånger med olika argument skrev bara EN rad,
    och den andra sökningen försvann ur historiken. Poster utan call_id
    (skrivna före 2026-10-08) faller tillbaka på namnet, eftersom de inte har
    något annat att identifiera sig med.

    tool_call_id sparas på raden (2026-10-08) så att historiken kan byggas
    om i giltigt OpenAI-format — utan det avvisar strikta providers hela
    anropet med 422 "missing field tool_call_id".
    """
    if not session_id or not loop_obj:
        return
    from odoo.addons.ai_agent_core.core.loop import tool_history_entries
    history = tool_history_entries(
        getattr(loop_obj, 'tool_history', None))
    if not history:
        return
    session = env['ai.coworker.session'].sudo().browse(int(session_id))
    if not session.exists():
        return
    tool_lines = session.session_line_ids.filtered(
        lambda l: l.role == 'tool')
    existing_ids = {l.tool_call_id for l in tool_lines if l.tool_call_id}
    # Poster utan call_id kan bara identifieras på namn — behåll den
    # bakåtkompatibla nyckeln för dem.
    existing_names = {l.tool_name for l in tool_lines
                      if l.tool_name and not l.tool_call_id}
    base_seq = _next_session_sequence(env, session.id)
    written = 0
    for (t_name, t_preview, t_call_id, t_args) in history:
        if t_call_id and t_call_id in existing_ids:
            continue
        if not t_call_id and t_name in existing_names:
            continue
        tool_cost = 500  # default (ai.tool.sys_token_cost)
        try:
            tool_rec = env['ai.tool'].sudo().search(
                [('name', '=', t_name)], limit=1)
            if tool_rec:
                tool_cost = tool_rec.sys_token_cost
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        # Argumenten sparas så raden går att granska (webui-show-work-again
        # 3.2). Samma tak som `content` (2000 tecken): en `odoo_write` med
        # ett stort fältvärde får inte bli större än resultatet.
        try:
            _args_json = json.dumps(dict(t_args or {}), ensure_ascii=False)
        except (TypeError, ValueError):
            _args_json = ''
        env['ai.coworker.session.line'].sudo().create({
            'session_id': session.id,
            'role': 'tool',
            'tool_name': t_name,
            'tool_call_id': t_call_id or False,
            'content': str(t_preview)[:2000],
            'tool_calls': _args_json[:2000] or False,
            'sequence': base_seq + written,
            'token_input': tool_cost,
            'sys_multiplier': 1.0,
        })
        written += 1
        # Håll koll inom samma körning också: identiska call_id:n i
        # historiken (kan hända vid retry) får inte skriva två rader.
        if t_call_id:
            existing_ids.add(t_call_id)
        else:
            existing_names.add(t_name)
    _logger.info('persisted %d of %d tool line(s) for session %s',
                 written, len(history), session_id)


# Marker som skrivs när en tur avslutats utan något visningsbart innehåll.
# Avsiktligt synlig: motsatsen (tyst bortfall) är själva buggen.
_NO_ANSWER_MARKER = '(inget svar)'


#: Läsbart språknamn per kod. Modellen svarar på språkets namn, inte koden —
#: "sv_SE" betyder inget för en LLM, "Swedish" gör det.
_LANG_NAMES = {
    'sv_SE': 'Swedish', 'sv': 'Swedish',
    'en_US': 'English', 'en_GB': 'English', 'en': 'English',
    'nb_NO': 'Norwegian', 'nn_NO': 'Norwegian', 'no': 'Norwegian',
    'da_DK': 'Danish', 'fi_FI': 'Finnish', 'de_DE': 'German',
    'fr_FR': 'French', 'es_ES': 'Spanish', 'nl_NL': 'Dutch',
    'pl_PL': 'Polish', 'et_EE': 'Estonian', 'lv_LV': 'Latvian',
    'lt_LT': 'Lithuanian', 'ru_RU': 'Russian', 'uk_UA': 'Ukrainian',
}


def _language_instruction(user):
    """Systemprompt-rad som binder svaret till användarens språk.

    VARFÖR (mätt 2026-11-12): ingenting i systemprompten sa vilket språk
    svaret skulle ha. Modellen gissade — samma fråga ("hi") från samma
    användare svarade på svenska ena gången och engelska nästa:

        "Hej Anders! 👋 Torsdag eftermiddag — jag är igång…"
        "Hi! Good to see you. 👋 Before we dive in…"

    Användarens språk är en INSTÄLLNING (`res.users.lang`), inte en
    gissning. Vi läser den och säger det rakt ut.

    Regeln är avsiktligt tvådelad: svara på användarens språk, men byt om
    användaren själv skriver på ett annat. Annars blir en engelsk fråga
    besvarad på svenska — vilket är lika fel som det omvända.

    Returnerar '' när språket är okänt: då är en påhittad regel sämre än
    ingen regel, och modellen får göra som den gjorde förut.
    """
    try:
        code = (user.lang or '').strip() if user else ''
    except Exception:
        return ''
    if not code:
        return ''
    name = _LANG_NAMES.get(code) or _LANG_NAMES.get(code.split('_')[0])
    if not name:
        return ''
    return (
        '## Language\n'
        'The user\'s interface language is %s (%s). Write your answer in '
        '%s. If the user writes to you in another language, answer in THAT '
        'language instead — the setting is the default, not a constraint.\n\n'
        % (name, code, name)
    )

def _humanize_provider_error(exc):
    """Översätt ett provider-/gatewayfel till en mening användaren förstår.

    VARFÖR (punkt 3, 2026-11-10): web-UI:t visade "Anslutningen till
    AI-servern bröts" för en uttömd token-kvot. Det är ett felmeddelande som
    pekar på nätverket medan felet sitter i kvoten — användaren letar i
    fel ände. Klassnamnet (`ProviderRetriesExhausted`) är inte heller något
    en människa kan agera på.

    Mappningen sker på `last_reason`/`reason` (providerns egen
    klassificering), aldrig på fri text — samma princip som
    `map_gateway_rejection`.

    Returnerar en sträng som är meningsfull att visa. Okända fel får sitt
    ursprungliga meddelande, aldrig en påhittad orsak.
    """
    from odoo.addons.ai_agent_core.core.provider import (
        ProviderRetriesExhausted, GatewayRejection)

    if isinstance(exc, ProviderRetriesExhausted):
        reason = (exc.last_reason or '').lower()
        attempts = exc.attempts or 1
        if 'rate_limit' in reason or 'token_limit' in reason:
            return (
                'AI-tjänsten svarade "för många anrop" (rate limit) efter '
                '%d försök. Det betyder oftast att token-kvoten är tillfälligt '
                'slut — den återställs automatiskt. Försök igen om en stund, '
                'eller byt modell för medarbetaren.' % attempts)
        if 'timeout' in reason:
            return (
                'AI-tjänsten svarade inte i tid efter %d försök. '
                'Försök igen.' % attempts)
        if 'overloaded' in reason or 'unavailable' in reason:
            return (
                'AI-tjänsten är överbelastad just nu (%d försök). '
                'Försök igen om en stund.' % attempts)
        return (
            'AI-tjänsten gav upp efter %d försök (%s).'
            % (attempts, exc.last_reason or 'okänd orsak'))

    if isinstance(exc, GatewayRejection):
        if exc.reason == 'combo_forbidden':
            return (
                "Modellen '%s' är inte tillgänglig för den här nyckeln. "
                'Kontrollera att modellnamnet finns i gatewayens katalog och '
                'att nyckeln har rättighet till det.' % exc.model)
        if exc.reason in ('model_not_found', 'not_found'):
            return (
                "Modellen '%s' finns inte hos leverantören." % exc.model)
        if exc.reason in ('rate_limited', 'token_limited'):
            return (
                'AI-tjänsten svarade "för många anrop" (rate limit) för '
                'modellen %s. Token-kvoten är tillfälligt slut — den '
                'återställs automatiskt. Försök igen om en stund.' % exc.model)
        return ('Gatewayen avvisade modellen %s (%s).'
                % (exc.model, exc.reason))

    return str(exc)


def _tool_calls_json(loop_obj):
    """Verktygsanropen för en tur som OpenAI-format JSON (webui-show-work-again 5.1).

    Bygger `[{"id":.., "type":"function", "function":{"name":..,"arguments":..}}]`
    ur `loop_obj.tool_history`, så assistant-raden bär dem även när klientens
    POST aldrig anländer. Samma form som `_save_client_response` tar emot, så
    historiken kan replayas och trådvyn kan rendera anropen.

    Returnerar '' när turen inte anropade något verktyg.
    """
    if not loop_obj:
        return ''
    try:
        from odoo.addons.ai_agent_core.core.loop import tool_history_entries
        entries = tool_history_entries(
            getattr(loop_obj, 'tool_history', None))
    except Exception:
        return ''
    out = []
    for (name, _preview, call_id, arguments) in entries:
        if not name:
            continue
        try:
            args = json.dumps(dict(arguments or {}), ensure_ascii=False)
        except (TypeError, ValueError):
            args = '{}'
        out.append({
            'id': call_id or '',
            'type': 'function',
            'function': {'name': name, 'arguments': args},
        })
    return json.dumps(out, ensure_ascii=False) if out else ''


def _turn_reasoning(state):
    """Turens resonemang — från loopen, med det strömmade som fallback.

    VARFÖR (punkt 3, 2026-11-10): `loop_obj.reasoning_log` fylls av loopen
    när den AVSLUTAR normalt. Dör strömmen mitt i (klienten kopplar ner,
    kvoten tar slut) är loggen tom — och då skrevs `reasoning` som tom
    sträng trots att hundratals thinking-tokens faktiskt hade strömmats.
    `state['thinking_text']` samlar dem i sändningsvägen, så det som
    användaren SÅG också går att granska i efterhand.

    Loopen har företräde: den är den kanoniska, kompletta sekvensen.
    """
    loop_reasoning = ''.join(
        getattr(state.get('loop_obj'), 'reasoning_log', None) or [])
    if loop_reasoning:
        return loop_reasoning
    return ''.join(state.get('thinking_text') or [])


def _sole_agent_id(env, session_id):
    """Agentens id när coworkern har exakt en aktiv agent, annars None.

    Attribueringen får aldrig gissa (session-line-dimensions D4): en
    coworker med flera agenter vet inte vilken som svarade om ingen
    delegering skedde. `None` → fältet lämnas tomt.
    """
    try:
        session = env['ai.coworker.session'].sudo().browse(int(session_id))
        if not session.exists():
            return None
        agents = session.coworker_id.agent_ids.mapped('agent_id').filtered(
            lambda a: a.active)
        return agents.id if len(agents) == 1 else None
    except Exception:
        return None


def _persist_stream_answer(env, session_id, answer, reasoning='',
                           finish_reason='', error='', token_input=0,
                           token_output=0, model_real='', cached_tokens=0,
                           rounds=0, round_inputs=None,
                           source_urls='', debug_info='', tool_calls='',
                           timing=None, agent_id=None):
    """Persistera turens avslutande assistantsvar server-side.

    Servern är garanten (web-ui-stream-turn-persistens 2.1): klienten kan
    stänga fliken, tappa nätet eller få tomt innehåll — då tystnade turen
    helt (session 20286). Skriver en assistant-rad när turen inte redan
    fått ett assistantsvar, med ackumulerad svarstext, narrering, eller en
    explicit markering att inget svar gavs.

    Idempotent: om sessionens sista rad redan är ett assistantsvar skrivs
    ingen ny rad (klientens POST hanteras separat och dedupas i
    `_save_client_response`).

    ``timing`` (kanalprestanda D3): valfri dict med ``first_token``,
    ``longest_gap`` och ``stream`` i sekunder. ``None`` ⇒ fälten skrivs inte
    alls (befintliga anropare och tester är oförändrade). En dict ⇒ de tre
    måtten skrivs på raden — det är den ENDA platsen en tur får sina mått.

    Returnerar antalet skapade rader (0 eller 1). Tyst no-op vid fel —
    persist får aldrig krascha en avslutad körning.
    """
    if not session_id:
        return 0
    try:
        session = env['ai.coworker.session'].sudo().browse(int(session_id))
        if not session.exists():
            return 0
        lines = session.session_line_ids.sorted(
            key=lambda l: (l.sequence or 0, l.id or 0))
        if lines and lines[-1].role == 'assistant':
            # Turen har redan ett avslutande assistantsvar.
            return 0
        content = (answer or '').strip()
        if not content:
            # VARFÖR INTE reasoning som svar (punkt 3, 2026-11-10):
            # Tidigare föll `content` tillbaka på `reasoning`, vilket gjorde
            # att en tur som dog mitt i skrev sin NARRERING som svar —
            # session 28076 fick raden "The user asks: 'lista de 5
            # viktigaste…'" som om det vore ett svar. Det är inte ett svar,
            # det är modellens tanke, och den hör i `reasoning`-fältet.
            # Nu skrivs markören, som är avsiktligt synlig: motsatsen (tyst
            # bortfall) är själva buggen.
            content = _NO_ANSWER_MARKER
        seq = _next_session_sequence(env, session.id)
        # ── Boka turens VERKLIGA usage på raden (3.2) ──────────────────
        # Tidigare skapades raden utan tokenfält → token_input/output = 0
        # och `usage_reported` föll på modellens default True. Resultatet
        # var en rad som SÅG mätt ut men hade cost_usd strukturellt 0:
        # tomheten var omöjlig att skilja från "inga tokens".
        #
        # Följer samma bokföringskonvention som övriga vägar
        # (ai_coworker.chat / _persist_session): assistant-raden bär
        # output, user-raden bär input. Här finns ingen user-rad att
        # skriva på (den skapas av /ai/stream-requesten), så input bokförs
        # på assistant-raden — annars tappas promptkostnaden helt.
        in_t = int(token_input or 0)
        out_t = int(token_output or 0)
        usage_reported = bool(in_t or out_t)
        m_real = (model_real or '').strip()
        sys_mult = 1.0
        ai_model = None
        if m_real:
            try:
                ai_model = env['ai.model']._resolve_from_real(
                    m_real, session.coworker_id)
            except Exception:
                ai_model = None
            if ai_model:
                sys_mult = ai_model.sys_multiplier
        line_vals = {
            'session_id': session.id,
            'role': 'assistant',
            'content': content,
            'reasoning': (reasoning or '').strip() or False,
            'sequence': seq,
            'token_input': in_t,
            'token_output': out_t,
            'model_real': m_real,
            'sys_multiplier': sys_mult,
            'usage_reported': usage_reported,
            'cached_tokens': int(cached_tokens or 0),
            # Per-varv (webui-show-work-again 4.1). `token_input` ovan är
            # summan och rörs inte — dessa två förklarar den.
            'rounds': int(rounds or 0),
            'round_inputs': ','.join(
                str(int(r or 0)) for r in (round_inputs or [])) or False,
            # Arbetet (webui-show-work-again 5.1): källor, debug-text och
            # verktygsanrop skrevs tidigare bara av klientens POST. Nu skriver
            # servern dem — annars tappas de när fliken stängs eller svaret
            # blir tomt, och en misslyckad tur går inte att granska.
            'source_urls': (source_urls or '').strip() or False,
            'debug_info': (debug_info or '').strip() or False,
            'tool_calls': (tool_calls or '').strip() or False,
        }
        # Attribuering (session-line-dimensions 2.1/2.2): agenten fylls
        # när den är KÄND — vid delegering, eller när coworkern har exakt
        # en aktiv agent. Okänd lämnas tom; att defaulta till "första
        # agenten" hade gjort fältet till en position i en lista som ser
        # ut som data.
        if agent_id:
            line_vals['agent_id'] = int(agent_id)
        # Tidsmåtten (kanalprestanda D3): bara när en dict gavs. `timing=None`
        # lämnar fälten på sina default (0) — samma beteende som före
        # ändringen, så alla befintliga anropsplatser är oförändrade.
        if timing:
            line_vals.update({
                'first_token_seconds': float(
                    timing.get('first_token', 0.0) or 0.0),
                # Första SYNLIGA tecknet (webui-thinking-and-turn-metrics
                # 3.3): `first_token_seconds` ovan räknar även resonemang,
                # så en tänkande modell såg snabb ut medan användaren vän-
                # tade. 0 = turen gav inget synligt svar (bara resonemang).
                'first_visible_token_seconds': float(
                    timing.get('first_visible_token', 0.0) or 0.0),
                # Första verktygsanropet (4.1). Fältet fanns men fylldes
                # aldrig — 0 på samtliga rader i drift.
                'first_tool_seconds': float(
                    timing.get('first_tool', 0.0) or 0.0),
                'longest_gap_seconds': float(
                    timing.get('longest_gap', 0.0) or 0.0),
                'stream_seconds': float(timing.get('stream', 0.0) or 0.0),
            })
        # Prisögonblickbild (utfall-och-tokenmatning 4.1–4.4): frys
        # modellens priser vid radens skapande så en historisk rad visar
        # vad den faktiskt kostade.
        try:
            if ai_model:
                line_vals['cost_input_1k'] = ai_model.cost_input_1k or 0.0
                line_vals['cost_output_1k'] = ai_model.cost_output_1k or 0.0
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        env['ai.coworker.session.line'].sudo().create(line_vals)
        # Avslutsorsak i sessionsmetadata (2.3): skilj "avslutad utan
        # sammanfattning" från normal avslutning, och fyll feldetalj när
        # det avslutande anropet felat.
        #
        # STATUS RÖRS INTE HÄR. En session är en KONVERSATION, inte en
        # enskild fråga: den ska förbli 'active' så att nästa tur återupptar
        # SAMMA session (ai_session._find_or_create letar på status='active')
        # i stället för att fragmentera historiken. Att sätta 'done' efter
        # varje tur stängde tråden så fort användaren ställde en följdfråga.
        # mark_interrupted gör samma avvägning: behåller 'active', sätter
        # end_date + finish_reason.
        #
        # TURENS SLUT markeras med finish_reason — inte med status. Det är
        # skillnaden mellan "turen är klar" och "konversationen är stängd".
        meta = {
            'end_date': fields.Datetime.now(),
        }
        if finish_reason:
            meta['finish_reason'] = finish_reason
        if error:
            meta['error_detail'] = error
        try:
            session.sudo().write(meta)
        except Exception as e:
            _logger.warning(
                'kunde inte skriva sessionsmetadata: %s', e)
        _logger.info('persisted stream answer for session %s (seq=%s)',
                     session_id, seq)
        return 1
    except Exception as e:
        _logger.warning('persist stream answer failed: %s', e, exc_info=True)
        return 0


def _timing_from_state(state):
    """Plocka ut tidsmåtten ur en SSE-turs `state` (kanalprestanda 2.3).

    Tre fall:
    * ``state['timing']`` finns — `_stream()` hann räkna ut måtten.
    * bara ``state['timing_marks']`` finns — klienten kopplade ner mitt i
      strömmen. Måtten räknas ur den delade stämpelserien, så det som hann
      mätas sparas (kravet "avbruten strömning tappar inte måtten").
    * ingen av dem — ingen mätning gjordes (t.ex. en annan kanal). ``None``
      ⇒ `_persist_stream_answer` skriver inga tidsfält alls.

    Returnerar en dict eller ``None``.
    """
    timing = state.get('timing')
    if timing:
        return timing
    marks = state.get('timing_marks')
    if marks is None:
        return None
    return _compute_turn_timing(marks, state.get('timing_started'))


def _finalize_stream_turn(dbname, uid, context, session_id, full_response,
                          state):
    """Persistera en SSE-turs avslutande rader — kallas BÅDE normalt och i
    finally (2026-10-12).

    Bakgrund: persisten låg tidigare efter yield-loopen i generate(). Om
    klienten kopplade ner mitt i strömmen fick generatorn GeneratorExit vid
    `yield`, kontrollen gick rakt till finally och raderna efter loopen —
    inklusive `_persist_stream_answer` och `gen_cr.commit()` — kördes aldrig.
    Följden: turen lämnades med enbart en user-rad (session 23801: fyra
    identiska user-rader, noll assistantsvar), och sessionen stod kvar som
    'active' med pi_message_count=0. Symptomet såg ut som en tyst död.

    Därför körs finaliseringen från finally med en EGEN cursor (den vanliga
    gen_cr kan vara stängd eller aborterad när vi kommer hit) och med
    kast-säker semantik — en stängningsfas får aldrig kasta ut ett annat
    undantag än GeneratorExit, annars blir det 'generator ignored
    GeneratorExit' och generatorn kan inte stängas alls.

    Idempotent: både _persist_stream_tool_lines (hoppar över tool_name som
    redan finns) och _persist_stream_answer (skriver inget om sista raden
    redan är assistant) är det. Att anropa oss två gånger — en gång i try,
    en gång i finally — ger därför exakt en assistant-rad.

    Returnerar True om en färsk cursor kunde användas, annars False. Kastar
    aldrig.
    """
    if not session_id:
        return False
    from odoo import api as _api
    from odoo.modules.registry import Registry as _Registry
    try:
        with _Registry(dbname).cursor() as _cr:
            _env = _api.Environment(_cr, uid, context)
            try:
                _persist_stream_tool_lines(
                    _env, session_id, state.get('loop_obj'))
            except Exception:
                _logger.warning(
                    'persist stream tool lines failed', exc_info=True)
            try:
                _persist_stream_answer(
                    _env, session_id,
                    ''.join(full_response),                    # reasoning_log är en lista av ENSKILDA TOKENS (loop.py
                    # appendar varje `event.token` för sig). Att sätta ihop
                    # dem med '\n' gav ett token per rad i den sparade
                    # texten — t.ex. "The\n user\n is\n asking\n ..." — medan
                    # modellens egna styckbrytningar (\n\n) bevarades. Det
                    # såg ut som ett trasigt svar men var en trasig join.
                    # Samma separator som full_response: ''.
                    reasoning=_turn_reasoning(state),
                    finish_reason=state.get('finish_reason', ''),
                    error=state.get('error', ''),
                    # Verklig usage (3.3) — annars skrevs raden med 0/0 och
                    # såg mätt ut trots att providern rapporterat siffror.
                    token_input=state.get('input_tokens', 0) or 0,
                    token_output=state.get('output_tokens', 0) or 0,
                    rounds=state.get('rounds', 0) or 0,
                    round_inputs=state.get('round_inputs') or [],
                    source_urls='\n'.join(state.get('sources') or []),
                    debug_info=''.join(state.get('debug_text') or []),
                    tool_calls=_tool_calls_json(state.get('loop_obj')),
                    model_real=state.get('model_real', '') or '',
                    cached_tokens=state.get('cached_tokens', 0) or 0,
                    # Attribuering (session-line-dimensions 2.2): agenten
                    # är känd bara när coworkern har EXAKT en aktiv agent.
                    # Två agenter utan delegering = okänt, och då lämnas
                    # fältet tomt (specen: gissa aldrig).
                    agent_id=_sole_agent_id(_env, session_id),
                    # Tidsmåtten (kanalprestanda 2.3). `_stream()` sätter
                    # state['timing'] när den är klar; kopplar klienten ner
                    # före det räknas måtten här ur den delade
                    # stämpelserien, så det som hann mätas ändå sparas.
                    # `timing_marks is None` ⇒ ingen mätning alls ⇒ None ⇒
                    # fälten skrivs inte (befintliga anrop oförändrade).
                    timing=_timing_from_state(state),
                )
            except Exception:
                _logger.warning(
                    'persist stream answer failed', exc_info=True)
            # ── Avisering vid tur-slut (push-notification 2.2) ─────────
            # Här, inte i _persist_stream_answer: den körs i `finally` med
            # egen cursor och får inte göra mer arbete. Efter raden finns
            # "turen är slut"-semantiken, och aktivitetsgrinden i
            # _push_done_notification avgör om användaren är kvar.
            #
            # Kast-säkert: pushen får aldrig hindra att raden skrivs eller
            # att commit körs. _push_user_notification köar bara (ingen
            # nätverks-I/O i den här tråden).
            try:
                _sess = _env['ai.coworker.session'].sudo().browse(
                    int(session_id))
                if _sess.exists():
                    _sess._push_done_notification()
            except Exception:
                _logger.warning(
                    'stream turn push notification failed (session %s)',
                    session_id, exc_info=True)
            _cr.commit()
        return True
    except Exception as e:
        _logger.warning('stream turn finalize failed: %s', e)
        return False


def _persist_session_with_retry(cr, env, sess, response_text, input_t,
                                output_t, model_real, tool_history, messages,
                                persist_fn, max_attempts=3):
    """Persistera en stream-tur med savepoint + retry vid serialisering.

    Flera samtidiga /ai/stream- eller /ai/v1/chat/completions-anrop mot
    SAMMA session skriver samma ai_coworker_session-rad. Odoo kör
    SERIALIZABLE, så den ena transaktionen vinner och den andra kastas ut
    med "could not serialize access due to concurrent update". Utan retry
    dog hela strömmen TYST (inget fel till klienten) och sessionen lämnades
    tom men 'active' (session 23801, 2026-10-12).

    Mönstret (savepoint + retry) är samma som
    ai_coworker._ensure_orchestration_skill(). `persist_fn` buffrar bara
    writes; flush sker i savepointens __init__/_close. Vid kollision rullas
    savepointen tillbaka OCH ORM-cachen rensas
    (_FlushingSavepoint.rollback → cr.clear()), så nästa försök läser färskt
    pi_message_count från DB och skriver samma delta — ingen dubblering.

    ⚠ commit() ligger UTANFÖR savepointen: att committa inuti gör att
    RELEASE SAVEPOINT kör mot en redan avslutad transaktion.

    Fångar BÅDE TransactionRollbackError (SerializationFailure,
    DeadlockDetected) och InFailedSqlTransaction — det senare när
    persist_fn svalde felet internt och savepointens _close-flush körde mot
    en redan aborterad transaktion.

    Returnerar True om skrivningen lyckades, annars False. Kastar aldrig.
    """
    import psycopg2
    for attempt in range(max_attempts):
        try:
            with cr.savepoint():
                persist_fn(env, sess, response_text, input_t, output_t,
                           model_real, tool_history, messages)
            cr.commit()
            return True
        except (psycopg2.errors.TransactionRollbackError,
                psycopg2.errors.InFailedSqlTransaction):
            try:
                cr.rollback()
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
            if attempt >= max_attempts - 1:
                _logger.warning(
                    'session %s: persist failed even after retries (serialization) — the answer was delivered but not logged',
                    sess.id if sess else '?')
                return False
            time.sleep(0.15 * (attempt + 1))
        except Exception as e:
            # Övriga fel (t.ex. programmeringsfel) — logga och ge upp.
            # Persist får aldrig krascha en körning.
            #
            # LÅSTAK (2026-11-04): en låstidskollision (LockNotAvailable) är
            # INTE ett programmeringsfel. Utan rollback lämnades transaktionen
            # aborterad men ÖPPEN — och med den ACCESS SHARE på de tabeller
            # persist-vägen läst (ai_coworker_session). Nästa
            # moduluppgradering som behövde ACCESS EXCLUSIVE stod då still
            # tills Odoos cron-timeout dödade workern (mätt: 10 min, två
            # gånger samma dag). Rulla alltid tillbaka innan vi ger upp.
            try:
                cr.rollback()
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
            _logger.warning('session persist failed: %s', e)
            return False
    return False


def _drain_tasks_with_timeout(loop, timeout=5.0):
    """Dränera kvarvarande asyncio-tasks med en tidsgräns.

    Efter-strömmens uppstädning kördes tidigare utan gräns
    (`run_until_complete(gather(...))`), vilket kunde hålla en worker-tråd
    tills Odoos `limit_time_real` tvingade en reload (session 20286: 21 min,
    1297/1200 s). Här avbryts uppstädningen i stället vid timeout och
    loggas — turen är redan persisterad, så inget data går förlorat.

    Returnerar True om alla tasks hann klart, annars False.
    """
    try:
        tasks = [t for t in asyncio.all_tasks(loop) if not t.done()]
    except Exception:
        return True
    if not tasks:
        return True
    try:
        loop.run_until_complete(
            asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=timeout,
            )
        )
        return True
    except (asyncio.TimeoutError, TimeoutError):
        _logger.warning(
            'post-stream cleanup exceeded %.1fs — aborting (%d task(s) left); the turn is already persisted',
            timeout, len(tasks))
        for t in tasks:
            try:
                t.cancel()
            except Exception:
                pass  # best-effort: tyst fallback — se etiketteringsregeln
        return False
    except Exception as e:
        _logger.warning('post-stream cleanup failed: %s', e)
        return False


# ---------------------------------------------------------------------------
# Chat UI HTML template
# ---------------------------------------------------------------------------

import os as _os

def _load_chat_template():
    """Load the chat HTML template from file."""
    _path = _os.path.join(_os.path.dirname(__file__), '..', 'views', 'chat_template.html')
    try:
        with open(_os.path.abspath(_path), 'r', encoding='utf-8') as _f:
            return _f.read()
    except Exception:
        return '<html><body>Error loading template</body></html>'

_CHAT_HTML_v3 = _load_chat_template()


def _extract_text(filename: str, content: bytes) -> str:
    """Extract text from uploaded file. Supports:
    - Plain text: txt, md, csv, py, js, html, xml, json, yml, yaml, rst
    - PDF: via PyPDF2
    - Word: docx (python-docx)
    - Excel: xlsx (openpyxl)
    - PowerPoint: pptx (python-pptx)
    - OpenDocument: odt, ods, odp (ZIP+XML parser)
    - Legacy: doc, xls, ppt, rtf (via LibreOffice if installed)
    """
    ext = filename.lower().split('.')[-1] if '.' in filename else ''

    # Plain text formats
    if ext in ('txt', 'md', 'csv', 'py', 'js', 'html', 'xml', 'json', 'yml', 'yaml', 'rst', 'log', 'ini', 'cfg'):
        try:
            return content.decode('utf-8')
        except UnicodeDecodeError:
            return content.decode('utf-8', errors='replace')

    # PDF
    elif ext == 'pdf':
        try:
            import io, PyPDF2
            reader = PyPDF2.PdfReader(io.BytesIO(content))
            return '\n'.join(p.extract_text() or '' for p in reader.pages)
        except ImportError:
            return f"[PDF requires PyPDF2 — {len(content)} bytes]"
        except Exception as e:
            return f"[PDF error: {e}]"

    # Word .docx
    elif ext == 'docx':
        try:
            import io, docx
            doc = docx.Document(io.BytesIO(content))
            return '\n'.join(p.text for p in doc.paragraphs if p.text.strip())
        except ImportError:
            return f"[DOCX requires python-docx — {len(content)} bytes]"
        except Exception as e:
            return f"[DOCX-fel: {e}]"

    # Excel .xlsx
    elif ext == 'xlsx':
        try:
            import io, openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            text = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                text.append(f'=== {sheet_name} ===')
                for row in ws.iter_rows(values_only=True):
                    row_text = ' | '.join(str(c) if c is not None else '' for c in row)
                    if row_text.strip():
                        text.append(row_text)
            return '\n'.join(text)
        except ImportError:
            return f"[XLSX requires openpyxl — {len(content)} bytes]"
        except Exception as e:
            return f"[XLSX-fel: {e}]"

    # PowerPoint .pptx
    elif ext == 'pptx':
        try:
            import io, pptx
            prs = pptx.Presentation(io.BytesIO(content))
            text = []
            for i, slide in enumerate(prs.slides, 1):
                text.append(f'=== Slide {i} ===')
                for shape in slide.shapes:
                    if shape.has_text_frame:
                        for para in shape.text_frame.paragraphs:
                            if para.text.strip():
                                text.append(para.text)
            return '\n'.join(text)
        except ImportError:
            return f"[PPTX requires python-pptx — {len(content)} bytes]"
        except Exception as e:
            return f"[PPTX-fel: {e}]"

    # OpenDocument: odt, ods, odp (ZIP med content.xml)
    elif ext in ('odt', 'ods', 'odp'):
        try:
            import io, zipfile, xml.etree.ElementTree as ET
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                if 'content.xml' in zf.namelist():
                    xml_content = zf.read('content.xml')
                    root = ET.fromstring(xml_content)
                    # All text content (ns-agnostic)
                    text = []
                    for elem in root.iter():
                        if elem.text and elem.text.strip():
                            tag = elem.tag.split('}')[-1] if '}' in elem.tag else elem.tag
                            if tag in ('p', 'h', 'title', 'td', 'th', 'li'):
                                text.append(elem.text.strip())
                    return '\n'.join(text) if text else f"[ODF: kunde ej extrahera text]"
                else:
                    return f"[ODF: content.xml saknas i {filename}]"
        except Exception as e:
            return f"[ODF-fel: {e}]"

    # Legacy formats: doc, xls, ppt, rtf → LibreOffice headless
    elif ext in ('doc', 'xls', 'ppt', 'rtf'):
        try:
            import subprocess, tempfile, os
            with tempfile.NamedTemporaryFile(suffix=f'.{ext}', delete=False) as tmp_in:
                tmp_in.write(content)
                tmp_in_path = tmp_in.name
            tmp_out_path = tmp_in_path + '.txt'
            result = subprocess.run(
                ['libreoffice', '--headless', '--convert-to', 'txt:Text',
                 '--outdir', os.path.dirname(tmp_out_path), tmp_in_path],
                capture_output=True, timeout=30,
            )
            if result.returncode == 0 and os.path.exists(tmp_out_path):
                with open(tmp_out_path, 'r', errors='replace') as f:
                    text = f.read()
                os.unlink(tmp_in_path)
                os.unlink(tmp_out_path)
                return text
            os.unlink(tmp_in_path)
            return f"[LibreOffice failed for {filename}]"
        except FileNotFoundError:
            return f"[LibreOffice not installed — {filename} cannot be read]"
        except Exception as e:
            return f"[{ext.upper()} error: {e}]"

    # Fallback: try UTF-8
    else:
        try:
            return content.decode('utf-8')
        except Exception:
            return f"[Binary file: {filename} ({len(content)} bytes) — the format '{ext}' is not supported]"


def _chunk_text(text: str, max_chars: int = 2000) -> list:
    """Split text into chunks."""
    if len(text) <= max_chars:
        return [text]
    return [text[i:i + max_chars] for i in range(0, len(text), max_chars)]


def _summarize_history(session, lines, max_chars=4000):
    """Sammanfatta lång sessionshistorik — DELEGERAR till sessionen (4.6).

    Tidigare körde denna funktion en egen LLM-sammanfattning och skrev
    resultatet till OKF, men persisterade det aldrig på `session.summary`.
    Nästa anrop kände därför inte till sammanfattningen. Den var alltså en
    fjärde, parallell sammanfattare med eget format.

    Nu anropar den sessionens ENDA sammanfattare (`_write_final_summary`),
    vilket ger samma struktur, samma språk och samma idempotens. Returen
    finns kvar eftersom anroparen använder den som systemmeddelande i den
    fortsatta konversationen.

    Returnerar sammanfattningen (str) eller None.
    """
    if session is None:
        return None
    try:
        return session._write_final_summary()
    except Exception as e:
        _logger.warning('Session-sammanfattning misslyckades: %s', e)
        return None


def _detect_and_suggest_mission(session_id, last_response, company_id, threshold=0.7):
    """Async thread: detect mission gap and suggest update via ai.company.memory."""
    try:
        with api.Environment.manage():
            env = api.Environment(request.env.cr, request.env.uid, request.env.context)
            session = env['ai.coworker.session'].browse(session_id)
            if not session.exists():
                return

            quest = session.coworker_id
            company = env['res.company'].browse(company_id)
            if not company.exists():
                return

            # Build conversation context
            lines = session.session_line_ids.sorted('sequence')
            conversation = '\n'.join(
                f"[{l.role}] {l.content[:300]}"
                for l in lines[-8:]
            )

            prompt = f"""
            Compare the conversation below with this company's mission and values.

            Mission: {company.company_mission or '(not set)'}
            Values: {company.company_values or '(not set)'}

            Conversation:
            {conversation}

            Is there a gap, deepening, or clarification opportunity?
            Return ONLY JSON or null:
            {{"has_opportunity": true/false, "type": "gap|deepening|clarification",
              "reason": "...", "suggested_mission": "...", "suggested_values": "...",
              "field": "mission|values|both", "confidence": 0.0-1.0}}
            """
            try:
                Provider = env['ai.provider']
                response = Provider._generate(
                    model='gpt-4o-mini',
                    messages=[{'role': 'user', 'content': prompt}],
                )
                import json as _json
                result = _json.loads(response)
            except Exception:
                return

            if not result.get('has_opportunity') or result.get('confidence', 0) < threshold:
                return

            # Log the suggestion as a company memory for review
            suggested = []
            if result.get('suggested_mission') and result['suggested_mission'] != company.company_mission:
                suggested.append(f"Mission: {result['suggested_mission']}")
            if result.get('suggested_values') and result['suggested_values'] != company.company_values:
                suggested.append(f"Values: {result['suggested_values']}")

            if suggested:
                env['ai.company.memory'].create({
                    'company_id': company.id,
                    'content': (
                        f"**AI-suggested {result.get('type', 'update')}**\n"
                        f"**Reason**: {result.get('reason', '')}\n"
                        f"**Suggested**: {' | '.join(suggested)}\n"
                        f"**Confidence**: {result.get('confidence', 0)}\n"
                        f"**Session**: {session.name}\n"
                        f"**Date**: {fields.Datetime.now()}"
                    ),
                    'category': 'management',
                    'scope': 'public',
                    'importance': 'medium',
                })
    except Exception:
        pass  # best-effort: tyst fallback — se etiketteringsregeln


# ---------------------------------------------------------------------------
# Callback Controllers — external systems report results back to Odoo
# ---------------------------------------------------------------------------

CALLBACK_SECRET_PARAM = 'ai_agent_core.api_secret'


def _get_callback_secret():
    """Resolve the shared API secret.

    Fallback chain:
      1. System parameter ``ai_agent_core.api_secret``
         (Settings → Technical → System Parameters)
      2. Environment variable ``AI_AGENT_API_SECRET``
         (injectable via Salt pillar → systemd Environment=)

    Returnerar None när ingen källa är satt — fail-closed.

    A2: tidigare fanns en hårdkodad default ('CHANGE_ME_IN_PILLAR') som sista
    steg. Den betydde att `Bearer CHANGE_ME_IN_PILLAR` autentiserade mot
    /pi/* på varje installation som inte konfigurerat hemligheten — och
    strängen stod i källkoden, så alla som läst repot kände den. En
    oskyddad endpoint är värre än en otillgänglig: hellre 403 än tyst
    full åtkomst.
    """
    try:
        param = request.env['ir.config_parameter'].sudo().get_param(
            CALLBACK_SECRET_PARAM)
        if param:
            return param
    except Exception:
        pass  # best-effort: tyst fallback — se etiketteringsregeln
    import os
    return os.environ.get('AI_AGENT_API_SECRET') or None


class PICallbackController(http.Controller):
    """Endpoints for Pi workers, Zabbix, and Bifrost to report results."""

    def _check_callback_auth(self, session=None):
        """Validate pre-shared token from Authorization header.

        Två vägar in:
          1. Den delade hemligheten (systemparameter eller env). Jämförs i
             konstant tid. Saknas hemligheten nekas anropet — A2.
          2. En giltig res.users.apikeys. `pi-agent --task` använder EN
             `--api-key` för både /pi/* och /ai/v1/*, så den vägen måste
             finnas. Men nyckeln ska binda till SESSIONENS ÄGARE, inte bara
             till "någon giltig användare" — annars kunde användare A läsa
             användare B:s uppdrag med sin egen nyckel (A3).

        `session` är sessionen anropet gäller. Skickas den inte nekas
        API-nyckelvägen (fail-closed) — den delade hemligheten fungerar
        fortfarande, eftersom den inte är knuten till en person.
        """
        import hmac

        auth = request.httprequest.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return False
        token = auth[len('Bearer '):].strip()
        if not token:
            return False

        secret = _get_callback_secret()
        if secret and hmac.compare_digest(token, secret):
            return True

        # API-nyckelvägen — kräver en känd session och ägarskap.
        if session is None:
            return False
        try:
            uid = request.env['res.users.apikeys'].sudo()._check_credentials(
                scope='rpc', key=token)
        except Exception:
            return False
        if not uid:
            return False
        if not session.exists():
            return False
        if uid == request.env.ref('base.user_admin').id:
            return True
        if session.user_id.id == uid:
            return True
        _logger.warning(
            'Callback denied: API key for uid %s against session %s owned by uid %s', uid, session.id, session.user_id.id)
        return False

    @http.route('/pi/task/<int:task_id>', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def pi_task(self, task_id, **kw):
        """GET /pi/task/<id> — hämta uppdrag + abort-poll (pi-agent-cli 5.5).

        Pi-agenten använder detta för BÅDE uppdragshämtning och abort-poll:

          1. GET /pi/task/<id>  → {task: {prompt, skills, model, state}}
          2. ... LLM-loop ...
          3. Mellan verktygsanrop: samma GET → om state=aborting: avbryt

        `task_id` är sessions-id (samma som /pi/callback/<id>). Utan denna
        route kunde `pi-agent --task` inte hämta sitt uppdrag — den fanns i
        designen men aldrig i koden.
        """
        if not self._check_callback_auth():
            return Response(json.dumps({'error': 'Unauthorized'}),
                            status=403, content_type='application/json')

        session = request.env['ai.coworker.session'].sudo().browse(task_id)
        if not session.exists():
            return Response(json.dumps({'error': 'Session not found'}),
                            status=404, content_type='application/json')

        # Ägarskapet prövas EFTER uppslaget — `_check_callback_auth` behöver
        # sessionen för att kunna binda API-nyckeln till dess ägare (A3).
        # Den delade hemligheten har redan passerat ovan; här prövas bara
        # API-nyckelvägen. Ett andra anrop är billigt (ingen DB-åtkomst när
        # hemligheten redan matchat).
        if not self._check_callback_auth(session=session):
            return Response(json.dumps({'error': 'Unauthorized'}),
                            status=403, content_type='application/json')

        # Uppdragets prompt: sessionens job_prompt (fryst vid köning) eller
        # sista user-raden — samma källor som körvägarna använder.
        prompt = session.job_prompt or ''
        if not prompt:
            user_line = session.session_line_ids.filtered(
                lambda l: l.role == 'user')[-1:]
            prompt = user_line.content if user_line else ''

        coworker = session.coworker_id
        agent = coworker.agent_ids[:1].agent_id if coworker.agent_ids else None
        model = agent.model_id if agent and agent.model_id else coworker.model_id
        skills = agent.skill_ids.mapped('name') if agent and agent.skill_ids else []

        return Response(json.dumps({
            'task': {
                'id': session.id,
                'prompt': prompt,
                'skills': skills,
                'model': model._get_api_name() if model else '',
                # Abort-poll: 'aborting' när sessionen avbrutits.
                'state': 'aborting' if session.status == 'cancelled'
                         else session.status,
            },
        }, ensure_ascii=False), content_type='application/json')

    @http.route('/pi/callback/<int:task_id>', type='json', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def pi_callback(self, task_id, **kw):
        """Receive results from Pi workers/controller.

        Body: {state, result, artifacts, token_usage}
        Updates the corresponding ai.coworker.session.
        """
        if not self._check_callback_auth():
            return {'error': 'Unauthorized', 'status': 403}

        body = json.loads(request.httprequest.data or '{}')
        state = body.get('state', 'done')
        result_text = body.get('result', '')
        artifacts = body.get('artifacts', [])
        token_usage = body.get('token_usage', {})

        session = request.env['ai.coworker.session'].sudo().browse(task_id)
        if not session.exists():
            return {'error': 'Session not found', 'status': 404}

        # A3: API-nyckeln måste tillhöra sessionens ägare.
        if not self._check_callback_auth(session=session):
            return {'error': 'Unauthorized', 'status': 403}

        # Update session
        # `finish_reason` är en Selection (utfall-och-tokenmatning) — den får
        # bara typade värden. Resultattexten hör i `error_detail`/raden, inte
        # här; att skriva den gav ValueError och 500 på callbacken.
        #
        # Här sätts status='done' med flit: /pi/callback är Pi-agentens
        # SLUTRAPPORT — uppgiften är genuint avslutad, inte en tur i en
        # pågående konversation. (Stream-vägen gör motsatt avvägning: den
        # behåller 'active' så nästa fråga återupptar samma session.)
        #
        # `end_date` sätts samtidigt — annars stod den kvar som false trots
        # status='done'. Mätt 2026-10-16.
        session.write({
            'status': 'done' if state == 'done' else 'error',
            'finish_reason': 'stop' if state == 'done' else 'error',
            'end_date': fields.Datetime.now(),
        })
        if state != 'done' and result_text:
            session.write({'error_detail': result_text[:4000]})

        # Save as session line
        next_seq = _next_session_sequence(request.env, session.id)
        request.env['ai.coworker.session.line'].sudo().create({
            'session_id': session.id,
            'sequence': next_seq,
            'role': 'assistant',
            'content': result_text[:4000] if result_text else f'Callback: {state}',
            'token_input': token_usage.get('input', 0),
            'token_output': token_usage.get('output', 0),
            'model_real': 'pi-callback',
        })

        # Save artifacts as attachments
        for art in artifacts:
            if art.get('name') and art.get('data'):
                request.env['ir.attachment'].sudo().create({
                    'name': art['name'],
                    # #if VERSION >= "20.0"
                    # 20.0: `datas` is gone; `raw` takes bytes, not base64.
                    'raw': base64.b64decode(art['data']),
                    # #else
                    'datas': art['data'],
                    # #endif
                    'res_model': 'ai.coworker.session',
                    'res_id': session.id,
                })

        _logger.info('Callback received for session %d: state=%s', task_id, state)
        return {'status': 'ok', 'session_id': session.id}

    @http.route('/pi/bifrost/batch/callback', type='json', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def bifrost_batch_callback(self, **kw):
        """Receive Bifrost batch processing results.

        Body: {batch_id, coworker_id, results, errors}
        Stores results in the corresponding quest session.
        """
        if not self._check_callback_auth():
            return {'error': 'Unauthorized', 'status': 403}

        body = json.loads(request.httprequest.data or '{}')
        batch_id = body.get('batch_id', '')
        coworker_id = body.get('coworker_id')
        results = body.get('results', [])
        errors = body.get('errors', [])

        if not coworker_id:
            return {'error': 'Missing coworker_id', 'status': 400}

        quest = request.env['ai.coworker'].sudo().browse(int(coworker_id))
        if not quest.exists():
            return {'error': 'Quest not found', 'status': 404}

        session = request.env['ai.coworker.session'].sudo().create({
            'coworker_id': quest.id,
            'name': f'Bifrost batch: {batch_id}',
            'status': 'done',
            'user_id': request.env.ref('base.user_root', raise_if_not_found=False).id or 1,
        })

        # Store results
        result_text = json.dumps(results, indent=2)[:4000] if results else ''
        error_text = json.dumps(errors, indent=2)[:2000] if errors else ''
        content = result_text
        if error_text:
            content += f'\n\nErrors:\n{error_text}'

        request.env['ai.coworker.session.line'].sudo().create({
            'session_id': session.id,
            'sequence': _next_session_sequence(request.env, session.id),
            'role': 'assistant',
            'content': content or f'Batch {batch_id} completed',
            'model_real': 'bifrost-batch',
        })

        _logger.info('Bifrost batch callback: batch=%s quest=%d → session=%d',
                    batch_id, quest.id, session.id)
        return {'status': 'ok', 'session_id': session.id}


class AIOpenAIAPI(http.Controller):
    """OpenAI-compatible API for ai.coworker.

    Enables Pi CLI agents and other OpenAI-compatible clients
    to interact with Odoo quests.
    """

    def _check_api_key(self):
        """Tunn delegat — logiken ligger i _check_api_key_request()."""
        return _check_api_key_request()

    @http.route('/ai/v1/models', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def list_models(self, **kw):
        """GET /ai/v1/models — Lista AI coworkers med API aktiverat."""
        if not self._check_api_key():
            return Response(json.dumps({'error': {'message': 'Unauthorized', 'type': 'authentication_error'}}),
                          status=401, content_type='application/json')

        models = []
        quests = request.env['ai.coworker'].sudo().search(
            [('status', '=', 'active'), ('active', '=', True)],
            order='sequence asc, name asc')

        seen_ids = {}
        for q in quests:
            oai = q.init_type_ids.filtered(
                lambda it: it.init_type == 'openai_api' and it.enabled)
            if not oai:
                continue
            model_id = self._model_id_for(q)

            # ai.coworker.name har inget unikhetsvillkor. Vid dubbelt namn
            # annonseras coworkern med lägst id (deterministiskt) och
            # konflikten loggas så att den går att åtgärda — ingen post
            # utelämnas tyst.
            previous = seen_ids.get(model_id)
            if previous is not None:
                winner = min(previous, q.id)
                loser = max(previous, q.id)
                _logger.warning(
                    "Two active coworkers with openai_api share the name %r: id %s is announced, id %s is omitted",
                    model_id, winner, loser)
                if q.id > previous:
                    continue
                models = [m for m in models if m['id'] != model_id]
            seen_ids[model_id] = q.id

            models.append({
                'id': model_id,
                'object': 'model',
                'created': int(q.create_date.timestamp()) if q.create_date else 0,
                'owned_by': 'vertel',
                'description': q.sub_description or (q.description[:200] if q.description else ''),
                # Kontextfönster som klienten (Pi/Cline) kan läsa för att veta
                # när den måste komprimera — minsta värdet i agentkedjan.
                'context_window': oai[0]._effective_context_window(),
                # Modellens tak för max_tokens (tokenbudget-och-arilig-
                # finish-reason 4.2). Klienten läser det i stället för att
                # hårdkoda 16384 — annars klipper Pi svar som modellen hade
                # klarat. 0 = okänt, klienten faller tillbaka på sin default.
                'max_output_tokens': self._announced_max_output_tokens(oai),
            })

        return Response(json.dumps({'object': 'list', 'data': models}),
                      content_type='application/json')

    @http.route('/ai/v1/skills', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def list_skills(self, **kw):
        """GET /ai/v1/skills — skills som en extern agent kan ladda.

        Domain-clean (external-agent-runtime §7): endpointen listar
        `ai.skill`-poster ur core. Ingen salt/zabbix/caddy-logik här —
        domänspecifika skills ligger i specialistlagret och filtreras av
        anroparen, inte av denna route.

        Auth: Bearer API-nyckel (samma mönster som övriga /ai/v1/*).

        Query-parametrar (valfria):
            coworker — alias eller id; begränsar till coworkerns skills.
            names    — kommaseparerade skill-namn (som `--skills` skickar).

        Svar: {"object": "list", "data": [{"name", "description",
              "recipe_text", "trigger_keywords"}]}
        """
        if not self._check_api_key():
            return Response(
                json.dumps({'error': {
                    'message': 'Unauthorized',
                    'type': 'authentication_error'}}),
                status=401, content_type='application/json')

        Skill = request.env['ai.skill'].sudo()
        names = (kw.get('names') or '').strip()
        coworker = (kw.get('coworker') or '').strip()

        domain = [('active', '=', True)]
        if names:
            wanted = [n.strip() for n in names.split(',') if n.strip()]
            domain.append(('name', 'in', wanted))
        elif coworker:
            cw = request.env['ai.coworker'].sudo()
            if coworker.isdigit():
                rec = cw.browse(int(coworker)).exists()
            else:
                rec = cw.search([('name', '=', coworker)], limit=1)
            if not rec:
                return Response(
                    json.dumps({'error': {
                        'message': 'Coworker not found',
                        'type': 'invalid_request_error'}}),
                    status=404, content_type='application/json')
            domain.append(('id', 'in', rec.skill_ids.ids))

        # `ai.skill` har inget `sequence`-fält (dess `_order` är
        # `category, name asc`). Att sortera på `sequence` gav
        # `ValueError: Invalid field 'sequence' on model 'ai.skill'` → 500
        # på /ai/v1/skills, vilket i sin tur fällde `pi-agent --task`
        # (den hämtar skills först). Sortera på modellens egna ordning.
        skills = Skill.search(domain, order='category, name asc')
        data = [{
            'id': s.id,
            'name': s.name,
            'description': s.description or '',
            'recipe_text': s.recipe_text or '',
            'trigger_keywords': s.trigger_keywords or '',
        } for s in skills]
        return Response(
            json.dumps({'object': 'list', 'data': data}),
            content_type='application/json')

    @http.route('/ai/v1/<string:coworker>/models', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def coworker_models(self, coworker, **kw):
        """GET /ai/v1/<coworker>/models — Lista modellen för en specifik coworker."""
        if not self._check_api_key():
            return Response(json.dumps({'error': {'message': 'Unauthorized', 'type': 'authentication_error'}}),
                          status=401, content_type='application/json')

        quest = self._resolve_coworker(coworker)
        if not quest:
            return Response(json.dumps({'error': {'message': f"Coworker '{coworker}' not found"}}),
                          status=404, content_type='application/json')

        oai = quest.sudo().init_type_ids.filtered(
            lambda it: it.init_type == 'openai_api' and it.enabled)
        return Response(json.dumps({'object': 'list', 'data': [{
            'id': self._model_id_for(quest),
            'object': 'model',
            'owned_by': 'vertel',
            # Minsta context_window i agentkedjan (se ai_coworker
            # ._effective_context_window). Klienten använder detta för att
            # veta när konversationen måste komprimeras.
            'context_window': (oai[0]._effective_context_window() if oai else 0),
        }]}), content_type='application/json')

    @http.route('/ai/v1/sessions/lookup', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def session_lookup(self, **kw):
        """POST /ai/v1/sessions/lookup — find-or-create session via pi_session_id.

        Body: {"pi_session_id": "<uuid>",
               "copy_from_pi_session_id": "<käll-uuid>"}   (copy_from valfritt)
        Auth: Bearer API-nyckel (samma mönster som övriga /ai/v1/*).
        Svar: {session_id, project_id, task_id, partner_id,
               cost_context_confirmed}

        Idempotent: samma pi_session_id → samma session. Vid
        copy_from_pi_session_id (fork) skapas en NY session med kontexten
        (project/task/partner + bekräftelse) kopierad från källsessionen.
        """
        if not self._check_api_key():
            return Response(json.dumps({
                'error': {'message': 'Unauthorized',
                          'type': 'authentication_error'}}),
                status=401, content_type='application/json')
        try:
            body = json.loads(request.httprequest.data or '{}')
        except json.JSONDecodeError:
            return Response(json.dumps({
                'error': {'message': 'Invalid JSON',
                          'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')
        pi_session_id = (body.get('pi_session_id') or '').strip()
        if not pi_session_id:
            return Response(json.dumps({
                'error': {'message': 'Missing pi_session_id',
                          'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')
        copy_from = (body.get('copy_from_pi_session_id') or '').strip()
        # session-title steg A: klienten kan skicka den första prompten så
        # sessionen döps efter den i stället för efter UUID:ns åtta första
        # tecken (som inte gick att skilja från någon annan session).
        prompt = (body.get('prompt') or '').strip()
        # Livscykel (session-observability): Pi:s `session_start.reason`
        # (`startup|new|resume|fork`) säger VARFÖR sessionen skapades.
        # Okänt/tomt värde faller tillbaka på modellens default.
        start_reason = (body.get('start_reason') or '').strip()
        valid_reasons = {
            'startup', 'new', 'resume', 'fork', 'api', 'cron', 'mail',
            'webhook', 'heartbeat', 'manual'}
        if start_reason not in valid_reasons:
            start_reason = ''
        # Körplats (session-machine): Pi-processens hostname. Valfritt —
        # en äldre klient utan fältet får `Odoo`, aldrig ett fel.
        machine = _clean_machine(body.get('machine'))

        Session = request.env['ai.coworker.session'].sudo()
        session, _created = Session._lookup_or_create_pi_session(
            pi_session_id, copy_from_pi_session_id=copy_from,
            prompt=prompt, start_reason=start_reason, machine=machine)

        def _field_id(name):
            return (session[name].id
                    if name in session._fields and session[name] else None)

        return Response(json.dumps({
            'session_id': session.id,
            'name': session.name or '',
            'title_source': session.title_source or '',
            'project_id': _field_id('project_id'),
            'task_id': _field_id('task_id'),
            'partner_id': session.partner_id.id if session.partner_id else None,
            'cost_context_confirmed': session.cost_context_confirmed,
            # Körplatsen (session-machine): Pi kan logga vilken maskin Odoo
            # kopplade sessionen till.
            'machine': session.machine or '',
        }), content_type='application/json')

    @http.route('/ai/v1/sessions/close', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def session_close(self, **kw):
        """POST /ai/v1/sessions/close — klienten stänger sin session.

        Body: {"pi_session_id": "<uuid>", "reason": "quit", "at": "<ISO>"}
        Svar: {"session_id": N, "created": bool}

        Varför endpointen finns (session-observability): Pi:s
        `session_shutdown` vet varför en session tar slut (quit/reload/new/
        resume/fork), men den signalen nådde aldrig Odoo. Utan den förblev
        idle-cronen (60 min) enda svaret, och `end_reason` gick inte att
        skilja från "övergiven".

        Idempotent på `(session, reason, at)`: Pi kan skicka samma stängning
        två gånger (reload under avslut) utan att historiken dubbleras.

        Okänt `pi_session_id` ger HTTP 200 med `created=false` — stängningen
        är en signal, inte ett krav, och får aldrig fälla klienten.
        """
        if not self._check_api_key():
            return Response(json.dumps({
                'error': {'message': 'Unauthorized',
                          'type': 'authentication_error'}}),
                status=401, content_type='application/json')
        body = self._parse_json_body()
        if body is None:
            return self._error_json(
                ValueError('Invalid JSON body'))
        pi_session_id = (body.get('pi_session_id') or '').strip().lower()
        if not pi_session_id:
            return Response(json.dumps({
                'error': {'message': 'Missing pi_session_id',
                          'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')

        # Vokabulär: Pi:s shutdown-reasons + de interna (idle/timeout/error).
        # Ett okänt värde blir `unknown` — inte ett fel, och inte en gissning.
        reason = (body.get('reason') or '').strip().lower()
        valid = {'quit', 'reload', 'new', 'resume', 'fork', 'timeout',
                 'idle', 'error'}
        if reason not in valid:
            _logger.info(
                'sessions/close: unknown reason %r — logged as "unknown"',
                reason)
            reason = 'unknown'

        at = None
        raw_at = body.get('at')
        if raw_at:
            try:
                at = fields.Datetime.to_datetime(raw_at)
            except Exception:
                _logger.warning(
                    'sessions/close: could not parse at=%r — using now',
                    raw_at)
        if not at:
            at = fields.Datetime.now()

        Session = request.env['ai.coworker.session'].sudo()
        session = Session.search(
            [('pi_session_id', '=', pi_session_id)], limit=1)
        if not session:
            # Ingen gissning: en stängning för en session vi inte känner
            # igen är inte ett fel (sessionen kan ha skapats i en annan
            # databas, eller aldrig hunnit få en tur).
            _logger.info(
                'sessions/close: no session for pi_session_id %s — ignored',
                pi_session_id)
            return Response(json.dumps({
                'session_id': 0, 'created': False}),
                content_type='application/json')

        created = session._close_from_client(reason=reason, at=at)
        return Response(json.dumps({
            'session_id': session.id,
            'created': bool(created),
        }), content_type='application/json')

    @staticmethod
    def _json_error(message, err_type='invalid_request_error', status=400):
        """JSON-fel för /ai/v1/** — aldrig Werkzeug-HTML.

        Samma skäl som _error_json: Odoo renderar HTTPException som en
        HTML-sida för type='http'-routes, vilket blir ogenomskinligt i
        klienten. Här blir det alltid giltig JSON.
        """
        return Response(json.dumps({
            'error': {'message': message, 'type': err_type}}),
            status=status, content_type='application/json')

    @http.route('/ai/v1/handover/list', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def handover_list(self, **kw):
        """POST /ai/v1/handover/list — hängande handovers + förslag.

        Två sektioner, för de är olika saker:
          offered      explicita — ett LÖFTE, ligger kvar tills det infrias
          suggestions  implicita — ingen state, en FRÅGA vid läsning

        Listan är användarens EGEN (behörighetsgräns i listmetoden, inte
        bara ett UI-filter).

        Varje post bär `pi_session_id` — det är nyckeln klienten matchar
        mot sina LOKALA sessioner för att sätta markeringen. Utan den kan
        extensionen inte veta vilken av dess filer posten gäller.
        """
        if not self._check_api_key():
            return self._json_error('Unauthorized', 'authentication_error', 401)
        Session = request.env['ai.coworker.session'].sudo()
        user = request.env.user

        offered = Session.search(
            Session._handover_owned_domain(user) + [
                ('handover_state', '=', 'offered'),
            ], order='handover_at asc')
        suggestions = Session._handover_suggestions(user=user, limit=20)

        def _age(dt):
            if not dt:
                return ''
            delta = fields.Datetime.now() - dt
            days = delta.days
            hours = delta.seconds // 3600
            if days:
                return '%dd' % days
            if hours:
                return '%dh' % hours
            return '%dm' % max(1, delta.seconds // 60)

        return Response(json.dumps({
            'offered': [{
                'session_id': s.id,
                'pi_session_id': s.pi_session_id or '',
                'pi_session_ids': s.pi_session_ids or '',
                'state': 'offered',
                'note': s.handover_note or '',
                'mode': s.handover_mode or 'note',
                'age': _age(s.handover_at),
                'title': s.name or '',
            } for s in offered],
            'suggestions': [{
                'session_id': s.id,
                'pi_session_id': s.pi_session_id or '',
                'state': 'aborted',
                'title': s.name or '',
                'init_type': s.init_type or '',
                'age': _age(s.write_date),
            } for s in suggestions],
        }), content_type='application/json')

    @http.route('/ai/v1/handover/offer', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def handover_offer(self, **kw):
        """POST /ai/v1/handover/offer — skapa en EXPLICIT handover.

        Luckan som D9 lämnade: väljaren kan läsa och claima, men inte sätta
        `offered`. En implicit handover upptäcks automatiskt (avbruten tur);
        en explicit är ett LÖFTE som bara kan skapas medvetet — och det
        fanns ingen yta för det. Fältet gick bara att sätta via Odoo-shell.

        Body: {"session_id": N | "pi_session_id": "...", "note": "..."}

        Sessionen identifieras helst på `pi_session_id` — det är vad Pi
        känner till om sig själv. `session_id` finns för Odoo-UI:t och
        tester. Båda accepteras; `pi_session_id` vinner om båda anges.
        """
        if not self._check_api_key():
            return self._json_error('Unauthorized', 'authentication_error', 401)
        try:
            body = json.loads(request.httprequest.data or '{}')
        except json.JSONDecodeError:
            return self._json_error('Invalid JSON', 'invalid_request_error', 400)

        session_id = int(body.get('session_id') or 0)
        pi_session_id = (body.get('pi_session_id') or '').strip()
        note = (body.get('note') or '').strip()
        mode = (body.get('mode') or 'note').strip() or 'note'

        Session = request.env['ai.coworker.session'].sudo()
        user = request.env.user
        sess = Session.browse(0)
        if pi_session_id:
            sess = Session.search([('pi_session_id', '=', pi_session_id)],
                                  limit=1)
        if not sess.exists() and session_id:
            sess = Session.browse(session_id)
        if not sess.exists():
            return self._json_error('Session not found', 'not_found', 404)

        # Samma behörighetsgräns som listan: man lämnar bara över sitt eget.
        if sess.user_id.id != user.id:
            return self._json_error('Not your session', 'forbidden', 403)

        sess.action_handover_offer(note=note, mode=mode)
        request.env.cr.commit()
        return Response(json.dumps({
            'ok': True,
            'session_id': sess.id,
            'pi_session_id': sess.pi_session_id or '',
            'state': sess.handover_state,
            'note': sess.handover_note or '',
        }), content_type='application/json')

    @http.route('/ai/v1/handover/transcript', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def handover_transcript(self, **kw):
        """POST /ai/v1/handover/transcript — sessionens rader som JSON.

        Pi-sessionens JSONL-fil bor på den URSPRUNGLIGA maskinens disk.
        På en annan maskin finns den inte — därför REKONSTRUERAS
        historiken ur Odoo:s rader (pi-session-handover D10).

        Odoo levererar data; Pi bygger sin fil. Kärnan känner inte till
        Pi:s sessionsformat (D12) — den skickar bara raderna i ordning.
        """
        if not self._check_api_key():
            return self._json_error('Unauthorized', 'authentication_error', 401)
        try:
            body = json.loads(request.httprequest.data or '{}')
        except json.JSONDecodeError:
            return self._json_error('Invalid JSON', 'invalid_request_error', 400)

        Session = request.env['ai.coworker.session'].sudo()
        session = None
        sid = int(body.get('session_id') or 0)
        if sid:
            session = Session.browse(sid)
        elif body.get('pi_session_id'):
            session = Session.search(
                [('pi_session_id', '=', body['pi_session_id'])], limit=1)
        if not session or not session.exists():
            return self._json_error('Session not found', 'invalid_request_error', 404)
        if session.user_id != request.env.user:
            return self._json_error(
                'The session belongs to another user.',
                'permission_error', 403)

        lines = session.session_line_ids.sorted('sequence')
        return Response(json.dumps({
            'session_id': session.id,
            'pi_session_id': session.pi_session_id or '',
            'name': session.name or '',
            'handover_note': session.handover_note or '',
            'handover_mode': session.handover_mode or 'note',
            'lines': [{
                'sequence': l.sequence,
                'role': l.role,
                'content': l.content or '',
                'tool_calls': l.tool_calls or '',
                'tool_name': l.tool_name or '',
                'tool_call_id': l.tool_call_id or '',
                'reasoning': l.reasoning or '',
                'model_real': l.model_real or '',
                'token_input': l.token_input or 0,
                'token_output': l.token_output or 0,
            } for l in lines],
        }), content_type='application/json')

    @http.route('/ai/v1/handover/claim', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def handover_claim(self, **kw):
        """POST /ai/v1/handover/claim — ta över en handover.

        Ägarskapet överförs atomiskt via NATS KV (D5). Kan låset inte tas
        nekas claimen — ingen halv handover skrivs.
        """
        if not self._check_api_key():
            return self._json_error('Unauthorized', 'authentication_error', 401)
        try:
            body = json.loads(request.httprequest.data or '{}')
        except json.JSONDecodeError:
            return self._json_error('Invalid JSON', 'invalid_request_error', 400)
        session = request.env['ai.coworker.session'].sudo().browse(
            int(body.get('session_id') or 0))
        if not session.exists():
            return self._json_error('Session not found', 'invalid_request_error', 404)
        if session.user_id != request.env.user:
            return self._json_error(
                'Handover happens within the same user.',
                'permission_error', 403)
        pi_session_id = (body.get('pi_session_id') or '').strip()
        try:
            ok = session.action_handover_claim(pi_session_id=pi_session_id)
        except Exception as exc:  # noqa: BLE001
            return self._json_error(str(exc), 'invalid_request_error', 400)
        if not ok:
            return self._json_error(
                'The session is already owned by another Pi (the lock could not be taken).',
                'conflict_error', 409)
        return Response(json.dumps({
            'session_id': session.id,
            'note': session.handover_note or '',
            'mode': session.handover_mode,
            'pi_session_id': session.pi_session_id or '',
            'pi_session_ids': session.pi_session_ids or '',
        }), content_type='application/json')

    @http.route('/ai/v1/<string:coworker>/chat/completions', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def coworker_chat(self, coworker, **kw):
        """POST /ai/v1/<coworker>/chat/completions — Coworker i URL:en."""
        try:
            return self._handle_chat(coworker, **kw)
        except Exception as exc:  # noqa: BLE001 — /ai/** får aldrig svara HTML
            return self._error_json(exc)

    @http.route('/ai/v1/chat/completions', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def chat_completions(self, **kw):
        """POST /ai/v1/chat/completions — Coworker i body (model-fältet).
        
        Detta är standard OpenAI-formatet. Pi skickar hit med model=<alias>.
        """
        body = self._parse_json_body()
        if body is None:
            return Response(json.dumps({'error': {
                'message': 'Invalid JSON body',
                'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')
        coworker = body.get('model', '')
        if not coworker:
            return Response(json.dumps({'error': {'message': 'Missing model', 'type': 'invalid_request_error'}}),
                          status=400, content_type='application/json')
        try:
            return self._handle_chat(coworker, **kw)
        except Exception as exc:  # noqa: BLE001 — /ai/** får aldrig svara HTML
            return self._error_json(exc)

    @staticmethod
    def _error_json(exc):
        """/ai/** får aldrig svara Werkzeug-HTML (2026-09-20).

        Odoo renderar HTTPException (t.ex. UserError -> BadRequest) som en
        HTML-sida för type='http'-routes. Ett fel djupt i ORM:en blev därför en
        ogenomskinlig "400 <!doctype html>" i klienten (Pi) — och syntes inte i
        loggen eftersom UserError inte loggas som ERROR. Här blir det JSON med
        det verkliga meddelandet plus en WARNING.
        """
        from werkzeug.exceptions import HTTPException
        from odoo.exceptions import UserError
        if isinstance(exc, HTTPException):
            code = exc.code or 500
            message = (exc.args[0] if exc.args and exc.args[0]
                       else (exc.description or exc.name))
        elif isinstance(exc, UserError):  # inkl. ValidationError
            code = 400
            message = str(exc.args[0]) if exc.args else 'User error'
        else:
            code = 500
            message = 'Internal server error'
        if code >= 500:
            _logger.error('Ohanterat fel i /ai/v1: %s', exc, exc_info=True)
            message = 'Internal server error'
        else:
            _logger.warning('Fel i /ai/v1 (%s): %s', type(exc).__name__, message)
        return Response(json.dumps({'error': {
            'message': str(message),
            'type': 'server_error' if code >= 500 else 'invalid_request_error',
        }}), status=code, content_type='application/json')

    @staticmethod
    def _parse_json_body():
        """Parsa request-body som JSON — tolerant (aldrig ohanterat fel).

        Returnerar en dict, eller None vid ogiltig JSON. Kravet är att
        endpointen alltid svarar giltig JSON — en trasig body ska ge 400,
        inte en HTML-500.
        """
        try:
            data = json.loads(request.httprequest.data or '{}')
        except (ValueError, TypeError) as e:
            _logger.warning('ogiltig JSON-body i /ai/v1/chat/completions: %s', e)
            return None
        return data if isinstance(data, dict) else None

    def _handle_chat(self, coworker, **kw):
        body = self._parse_json_body() or {}
        messages = body.get('messages', [])
        stream = body.get('stream', True)

        quest = self._resolve_coworker(coworker)
        if not quest:
            return Response(json.dumps({'error': {
                'message': f"Coworker '{coworker}' not found. See /ai/v1/models",
                'type': 'invalid_request_error'
            }}), status=404, content_type='application/json')

        # Kräv att openai_api är aktiverat för denna coworker
        oai = quest.init_type_ids.filtered(
            lambda it: it.init_type == 'openai_api' and it.enabled)
        if not oai:
            return Response(json.dumps({'error': {
                'message': f"Coworker '{coworker}' has no API access. Enable openai_api init type.",
                'type': 'invalid_request_error'
            }}), status=403, content_type='application/json')

        # Auth: validate user API key
        if not self._check_api_key():
            return Response(json.dumps({'error': {'message': 'Unauthorized', 'type': 'authentication_error'}}),
                          status=401, content_type='application/json')

        # ── Budgetkontroll (2026-10-27) ────────────────────────────────────
        # Denna route hade INGEN budgetkontroll: varken månads- eller
        # dagsbudget. En medarbetare som låg 937 % över sitt dagstak svarade
        # ändå HTTP 200 — användaren fick ett glatt svar i stället för besked
        # om att budgeten var slut. openai_api.py hade kontrollen, men Pi
        # använder denna route.
        #
        # budget_block_message() är EN källa för texten i alla kanaler.
        _budget_code, _budget_msg = quest.budget_block_message()
        if _budget_code:
            if _budget_code == 'daily_budget_exhausted':
                quest.check_daily_cap()
            else:
                quest.check_cap()
            _logger.info('/ai/v1/chat/completions: %s for %s',
                         _budget_code, quest.name)
            return Response(json.dumps({'error': {
                'message': _budget_msg,
                'type': 'insufficient_quota',
                'code': _budget_code,
            }}), status=429, content_type='application/json')

        # ── Pi-session-id (transport A + C) ───────────────────────────────
        # Primär transport: body-fältet `pi_session_id` (Pi-klienten äger
        # UUID:t). Fallback (C): klienten märker system-/första user-
        # meddelandet med `{pi session: <uuid>}` — plocka ut det om
        # body-fältet saknas (t.ex. proxad trafik som strippar okända fält).
        #
        # KRAV (openai-api-kontextfonster-och-kompaktering): ett saknat
        # `pi_session_id` får ALDRIG ge ett ohanterat serverfel (HTML-500).
        # Pi:s auto-kompaktering skickar en sammanfattnings-request som inte
        # passerar `before_provider_request`-hooken och därför saknar id:t —
        # den ska behandlas som ren generering utan session. Extraktionen är
        # därför tolerant: fel loggas och körningen fortsätter utan id.
        pi_session_id = (body.get('pi_session_id') or '').strip()
        if not pi_session_id:
            try:
                marker_texts = []
                for m in messages:
                    if (m.get('role') or '') in ('system', 'developer', 'user'):
                        marker_texts.append(_content_to_text(m.get('content')))
                pi_session_id = request.env['ai.coworker.session'] \
                    ._extract_pi_session_marker(*marker_texts)
                if pi_session_id:
                    _logger.info(
                        'pi_session_id was missing from the body — found a marker in the message: %s', pi_session_id)
            except Exception as e:
                # Best-effort: markören är en extra transport. Ett fel här
                # får inte fälla requesten (t.ex. kompakterings-anrop).
                _logger.warning(
                    'the pi_session_id marker could not be extracted: %s', e)
                pi_session_id = ''

        # Turn-trace (session-observability): Pi kan skicka denna turs
        # verktygsanrop och tidsstämplar. Tolerant läsning — ett trasigt
        # fält får aldrig fälla requesten (samma mönster som
        # `pi_session_id`: klientens auto-kompaktering saknar det helt).
        pi_trace = None
        _raw_trace = body.get('pi_trace')
        if isinstance(_raw_trace, dict):
            tools = _raw_trace.get('tools')
            if tools is not None and not isinstance(tools, list):
                _logger.warning(
                    'pi_trace.tools is not a list (%s) — ignored',
                    type(tools).__name__)
                tools = []
            pi_trace = {
                'turn': _raw_trace.get('turn') or 0,
                'started_at': _raw_trace.get('started_at') or None,
                'tools': [t for t in (tools or []) if isinstance(t, dict)],
            }
        elif _raw_trace is not None:
            _logger.warning(
                'pi_trace is not an object (%s) — ignored',
                type(_raw_trace).__name__)

        # Körplats (session-machine): Pi-processens hostname. Valfritt —
        # ett chat-anrop utan föregående lookup ska också få rätt maskin,
        # och en äldre klient utan fältet får `Odoo`, aldrig ett fel.
        machine = _clean_machine(body.get('machine'))

        return self._run_coworker_chat(
            quest, messages, body.get('model', coworker), stream,
            pi_session_id=pi_session_id,
            session_id=body.get('session_id', 0),
            tools=body.get('tools', []),
            temperature=body.get('temperature', 0.7),
            max_tokens=body.get('max_tokens', 0),
            pi_trace=pi_trace,
            machine=machine,
        )

    # ── Coworker helpers ──────────────────────────────────────────────

    @staticmethod
    def _tool_names(tools):
        """Extrahera verktygsnamn ur OpenAI tool-formatet."""
        out = []
        for t in tools or []:
            fn = t.get('function') if isinstance(t, dict) else None
            if fn and isinstance(fn, dict):
                name = fn.get('name')
                if name:
                    out.append((name, t))
        return out

    @staticmethod
    def _skill_triggered(skill, low_text):
        """Matchar en skills trigger_keywords mot texten (helordsmatchning).

        Helordsmatchning: "read" ska inte plocka upp "read/write"-larm via
        delsträng, och "pg" inte matcha inuti ett annat ord. Kortare/vanligare
        nyckelord i ai.skill.trigger_keywords ger fler träffar — det är data
        som kan trimmas i UI:t utan deploy.
        """
        import re as _re
        for _k in _re.split(r'[,\n]', skill.trigger_keywords or ''):
            _k = _k.strip().lower()
            if not _k:
                continue
            if _re.search(r'(?<![a-z0-9])' + _re.escape(_k)
                          + r'(?![a-z0-9])', low_text):
                return True
        return False

    @staticmethod
    def _select_relevant_skills(messages, skill_recs):
        """Välj vilka skills som ska med i LLM-kontexten (data-driven).

        En skill tas med när frågan matchar dess `trigger_keywords` — reglerna
        bor i ai.skill och kan ändras i UI:t utan deploy. Ingen hårdkodad
        tabell.

        - `orchestration.*` behålls alltid (styr arbetsupplägget).
        - Ingen träff alls → behåll samtliga (oförändrat beteende).
        """
        skill_recs = list(skill_recs)
        low = ' '.join(
            str(m.get('content') or '') for m in (messages or [])
        )[:4000].lower()
        always = [s for s in skill_recs
                  if (s.name or '').startswith('orchestration')]
        always_ids = {s.id for s in always}
        matched = [s for s in skill_recs
                   if s.id not in always_ids
                   and AIOpenAIAPI._skill_triggered(s, low)]
        # 2026-12-21: ingen träff → bara orchestration (always), INTE alla.
        # Fallbacken `skill_recs` skickade 73 skills (~72 600 tokens) på varje
        # prompt utan nyckelordsträff — pi:s 920k-promptar slog i VK-taket
        # (20M tokens/min). En allmän prompt ska inte bära hela domänkatalogen.
        return always + matched

    @staticmethod
    def _select_relevant_tools(messages, tools):
        """Supervisor-kontextoptimering: välj endast uppgiftsrelevanta tools.

        Alla 50+ verktygs-schemas i payload:en gör att LLM:en sväljer
        tool_calls i content-text och misslyckas (verifierat 2026-08-31:
        2 relevanta verktyg → native tool_calls + 2s; 58 → text-svullnad +
        87s). Detta metod reducerar verktygslistan så att modellen ser en
        liten uppgiftsmatchad uppsättning + ett litet bas-set.

        Verktygsformat (OpenAI): [{'type':'function',
        'function':{'name':...,'description':...,'parameters':...}}].
        """
        # Alltid behåll ett litet bas-set (kärnförmågor oavsett uppgift)
        BAS = {
            'bash', 'read', 'edit', 'write', 'grep',
            'describe_model', 'odoo_search',
            'salt_cmd_run', 'driftlarm_update_assessment',
        }

        # Verktyg som alltid behålls om klienten skickar dem. Skyddar
        # Pi-agentens egna kapaciteter (delegering, minne, sök, uppgifter):
        # Pi kör verktygen lokalt och tappar dem helt om de beskärs bort här.
        ALWAYS = {
            'subagent', 'bg_wait',
            'memory_write', 'memory_read', 'memory_search',
            'web_search', 'fetch_content',
            'task_get', 'task_set_status', 'task_update_fields',
            'okf_search',
            # mail_digest är ALWAYS av ett skäl som är mätt: en fråga om
            # "mina mail" innehöll ordet "mail", men RULES har ingen
            # mail-regel (den enda mail-post som fanns pekar på
            # postfix/dovecot — INFRASTRUKTUR, inte sökning). Följden var
            # att API-vägen fick noll användbara verktyg och svarade med
            # motfrågor i stället. Ett verktyg som svarar på en hel
            # domänfråga ska inte hänga på en nyckelordslista (se
            # audit-hardcoded-keyword-lists).
            'mail_digest',
            'odoo_search', 'describe_model',
        }

        # Sammanställ uppgiftstexten (senaste meddelanden)
        prompt_text = ' '.join(
            str(m.get('content') or '') for m in (messages or [])
        )[:4000].lower()
        if not prompt_text:
            prompt_text = 'generisk uppgift'

        # Nyckelord → EXPLICITA verktyg (prioritetsordning).
        #
        # OBS 2026-09-13: prefix-matchning togs bort. Tidigare matchade
        # reglerna på BREDA ord ("host", "salt", "minion", "odoo", "log") och
        # drog sedan in ALLA verktyg med det prefixet. En typisk driftlarm-
        # prompt innehåller "host", "salt" och "log" → 65 av 88 verktyg följde
        # med, vilket fick modellen att svälja tool_calls i content-text.
        # Explicit lista håller urvalet litet och förutsägbart.
        RULES = [
            (['disk', 'minne', 'memory', 'load', 'cpu', 'i/o'], [
                'salt_disk_usage', 'salt_memory_usage', 'salt_system_load',
                'salt_process_list']),
            (['service', 'service', 'systemd', 'restart', 'nere', 'down'], [
                'salt_service_status', 'salt_service_restart',
                'salt_journal_errors']),
            (['postgres', 'replication', 'database', 'databas', 'pg_'], [
                'pg_isready', 'pg_replication_lag', 'pg_stat_activity']),
            (['caddy', '502', '504', 'gateway', 'reverse prox', 'tls'], [
                'caddy_status', 'caddy_recent_errors',
                'caddy_upstream_health']),
            (['odoo', 'traceback'], [
                'tail_odoo_log', 'grep_odoo_errors', 'odoo_cron_status',
                'odoo_read', 'odoo_write']),
            (['zabbix', 'active check', 'trigger', 'item'], [
                'zabbix_get_alerts', 'zabbix_get_problems',
                'zabbix_get_triggers', 'zabbix_get_host',
                'zabbix_get_item']),
            (['wazuh', 'cve', 'security', 'security', 'correlat'], [
                'wazuh_agent_status', 'wazuh_recent_alerts',
                'wazuh_cve_list']),
            (['minion', 'pillar', 'grain', 'highstate'], [
                'salt_test_ping', 'salt_grains_items', 'salt_pillar_items',
                'salt_state_show_sls', 'salt_minion_list']),
            (['postfix', 'dovecot', 'mail'], [
                'salt_service_status', 'salt_journal_errors']),
            (['helpdesk', 'ticket', 'avvikelse', 'nonconformity'], [
                'create_helpdesk_ticket', 'document_nonconformity']),
        ]

        # Reglerna får lägga till högst så här många UTOVER bas+ALWAYS —
        # annars äter bas-setet upp hela budgeten och reglerna blir döda.
        MAX_RULE_TOOLS = 8

        named = dict(AIOpenAIAPI._tool_names(tools))
        if not named:
            return tools or []

        available = set(named.keys())
        # ALWAYS läggs till utanför regel-budgeten — de är få och skyddar Pi.
        selected = (BAS | ALWAYS) & available
        # 2026-12-21: specialisternas delegeringsverktyg (call_specialist_*)
        # MÅSTE alltid med — annars kan en supervisor aldrig delegera, och
        # domänskills som bara finns på agenten blir oanvändbara i Pi-vägen.
        # De registreras av _register_specialist_tools() och filtrerades
        # tidigare bort av denna funktion (19/71 verktyg utan en enda
        # call_specialist — delegering skedde aldrig, 0 träffar i loggen).
        selected |= {n for n in available if n.startswith('call_specialist_')}
        base_count = len(selected)

        # Fyll på regel för regel tills regel-budgeten är nådd
        # (mest-specifik-först).
        for keywords, tool_names in RULES:
            if len(selected) - base_count >= MAX_RULE_TOOLS:
                break
            if not any(k in prompt_text for k in keywords):
                continue
            for name in tool_names:
                if len(selected) - base_count >= MAX_RULE_TOOLS:
                    break
                if name in available:
                    selected.add(name)

        # Behåll originalordning
        result = [t for name, t in named.items() if name in selected]
        _logger.info(
            'supervisor tool-select: %d/%d verktyg skickas till LLM (%s)',
            len(result), len(named),
            ','.join(sorted(selected))[:300])
        return result

    @staticmethod
    def _announced_max_output_tokens(oai):
        """Modellens tak för max_tokens, annonserat till API-klienter.

        Klienten (Pi) läser detta i stället för att hårdkoda 16384. 0 = okänt
        (klienten faller tillbaka på sin default).

        `oai` är coworkerns `openai_api`-init_typer; modellen hämtas ur
        coworkerns agentkedja (samma uppslag som körvägen använder).
        """
        try:
            coworker = oai[0].coworker_id if oai else None
            if not coworker:
                return 0
            agent = coworker.agent_ids[:1].agent_id if coworker.agent_ids else None
            model = agent.model_id if agent and agent.model_id else coworker.model_id
            return int(getattr(model, 'max_output_tokens', 0) or 0)
        except Exception:
            return 0

    @staticmethod
    def _coworker_alias(quest):
        """Get a URL-safe alias for a coworker."""
        alias = (quest.channel_alias or '').strip()
        if alias:
            return alias
        return ''.join(
            c if c.isalnum() or c in '-_' else '-'
            for c in quest.name
        ).strip('-').lower() or f'coworker-{quest.id}'

    @staticmethod
    def _model_id_for(quest):
        """Modell-id som annonseras till OpenAI-kompatibla klienter.

        Id:t är coworkerns `ai.coworker.name` ORDAGRANT — versaler,
        mellanslag, bindestreck och nationella tecken bevaras. Det är
        namnet användaren känner igen ("Faktura-Assistenten"), inte
        @mention-slugen i `channel_alias` ("fakturaassistenten").

        Används ENBART av modell-listningarna (/ai/v1/models och
        /ai/v1/<coworker>/models). `_coworker_alias()` behålls oförändrad
        för sina övriga anropare (tools-svar, sessionsreferenser) där ett
        id med mellanslag och åäö vore olämpligt som maskinellt fältvärde.
        """
        return quest.name or f'coworker-{quest.id}'

    def _run_coworker_chat(self, quest, messages, model_ref, stream,
                           pi_session_id='', session_id=0, tools=None,
                           temperature=0.7, max_tokens=0, pi_trace=None,
                           machine=''):
        """Execute a chat completion through a coworker as Pi's LLM backend.

        HYBRID (pi+odoo, 2026-08): istället för att köra Odoos egen AgentLoop
        (som exekverar verktyg inuti Odoo och kastar bort Pi:s lokala
        tools), gör denna väg REN generation: Pi:s fullständiga messages-
        historik + tool-schemas (inkl. Pi:s egna bash/ssh/salt) skickas
        oförändrade till coworkerns underliggande LLM. Returnerade
        tool_calls skickas tillbaka till Pi, som exekverar sina LOKALA
        verktyg själv och skickar Odoo-verktyg till /ai/v1/tools/run.
        Sessionen loggas i Odoo som vanligt.
        """
        # ── Imports (must be at method level for both sync + stream paths) ──
        import asyncio
        from odoo.addons.ai_agent_core.core.provider import (
            ProviderFactory, get_default_provider, Message, Role,
            bifrost_session_headers, normalize_role_name,
            resolve_coworker_or_default)

        tools = tools or []
        # Turn-trace från klienten (session-observability). None = ingen
        # trace (äldre Pi, kompakterings-anrop) — aldrig ett fel.
        kwargs_trace = pi_trace if isinstance(pi_trace, dict) else {}

        # Extract last user message (för sessionens name + init-prompt)
        user_messages = [m for m in messages if m.get('role') == 'user']
        if not user_messages:
            return Response(json.dumps({'error': {'message': 'No user message provided', 'type': 'invalid_request_error'}}),
                          status=400, content_type='application/json')

        prompt = _clean_user_message(
            _content_to_text(user_messages[-1].get('content')))
        system_prompt = quest.description or ''
        # Samma språkregel på API-vägen (se _language_instruction). Utan den
        # svarade /ai/v1 på engelska för en svensk användare — mätt
        # 2026-11-12, samma fråga som web-UI:t besvarade på svenska.
        try:
            system_prompt = _language_instruction(
                request.env.user) + system_prompt
        except Exception as e:
            _logger.warning('language instruction failed (api path): %s', e)

        # Spår-context för turen (session-observability): urvalet av skills,
        # klientens `pi_trace` och turens metadata samlas här och skrivs som
        # en `agent_run` när turen persisteras. Utan den här hållaren fanns
        # skill-urvalet bara i loggen — det gick inte att läsa i efterhand
        # vilka skills som faktiskt aktiverades.
        _selected_skills = {
            'skills': [],
            'model_requested': '',
            'turn': int(kwargs_trace.get('turn') or 0),
            'started_at': kwargs_trace.get('started_at') or None,
            'pi_trace': kwargs_trace,
        }

        # ── Konvertera Pi:s messages → Message-objekt (ren generering) ──
        # Behovar HELA historiken (inkl. role:'tool', tool_calls,
        # tool_call_id) så att Pi:s loop kan fortsätta korrekt.
        msgs = _to_message_list(messages)
        # Sista assistant-meddelandet får alltid korrekt content om det tomt
        if not msgs:
            return Response(json.dumps({'error': {'message': 'No valid messages', 'type': 'invalid_request_error'}}),
                          status=400, content_type='application/json')

        # ── Supervisor-kontextoptimering (A): Välj RELEVANTA tools per uppgift ──
        # Sänder alla 50+ verktygs-schemas får modellen att SVÄLJA tool_calls i
        # content-text och misslyckas (verifierat: 2 relevanta → native
        # tool_calls + 2s; 58 → text-svullnad + 87s). Här reduceras `tools`-
        # payloaden till en uppgiftsrelevant subset (bas + nyckelordsmatch.
        tools = self._select_relevant_tools(messages, tools)

        # Skills (samma block som ai.coworker.run()): medarbetarens egna +
        # teamets agenters skills. Injiceras i request-kontexten så att även
        # stream-generatorn (körs efter teardown) får med dem via strängen.
        # Gör att /ai/v1-klienter (Pi m.fl.) ser samma kapaciteter som
        # chat-UI:t och run()-vägen.
        try:
            skill_recs = (quest.skill_ids
                          | quest.agent_ids.agent_id.skill_ids
                          | quest.identity_id.skill_ids)
            if skill_recs:
                _chosen = AIOpenAIAPI._select_relevant_skills(
                    messages, skill_recs)
                _selected_skills['skills'] = list(_chosen)
                _logger.info('supervisor skill-select: %d/%d skills (%s)',
                             len(_chosen), len(skill_recs),
                             ','.join(s.name or '?' for s in _chosen)[:200])
                skill_ctx = '\n\n## Skills (follow these when needed)\n' + '\n'.join(
                    f'### {s.name}\n{s.recipe_text or s.description or ""}'
                    for s in _chosen)
                system_prompt = (system_prompt or '') + skill_ctx
        except Exception as e:
            _logger.warning('skill injection failed (openai_api): %s', e)


        # ── Session (session-cost-context 3.1) ──────────────────────────────
        # Hitta/skapa session via pi_session_id (Pi) eller återanvänd
        # session_id. Sync-vägen gör det i request-transaktionen; stream-vägen
        # i generatorn (egen cursor så den nya sessionen syns).
        def _find_or_create_session(env):
            """Hitta/skapa session — tolerant (openai-api-kontextfonster).

            Ett fel här får ALDRIG fälla requesten: Pi:s
            kompakterings-anrop saknar `pi_session_id` och ska behandlas
            som ren generering. Vid fel loggas en varning och en tom
            recordset returneras; anropare hanterar tom `sess`
            (ingen sessionsloggning, ingen kostnadskontext).
            """
            try:
                sess, _created = env['ai.coworker.session'] \
                    ._find_or_create_coworker_session(
                        quest.id, env.user.id,
                        pi_session_id=pi_session_id, session_id=session_id,
                        prompt=prompt, machine=machine)
                return sess
            except Exception as e:
                _logger.warning(
                    'session find-or-create failed (continuing without a session): %s', e)
                return env['ai.coworker.session'].browse(0)

        def _cost_context_prompt_block(sess):
            """Bygg kostnadskontext-blocket (D9) för systemprompten.

            Injiceras endast för openai_api-körningar. Innehåller aktuell
            session-kontext + coworkerns konfigurerade frågetext +
            "fråga en gång"-instruktion. Tyst no-op vid fel.

            OBS (kostnadskontext-injektion-stream 2.1): coworkern hämtas
            ALLTID ur sessionens egen cursor (sess.env) — aldrig ur
            closure-variabeln `quest`. Generatorn kör efter request-teardown,
            så `quest` är bunden till en stängd cursor: relationsläsningar på
            den kastar InterfaceError. Fältet `quest.id` är cachat och maskerar
            felet, vilket gjorde att fallbacken såg fungerande ut medan varje
            streamad tur tappade sin kostnadskontext.
            """
            try:
                if 'coworker_id' not in sess._fields or not sess.coworker_id:
                    # Ingen coworker på sessionen → ingen kontext att bygga.
                    # Läs INGET request-bundet; returnera tomt block.
                    _logger.info(
                        'cost-context: session %s saknar coworker — '
                        'inget block byggs', getattr(sess, 'id', None))
                    return ''
                cw = sess.coworker_id
                has_openai = bool(cw.init_type_ids.filtered(
                    lambda it: it.init_type == 'openai_api' and it.enabled))
                if not has_openai:
                    return ''
                cc = []
                if 'project_id' in sess._fields and sess.project_id:
                    cc.append(f'projekt: {sess.project_id.name} '
                              f'(id={sess.project_id.id})')
                if 'task_id' in sess._fields and sess.task_id:
                    cc.append(f'uppgift: {sess.task_id.name} '
                              f'(id={sess.task_id.id})')
                if sess.partner_id:
                    cc.append(f'kund: {sess.partner_id.name} '
                              f'(id={sess.partner_id.id})')
                confirmed = sess.cost_context_confirmed
                question = (cw.cost_context_question or '').strip()
                block = (
                    '\n\n## Kostnadskontext\n'
                    'Aktuell kontext: '
                    f'{chr(44).join(cc) if cc else "ingen (saknas)"}'
                    f'. Confirmed: {"yes" if confirmed else "no"}.\n'
                )
                if not confirmed:
                    block += (
                        'All sessions are billable work. If cost context is missing: ask the user the question below, ONCE per session.\n'
                        + (f'Question: "{question}"\n' if question else
                           'Question: "Which project does this work belong to? (or customer if there is no project)"\n')
                        + 'Once the user has answered: confirm that the cost is charged to the project/customer and call cost_context_set (check with cost_context_get first). NEVER ask the question again when cost_context_confirmed is set.\n'
                    )
                else:
                    block += 'Do not ask about cost context again.\n'
                return block
            except Exception as e:
                # Kostnadskontext-injektion-stream 3.1: felet får inte tyst
                # degradera varje tur till "ingen kostnadskontext". Logga
                # sessionens identitet och orsaken så mönstret syns i drift
                # (felet var osynligt i en månad trots 432 loggrader).
                _logger.warning(
                    'cost-context injection failed: %s (session=%s, '
                    'coworker=%s)', e, getattr(sess, 'id', None),
                    getattr(sess.coworker_id, 'id', None)
                    if 'coworker_id' in getattr(sess, '_fields', {}) else None)
                return ''

        def _write_agent_run(env, sess, input_t, output_t, model_real,
                             tool_history):
            """Skriv turens `agent_run` (session-observability).

            `kind='pi_generation'`: den här vägen är REN generering — Odoo
            exekverar ingen agentloop, Pi äger verktygsexekveringen. Att
            sätta coworkerns första agent som `agent_id` är en DIMENSION för
            aggregering ("vilken medarbetare/modell svarade?"), inte ett
            påstående om att en agent körde; `kind` skiljer fallen åt.

            Best-effort: spåret får aldrig fälla turen.
            """
            try:
                if not sess:
                    return
                agent = (sess.coworker_id.agent_ids[:1].agent_id
                         if sess.coworker_id and sess.coworker_id.agent_ids
                         else False)
                skills = _selected_skills.get('skills') or []
                # Knyt körningen till turens assistant-rad (den senaste), så
                # spåret kan läsas per meddelande i UI:t. Saknas raden (t.ex.
                # ett kompakterings-anrop utan ny assistant-rad) lämnas
                # `line_id` tom — körningen finns ändå på sessionen.
                _last_line = env['ai.coworker.session.line'].sudo().search(
                    [('session_id', '=', sess.id)],
                    order='sequence desc, id desc', limit=1)
                run = env['ai.coworker.session.agent_run'].sudo().create({
                    'session_id': sess.id,
                    'line_id': _last_line.id if _last_line else False,
                    'kind': 'pi_generation',
                    'agent_id': agent.id if agent else False,
                    'skill_ids': [(6, 0, [s.id for s in skills])],
                    'model_requested': _selected_skills.get(
                        'model_requested') or '',
                    'model_served': model_real or '',
                    'turn_index': int(_selected_skills.get('turn') or 0),
                    'started_at': _selected_skills.get('started_at')
                                  or fields.Datetime.now(),
                    'ended_at': fields.Datetime.now(),
                    'tokens_in': int(input_t or 0),
                    'tokens_out': int(output_t or 0),
                    'finish_reason': _selected_skills.get('finish_reason')
                                     or 'stop',
                })
                # Verktygsanropen (om klienten skickade ett spår) knyts till
                # körningen. Utan spår finns inget att skriva — Pi:s egna
                # verktyg syns då bara som text i historiken.
                _pi_trace = _selected_skills.get('pi_trace') or {}
                # #if VERSION <= "19.0"
                if _pi_trace.get('tools'):
                    _trace_tool_calls(
                        sess, _pi_trace['tools'], _pi_trace['tools'],
                        agent_run=run, executor='pi_local')
                # #endif
            except Exception as e:
                _logger.warning(
                    'agent_run persist failed (session=%s): %s',
                    getattr(sess, 'id', None), e)

        def _persist_session(env, sess, response_text, input_t, output_t,
                             model_real='', tool_history=None, messages=None):
            """Persistera körningen till sessionen.

            Primärt: varje NY post i Pi:s `messages[]` blir EXAKT en
            ai.coworker.session.line (delta via sess.pi_message_count) —
            ingen duplicering trots att Pi skickar hela historiken varje
            anrop. Fallback (utan messages): den äldre user+assistant+
            tools-scheman.

            Utöver konversationen skrivs spåret (session-observability):
            en `agent_run` för turen och en `tool_call`-rad per verktyg.
            """
            try:
                # Tom session (kompakterings-anrop utan pi_session_id):
                # ren generering — ingen sessionsloggning.
                if not sess:
                    return
                if messages:
                    env['ai.coworker.session']._persist_pi_messages(
                        env, sess, messages,
                        input_t=input_t, output_t=output_t,
                        model_real=model_real)
                    # Skriv även DETTA anrops svar direkt (assistant), så
                    # sista turen inte tappas när ingen ny request följer.
                    # Nästa anrops delta börjar med samma assistant-post —
                    # _persist_pi_messages dedupar den då.
                    if response_text:
                        try:
                            _th = tool_history_triples(tool_history)
                            env['ai.coworker.session.line'].create({
                                'session_id': sess.id, 'role': 'assistant',
                                'content': response_text,
                                'model_real': model_real or '',
                                'sequence': _next_session_sequence(env, sess.id),
                                'token_input': 0, 'token_output': 0,
                                # OpenAI-format (med id) så tool-raderna kan
                                # paras och historiken replayas. Preview-texten
                                # behålls i content-sammanfattningen.
                                'tool_calls': json.dumps([
                                    _openai_tool_call(n, p, c)
                                    for n, p, c in _th],
                                    ensure_ascii=False),
                            })
                        except Exception as e:
                            _logger.warning(
                                'assistant response persist failed: %s', e)
                    _write_agent_run(env, sess, input_t, output_t,
                                     model_real, tool_history)
                    return
                Line = env['ai.coworker.session.line']
                sys_mult = 1.0
                if model_real:
                    ai_model = env['ai.model']._resolve_from_real(
                        model_real, sess.coworker_id)
                    if ai_model:
                        sys_mult = ai_model.sys_multiplier
                # Sekvensen härleds från sessionens högsta värde — hårdkodade
                # 1/2 kolliderade så snart verktygsrader skrivits direkt
                # (web-ui-session-kontext D3).
                _base_seq = _next_session_sequence(env, sess.id)
                _th = tool_history_triples(tool_history)
                Line.create({
                    'session_id': sess.id, 'role': 'user',
                    'content': (prompt or '')[:2000],
                    'sequence': _base_seq,
                    'token_input': input_t, 'token_output': 0,
                    'sys_multiplier': sys_mult,
                })
                Line.create({
                    'session_id': sess.id, 'role': 'assistant',
                    'content': response_text,
                    'token_input': 0, 'token_output': output_t,
                    'model_real': model_real or '',
                    'sequence': _base_seq + 1,
                    'sys_multiplier': sys_mult,
                    'tool_calls': json.dumps([
                        _openai_tool_call(n, p, c) for n, p, c in _th],
                        ensure_ascii=False),
                })
                for i, (t_name, t_preview, t_call_id) in enumerate(_th):
                    Line.create({
                        'session_id': sess.id, 'role': 'tool',
                        'tool_name': t_name, 'content': t_preview,
                        'tool_call_id': t_call_id or False,
                        'sequence': _base_seq + 2 + i,
                    })
                sess.write({
                    'token_input': (sess.token_input or 0) + input_t,
                    'token_output': (sess.token_output or 0) + output_t,
                })
                _write_agent_run(env, sess, input_t, output_t,
                                 model_real, tool_history)
            except Exception as e:
                _logger.warning('session persist failed: %s', e)

        # Get model from quest's first agent (model_id — inte legacy ai_agent_llm)
        model_name = ''

        for agent_rel in quest.agent_ids:
            if agent_rel.agent_id and agent_rel.agent_id.model_id \
                    and agent_rel.agent_id.model_id.name:
                model_name = agent_rel.agent_id.model_id._get_api_name()
                break
        if not model_name:
            from odoo.addons.ai_agent_core.core.provider import get_default_model_name
            model_name = get_default_model_name()
        # Modellen som EFTERFRÅGADES hör till turens spår. `model_served`
        # sätts ur providerns svar och kan skilja sig (gateway-fallback).
        _selected_skills['model_requested'] = model_name

        coworker_id = quest.id
        # Request-kontext för generatorn (körs efter teardown)
        _gen_dbname = request.env.cr.dbname
        _gen_uid = request.env.uid
        _gen_context = dict(request.env.context)

        if not stream:
            try:
                # Session i request-transaktionen (sync)
                _sess = _find_or_create_session(request.env)
                try:
                    _sess._session_capture_context()
                    _sess._session_auto_capture(prompt)
                except Exception as e:
                    _logger.warning('session capture failed: %s', e)
                system_prompt = (system_prompt or '') + \
                    _cost_context_prompt_block(_sess)
                tool_env = request.env(context=dict(
                    request.env.context,
                    _ai_context_model='ai.coworker.session',
                    _ai_context_id=_sess.id,
                    ai_lineage_session_id=_sess.id,
                ))

                # Coworker = skal, agent = hjärna: auto-skapa default-agenten
                # om medarbetaren saknar agent (samma som _ensure_agent i
                # chat/channel/cron-vägar) så providern aldrig blir None.
                if not quest.agent_ids:
                    try:
                        quest._ensure_agent()
                    except Exception:
                        _logger.exception('Failed to auto-create default agent')
                # Fallback-kedja (default-coworker-som-provider D3.1):
                # medarbetarens egen agent → bolagets default-medarbetare →
                # parametern. Ersätter det modellösa
                # `provider_instance or get_default_provider()[0]`.
                provider, provider_model = resolve_coworker_or_default(quest)
                if provider is None:
                    raise ValueError(
                        'No AI provider configured for the coworker. Check the agent model or ai_agent_core.default_model_id.')
                # OBS: ProviderFactory returnerar (provider, ai.model-record),
                # INTE modellnamn. Använd model_name (sträng) för provider.chat.
                gen_model = model_name

                # Tokenbudget. Pi skickar normalt max_tokens, men anrop via
                # /ai/v1/chat/completions UTAN max_tokens fick tidigare 4096 —
                # mindre än vad resonemangsmodeller (DeepSeek m.fl.) gör av med
                # ENBART på reasoning. Följden blev 0 tecken svar +
                # finish_reason=length, dvs ett tyst "hmm, " hos Pi.
                # 0/None = auto -> modellens max_output_tokens, annars 16384.
                # Ett uttryckligt max_tokens respekteras men klampas mot
                # modellens egen gräns (annars svarar providern med fel).
                _model_budget = 0
                try:
                    if provider_model is not None:
                        _model_budget = int(
                            getattr(provider_model, 'max_output_tokens', 0) or 0)
                except (TypeError, ValueError):
                    _model_budget = 0
                if not max_tokens or max_tokens <= 0:
                    max_tokens = _model_budget or 16384
                elif _model_budget and max_tokens > _model_budget:
                    _logger.info(
                        'max_tokens %s exceeds the model max_output_tokens %s — clamping to the model budget',
                        max_tokens, _model_budget)
                    max_tokens = _model_budget

                # HYBRID: REN generation — skicka Pi:s messages + tools
                # (inkl. Pi:s lokala bash/ssh/salt) oförändrade till LLM:en.
                # Odoo exekverar INTE verktyg här; tool_calls går tillbaka
                # till Pi. Odoo-verktyg körs via /ai/v1/tools/run.
                aloop = asyncio.new_event_loop()
                asyncio.set_event_loop(aloop)
                try:
                    response = aloop.run_until_complete(provider.chat(
                        model=gen_model,
                        messages=msgs,
                        tools=tools,          # Pi:s lokala tool-schemas
                        system_prompt=system_prompt,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        # Sessionskorrelation (T/12802): Pi-proxyn skickade
                        # tidigare inga x-bf-*-headers, så gateway-loggen
                        # saknade session-id och kostnaden gick inte att
                        # knyta till sessionen.
                        extra_headers=bifrost_session_headers(
                            _sess.gateway_session_id, provider),
                    ))
                finally:
                    # Stäng providerns httpx-klient innan loopen stängs.
                    try:
                        if provider is not None:
                            aloop.run_until_complete(provider.aclose())
                    except Exception:
                        _logger.warning('provider aclose failed', exc_info=True)
                    aloop.close()

                response_text = response.text if hasattr(response, 'text') else str(response)
                response_id = f'chatcmpl-{coworker_id}-{fields.Datetime.now().timestamp()}'

                # Bokför anropet. tool_calls (från coworkern) bokförs som
                # granskningsbar kontext på assistant-raden.
                tool_history = [
                    (tc.name, json.dumps(tc.arguments)[:200])
                    for tc in (response.tool_calls or [])]
                # Savepoint + retry (2026-12-12): den här vägen anropade
                # `_persist_session` DIREKT, utan det skydd `/ai/stream`
                # har. Två samtidiga /ai/v1/chat/completions-anrop mot
                # samma session gav därför
                #
                #   ERROR: could not serialize access due to concurrent
                #   update   (UPDATE ai_coworker_session ... token_input)
                #
                # Mätt 2026-12-12 07:39: 3 gånger i rad på session 31466 —
                # tokenräknaren tappades. Nu samma väg som /ai/stream.
                _persist_session_with_retry(
                    tool_env.cr, tool_env, _sess, response_text,
                    getattr(response, 'input_tokens', 0),
                    getattr(response, 'output_tokens', 0),
                    model_ref, tool_history, messages,
                    _persist_session)
                # Sessionsnamn (session-title steg B): döp sessionen till EN
                # mening i bakgrunden. Steg A (första prompten) har redan
                # gett ett namn — detta uppgraderar det när konversationen
                # finns. ⚠ Tråden startas EFTER commit (se
                # _start_title_thread): annars kolliderar den med
                # requestens radlås och dör tyst.
                _title_session_id = _sess.id
                cost_ctx = {
                    'project_id': (
                        _sess.project_id.id
                        if 'project_id' in _sess._fields and _sess.project_id
                        else None),
                    'task_id': (
                        _sess.task_id.id
                        if 'task_id' in _sess._fields and _sess.task_id
                        else None),
                    'partner_id': _sess.partner_id.id if _sess.partner_id else None,
                    'cost_context_confirmed': _sess.cost_context_confirmed,
                }

                # OpenAI-format och OFFRETFULLT: tool_calls skickas tillbaka
                # till Pi så Pi exekverar dem (lokala tools själv, Odoo-tools
                # via /ai/v1/tools/run).
                msg = {'role': 'assistant', 'content': response_text}
                if response.tool_calls:
                    msg['tool_calls'] = [{
                        'id': tc.id,
                        'type': 'function',
                        'function': {
                            'name': tc.name,
                            'arguments': json.dumps(tc.arguments),
                        },
                    } for tc in response.tool_calls]

                # Sessionsnamn (session-title steg B): startas EFTER commit.
                # request.env:s transaktion committas först när svaret gått
                # ut — att starta tråden här skulle kollidera med radlåset
                # ("could not serialize access due to concurrent update").
                # Odoos post-commit-hook kör efter den faktiska commit:en.
                try:
                    _title_sess = _sess
                    _env_cr = _sess.env.cr
                    _env_cr.postcommit.add(
                        lambda: _start_title_thread(_title_sess))
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln

                return Response(json.dumps({
                    'id': response_id,
                    'object': 'chat.completion',
                    'created': int(fields.Datetime.now().timestamp()),
                    'model': model_ref,
                    'session_id': _sess.id,
                    'cost_context': cost_ctx,
                    'choices': [{
                        'index': 0,
                        'message': msg,
                        'finish_reason': (
                            response.finish_reason
                            if hasattr(response, 'finish_reason')
                            else 'stop'),
                    }],
                    'usage': {
                        'prompt_tokens': getattr(response, 'input_tokens', 0),
                        'completion_tokens': getattr(response, 'output_tokens', 0),
                        'total_tokens': getattr(response, 'input_tokens', 0) + getattr(response, 'output_tokens', 0),
                    },
                }), content_type='application/json')

            except Exception as e:
                _logger.error('OpenAI API error: %s', e, exc_info=True)
                return Response(json.dumps({
                    'error': {'message': str(e), 'type': 'server_error'}
                }), status=500, content_type='application/json')

        else:
            # Streaming SSE
            # Samma fallback-kedja som icke-strömningsgrenen — en väg, inte
            # två (default-coworker-som-provider D3.1).
            _gen_provider, _gen_pmodel = resolve_coworker_or_default(quest)
            # OBS: andra elementet är ai.model-record — använd model_name (sträng)
            gen_model = model_name

            # Tokenbudget (samma härledning som icke-strömningsgrenen ovan).
            # Pi:s normala väg är streaming — utan detta låg max_tokens kvar
            # på 0 och skickades rakt igenom till providern, vilket gjorde att
            # modellen kapades efter en enda chunk (finish_reason=length).
            _model_budget = 0
            try:
                if _gen_pmodel is not None:
                    _model_budget = int(
                        getattr(_gen_pmodel, 'max_output_tokens', 0) or 0)
            except (TypeError, ValueError):
                _model_budget = 0
            if not max_tokens or max_tokens <= 0:
                max_tokens = _model_budget or 16384
            elif _model_budget and max_tokens > _model_budget:
                _logger.info(
                    'max_tokens %s exceeds the model max_output_tokens %s — clamping to the model budget (streaming)',
                    max_tokens, _model_budget)
                max_tokens = _model_budget

            # Sessionskorrelation för stream-vägen (T/12802). Sätts i
            # generate() från sessionen och läses av _stream() — alltså en
            # closure-variabel, precis som _dsml.
            _bifrost_headers = None

            def generate():
                nonlocal _bifrost_headers
                full_response = []
                aggregated_tool_calls = []  # (index, {id,name,arguments}) buffrar
                tool_call_delta_buf = {}   # index → {'id','name','arguments','partial_idx'}
                response_id = f'chatcmpl-{coworker_id}-{fields.Datetime.now().timestamp()}'
                created = int(fields.Datetime.now().timestamp())
                # DSML-hallare (2026-09-22): delad mellan generate() och
                # den nästlade _stream(). Vi MUTERAR dict:en i stället för
                # att tilldela namnet — annars blir dsml_hold en lokal i
                # _stream() och första läsningen kastar UnboundLocalError
                # (dödar hela SSE-strömmen).
                _dsml = {'hold': [], 'prefixes': (
                    '<\uff5c\uff5cDSML\uff5c\uff5c', '<||DSML||')}
                # Avslutsmetadata/usage for turens persisterade rad
                # (restore-webui-token-usage 3.1). Samma nycklar som
                # AgentLoop-vagen sa att bokforingen blir identisk.
                state = {'loop_obj': None, 'model_real': model_ref or ''}

                try:
                    provider = _gen_provider
                    from odoo import api as _api, registry as _registry
                    _gen_cr = _registry(_gen_dbname).cursor()
                    # ── Låstak på turens cursor (2026-11-04) ──────────────
                    # /ai/v1/tools/run exekverar verktyg på EN långlivad
                    # cursor per request. Under en Pi-tur ligger den i
                    # 'idle in transaction' medan Pi väntar på LLM — och
                    # ACCESS SHARE på varje tabell verktyget läst (t.ex.
                    # ai_coworker_session) hålls kvar. En moduluppgradering
                    # som behöver ACCESS EXCLUSIVE (ALTER TABLE/CREATE INDEX)
                    # får då inte låset och faller på Odoos 15 s låstak
                    # (mätt 2026-11-04: CREATE INDEX ... ON
                    # ai_coworker_session föll på lock timeout).
                    #
                    # Sätt ett låstak på cursorn: en verktygsskrivning som
                    # krockar med en DDL ger då ett tydligt fel i stället för
                    # att blockera uppgraderingen. Läsande verktyg påverkas
                    # inte (de tar inga konfliktande lås).
                    try:
                        _gen_cr.execute("SET lock_timeout = '3s'")
                    except Exception:
                        pass  # best-effort: tyst fallback — se etiketteringsregeln
                    try:
                        _gen_env = _api.Environment(_gen_cr, _gen_uid, _gen_context)
                        # Session (session-cost-context 3.1): skapas i
                        # generatorns egen cursor så den är synlig (och kan
                        # committas). Injicera kostnadskontext i prompten.
                        _sess = _find_or_create_session(_gen_env)
                        try:
                            _sess._session_capture_context()
                            _sess._session_auto_capture(prompt)
                        except Exception as e:
                            _logger.warning('session capture failed: %s', e)
                        _gen_sys_prompt = (system_prompt or '') + \
                            _cost_context_prompt_block(_sess)
                        _gen_env = _api.Environment(_gen_cr, _gen_uid, dict(
                            _gen_context,
                            _ai_context_model='ai.coworker.session',
                            _ai_context_id=_sess.id,
                            ai_lineage_session_id=_sess.id,
                        ))
                        # Sessions-id för slut-committen nedan. Efter en
                        # commit är ORM-cachen ogiltig — vi måste binda om
                        # sessionen från den NYA transaktionen (annars skriver
                        # persist-vägen på en död cache).
                        _sess_id = _sess.id
                        _bifrost_headers = bifrost_session_headers(
                            _sess.gateway_session_id, provider)
                    except Exception:
                        _gen_cr.close()
                        raise

                    # Transaktionshygien (punkt 5): sessions-skapandet ovan har
                    # DB-arbete på _gen_cr. Släpp transaktionen innan den långa
                    # LLM-strömmen — annars hålls ACCESS SHARE på allt vi läst
                    # (res_users, ai_coworker, sessionen) i minuter, och en
                    # moduluppgradering med DDL faller på Odoos 15 s låstak.
                    try:
                        _gen_cr.commit()
                    except Exception:
                        _logger.warning(
                            'could not commit before the stream', exc_info=True)

                    # HYBRID: REN streaming-generering — Pi:s messages +
                    # tools skickas oförändrade; tool_calls emitteras till Pi.
                    async def _stream():
                        async for event in provider.chat_stream(
                            model=gen_model,
                            messages=msgs,
                            tools=tools,
                            system_prompt=_gen_sys_prompt,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            # Sessionskorrelation (T/12802): se den
                            # icke-strömmande vägen ovan.
                            extra_headers=_bifrost_headers,
                        ):
                            if event.type == 'thinking':
                                # DeepSeek/OpenRouter reasoning — vidarebefordra
                                yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"reasoning_content": event.token}}]})}\n\n'
                            elif event.type == 'token':
                                full_response.append(event.token)
                                # DSML-hallare: buffra tills vi vet om svaret
                                # ar DSML-markup eller vanlig text. Annars
                                # lacker markup till anvandaren och kan inte
                                # tas tillbaka (streaming ar oaterkallelig).
                                _tok = event.token
                                if _dsml['hold'] is not None:
                                    _dsml['hold'].append(_tok)
                                    _acc = ''.join(_dsml['hold'])
                                    if contains_dsml(_acc):
                                        pass  # DSML — konverteras vid done
                                    elif any(_p.startswith(_acc) or _acc.startswith(_p)
                                             for _p in _dsml['prefixes']):
                                        pass  # avvakta — kan bli DSML
                                    else:
                                        yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"content": _acc}}]})}\n\n'
                                        _dsml['hold'] = None
                                else:
                                    yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"content": _tok}}]})}\n\n'
                            elif event.type == 'retry':
                                # provider-transient-retry D5: ett synligt
                                # "försöker igen" utan innehåll. Klienten ser
                                # att körningen lever under väntan i stället
                                # för att tolka tystnaden som avbrott.
                                # `delta: {}` = keep-alive, inget läggs till
                                # svaret. Äldre klienter ignorerar en chunk
                                # utan content/tool_calls.
                                _logger.info(
                                    'provider retry %s/%s (%s) — streamen lever',
                                    getattr(event, 'attempt', 0),
                                    getattr(event, 'attempt', 0),
                                    getattr(event, 'reason', ''))
                                yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {}}]})}\n\n'
                            elif event.type == 'tool_call_start':
                                tc = event.tool_call
                                idx = len(aggregated_tool_calls)
                                aggregated_tool_calls.append({
                                    'id': tc.id, 'name': tc.name,
                                    'arguments': ''})
                                tool_call_delta_buf[idx] = dict(
                                    id=tc.id, name=tc.name, args='')
                                yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": ""}}]}}]})}\n\n'
                            elif event.type == 'tool_call_delta':
                                # Delvisa arguments-radsignaler — appenda
                                tc = event.tool_call
                                for idx, buf in tool_call_delta_buf.items():
                                    if buf['id'] == tc.id:
                                        if idx < len(aggregated_tool_calls):
                                            aggregated_tool_calls[idx]['arguments'] += tc.arguments
                                        yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "function": {"arguments": tc.arguments}}]}}]})}\n\n'
                                        break
                            elif event.type == 'tool_call_end':
                                tc = event.tool_call
                                # Hitta buffrad tool_call eller lägg till ny.
                                idx = None
                                for i, ent in enumerate(aggregated_tool_calls):
                                    if ent['id'] == tc.id:
                                        idx = i
                                        break
                                full_args = json.dumps(tc.arguments)
                                if idx is None:
                                    aggregated_tool_calls.append({
                                        'id': tc.id, 'name': tc.name,
                                        'arguments': full_args})
                                    idx = len(aggregated_tool_calls) - 1
                                else:
                                    aggregated_tool_calls[idx]['name'] = tc.name
                                    aggregated_tool_calls[idx]['arguments'] = \
                                        full_args
                                # Emittera KOMPLETTA arguments för tool_calls
                                # (providern buffrar och ger inga tool_call_delta
                                # — skicka full args nu så Pi bygger rätt anrop).
                                yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": idx, "function": {"name": tc.name, "arguments": full_args}}]}}]})}\n\n'
                            elif event.type == 'done':
                                # DSML: DeepSeek kan skriva tool-anrop som
                                # text i content istallet for strukturerade
                                # tool_calls. Konvertera dem sa de exekveras.
                                if _dsml['hold']:
                                    _held = ''.join(_dsml['hold'])
                                    if not contains_dsml(_held):
                                        yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"content": _held}}]})}\n\n'
                                    _dsml['hold'] = None
                                if not aggregated_tool_calls:
                                    _raw = ''.join(full_response)
                                    if contains_dsml(_raw):
                                        _dsml_calls = parse_dsml(_raw)
                                        if _dsml_calls:
                                            for _i, _dc in enumerate(_dsml_calls):
                                                aggregated_tool_calls.append({
                                                    'id': _dc['id'],
                                                    'name': _dc['function']['name'],
                                                    'arguments': _dc['function']['arguments'],
                                                })
                                                yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": _i, "id": _dc["id"], "type": "function", "function": {"name": _dc["function"]["name"], "arguments": _dc["function"]["arguments"]}}]}}]})}\n\n'
                                            # Rensa markup ur den sparade texten
                                            _clean = strip_dsml(_raw)
                                            full_response[:] = [_clean] if _clean else []
                                            _logger.info(
                                                'DSML: konverterade %d tool-call(s) ur content-text',
                                                len(_dsml_calls))
                                # Verklig usage — bokförs på sessionen.
                                usage_state['input'] = getattr(
                                    event, 'input_tokens', 0) or 0
                                usage_state['output'] = getattr(
                                    event, 'output_tokens', 0) or 0
                                state['input_tokens'] = usage_state['input']
                                state['output_tokens'] = usage_state['output']
                                state.setdefault('model_real', model_ref or '')
                                # finish_reason: tool_calls om verktyg, annars
                                # providerns VERKLIGA orsak (t.ex. "length").
                                # Att hardkoda "stop" dolde att modellen gjort
                                # slut pa max_tokens: Pi fick ett tomt svar som
                                # såg ut som ett lyckat slut och tystnade
                                # (pi-agent-integration 4.3).
                                _real_finish = (
                                    getattr(event, 'finish_reason', '') or ''
                                ).strip()
                                # Vitlista: Pi:s mapStopReason() gör ett
                                # OKÄNT värde till stopReason "error" — att
                                # skicka vidare t.ex. "network_error" vore en
                                # värre regression än att säga "stop".
                                if aggregated_tool_calls:
                                    _finish_reason = 'tool_calls'
                                elif _real_finish in (
                                        'tool_calls', 'function_call'):
                                    _finish_reason = 'tool_calls'
                                elif _real_finish in (
                                        'stop', 'length', 'content_filter'):
                                    _finish_reason = _real_finish
                                else:
                                    _finish_reason = 'stop'
                                if _finish_reason == 'length':
                                    _logger.warning(
                                        'provider truncation: finish_reason=length '
                                        '(max_tokens=%s, coworker=%s) — svaret '
                                        'avslutades av tokenbudgeten',
                                        max_tokens, quest.id)
                                # Utfallet hör till turens spår
                                # (session-observability): `agent_run` skrivs
                                # efter strömmen och behöver veta varför den
                                # slutade.
                                _selected_skills['finish_reason'] = \
                                    _finish_reason
                                yield f'data: {json.dumps({"id": response_id, "object": "chat.completion.chunk", "created": created, "model": model_ref, "choices": [{"index": 0, "delta": {}, "finish_reason": _finish_reason}]})}\n\n'
                                # Session-info (session-cost-context 3.3)
                                yield f'data: {json.dumps({"session_id": _sess.id, "cost_context": {"project_id": _sess.project_id.id if "project_id" in _sess._fields and _sess.project_id else None, "task_id": _sess.task_id.id if "task_id" in _sess._fields and _sess.task_id else None, "partner_id": _sess.partner_id.id if _sess.partner_id else None, "cost_context_confirmed": _sess.cost_context_confirmed}})}\n\n'
                                yield 'data: [DONE]\n\n'
                            elif event.type == 'error':
                                yield f'data: {json.dumps({"error": {"message": event.message}})}\n\n'
                                yield 'data: [DONE]\n\n'

                    # ── ÄKTA STREAMING (2026-09-22) ──────────────────
                    # Tidigare samlades ALLA chunks i en lista och yieldades
                    # först när generatorn var klar → klienten såg ingenting
                    # förrän hela svaret var genererat (långa svar = frusen
                    # UI). Nu driver en bakgrundstråd den async-generatorn
                    # och lägger chunks i en kö som yieldas direkt.
                    import queue as _queue
                    import threading as _threading

                    aloop = asyncio.new_event_loop()
                    usage_state = {'input': 0, 'output': 0}
                    _chunk_q = _queue.Queue(maxsize=256)
                    _SENTINEL = object()
                    _stream_err = {'exc': None}

                    def _drive_stream():
                        """Kör async-generatorn i egen loop, putta chunks."""
                        asyncio.set_event_loop(aloop)
                        try:
                            async def _run(agen):
                                try:
                                    async for chunk in agen:
                                        _chunk_q.put(chunk)
                                finally:
                                    try:
                                        await agen.aclose()
                                    except Exception:
                                        pass  # best-effort: tyst fallback — se etiketteringsregeln

                            _agen = _stream()
                            aloop.run_until_complete(_run(_agen))
                        except Exception as _e:
                            _stream_err['exc'] = _e
                        finally:
                            # Drain: pending athrow-tasks innan loopen stängs
                            try:
                                _dbg_tasks = asyncio.all_tasks(aloop)
                                if _dbg_tasks:
                                    aloop.run_until_complete(
                                        asyncio.gather(*_dbg_tasks,
                                                       return_exceptions=True))
                            except Exception:
                                pass  # best-effort: tyst fallback — se etiketteringsregeln
                            try:
                                if _gen_provider is not None:
                                    aloop.run_until_complete(
                                        _gen_provider.aclose())
                            except Exception:
                                _logger.warning(
                                    'provider aclose failed', exc_info=True)
                            aloop.close()
                            _chunk_q.put(_SENTINEL)

                    _thread = _threading.Thread(
                        target=_drive_stream, daemon=True)
                    _thread.start()

                    # Yielda direkt medan tråden producerar.
                    while True:
                        try:
                            _item = _chunk_q.get(timeout=300)
                        except _queue.Empty:
                            _logger.error(
                                'stream timeout: no chunk for 300s')
                            break
                        if _item is _SENTINEL:
                            break
                        yield _item

                    _thread.join(timeout=30)

                    if _stream_err['exc'] is not None:
                        raise _stream_err['exc']

                    try:
                        tool_history = [
                            (tc['name'], tc['arguments'][:200])
                            for tc in aggregated_tool_calls]
                        # ── Släpp turens transaktion före persist ─────────
                        # (2026-11-04) Strömmen är klar och inget i den här
                        # grenen har skrivit något: sessionen skapades ovan
                        # och committades redan före LLM-anropet. Att behålla
                        # den långlivade transaktionen genom persist-fasen
                        # håller kvar ACCESS SHARE på ai_coworker_session
                        # (läst av _find_or_create_session) och blockerar
                        # DDL-uppgraderingar i onödan.
                        #
                        # Efter commit är ORM-cachen ogiltig → bind om
                        # sessionen från den nya transaktionen. Persist-vägen
                        # skriver bara på en färsk cursor.
                        try:
                            _gen_cr.commit()
                        except Exception:
                            _logger.warning(
                                'could not commit before persist',
                                exc_info=True)
                        _sess = _gen_env['ai.coworker.session'].browse(
                            _sess_id)
                        # Konkurrensskydd (2026-10-12): flera samtidiga
                        # /ai/stream- eller /ai/v1/chat/completions-anrop mot
                        # SAMMA session skriver samma ai_coworker_session-rad.
                        # Savepoint + retry (se _persist_session_with_retry)
                        # gör skrivningen idempotent i stället för att hela
                        # strömmen dör tyst (session 23801).
                        _persist_ok = _persist_session_with_retry(
                            _gen_cr, _gen_env, _sess,
                            ''.join(full_response),
                            usage_state['input'] or (len(prompt) // 4),
                            usage_state['output'] or (
                                len(''.join(full_response)) // 4),
                            model_ref, tool_history, messages,
                            _persist_session)
                        if _persist_ok:
                            # Sessionsnamn (session-title steg B): döp sessionen
                            # till EN mening i bakgrunden. Steg A (första
                            # prompten) har redan gett ett namn — detta
                            # uppgraderar det när konversationen finns.
                            # ⚠ Tråden MÅSTE startas efter commit: den öppnar en
                            # egen cursor och skriver samma rad. Före commit håller
                            # requesten radlåset och tråden dör på
                            # "could not serialize access due to concurrent update".
                            _start_title_thread(_sess)
                    finally:
                        _gen_cr.close()

                except Exception as e:
                    try:
                        _gen_cr.close()
                    except Exception:
                        pass  # best-effort: tyst fallback — se etiketteringsregeln
                    _logger.error('OpenAI SSE error: %s', e, exc_info=True)
                    yield f'data: {json.dumps({"error": {"message": str(e)}})}\n\n'
                    yield 'data: [DONE]\n\n'

            return request.make_response(
                generate(),
                headers={
                    'Content-Type': 'text/event-stream',
                    'Cache-Control': 'no-cache',
                    'Connection': 'keep-alive',
                    'X-Accel-Buffering': 'no',
                }
            )

    # ── Odoo-tools för hybriden (pi+odoo) ────────────────────────────

    @http.route('/ai/v1/<string:coworker>/tools', type='http', auth='public',
                methods=['GET'], csrf=False, sitemap=False)
    def coworker_tools(self, coworker, **kw):
        """GET /ai/v1/<coworker>/tools — Odoo-verktygens schemas.

        Hybriden: Pi hämtar coworkerns Odoo-verktyg och registrerar dem som
        Pi-tools med en handler som anropar /ai/v1/tools/run. Coworkern kan
        då använda Odoo-förmågor (describe_model, odoo_search, task_get …)
        samtidigt som Pi behåller sina LOKALA tools (bash/ssh/salt).
        Access-filtreras per autentiserad användares grupper; NATS-verktyg
        utesluts (kräver lyssnande Pi-agent).
        """
        if not self._check_api_key():
            return Response(json.dumps({
                'error': {'message': 'Unauthorized',
                          'type': 'authentication_error'}}),
                status=401, content_type='application/json')

        quest = self._resolve_coworker(coworker)
        if not quest:
            return Response(json.dumps({'error': {
                'message': f"Coworker '{coworker}' not found. See /ai/v1/models",
                'type': 'invalid_request_error'
            }}), status=404, content_type='application/json')

        try:
            from odoo.addons.ai_agent_core.core.tools import (
                ToolRegistry, ai_tool_records_to_tools)
            # Samma verktygsurval som _run_coworker_chat tidigare hämtade:
            # settings-default + explicita verktyg, access-filtrerat.
            tool_ids = quest._session_tool_ids(
                access_groups=request.env.user.groups_id.ids)
            tool_env = request.env(context=dict(
                request.env.context,
                _ai_context_model='ai.coworker.session',
            ))
            reg = ToolRegistry()
            if tool_ids:
                recs = tool_env['ai.tool'].browse(tool_ids).filtered(
                    lambda t: t.executor != 'nats')
                tools = ai_tool_records_to_tools(recs, tool_env)
                reg.register_many(tools)
            schemas = reg.to_openai()
        except Exception as e:
            _logger.error('coworker_tools error: %s', e, exc_info=True)
            return Response(json.dumps({'error': {
                'message': str(e), 'type': 'server_error'}}),
                status=500, content_type='application/json')

        return Response(json.dumps({
            'object': 'list',
            'data': schemas,
            'coworker': self._coworker_alias(quest),
        }), content_type='application/json')

    @http.route('/ai/v1/tools/begin', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def tools_begin(self, **kw):
        """POST /ai/v1/tools/begin — Pi signalerar att ett verktyg börjar.

        session-trace-durability D3: på Pi-vägen körs verktyget i en annan
        process på en annan maskin. Vi kan inte skriva raden "före
        exekvering" på servern — bara Pi kan. Utan startraden lämnar en tur
        som kraschar mitt i inga spår alls, och det är den mest intressanta
        händelsen.

        Body: {"session_id": N, "pi_session_id": "...",
               "tool_calls": [{id, name, arguments}]}

        Anropet är fire-and-forget från Pi: det får aldrig fördröja
        verktyget. Svaret är därför minimalt och alltid 200 när sessionen
        hittades — Pi loggar en varning och går vidare annars.
        """
        if not self._check_api_key():
            return Response(json.dumps({
                'error': {'message': 'Unauthorized',
                          'type': 'authentication_error'}}),
                status=401, content_type='application/json')
        try:
            body = json.loads(request.httprequest.data or '{}')
        except json.JSONDecodeError:
            return Response(json.dumps({
                'error': {'message': 'Invalid JSON',
                          'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')

        session_id = int(body.get('session_id') or 0)
        pi_session_id = (body.get('pi_session_id') or '').strip()
        tool_calls = body.get('tool_calls') or []
        if not tool_calls:
            return Response(json.dumps({
                'error': {'message': 'Missing tool_calls',
                          'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')

        Session = request.env['ai.coworker.session'].sudo()
        sess = Session.browse(session_id) if session_id else Session
        if (not sess or not sess.exists()) and pi_session_id:
            sess = Session.search(
                [('pi_session_id', '=', pi_session_id)], limit=1)
        if not sess or not sess.exists():
            # Ingen session att hänga raden på — Pi fortsätter ändå.
            return Response(json.dumps({'session_id': 0, 'created': 0}),
                            content_type='application/json')

        # #if VERSION <= "19.0"
        try:
            created = _trace_tool_calls(
                sess, tool_calls, [], executor='pi_local', status='started')
        except Exception as _err:
            _logger.warning(
                'tools/begin: could not write the start rows (session %s): %s',
                sess.id, _err)
            created = 0
        # #else
        created = 0
        # #endif
        return Response(json.dumps({
            'session_id': sess.id, 'created': created}),
            content_type='application/json')

    @http.route('/ai/v1/tools/run', type='http', auth='public',
                methods=['POST'], csrf=False, sitemap=False)
    def tools_run(self, **kw):
        """POST /ai/v1/tools/run — exekvera Odoo-verktyg med full kontext.

        Hybriden återinbäddar: när coworkerns LLM returnerar en tool_call för
        ett Odoo-verktyg (som Pi inte kan exekvera lokalt), skickar Pi den
        hit. Odoo exekverar verktyget med den autentiserade användarens
        rättigheter och sessionens kostnadskontext — aldrig Pi→Odoo-RPC
        direkt. Body: {"session_id": N, "tool_calls": [{id, name, arguments}]}.
        Returnerar {results: [{name, result, is_error}]}.
        """
        if not self._check_api_key():
            return Response(json.dumps({
                'error': {'message': 'Unauthorized',
                          'type': 'authentication_error'}}),
                status=401, content_type='application/json')
        try:
            body = json.loads(request.httprequest.data or '{}')
        except json.JSONDecodeError:
            return Response(json.dumps({
                'error': {'message': 'Invalid JSON',
                          'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')

        session_id = int(body.get('session_id') or 0)
        pi_session_id = (body.get('pi_session_id') or '').strip()
        coworker_ref = (body.get('coworker') or '').strip()
        tool_calls = body.get('tool_calls') or []
        # Mänskligt godkännande, givet i Pi:s UI (inte här).
        #
        # /tools/run har ingen godkännandekanal: när PermissionEngine säger
        # needs_user nekar grinden fail-closed. Pi-extensionen fångar det
        # nekandet, frågar användaren i sin egen dialog och skickar om
        # anropet med denna flagga satt.
        #
        # Flaggan vidgar INTE behörigheten — den ersätter bara det uteblivna
        # svaret på frågan "får detta köras?". Hårda stopp
        # (odoo_call_method, odoo_unlink) prövas före needs_user i
        # PermissionEngine.evaluate() och nekas därför fortfarande, oavsett
        # flaggan. Behörigheten i övrigt kommer från API-nyckelns användare
        # (request.uid) och Odoos egna ir.model.access/record rules.
        approved_by_user = body.get('approved_by_user') is True
        # Klienten kan be om den asynkrona svarskanalen (se kommentaren vid
        # _approval_handler_for längre ner). Utan flaggan nekar vi direkt i
        # stället för att blockera i 60 s på ett svar som inte kan komma.
        approval_channel = body.get('approval_channel') is True
        # 'ask' återställer det gamla beteendet (godkännande per skrivning).
        # Standard är 'allow': Pi-agenten är en delegerad människa.
        _permission_defaults = str(
            body.get('permission_defaults') or 'allow').lower()
        if not tool_calls:
            return Response(json.dumps({
                'error': {'message': 'Missing tool_calls',
                          'type': 'invalid_request_error'}}),
                status=400, content_type='application/json')

        import asyncio
        # ── Låstak på request-cursorn (2026-11-04) ─────────────────────
        # Den här vägen är Pi:s mest trafikerade: Pi gör ett anrop per
        # verktygsrunda och Odoo exekverar verktygen på requestens cursor.
        # Pi väntar sedan på LLM medan transaktionen ligger 'idle in
        # transaction' och håller ACCESS SHARE på allt verktyget läst — bl.a.
        # ai_coworker_session. En moduluppgradering som behöver ACCESS
        # EXCLUSIVE (ALTER TABLE / CREATE INDEX) faller då på Odoos 15 s
        # låstak, vilket 2026-11-04 stoppade uppgraderingen av ai_agent_core.
        #
        # Låstaket gör en krock till ett tydligt fel i stället för en lång
        # blockering. Läsande verktyg påverkas inte (inga konfliktande lås).
        try:
            request.env.cr.execute("SET lock_timeout = '3s'")
        except Exception:
            pass  # best-effort: tyst fallback — se etiketteringsregeln
        Sess = request.env['ai.coworker.session'].sudo()
        sess = Sess.browse(session_id) if session_id else Sess.browse(0)
        if not sess.exists() and pi_session_id:
            sess = Sess.search([('pi_session_id', '=', pi_session_id)],
                               limit=1)
            # En session skapad via sessions-lookup bär ingen coworker (Pi
            # väljer den inte vid session_start). Hittas den här utan
            # coworker men anropet namnger en, backfilla den — annars läses
            # grinden mot en TOM coworker och `auto_allowed_tools` saknas
            # helt. Det var hela orsaken till att en Pi-agent med regler
            # ändå nekades: sessionen var från september, skapad före
            # coworker-införandet, och hade coworker_id = NULL.
            if sess and not sess.coworker_id and coworker_ref:
                _bf_quest = self._resolve_coworker(coworker_ref)
                if _bf_quest:
                    sess._backfill_coworker(_bf_quest.id)
        if not sess.exists() and pi_session_id and coworker_ref:
            # Pi-session känd men Odoo-sessionen finns ännu inte (t.ex. ett
            # Odoo-verktyg anropas innan chat-completions hunnit skapa den):
            # skapa den nu så verktyget får rätt kostnadskontext — fall inte
            # tillbaka på en annan sessions kontext.
            quest_ref = self._resolve_coworker(coworker_ref)
            if quest_ref:
                sess, _created = Sess._find_or_create_coworker_session(
                    quest_ref.id, request.env.user.id,
                    pi_session_id=pi_session_id)
        # Om en coworker anges explicit men vi ännu inte har en session för
        # den: skapa/återanvänd en session bunden till DEN coworkern INNAN vi
        # faller tillbaka på användarens senaste aktiva session. Annars
        # ignoreras coworker-parametern helt (quest sätts från fallback-
        # sessionens coworker_id) och anropet körs med fel verktygsregister —
        # det ger 'Unknown or not-allowed tool' för verktyg som den
        # efterfrågade coworkern faktiskt har. (T/11527, verifierat på luke18.)
        if not sess.exists() and coworker_ref:
            quest_ref = self._resolve_coworker(coworker_ref)
            if quest_ref:
                sess, _created = Sess._find_or_create_coworker_session(
                    quest_ref.id, request.env.user.id,
                    pi_session_id=pi_session_id or None)
        if not sess.exists():
            # Fallback: använd den autentiserade användarens senaste aktiva
            # session för sammanhang; annars körs med user-kontext enbart.
            sess = Sess.search([
                ('user_id', '=', request.env.user.id),
                ('status', '=', 'active'),
            ], limit=1)

        try:
            quest = sess.coworker_id if sess.exists() else Sess.browse(0)
            if not quest.exists() and coworker_ref:
                # Sessionen kan sakna coworker_id (t.ex. Pi-extensionens
                # sessions/lookup-väg) — lös istället via det skickade alias:et.
                quest = self._resolve_coworker(coworker_ref)
            # Steg 1 (T/11527) skapar ratt session innan fallback, sa en
            # avvikelse har borde vara sallsynt — men om sessionen och den
            # efterfragade coworkern anda pekar pa olika coworkers kor
            # verktyget med sessionens register, inte den efterfragades.
            # Gor avvikelsen synlig i stallet for tyst (T/11533 steg 2).
            if sess.exists() and sess.coworker_id and coworker_ref:
                ref_quest = self._resolve_coworker(coworker_ref)
                if ref_quest and ref_quest.id != sess.coworker_id.id:
                    _logger.warning(
                        'tools/run: coworker mismatch — session %s is bound '
                        'to coworker %s but request asked for coworker %s '
                        '(%r); using the session coworker',
                        sess.id, sess.coworker_id.id, ref_quest.id,
                        coworker_ref)
            if not quest.exists():
                return Response(json.dumps({'error': {
                    'message': 'No coworker session context; pass a valid session_id or coworker',
                    'type': 'invalid_request_error'}}),
                    status=400, content_type='application/json')

            from odoo.addons.ai_agent_core.core.tools import (
                ToolRegistry, ai_tool_records_to_tools)

            # Autentiserad användares rättigheter (ej sudo för grupp-koll),
            # med session-kontext för verktygens ORM-anrop.
            tool_env = request.env(context=dict(
                request.env.context,
                _ai_context_model='ai.coworker.session',
                _ai_context_id=sess.id,
                ai_lineage_session_id=sess.id,
            ))
            tool_ids = quest._session_tool_ids(
                access_groups=request.env.user.groups_id.ids)
            reg = ToolRegistry()
            if tool_ids:
                recs = tool_env['ai.tool'].browse(tool_ids).filtered(
                    lambda t: t.executor != 'nats')
                reg.register_many(ai_tool_records_to_tools(recs, tool_env))

            aloop = asyncio.new_event_loop()
            asyncio.set_event_loop(aloop)

            # ── HITL-grinden ──
            # Den här vägen är den mest trafikerade (Pi-extensionen kör alla
            # Odoo-verktyg här) och byggde tidigare en ToolRegistry och
            # anropade tool.execute() DIREKT — utan PermissionEngine. De två
            # hårda stoppen (odoo_call_method, odoo_unlink) i
            # core/permission.py:303 kunde därför köras utan mänskligt
            # godkännande, trots approvals-specens "Hard stops SHALL apply
            # regardless of trust step and runtime".
            #
            # Läget är INTERACTIVE, inte AUTO: den här ytan har ingen
            # människa i loopen som kan svara på en godkännandefråga, så
            # AUTO vore att bevilja full access utan människa. INTERACTIVE
            # släpper igenom läsande verktyg tyst och låter hårda stopp
            # kräva människa → de nekas här (fail-closed), vilket är rätt
            # svar på en yta som saknar godkännandekanal.
            from odoo.addons.ai_agent_core.core.permission import (
                PermissionEngine, PermissionMode)
            _permissions = PermissionEngine(
                mode=PermissionMode.INTERACTIVE,
                user_group_ids=set(request.env.user.groups_id.ids),
            )
            # ── Coworkerns stående regler (2026-11-04) ──
            # Grinden byggdes här UTAN att coworkerns regler lästes in, så
            # `auto_allowed_tools` och godkända automationer
            # (`ai.coworker.hitl.standing_rule`) hade ingen verkan på den
            # mest trafikerade vägen. En Pi-agent med `odoo_write` i
            # auto_allowed_tools fastnade ändå i needs_user → fail-closed,
            # eftersom den här ytan inte har någon människa som svarar.
            #
            # Reglerna är ADD-only och prövas EFTER hårda stopp i
            # evaluate(), så de kan aldrig automatisera odoo_call_method
            # eller odoo_unlink. Se ai_coworker._apply_standing_rules.
            if quest and hasattr(quest, '_apply_standing_rules'):
                try:
                    quest.sudo()._apply_standing_rules(_permissions)
                except Exception:
                    _logger.warning(
                        'could not read the standing rules for coworker %s',
                        getattr(quest, 'name', '?'), exc_info=True)
                # `auto_allow_tools` prövas BARA i CUSTOM-läget (AUTO
                # släpper igenom allt ändå). Två fall måste båda sluta i
                # CUSTOM:
                #
                #   1. coworkern HAR auto_allowed_tools (t.ex. Faktura-
                #      Assistenten, Infrastructure Operator) — dess
                #      människoattesterade regler ska gälla.
                #   2. coworkern SAKNAR dem men anropet vill ha default-
                #      allow (`permission_defaults='allow'`) — Pi-vägen.
                #
                # BUGGEN (2026-11-04): dessa låg som if/else, så fall 2
                # fyllde listan men bytte ALDRIG läge. Resultatet blev
                # `allow=['odoo_write', ...]` i INTERACTIVE, där listan
                # inte läses alls → varje skrivning nekades med "write
                # tool — requires user approval". Fällan var att fixen
                # såg korrekt ut i loggen (listan var fylld) medan läget
                # teg.
                if not _permissions.auto_allow_tools \
                        and _permission_defaults != 'ask':
                    _permissions.auto_allow_tools.update(
                        _TOOLS_RUN_DEFAULT_ALLOW)
                if _permissions.auto_allow_tools:
                    _permissions.mode = PermissionMode.CUSTOM
                    _logger.info(
                        'tools/run: session %s -> CUSTOM, %d auto-allowed '
                        'verktyg (default_allow=%r)',
                        sess.id, len(_permissions.auto_allow_tools),
                        _permission_defaults)

            async def _run_one(tc):
                name = tc.get('name', '')
                args = tc.get('arguments') or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {}
                if not isinstance(args, dict):
                    args = {}
                # Normalisera nästlad 'arguments'-nyckel (samma som loop.py)
                if 'arguments' in args and set(args.keys()) == {'arguments'}:
                    args = args['arguments']
                tool = reg.get(name)
                if not tool:
                    # Skilj pa tva fall (T/11533): verktyget finns inte alls
                    # i Odoo (ai.tool) — eller finns men ar inte tillgangligt
                    # i DENNA coworker-kontext (fel coworker/access-grupp/
                    # nats-exkluderat). Ett enda meddelande dolde skillnaden
                    # och gjorde felkonfiguration svar att diagnostisera.
                    # Registret anvander saniterade namn; slå darfor upp bade
                    # det råa och det saniterade namnet i ai.tool.
                    from odoo.addons.ai_agent_core.core.tools import (
                        _sanitize_tool_name)
                    known = tool_env['ai.tool'].sudo().search(
                        [('name', 'in', [name, _sanitize_tool_name(name)])],
                        limit=1)
                    if known:
                        return {'name': name,
                                'result': (
                                    f"Tool '{name}' not available for "
                                    f"coworker '{quest.name}' "
                                    f"(session {sess.id})"),
                                'is_error': True}
                    return {'name': name,
                            'result': f"Unknown tool '{name}'",
                            'is_error': True}

                # Grinden FÖRE exekvering. needs_user på en yta utan
                # godkännandekanal = neka (fail-closed), inte köra.
                #
                # Undantag: `approved_by_user` betyder att användaren just
                # har svarat JA på exakt detta anrop i Pi:s dialog. Då finns
                # godkännandet — det kom bara från en annan yta.
                #
                # HÅRDA STOPP undantas från FLAGGAN: de får aldrig köras på
                # ett förhandsbesked, eftersom flaggan sätts av anroparen
                # innan någon människa har sett något. De går i stället genom
                # SVARSKANALEN (hitl-hard-stop-pi-channel): där visas hela
                # anropet för en människa och godkännandet binds till
                # argumentens avtryck.
                from odoo.addons.ai_agent_core.core.permission import (
                    _ODOO_EXEC_TOOLS, _ODOO_EXTERNAL_TOOLS)
                _is_hard_stop = (
                    name in _ODOO_EXEC_TOOLS or name in _ODOO_EXTERNAL_TOOLS)
                _decision = _permissions.evaluate(
                    name, args, metadata=tool)
                _needs_user_unmet = (
                    _decision.needs_user
                    and not (approved_by_user and not _is_hard_stop))
                if _needs_user_unmet and approved_by_user and not _is_hard_stop:
                    # Path B (OVERLAP-16a06ba7.md): flaggan finns kvar under
                    # övergången, men lämnar nu ett SPÅR. Utan loggraden
                    # fanns godkännandet bara i Pi:s lokala session, och
                    # servern kunde inte visa vem som sagt ja.
                    _log_approval(sess, name, 'pi-flag', args)

                if not _decision.allowed or _needs_user_unmet:
                    # Svarskanal (tools-run-approval-channel 3.1): finns en
                    # handler registrerad för sessionen kan vi FRÅGA i
                    # stället för att neka blint. Pi pollar
                    # `/ai/interrupt/poll`, visar frågan och svarar på
                    # `/ai/interrupt/respond`.
                    #
                    # MEN: klienten får inget svar förrän det här
                    # HTTP-anropet returnerar, så den kan inte polla medan
                    # vi väntar — den ligger i samma anrop. En väntan här
                    # kan därför bara sluta i timeout, och Pi:s egen dialog
                    # (som frågar EFTER att nekandet kommit) hinner aldrig
                    # ställas. Mätt 2026-11-04: varje skrivning från en Pi-
                    # agent tog 60 s och nekades sedan.
                    #
                    # Svarskanalen används därför bara när klienten uttryck-
                    # ligen säger att den pollar (`approval_channel`). Då är
                    # den ett medvetet val, inte en gissning. Standard är att
                    # neka DIREKT — Pi får sitt nekande, frågar i sin egen
                    # dialog och kör om med `approved_by_user`.
                    #
                    # HÅRDA STOPP går genom kanalen på samma villkor
                    # (hitl-hard-stop-pi-channel): klienten har då deklarerat
                    # att den kan visa hela anropet och polla. Utan kanal
                    # nekas de — men med en orsak som namnger den SAKNADE
                    # kanalen, inte "förbjudet".
                    _handler = (_approval_handler_for(sess)
                                if approval_channel else None)
                    if _needs_user_unmet and _handler is not None:
                        _req = _register_approval(
                            _handler, name, args, _decision, tool)
                        _answer = await _wait_for_approval(
                            _handler, _req.request_id)
                        if _answer is None:
                            _log_denial(sess, name, _req.request_id,
                                        'approval timed out')
                            return {'name': name,
                                    'result': ('Permission denied: '
                                               'approval timed out'),
                                    'is_error': True,
                                    'request_id': _req.request_id}
                        if not _answer.get('approved'):
                            _log_denial(sess, name, _req.request_id,
                                        _answer.get('reason') or 'rejected')
                            return {'name': name,
                                    'result': ('Permission denied: '
                                               + (_answer.get('reason')
                                                  or 'rejected by user')),
                                    'is_error': True,
                                    'request_id': _req.request_id}
                        # Godkänt: exekvera. Grinden anropas INTE igen
                        # (3.5) — beslutet fattades ovan.
                        _log_approval(sess, name, _req.request_id, args)

                    else:
                        _logger.warning(
                            'tools/run nekade %s (session %s): %s',
                            name, sess.id if sess.exists() else 0,
                            _decision.reason)
                        _log_denial(
                            sess, name, '', 'no approval channel connected')
                        # hitl-hard-stop-pi-channel 3.2: ett hårt stopp som
                        # nekas för att klienten inte pollar ska säga just
                        # det — inte läsa som "förbjudet". Prefixet
                        # `Permission denied: ` behålls så att Pi:s
                        # `isApprovalDenial` fortfarande känner igen svaret.
                        if _is_hard_stop:
                            _denial_reason = (
                                f'{name} requires human approval; '
                                'no approval channel connected')
                        else:
                            _denial_reason = _decision.reason
                        return {'name': name,
                                'result': ('Permission denied: '
                                           + _denial_reason),
                                'is_error': True}

                # Körtid mäts för spåret (session-observability). `_t0`
                # sätts före execute() så även ett kastat fel får en tid.
                _t0 = time.time()
                try:
                    result = await tool.execute(**args)
                    # Verktygen RETURNERAR ToolError(...).to_json() i stallet
                    # for att kasta den (core/tools.py, 12 stallen). ToolError
                    # ar ett undantag men blir har ett vanligt returvarde — och
                    # da sattes is_error: False trots att verktyget
                    # misslyckats. Las av resultatet och satt flaggan ratt;
                    # annars ser ett fel ut som framgang.
                    if isinstance(result, ToolError):
                        return {'name': name,
                                'result': result.to_json(),
                                'is_error': True,
                                '_duration_ms': int((time.time() - _t0) * 1000),
                                '_args': args}
                    text = str(result)
                    if _looks_like_tool_error(text):
                        return {'name': name,
                                'result': text,
                                'is_error': True,
                                '_duration_ms': int((time.time() - _t0) * 1000),
                                '_args': args}
                    return {'name': name, 'result': text,
                            'is_error': False,
                            '_duration_ms': int((time.time() - _t0) * 1000),
                            '_args': args}
                except Exception as e:
                    return {'name': name,
                            'result': f'Tool error ({name}): {e}',
                            'is_error': True,
                            '_duration_ms': int((time.time() - _t0) * 1000),
                            '_args': args}

            try:
                results = aloop.run_until_complete(asyncio.gather(
                    *[_run_one(tc) for tc in tool_calls]))
            finally:
                # Drain pending async-generator-tasks (från verktyg som gör
                # LLM/httpx-streaming) innan loopen stängs — annars
                # "Task was destroyed but it is pending!" vid GC.
                try:
                    _ttasks = asyncio.all_tasks(aloop)
                    if _ttasks:
                        aloop.run_until_complete(
                            asyncio.gather(*_ttasks, return_exceptions=True))
                except Exception:
                    pass  # best-effort: tyst fallback — se etiketteringsregeln
                aloop.close()

            # ── Spåret (session-observability) ────────────────────────
            # Den här vägen är Pi:s mest trafikerade: den exekverar Odoo:s
            # verktyg men skrev tidigare INGEN session line — arbetet var
            # helt ospårat. Nu skrivs en `tool_call`-rad per exekverat
            # verktyg (`executor='odoo'`), även vid fel.
            #
            # Best-effort: spåret får aldrig fälla verktygssvaret. Ett fel
            # här loggas och resultaten returneras ändå.
            # #if VERSION <= "19.0"
            if sess.exists():
                try:
                    # SAVEPOINT (2026-11-24): `_upsert_trace` gör search()
                    # → create(). Två parallella requests kan båda se "ingen
                    # rad finns" och den andra kraschar på UNIQUE
                    # (session_id, tool_call_id). Utan savepoint dödade det
                    # HELA transaktionen — och `sess.exists()` på nästa rad
                    # gav HTTP 500. Savepointen rullar tillbaka bara
                    # spårraden; verktygssvaret består.
                    # `request.env`, inte `self.env`: metoden ligger i en
                    # http.Controller (AIOpenAIAPI) som inte har något
                    # `.env`. `self.env` kastade AttributeError och då
                    # skrevs ALDRIG spårraden — felet syntes bara som en
                    # WARNING "could not write the tool trace" (mätt
                    # 2026-12-12: 3 gånger i drift på session 31466).
                    with request.env.cr.savepoint():
                        _trace_tool_calls(sess, tool_calls, results)
                except Exception as _trace_err:
                    _logger.warning(
                        'tools/run: could not write the tool trace '
                        '(session %s): %s', sess.id, _trace_err)
                    # Transaktionen kan ha aborterats av savepointen sjalv
                    # (InFailedSqlTransaction nar den redan var trasig).
                    # Utan aterstallning kraschar `sess.exists()` nedan och
                    # hela svaret blir 500 -- sparet far aldrig falla
                    # verktygssvaret. Matt 2026-12-12: ett anrop gav
                    # "current transaction is aborted" -> HTTP 500.
                    try:
                        request.env.cr.rollback()
                    except Exception:
                        pass
            # #endif

            # `session_uuid` krävs av godkännandekanalen: klienten pollar
            # `/ai/interrupt/poll` och svarar på `/ai/interrupt/respond`
            # med den nyckeln. Utan den i svaret kan Pi inte svara på en
            # `needs_approval`-begäran — kanalen vore verkningslös.
            _approval_uuid = (
                _approval_key(sess) if sess.exists() else '')
            # `_duration_ms`/`_args` är spår-interna och ska inte läcka ut
            # i API-svaret.
            _public = [
                {k: v for k, v in r.items() if not k.startswith('_')}
                for r in results]
            return Response(json.dumps({
                'session_id': sess.id if sess.exists() else 0,
                'session_uuid': _approval_uuid,
                'results': _public,
            }), content_type='application/json')
        except Exception as e:
            _logger.error('tools/run error: %s', e, exc_info=True)
            return Response(json.dumps({'error': {
                'message': str(e), 'type': 'server_error'}}),
                status=500, content_type='application/json')

    # ── Coworker resolution ───────────────────────────────────────────

    def _resolve_coworker(self, model_id):
        """Resolve a coworker from a model identifier.

        Supports (in order):
          - exact name    (e.g. 'Faktura-Assistenten') — det annonserade id:t
          - quest-<ID>    (backward compat)
          - channel_alias (e.g. 'redovisning')
          - name slug     (e.g. 'bokslut-britta')
        """
        coworker = request.env['ai.coworker'].sudo()

        # Robusthet: model_id kan komma som icke-sträng i en JSON-body
        # (t.ex. ett tal) — undvik AttributeError → HTML-500.
        model_id = str(model_id or '')

        # 0. Exact name match — id:t som /ai/v1/models annonserar. name har
        #    inget unikhetsvillkor: lägst id vinner (deterministiskt, samma
        #    regel som list_models).
        if model_id:
            q = coworker.search([
                ('name', '=', model_id),
                ('status', '=', 'active'),
                ('active', '=', True),
            ], order='id asc', limit=1)
            if q:
                return q

        # 1. quest-<ID> format
        if model_id.startswith('quest-'):
            try:
                qid = int(model_id.replace('quest-', ''))
                q = coworker.browse(qid)
                if q.exists() and q.status == 'active' and q.active:
                    return q
            except ValueError:
                pass  # best-effort: tyst fallback — se etiketteringsregeln

        # 2. Exact channel_alias match
        q = coworker.search([
            ('channel_alias', '=', model_id),
            ('status', '=', 'active'),
            ('active', '=', True),
        ], limit=1)
        if q:
            return q

        # 3. Name slug match (sanitized name)
        domain = [('status', '=', 'active'), ('active', '=', True)]
        all_coworkers = coworker.search(domain)
        for c in all_coworkers:
            name_slug = ''.join(
                ch if ch.isalnum() or ch in '-_' else '-'
                for ch in c.name
            ).strip('-').lower()
            if name_slug == model_id.lower():
                return c

        return None

    # ── (stub — proxy borttagen, ersatt av _resolve_coworker ovan) ──

    def _chat_completion_model_proxy(self, body, model_name, messages, stream):
        """Deprecated — använd _resolve_coworker + ordinarie AgentLoop."""
        return Response(json.dumps({
            'error': {
                'message': 'Use a coworker name (not a model name). See /ai/v1/models',
                'type': 'invalid_request_error'
            }
        }), status=400, content_type='application/json')
