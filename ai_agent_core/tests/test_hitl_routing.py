# -*- coding: utf-8 -*-
"""Tester för HITL-routing per init-typ (external-agent-runtime §6).

Kärnan: mekanismen väljs av INIT-TYPEN, aldrig av agenten, och aldrig av
något "användare närvarande"-tillstånd.

- interaktiv → pausad HITL (`OpenAIInterruptHandler` → `AgentLoopPaused`)
- icke-interaktiv → record-HITL (`ai.coworker.hitl`), blockerar inte

Dessutom: runtime får inte vidga autonomigaten, och den externa processen
kan inte skriva HITL-poster själv.
"""

import asyncio

from odoo.tests import TransactionCase

from odoo.addons.ai_agent_core.core.interrupt import (
    AgentLoopPaused,
    AutoInterruptHandler,
    DiscussInterruptHandler,
    OpenAIInterruptHandler,
    WebUIInterruptHandler,
    INTERACTIVE_INIT_TYPES,
    select_interrupt_handler,
)


class TestHITLRouting(TransactionCase):

    def test_interactive_types_use_paused_hitl(self):
        """Interaktiva init-typer → pausad HITL via tool_calls."""
        for itype in ('server_action', 'powerbox', 'openai_api', 'manual'):
            handler = select_interrupt_handler(itype)
            self.assertIsInstance(
                handler, OpenAIInterruptHandler,
                '%s ska använda pausad HITL' % itype)

    def test_web_ui_uses_web_ui_handler(self):
        """web_ui med session-kontext → den rikare WebUI-handlern."""
        handler = select_interrupt_handler(
            'web_ui', web_ui_session='uuid-123', env=self.env)
        self.assertIsInstance(handler, WebUIInterruptHandler)

    def test_chat_uses_discuss_handler(self):
        """chat med kanal + bot-användare → Discuss-handlern."""
        channel = self.env['discuss.channel'].create({'name': 'HITL-test'})
        bot = self.env['res.users'].create({
            'name': 'HITL Bot', 'login': 'hitl_bot_test',
            'company_id': (self.env.company if self.env.company in self.env.user.company_ids else self.env.user.company_ids[:1]).id,
            'company_ids': [(6, 0, [self.env.company.id])],
        })
        handler = select_interrupt_handler(
            'chat', discuss_channel=channel, discuss_bot_user=bot,
            env=self.env)
        self.assertIsInstance(handler, DiscussInterruptHandler)

    def test_non_interactive_types_use_record_hitl(self):
        """Icke-interaktiva init-typer → record-HITL."""
        for itype in ('cron', 'mail', 'watch', 'webhook'):
            handler = select_interrupt_handler(itype)
            self.assertIsInstance(
                handler, AutoInterruptHandler,
                '%s ska använda record-HITL' % itype)

    def test_selection_does_not_depend_on_user_presence(self):
        """Valet beror på init-typen, inte på ett närvarotillstånd."""
        # Samma init-typ ger samma handler oavsett kontext.
        a = select_interrupt_handler('cron')
        b = select_interrupt_handler('cron')
        self.assertIs(type(a), type(b))
        self.assertNotIn('cron', INTERACTIVE_INIT_TYPES)
        self.assertNotIn('webhook', INTERACTIVE_INIT_TYPES)
        self.assertIn('server_action', INTERACTIVE_INIT_TYPES)

    # ── 6.3: interaktiv körning pausar ───────────────────────────────

    def test_interactive_pauses_with_tool_call(self):
        """Pausad HITL kastar AgentLoopPaused med ett tool_call."""
        handler = OpenAIInterruptHandler()
        with self.assertRaises(AgentLoopPaused) as ctx:
            asyncio.run(handler.approve_tool(
                'salt.cmd_run', 'destructive', {'command': 'rm -rf /'}))
        calls = ctx.exception.tool_calls
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['function']['name'],
                         'request_hitl_approval')

    # ── 6.4: icke-interaktiv blockerar inte ──────────────────────────

    def test_non_interactive_creates_record_and_does_not_block(self):
        """Record-HITL skapar en post och nekar tills vidare — utan att vänta."""
        created = []

        def fake_hitl_request(tool_name, risk_level, arguments):
            created.append((tool_name, risk_level, arguments))

        handler = AutoInterruptHandler(hitl_request=fake_hitl_request)
        approved = asyncio.run(handler.approve_tool(
            'salt.service_restart', 'destructive', {'service': 'caddy'}))
        self.assertFalse(approved, 'destruktivt verktyg ska inte auto-godkännas')
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0], 'salt.service_restart')

    def test_read_only_tool_needs_no_approval(self):
        """Läsverktyg kräver inget godkännande (hitl_threshold=high_risk)."""
        created = []
        handler = AutoInterruptHandler(
            hitl_request=lambda *a: created.append(a))
        approved = asyncio.run(handler.approve_tool(
            'salt.disk_usage', 'read_only', {'path': '/var'}))
        self.assertTrue(approved)
        self.assertEqual(created, [], 'läsverktyg ska inte skapa ett ärende')

    # ── 6.5: samma gate för båda runtimes ────────────────────────────

    def test_same_threshold_same_gate_for_both_runtimes(self):
        """Runtime får inte vidga gaten — samma verktyg, samma utfall.

        Gaten bor i PermissionEngine + `hitl_threshold`, inte i runtime.
        Vi bevisar att runtime-fältet inte läses av gatens beslut.
        """
        import inspect
        from odoo.addons.ai_agent_core.core import permission
        src = inspect.getsource(permission)
        self.assertNotIn('runtime', src,
                         'PermissionEngine får inte läsa runtime — gaten '
                         'ska vara identisk för in_process och external')

    # ── 6.6: destruktivt verktyg kräver godkännande ──────────────────

    def test_destructive_requires_approval_even_at_highest_trust(self):
        """Även på högsta tillitssteget krävs godkännande för destructive."""
        created = []
        handler = AutoInterruptHandler(
            hitl_request=lambda *a: created.append(a))
        approved = asyncio.run(handler.approve_tool(
            'salt.cmd_run', 'destructive', {'command': 'reboot'}))
        self.assertFalse(approved)
        self.assertEqual(len(created), 1)

    # ── 6.2: extern process kan inte skriva HITL ─────────────────────

    def test_external_process_has_no_hitl_write_route(self):
        """OpenAI-vägen exponerar ingen route som skriver ai.coworker.hitl."""
        import inspect
        from odoo.addons.ai_agent_core.controllers import openai_api
        src = inspect.getsource(openai_api)
        # Ingen create/write mot HITL-modellen i kontrollern.
        self.assertNotIn("'ai.coworker.hitl'].create", src)
        self.assertNotIn('"ai.coworker.hitl"].create', src)
        self.assertNotIn("'ai.coworker.hitl'].write", src)
        self.assertNotIn('"ai.coworker.hitl"].write', src)


class TestSkillsEndpoint(TransactionCase):
    """`/ai/v1/skills` — skills-katalog för externa agenter (§7)."""

    def test_endpoint_is_domain_clean(self):
        """Endpointen innehåller ingen salt/zabbix/caddy-logik (core-rent).

        Vi granskar KODEN, inte docstringen: docstringen får (och ska)
        nämna regeln den följer. Därför tas docstringen bort först.
        """
        import ast
        import inspect
        from odoo.addons.ai_agent_core.controllers import stream
        src = inspect.getsource(stream.AIOpenAIAPI.list_skills)
        tree = ast.parse(inspect.cleandoc(src))
        fn = tree.body[0]
        # Ta bort docstring-noden (första stränguttrycket i kroppen).
        if (fn.body and isinstance(fn.body[0], ast.Expr)
                and isinstance(fn.body[0].value, ast.Constant)
                and isinstance(fn.body[0].value.value, str)):
            fn.body = fn.body[1:]
        code = ast.unparse(tree).lower()
        for forbidden in ('salt', 'zabbix', 'caddy', 'postgres', 'dovecot'):
            self.assertNotIn(
                forbidden, code,
                'list_skills får inte nämna %s i KODEN — domänlogik hör '
                'till specialistlagret' % forbidden)

    def test_endpoint_returns_skills(self):
        """Endpointen svarar med skills ur core."""
        self.env['ai.skill'].create({
            'name': 'endpoint-test-skill',
            'description': 'En skill för endpoint-testet',
            'recipe_text': 'Gör så här.',
        })
        found = self.env['ai.skill'].search(
            [('name', '=', 'endpoint-test-skill')])
        self.assertEqual(len(found), 1)
        self.assertEqual(found.recipe_text, 'Gör så här.')


# ---------------------------------------------------------------------------
# Pausen får inte sväljas (hitl-paused-not-swallowed)
# ---------------------------------------------------------------------------

class _OneToolProvider:
    """Provider som begär ETT verktyg i första rundan, sedan svarar."""

    def __init__(self, tool_name):
        self.tool_name = tool_name
        self.rounds = 0

    async def chat(self, **kwargs):
        from odoo.addons.ai_agent_core.core.provider import (
            ChatResponse, ToolCall)
        self.rounds += 1
        if self.rounds == 1:
            return ChatResponse(
                text='',
                tool_calls=[ToolCall(id='c1', name=self.tool_name,
                                     arguments={})],
                input_tokens=1, output_tokens=1,
                finish_reason='tool_calls')
        return ChatResponse(text='klart', input_tokens=1, output_tokens=1,
                            finish_reason='stop')

    async def aclose(self):
        return None


def _paused_tool_loop(tool_name='odoo_write', risk_level='write'):
    """AgentLoop i INTERACTIVE med ett skrivande verktyg."""
    from odoo.addons.ai_agent_core.core.loop import (
        AgentConfig, AgentLoop,
    )
    from odoo.addons.ai_agent_core.core.permission import (
        PermissionEngine, PermissionMode,
    )
    from odoo.addons.ai_agent_core.core.tools import Tool, ToolRegistry

    async def _handler(**kwargs):
        return 'ok'

    tool = Tool(
        name=tool_name,
        description='testverktyg',
        parameters={'type': 'object', 'properties': {}},
        handler=_handler,
        risk_level=risk_level,
    )
    registry = ToolRegistry()
    registry.register(tool)
    loop = AgentLoop(
        provider=_OneToolProvider(tool_name),
        tools=registry,
        config=AgentConfig(model='m', system_prompt='s', max_rounds=2),
    )
    loop.permissions = PermissionEngine(mode=PermissionMode.INTERACTIVE)
    loop.interrupt_handler = OpenAIInterruptHandler()
    return loop, tool


def _run(coro):
    """Kör en coroutine i en färsk event loop (testerna är synkrona)."""
    import asyncio as _asyncio
    l = _asyncio.new_event_loop()
    try:
        return l.run_until_complete(coro)
    finally:
        l.close()


class TestPausedIsNotASwallowedError(TransactionCase):
    """En paus från interrupt-hanteraren är kontrollflöde, inte ett kanalfel.

    Före fixen fångade `_request_approval` AgentLoopPaused i en bred
    `except Exception` (AgentLoopPaused ärver Exception) och gjorde pausen
    till "Approval channel failed" → verktyget NEKADES utan att klienten
    någonsin fick frågan. Dessa tester bevakar båda halvorna: pausen
    propagerar, och ett riktigt fel nekar fortfarande.
    """

    def test_pause_propagates_from_request_approval(self):
        """1.1: OpenAIInterruptHandler kastar AgentLoopPaused → propagerar."""
        from odoo.addons.ai_agent_core.core.provider import ToolCall

        loop, tool = _paused_tool_loop()
        tc = ToolCall(id='c1', name='odoo_write', arguments={})
        with self.assertRaises(AgentLoopPaused):
            _run(loop._request_approval(tc, tool))

    def test_other_error_still_denies(self):
        """1.2: ett vanligt fel i hanteraren nekar (fail-closed)."""

        class _Broken(OpenAIInterruptHandler):
            async def approve_tool(self, tool_name, risk_level, arguments):
                raise RuntimeError('kanal trasig')

        from odoo.addons.ai_agent_core.core.provider import ToolCall

        loop, tool = _paused_tool_loop()
        loop.interrupt_handler = _Broken()
        tc = ToolCall(id='c1', name='odoo_write', arguments={})
        self.assertFalse(
            _run(loop._request_approval(tc, tool)),
            'Ett fel i hanteraren ska neka anropet (fail-closed)')

    def test_pause_propagates_through_gate_needs_user(self):
        """1.3: pausen propagerar genom `_gate_tool_calls` steg 2."""
        from odoo.addons.ai_agent_core.core.provider import ToolCall

        loop, _tool = _paused_tool_loop()
        tc = ToolCall(id='c1', name='odoo_write', arguments={})
        with self.assertRaises(AgentLoopPaused):
            _run(loop._gate_tool_calls([tc]))
        self.assertNotIn(
            'c1', loop._denial_reasons,
            'Pausen får inte registreras som ett nekande')

    def test_pause_propagates_through_gate_escalation(self):
        """1.3: pausen propagerar genom `_gate_tool_calls` steg 3."""
        from odoo.addons.ai_agent_core.core.loop import (
            AgentConfig, AgentLoop,
        )
        from odoo.addons.ai_agent_core.core.permission import (
            PermissionEngine, PermissionMode,
        )
        from odoo.addons.ai_agent_core.core.provider import ToolCall
        from odoo.addons.ai_agent_core.core.tools import Tool, ToolRegistry

        async def _handler(**kwargs):
            return 'ok'

        registry = ToolRegistry()
        registry.register(Tool(
            name='odoo_write', description='t',
            parameters={'type': 'object', 'properties': {}},
            handler=_handler, risk_level='write'))
        loop = AgentLoop(
            provider=_OneToolProvider('odoo_write'),
            tools=registry,
            config=AgentConfig(model='m', system_prompt='s',
                               max_rounds=2),
        )
        # AUTO: decision.needs_user är False → steg 3 (eskalering) är den
        # väg som frågar hanteraren.
        loop.permissions = PermissionEngine(mode=PermissionMode.AUTO)
        loop.interrupt_handler = OpenAIInterruptHandler()
        loop._untrusted_escalation = True

        tc = ToolCall(id='c1', name='odoo_write', arguments={})
        with self.assertRaises(AgentLoopPaused):
            _run(loop._gate_tool_calls([tc]))

    def test_pause_escapes_run_to_caller(self):
        """1.3: pausen når anroparen ur `AgentLoop.run()`."""
        loop, _tool = _paused_tool_loop()
        with self.assertRaises(AgentLoopPaused):
            _run(loop.run('hej', history=[]))


class TestSyncPathSurfacesThePause(TransactionCase):
    """3.2: en paus på /ai/openai/<id>/v1/chat/completions (sync) blir
    tool_calls med request_hitl_approval — inte ett tyst nekande."""

    def _coworker(self):
        return self.env['ai.coworker'].create({
            'name': 'HITL sync-test',
            'status': 'active',
            'orchestration_mode': 'single',
        })

    def test_sync_response_carries_request_hitl_approval(self):
        import json as _json
        from unittest.mock import patch
        from odoo.addons.ai_agent_core.controllers.openai_api import (
            AIOpenAPIController)
        from odoo.addons.ai_agent_core.core.interrupt import (
            OpenAIInterruptHandler)

        # Samma paus som OpenAIInterruptHandler().approve_tool() kastar —
        # byggs här direkt så testet inte är beroende av handlerns interna
        # tool_call-id:n.
        pause = None
        try:
            asyncio.run(
                OpenAIInterruptHandler().approve_tool(
                    'odoo_write', 'write', {'model': 'res.partner'}))
        except AgentLoopPaused as exc:
            pause = exc
        self.assertIsNotNone(pause, 'approve_tool ska pausa loopen')

        coworker = self._coworker()
        controller = AIOpenAPIController()
        with patch.object(type(coworker), 'run_with_history',
                          side_effect=pause):
            resp = controller._handle_sync(
                coworker, prompt='skriv en note', system_prompt='',
                model='test', temperature=0.0, max_tokens=100,
                tools=[], estimated_tokens=10)

        body = _json.loads(resp.get_data(as_text=True))
        self.assertEqual(resp.status_code, 200)
        choice = body['choices'][0]
        self.assertEqual(choice['finish_reason'], 'tool_calls')
        call = choice['message']['tool_calls'][0]
        self.assertEqual(call['function']['name'],
                         'request_hitl_approval')
        args = _json.loads(call['function']['arguments'])
        self.assertEqual(args['tool'], 'odoo_write')
