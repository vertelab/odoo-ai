# -*- coding: utf-8 -*-
"""
Interrupt Handler — Human-in-the-Loop (HITL-001 to HITL-006).

HITL-001: InterruptHandler ABC
HITL-002: DiscussInterruptHandler — waits for channel message
HITL-004: AutoInterruptHandler — always approve (cron/server-action)
HITL-005: Approval threshold — risk_level per tool
HITL-006: Mid-turn steering — drain_steer()
"""

import asyncio
import hashlib
import json
import logging
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Optional

try:  # Odoo finns alltid i drift; testerna kan köra utan.
    from odoo import fields
except ImportError:  # pragma: no cover
    fields = None

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Risk levels (HITL-005)
# ---------------------------------------------------------------------------

RISK_LEVELS = {
    "safe": 0,        # Read-only lookups, never require approval
    "read_only": 1,   # Reads data, no side effects
    "write": 2,       # Modifies existing data
    "destructive": 3,  # Deletes data
    "execute": 4,     # Runs arbitrary code
}

APPROVAL_THRESHOLD_DEFAULT = 2  # Require approval for write and above


def needs_approval(risk_level: str, threshold: int = APPROVAL_THRESHOLD_DEFAULT) -> bool:
    """Check if a tool at this risk level requires human approval."""
    level = RISK_LEVELS.get(risk_level, 1)
    return level >= threshold


# ---------------------------------------------------------------------------
# Argumentavtryck (hitl-hard-stop-pi-channel D3)
# ---------------------------------------------------------------------------


def args_digest(arguments) -> str:
    """Stabilt avtryck av ett verktygsanrops argument.

    Ett godkännande ska gälla EXAKT det anrop människan såg. Avtrycket binder
    svaret till argumenten utan att argumentens värden behöver lagras —
    begäran får bara bära nycklar (se `ApprovalRequest.arg_keys`).

    Kanonisering: nycklar sorteras, JSON med sorterade nycklar och utan
    ovidkommande blanksteg. Två dicts med samma innehåll men olika
    nyckelordning ger därför samma avtryck; olika värden ger olika.

    Anroparen MÅSTE skicka argumenten EFTER den normalisering som
    `/ai/v1/tools/run` redan gör (JSON-sträng parsas, nästlad `arguments`
    packas upp) — annars kanoniseras olika indata till samma avtryck.

    Args:
        arguments: Verktygets argument (dict), eller None/{} för inga.

    Returns:
        Hex-digest (sha256), tom sträng för tomma argument.
    """
    if not isinstance(arguments, dict) or not arguments:
        return ''
    try:
        canonical = json.dumps(
            arguments, sort_keys=True, separators=(',', ':'),
            ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        # Icke-serialiserbara argument: avtrycket kan inte beräknas. Tom
        # sträng = "inget avtryck", och svarsvalideringen kräver då inget
        # (se `answer_approval`). Fail-closed ligger kvar på annat håll:
        # hårt stopp kräver ändå ett svar via kanalen.
        _logger.warning(
            'args_digest: argumenten kunde inte serialiseras (%s)',
            type(arguments).__name__)
        return ''
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# ApprovalRequest — en fråga som väntar på svar (tools-run-approval-channel)
# ---------------------------------------------------------------------------


@dataclass
class ApprovalRequest:
    """En godkännandebegäran som väntar på en människa.

    Används av `/ai/v1/tools/run` när grinden säger `needs_user`: i stället
    för att neka blint registreras en begäran som klienten kan läsa via
    `/ai/interrupt/poll` och svara på via `/ai/interrupt/respond`.

    `arg_keys` innehåller **nycklar**, aldrig värden. En begäran ska visa
    VILKA fält anropet rör, inte vad de innehåller — annars läcker
    verktygsargument (kunduppgifter, belopp, personnummer) ut i en kanal
    som pollas av klienten.
    """

    request_id: str
    tool_name: str
    arg_keys: list = field(default_factory=list)
    risk_class: str = ''
    reason: str = ''
    created: float = field(default_factory=time.time)
    # Avtryck av argumenten (hitl-hard-stop-pi-channel D3). Tom sträng =
    # inget avtryck (inga argument, eller icke-serialiserbara). Klienten
    # ekar tillbaka det i svaret; servern är auktoriteten på kanoniseringen.
    args_digest: str = ''

    def to_dict(self) -> dict:
        """Formen som `/ai/interrupt/poll` skickar till klienten."""
        return {
            'type': 'needs_approval',
            'request_id': self.request_id,
            'tool_name': self.tool_name,
            'arg_keys': list(self.arg_keys),
            'risk_class': self.risk_class,
            'reason': self.reason,
            'created': self.created,
            'args_digest': self.args_digest,
        }


# ---------------------------------------------------------------------------
# InterruptHandler ABC (HITL-001)
# ---------------------------------------------------------------------------


class InterruptHandler(ABC):
    """Abstract base for human-in-the-loop interrupt handlers.

    Three methods:
    - ask(): BLOCKING — pause loop, wait for human response
    - approve_tool(): BLOCKING — ask if a specific tool call may proceed
    - drain_steer(): NON-BLOCKING — fetch queued mid-turn messages
    """

    @abstractmethod
    async def ask(
        self,
        question: str,
        approval_type: str = "",
        context: str = "",
        timeout: float = 300,
    ) -> dict:
        """Pause the agent loop and wait for human input.

        Returns:
            {"action": "answer", "answer": "..."} — human responded
            {"action": "timeout", "reason": "..."} — no response in time
            {"action": "deny", "reason": "..."} — human denied
        """
        ...

    @abstractmethod
    async def approve_tool(
        self,
        tool_name: str,
        risk_level: str,
        arguments: dict,
    ) -> bool:
        """Ask if a tool call may proceed.

        Returns True if approved, False if denied.
        """
        ...

    @abstractmethod
    async def drain_steer(self) -> list[str]:
        """Non-blocking: fetch any queued mid-turn messages.

        Buzz pattern: messages injected without restarting the loop.
        Returns list of message strings (empty if none).
        """
        ...


# ---------------------------------------------------------------------------
# AutoInterruptHandler (HITL-004)
# ---------------------------------------------------------------------------


class AutoInterruptHandler(InterruptHandler):
    """Handler för obevakad körning som materialiserar RECORD-HITL.

    Används av icke-interaktiva init-typer (cron, mail, watch, webhook).
    Den blockerar aldrig: när ett verktyg kräver godkännande skapas en
    `ai.coworker.hitl`-post och körningen fortsätter (nekas tills vidare)
    i stället för att vänta på en människa.

    OBS: tidigare returnerade `approve_tool()` alltid True när `hitl_request`
    var None — vilket auto-godkände även destruktiva verktyg. Det motsade
    hitl-dispatch-routing: en obevakad körning ska INTE kunna kringgå gaten.

    B4 (ai-agent-core-fault-remediation): reservgrenen är BORTTAGEN. Saknas
    `hitl_request` finns ingen mottagare för ärendet — då nekar vi med
    orsaken "no approval recipient" i stället för att godkänna. Fail-closed:
    en obevakad körning som inte kan lämna ett ärende efter sig får inte
    heller utföra handlingen.

    Konsekvens i drift: cron-körningar som anropar godkännandekrävande
    verktyg nekas nu (tidigare släpptes de igenom). Det är avsiktligt —
    se `docs/failures.md`.
    """

    def __init__(self, hitl_request=None):
        self.hitl_request = hitl_request

    async def ask(self, question: str, approval_type: str = "", context: str = "", timeout: float = 300) -> dict:
        return {"action": "timeout", "reason": "unattended execution"}

    async def approve_tool(self, tool_name: str, risk_level: str, arguments: dict) -> bool:
        if risk_level in ('safe', 'read_only'):
            return True   # läsverktyg kräver inget godkännande
        if self.hitl_request is None:
            # Ingen mottagare för ärendet → ingen kan godkänna → neka.
            _logger.warning(
                'AutoInterruptHandler: denying %s (%s) — no approval recipient (hitl_request is missing on this path)', tool_name, risk_level)
            return False
        # Destruktivt/skrivande: materialisera ärendet och neka tills vidare.
        try:
            self.hitl_request(tool_name, risk_level, arguments)
        except Exception as e:  # noqa: BLE001 — HITL får aldrig krascha loopen
            _logger.warning('AutoInterruptHandler: could not create a HITL request for %s: %s', tool_name, e)
        return False

    async def drain_steer(self) -> list[str]:
        return []


# ---------------------------------------------------------------------------
# DiscussInterruptHandler (HITL-002)
# ---------------------------------------------------------------------------

class DiscussInterruptHandler(InterruptHandler):
    """Human-in-the-loop via Odoo discuss.channel.

    When the agent needs input:
    1. Posts a question as a message in the channel
    2. Waits for the next human message in that channel
    3. Returns the human's response

    Mid-turn steer: drain_steer() reads recent channel messages
    without blocking.
    """

    def __init__(self, channel, bot_user, env):
        self.channel = channel
        self.bot_user = bot_user
        self.env = env
        self._last_seen_message_id = channel.message_ids[-1].id if channel.message_ids else 0
        self._steer_buffer: list[str] = []

    async def ask(
        self,
        question: str,
        approval_type: str = "",
        context: str = "",
        timeout: float = 300,
    ) -> dict:
        """Post question in channel and wait for human response."""
        # Post the question
        self.channel.message_post(
            body=f"🤖 **Agent needs input:**\n\n{question}",
            message_type='comment',
        )

        # Wait for response
        start = time.time()
        while time.time() - start < timeout:
            await asyncio.sleep(2)

            # Check for new human messages
            messages = self.env['mail.message'].search([
                ('id', '>', self._last_seen_message_id),
                ('model', '=', 'discuss.channel'),
                ('res_id', '=', self.channel.id),
            ], order='id asc')

            for msg in messages:
                self._last_seen_message_id = max(self._last_seen_message_id, msg.id)
                # Skip bot's own messages
                if msg.author_id == self.bot_user.partner_id:
                    continue
                # Found human response
                body = msg.body or ""
                # Strip HTML
                if hasattr(body, 'striptags'):
                    body = body.striptags()
                return {"action": "answer", "answer": body.strip()}

        return {"action": "timeout", "reason": f"no response in {timeout}s"}

    async def approve_tool(
        self,
        tool_name: str,
        risk_level: str,
        arguments: dict,
    ) -> bool:
        """Ask for approval for a specific tool call."""
        result = await self.ask(
            question=f"May I run the tool **{tool_name}**?\n"
                     f"Risk level: {risk_level}\n"
                     f"Parameters: {arguments}",
            approval_type="tool_approval",
            timeout=120,
        )
        if result["action"] == "answer":
            answer = result["answer"].lower().strip()
            return answer in ("ja", "yes", "ok", "run", "approve", "approve")
        return False  # timeout = deny

    async def drain_steer(self) -> list[str]:
        """Non-blocking: fetch recent channel messages as steer input."""
        messages = self.env['mail.message'].search([
            ('id', '>', self._last_seen_message_id),
            ('model', '=', 'discuss.channel'),
            ('res_id', '=', self.channel.id),
        ], order='id asc', limit=10)

        steer = []
        for msg in messages:
            self._last_seen_message_id = max(self._last_seen_message_id, msg.id)
            if msg.author_id == self.bot_user.partner_id:
                continue
            body = msg.body or ""
            if hasattr(body, 'striptags'):
                body = body.striptags()
            if body.strip():
                steer.append(body.strip())

        return steer


# ---------------------------------------------------------------------------
# WebUIInterruptHandler (HITL-003) — placeholder
# ---------------------------------------------------------------------------

class WebUIInterruptHandler(InterruptHandler):
    """Human-in-the-loop via web UI (SSE + HTTP POST).

    Flow:
    1. Agent needs input → emit SSE event "needs_input"
    2. Frontend shows dialog → user types response
    3. Frontend POSTs to /ai/session/{uuid}/respond
    4. Handler resolves with the response
    """

    def __init__(self, session_uuid: str, env=None):
        self.session_uuid = session_uuid
        self.env = env
        self._pending: dict = {}
        self._response: dict | None = None
        self._steer_buffer: list[str] = []

        # Väntande godkännanden (tools-run-approval-channel 2.1). Nyckeln är
        # `request_id`, värdet är en `ApprovalRequest`. `/ai/v1/tools/run`
        # registrerar en begäran här när grinden säger `needs_user`, och
        # `/ai/interrupt/poll` levererar den till klienten.
        #
        # Skilt från `_pending`: `get_pending()` TÖMMER `_pending` (den är
        # en engångshändelse för SSE), medan en godkännandebegäran måste
        # kunna läsas om — klienten kan poll:a flera gånger innan
        # användaren har svarat.
        self.pending_approvals: dict = {}
        # Svar per request_id: {'approved': bool, 'reason': str}
        self._approval_responses: dict = {}

    def emit_sse(self, event_type: str, data: dict) -> None:
        """Store pending interrupt for SSE polling."""
        key = f"ai_interrupt_{self.session_uuid}"
        self._pending = {
            "type": event_type,
            "data": data,
            "timestamp": time.time(),
            "session_uuid": self.session_uuid,
        }

    def get_pending(self) -> dict | None:
        """Get and clear pending interrupt (for SSE poll)."""
        pending = self._pending
        self._pending = {}
        return pending if pending.get("type") else None

    # ── Väntande godkännanden (tools-run-approval-channel) ──

    # ── DB-backade godkännanden (HITL-B, 2026-12-07) ──────────────
    #
    # VARFÖR: `_webui_handlers` är en in-process-dict. Odoo kör 8
    # workers, så `/ai/v1/tools/run` (worker A) registrerade begäran i
    # A:s dict medan `/ai/interrupt/poll` (worker B) letade i B:s dict
    # — hittade inget, svarade `done`, och anropet timade ut efter 60 s.
    # Uppmätt 2026-12-07: 6 godkännanden "ok" i worker A, men anropet
    # nekades ändå ("approval timed out") eftersom det väntade i B.
    #
    # Nu lagras begäran i `ai.coworker.hitl` (riktig tabell). Den är
    # worker-oberoende och syns dessutom i Odoo-UI:t, vilket ger ett
    # spår av vem som godkände vad.
    #
    # Fallback: saknas `env` (tester, rena Python-kontexter) används
    # den gamla dicten. Beteendet är då som förut — sämre, men inte
    # trasigare.

    def _hitl_model(self):
        """ai.coworker.hitl-recordset, eller None om env saknas."""
        if self.env is None:
            return None
        try:
            return self.env['ai.coworker.hitl'].sudo()
        except Exception:  # noqa: BLE001 — fallback är rätt här
            return None

    def _session_record(self):
        """ai.coworker.session som handlern hör till (krävs av tabellen)."""
        if self.env is None:
            return None
        key = str(self.session_uuid or '')
        if not key.startswith('tools-run-'):
            return None
        try:
            sid = int(key.split('tools-run-', 1)[1])
        except (TypeError, ValueError):
            return None
        try:
            sess = self.env['ai.coworker.session'].sudo().browse(sid)
            return sess if sess.exists() else None
        except Exception:  # noqa: BLE001
            return None

    @contextmanager
    def _approval_env(self):
        """Egen, committad transaktion för godkännandeposten.

        VARFÖR (2026-12-14): `/ai/v1/tools/run` håller sin transaktion
        öppen medan den väntar på svar (upp till 60 s). En rad som skapas
        där är ocommittad → osynlig för `/ai/interrupt/poll` i en annan
        worker. Och den väntande transaktionen är REPEATABLE READ: även om
        en annan worker skrev beslutet skulle den aldrig se det.

        Posten skrivs och läses därför i en egen transaktion som committas
        direkt. I testläge (TestCursor på testtransaktionen) finns inga
        andra workers — då används handlerns egen env.
        """
        env = self.env
        registry = getattr(env, 'registry', None) if env is not None else None
        if registry is None or registry.in_test_mode():
            yield env
            return
        from odoo.api import Environment, SUPERUSER_ID
        cr = registry.cursor()
        try:
            yield Environment(cr, SUPERUSER_ID, {})
            cr.commit()
        except Exception:
            cr.rollback()
            raise
        finally:
            cr.close()

    def _db_approval(self, request_id):
        """Godkännandeposten ur DB (egen transaktion, färsk snapshot)."""
        sess = self._session_record()
        if sess is None:
            return None
        try:
            with self._approval_env() as env:
                rec = env['ai.coworker.hitl'].sudo().search([
                    ('session_id', '=', sess.id),
                    ('action_type', '=', 'tool_approval'),
                    ('context_hash', '=', request_id),
                ], limit=1)
                if not rec:
                    return None
                return {
                    'state': rec.state,
                    'decision': rec.decision or '',
                    'context': rec.context or '{}',
                }
        except Exception:  # noqa: BLE001
            return None

    def register_approval(self, request):
        """Registrera en väntande godkännandebegäran (DB först)."""
        sess = self._session_record()
        if sess is not None:
            # coworker_id och user_id är required på ai.coworker.hitl.
            # Sessionen bär båda (ai_session.py:92 och :2183), så de behöver
            # inte gissas — men saknas de är det ett fel i anroparen, inte
            # något att fylla ut med en godtycklig post.
            coworker = sess.coworker_id
            approver = sess.user_id
            if not coworker or not approver:
                _logger.warning(
                    'HITL-B: session %s saknar coworker/user — kan inte '
                    'skapa en DB-post för %s', sess.id, request.tool_name)
                self.pending_approvals[request.request_id] = request
                return request
            try:
                vals = {
                    'coworker_id': coworker.id,
                    'user_id': approver.id,
                    'session_id': sess.id,
                    'action_type': 'tool_approval',
                    'object_type': request.tool_name,
                    'context_hash': request.request_id,
                    'request_summary': '%s (%s) — %s' % (
                        request.tool_name,
                        request.risk_class or 'high',
                        request.reason or 'requires approval'),
                    'context': json.dumps({
                        'request_id': request.request_id,
                        'tool_name': request.tool_name,
                        'arg_keys': list(request.arg_keys or []),
                        'risk_class': request.risk_class,
                        'reason': request.reason,
                        'args_digest': request.args_digest,
                        'created': request.created,
                    }, sort_keys=True),
                    'risk_level': ('destructive'
                                   if request.risk_class == 'destructive'
                                   else 'high'),
                    'state': 'asked',
                }
                with self._approval_env() as env:
                    env['ai.coworker.hitl'].sudo().create(vals)
            except Exception as e:  # noqa: BLE001
                _logger.warning(
                    'HITL-B: kunde inte spara begäran %s i DB (%s) — '
                    'faller tillbaka på in-process-dict',
                    request.request_id, e)
        # Alltid i dict också: samma worker ska hitta den utan DB-läsning.
        self.pending_approvals[request.request_id] = request
        return request

    def _db_pending(self):
        """Väntande begäranden ur DB som ApprovalRequest-objekt."""
        model = self._hitl_model()
        sess = self._session_record()
        if model is None or sess is None:
            return []
        try:
            recs = model.search([
                ('session_id', '=', sess.id),
                ('action_type', '=', 'tool_approval'),
                ('state', '=', 'asked'),
            ], order='create_date')
        except Exception:  # noqa: BLE001
            return []
        out = []
        for r in recs:
            try:
                ctx = json.loads(r.context or '{}')
            except (TypeError, ValueError):
                ctx = {}
            out.append(ApprovalRequest(
                request_id=ctx.get('request_id') or r.context_hash or '',
                tool_name=ctx.get('tool_name') or r.object_type or '',
                arg_keys=list(ctx.get('arg_keys') or []),
                risk_class=ctx.get('risk_class') or r.risk_level or '',
                reason=ctx.get('reason') or '',
                created=float(ctx.get('created') or 0),
                args_digest=ctx.get('args_digest') or '',
            ))
        return out

    def get_approvals(self) -> list:
        """Alla väntande begäranden, i skapelseordning (DB + dict)."""
        seen, merged = set(), []
        for r in self._db_pending():
            if r.request_id and r.request_id not in seen:
                seen.add(r.request_id)
                merged.append(r)
        for r in self.pending_approvals.values():
            if r.request_id not in seen:
                seen.add(r.request_id)
                merged.append(r)
        return sorted(merged, key=lambda r: r.created)

    def answer_approval(self, request_id, approved, reason='', args_digest=None):
        """Registrera ett svar på en begäran.

        Ett godkännande gäller exakt det anrop människan såg
        (hitl-hard-stop-pi-channel D3). Klienten ekar tillbaka begärans
        `args_digest`; stämmer det inte avvisas svaret (fail-closed) och
        begäran ligger kvar — en senare, korrekt svar kan fortfarande tas
        emot, och tidsgränsen gäller som vanligt.

        `args_digest=None` betyder "klienten skickade inget avtryck". Det
        accepteras bara när begäran själv saknar avtryck (inga argument).
        En begäran MED avtryck kräver att svaret bär samma avtryck.

        Returns:
            bool: True om begäran fanns och svaret togs emot.
        """
        pending = self.pending_approvals.get(request_id)
        expected = ''
        if pending is None:
            # Svaret kan komma till en ANNAN worker än den som väntar —
            # posten bor i DB, så avtrycket läses därifrån i stället.
            row = self._db_approval(request_id)
            if row is None:
                return False
            if row['state'] != 'asked':
                # Redan besvarad (t.ex. dubbelklick) — inget att göra.
                return False
            try:
                expected = json.loads(row['context'] or '{}').get(
                    'args_digest') or ''
            except (TypeError, ValueError):
                expected = ''
        else:
            expected = getattr(pending, 'args_digest', '') or ''
        if expected and args_digest != expected:
            _logger.warning(
                'approval digest mismatch for %s (request %s): '
                'expected %s, got %s',
                getattr(pending, 'tool_name', '?'), request_id,
                (expected or '')[:12], (args_digest or '')[:12])
            return False
        self._approval_responses[request_id] = {
            'approved': bool(approved),
            'reason': reason or '',
        }
        self.pending_approvals.pop(request_id, None)
        # DB-posten stängs i en EGEN committad transaktion så att den
        # väntande workern (annan process) ser beslutet.
        sess = self._session_record()
        if sess is not None:
            try:
                with self._approval_env() as env:
                    rec = env['ai.coworker.hitl'].sudo().search([
                        ('session_id', '=', sess.id),
                        ('action_type', '=', 'tool_approval'),
                        ('context_hash', '=', request_id),
                        ('state', '=', 'asked'),
                    ], limit=1)
                    if rec:
                        rec.write({
                            'state': 'approved' if approved else 'rejected',
                            'decided_at': fields.Datetime.now(),
                            'decided_by': self.env.uid,
                            'decision': reason or '',
                        })
            except Exception as e:  # noqa: BLE001
                _logger.warning(
                    'HITL-B: kunde inte stänga DB-posten %s (%s)',
                    request_id, e)
        return True

    def take_approval_response(self, request_id):
        """Hämta och ta bort ett svar. None = inget svar ännu."""
        return self._approval_responses.pop(request_id, None)

    def take_db_decision(self, request_id):
        """Har någon annan worker svarat? Läs beslutet ur DB.

        Den väntande workern kan inte se beslutet i sitt eget minne (svaret
        kom till en annan process) och inte i sin egen transaktion
        (REPEATABLE READ). Därför läses raden i en egen transaktion.
        """
        row = self._db_approval(request_id)
        if not row or row['state'] not in ('approved', 'rejected'):
            return None
        return {
            'approved': row['state'] == 'approved',
            'reason': row['decision'] or '',
        }

    def expire_approval(self, request_id):
        """Tidsgränsen gick: stäng posten så den inte ligger kvar i kön."""
        self.pending_approvals.pop(request_id, None)
        sess = self._session_record()
        if sess is None:
            return
        try:
            with self._approval_env() as env:
                rec = env['ai.coworker.hitl'].sudo().search([
                    ('session_id', '=', sess.id),
                    ('action_type', '=', 'tool_approval'),
                    ('context_hash', '=', request_id),
                    ('state', '=', 'asked'),
                ], limit=1)
                if rec:
                    rec.write({
                        'state': 'expired',
                        'decision': 'timeout',
                        'decided_at': fields.Datetime.now(),
                    })
        except Exception as e:  # noqa: BLE001
            _logger.warning(
                'HITL-B: kunde inte stänga tidsutgången %s (%s)',
                request_id, e)

    def set_response(self, response: str) -> None:
        """Receive human response from POST endpoint."""
        self._response = {"action": "answer", "answer": response}

    async def ask(self, question: str, approval_type: str = "", context: str = "", timeout: float = 300) -> dict:
        """Emit SSE event and wait for POST response."""
        self.emit_sse("needs_input", {
            "question": question,
            "approval_type": approval_type,
            "context": context,
        })

        self._response = None
        start = time.time()
        while time.time() - start < timeout:
            await asyncio.sleep(1)
            if self._response:
                result = self._response
                self._response = None
                return result

        return {"action": "timeout", "reason": f"no response in {timeout}s"}

    async def approve_tool(self, tool_name: str, risk_level: str, arguments: dict) -> bool:
        self.emit_sse("needs_approval", {
            "tool_name": tool_name,
            "risk_level": risk_level,
            "arguments": arguments,
        })

        result = await self.ask(
            question=f"Approve tool: {tool_name}?",
            approval_type="tool_approval",
            timeout=120,
        )
        if result["action"] == "answer":
            return result["answer"].lower().strip() in ("ja", "yes", "ok", "approve")
        return False

    async def drain_steer(self) -> list[str]:
        """Return queued steer messages and clear buffer."""
        steers = list(self._steer_buffer)
        self._steer_buffer.clear()
        return steers

    def queue_steer(self, message: str) -> None:
        """Queue a mid-turn steer message."""
        self._steer_buffer.append(message)


# ---------------------------------------------------------------------------
# OpenAIInterruptHandler (HITL-008) — pausa via OpenAI tool_calls
# ---------------------------------------------------------------------------

class AgentLoopPaused(Exception):
    """Signal: loopen pausad för HITL — returnera tool_calls till klienten.

    Kastas av OpenAIInterruptHandler.ask()/approve_tool().
    Färdas naturligt upp genom AgentLoop.run() (interrupt-anropen ligger
    utanför try/except) → fångas av openai-controllern som returnerar
    tool_calls i OpenAI-svar.
    """

    def __init__(self, tool_calls: list[dict], state: dict):
        self.tool_calls = tool_calls      # OpenAI-format tool_calls
        self.state = state                # {kind, question, tool, ...}
        super().__init__(
            f"AgentLoop paused for HITL: {state.get('kind', 'unknown')}")


class OpenAIInterruptHandler(InterruptHandler):
    """HITL via OpenAI tool_calls — pausar loopen, låter klienten svara.

    Används av openai_api-init-typen (/ai/openai/<id>/v1/chat/completions)
    där klienten (Pi-agent, Cline, Continue.dev) är orkestratör.
    ask()/approve_tool() kastar AgentLoopPaused med tool_calls som
    klienten exekverar via ctx.ui (confirm/input) och svarar på med
    role:"tool"-meddelanden i nästa request.
    """

    def __init__(self):
        self.paused = False

    async def ask(
        self,
        question: str,
        approval_type: str = "",
        context: str = "",
        timeout: float = 300,
    ) -> dict:
        """Pausa — returnera en tool_call som klienten visar och svarar på."""
        self.paused = True
        raise AgentLoopPaused(
            tool_calls=[{
                "id": f"call_hitl_{int(time.time())}",
                "type": "function",
                "function": {
                    "name": "request_hitl_input",
                    "arguments": json.dumps({
                        "question": question,
                        "approval_type": approval_type,
                        "context": context,
                    }),
                },
            }],
            state={
                "kind": "ask",
                "question": question,
                "approval_type": approval_type,
            },
        )

    async def approve_tool(
        self,
        tool_name: str,
        risk_level: str,
        arguments: dict,
    ) -> bool:
        """Pausa — fråga om verktyget får köras."""
        self.paused = True
        raise AgentLoopPaused(
            tool_calls=[{
                "id": f"call_approve_{int(time.time())}",
                "type": "function",
                "function": {
                    "name": "request_hitl_approval",
                    "arguments": json.dumps({
                        "tool": tool_name,
                        "risk_level": risk_level,
                        "arguments": arguments,
                        "question": f"Approve tool {tool_name}?",
                    }),
                },
            }],
            state={
                "kind": "approve_tool",
                "tool": tool_name,
                "arguments": arguments,
            },
        )

    async def drain_steer(self) -> list[str]:
        """Inga köade styrmeddelanden via OpenAI-kanalen."""
        return []


# ---------------------------------------------------------------------------
# Val av HITL-mekanism per init-typ (external-agent-runtime D7/D8)
# ---------------------------------------------------------------------------

# Init-typer där en människa står vid rodret och kan svara inom rimlig tid.
# Övriga är obevakade: de får inte blockera på en människa.
INTERACTIVE_INIT_TYPES = (
    'server_action', 'powerbox', 'web_ui', 'chat', 'channel',
    'openai_api', 'manual',
)

# Init-typer som körs utan någon som kan svara just nu. De får record-HITL:
# ett ärende i godkännandekön, ingen blockering (init-type-execution-parity
# 2.2 — watch och heartbeat saknades i tabellen och föll därför i den
# underförstådda else-grenen, vilket gjorde dem till en oavsiktlig
# tredje kategori: INTERACTIVE-läge med handler=None → fail-open).
NON_INTERACTIVE_INIT_TYPES = (
    'cron', 'mail', 'watch', 'webhook', 'heartbeat',
)


def select_interrupt_handler(init_type, hitl_request=None, web_ui_session=None,
                             discuss_channel=None, discuss_bot_user=None,
                             env=None):
    """Välj HITL-mekanism UTIFRÅN INIT-TYPEN — aldrig utifrån agenten.

    Detta är den ENDA beslutsplatsen (hitl-dispatch-routing). Valet beror
    inte på något "användare närvarande"-tillstånd, utan på vilken kanal
    körningen kom in genom:

    - interaktiv (server_action, powerbox, web_ui, chat, channel,
      openai_api, manual) → PAUSAD HITL via OpenAI `tool_calls`
      (`OpenAIInterruptHandler` → `AgentLoopPaused`); körningen återupptas
      i samma session när svaret kommer.
    - icke-interaktiv (cron, mail, watch, webhook, heartbeat) →
      RECORD-HITL (`AutoInterruptHandler` med `hitl_request`), som skapar
      en `ai.coworker.hitl`-post och INTE blockerar körningen.

    Varje init-typ i `INIT_TYPES` måste hamna i någon av de två listorna —
    en typ som hamnar i ingen av dem får en hanterare som nekar allt, vilket
    ser ut som en trasig kanal i stället för ett säkerhetsbeslut.
    `tests/test_execution_parity.py` bevakar att så inte sker.

    Args:
        init_type: str — coworkerns init-typ.
        hitl_request: callable(tool_name, risk_level, arguments) som
            skapar record-HITL-posten. Krävs för den icke-interaktiva vägen.
        web_ui_session: session-uuid för WebUI-vägen (valfritt).
        discuss_channel: discuss.channel för Discuss-vägen (valfritt).
        discuss_bot_user: bot-användaren för Discuss-vägen (valfritt).
        env: Odoo-env för de rikare handlerarna (valfritt).

    Returns:
        En `InterruptHandler`.
    """
    if init_type in INTERACTIVE_INIT_TYPES:
        # web_ui och chat har egna, rikare handlers när deras kontext finns;
        # annars OpenAI-vägen (klienten är orkestratör).
        if init_type == 'web_ui' and web_ui_session:
            return WebUIInterruptHandler(web_ui_session, env=env)
        if init_type in ('chat', 'channel') and discuss_channel \
                and discuss_bot_user:
            return DiscussInterruptHandler(
                discuss_channel, discuss_bot_user, env)
        return OpenAIInterruptHandler()
    # Icke-interaktiv: record-HITL, blockerar aldrig.
    #
    # En okänd init-typ hamnar också här. Det är avsiktligt fail-closed:
    # `AutoInterruptHandler` utan `hitl_request` NEKAR (B4), så en ny
    # init-typ som glöms bort stoppas i stället för att köra ogrindat.
    return AutoInterruptHandler(hitl_request=hitl_request)
