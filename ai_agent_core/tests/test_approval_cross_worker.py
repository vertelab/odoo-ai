# -*- coding: utf-8 -*-
"""Godkännandekanalen mellan workers: posten måste bo i en committad transaktion.

Bakgrund (upptäckt 2026-12-14, samma kedja som `_handler_for_uuid`-fixen):

`/ai/v1/tools/run` registrerar en godkännandebegäran i `ai.coworker.hitl`
och vänter sedan upp till 60 s på svar. Två fel gjorde att svaret aldrig
nådde fram:

  1. Posten skapades i `tools/run`-transaktionen, som står ÖPPEN under hela
     väntan. Raden var därför ocommittad → osynlig för
     `/ai/interrupt/poll` i en annan worker.
     Mätt 2026-12-14: rad 1023 skapades 18:17:31 men syntes inte i DB förrän
     anropet timade ut 18:18:32.

  2. Den väntande transaktionen är REPEATABLE READ. Även om en annan worker
     skrev beslutet skulle den aldrig se det — och `take_approval_response`
     läste bara sitt eget minne (`_approval_responses`).

Fixen: posten skrivs och läses i en EGEN committad transaktion
(`_approval_env`), och väntan läser beslutet ur DB (`take_db_decision`).

Testerna bevakar:
  1. `_approval_env` öppnar en riktig cursor (inte handlerns env) i drift.
  2. `take_db_decision` läser state/decision ur posten.
  3. `_wait_for_approval` får svaret från DB när det inte finns i minnet.
  4. Tidsgränsen stänger posten (expire_approval) — den får inte ligga kvar
     i kön och levereras före nästa riktiga begäran.
"""

import asyncio
import inspect
import textwrap

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.ai_agent_core.core.interrupt import (
    ApprovalRequest,
    WebUIInterruptHandler,
)


@tagged('ai_core', 'post_install', '-at_install')
class TestApprovalCrossWorker(TransactionCase):
    """Godkännandeposten ska vara synlig mellan workers."""

    def setUp(self):
        super().setUp()
        self.coworker = self.env['ai.coworker'].create({
            'name': 'Cross-worker HITL',
        })
        self.session = self.env['ai.coworker.session'].create({
            'coworker_id': self.coworker.id,
            'user_id': self.env.user.id,
            'status': 'active',
            'name': 'Cross-worker session',
        })

    def _handler(self):
        return WebUIInterruptHandler(
            'tools-run-%s' % self.session.id, env=self.env)

    def _request(self, **kw):
        args = dict(
            request_id='req-cross-1',
            tool_name='odoo_call_method',
            arg_keys=['model', 'method', 'id'],
            risk_class='execute',
            reason='hard stop',
            args_digest='abc123',
        )
        args.update(kw)
        return ApprovalRequest(**args)

    # ── 1. transaktionen ──────────────────────────────────────────────

    def test_approval_env_uses_its_own_cursor_in_production(self):
        """I drift ska _approval_env öppna en RIKTIG cursor (egen transaktion).

        Strukturell grind: annars är posten ocommittad och osynlig för
        poll i en annan worker — precis buggen.
        """
        src = textwrap.dedent(
            inspect.getsource(WebUIInterruptHandler._approval_env))
        self.assertIn('registry.cursor()', src,
                      '_approval_env måste öppna en egen cursor')
        self.assertIn('cr.commit()', src,
                      'posten måste committas, inte ligga i tools/run-transaktionen')

    def test_approval_env_falls_back_in_test_mode(self):
        """I testläge finns inga andra workers — då används handlerns env."""
        handler = self._handler()
        with handler._approval_env() as env:
            self.assertIs(env, handler.env)

    # ── 2. läsningen ur DB ────────────────────────────────────────────

    def test_register_writes_an_asked_row(self):
        """register_approval skapar en DB-post (via _approval_env)."""
        handler = self._handler()
        handler.register_approval(self._request())
        rec = self.env['ai.coworker.hitl'].search([
            ('session_id', '=', self.session.id),
            ('context_hash', '=', 'req-cross-1'),
        ], limit=1)
        self.assertTrue(rec, 'begäran ska finnas som ai.coworker.hitl-rad')
        self.assertEqual(rec.state, 'asked')

    def test_db_approval_reads_state_and_decision(self):
        """_db_approval läser posten (state/decision/context)."""
        handler = self._handler()
        handler.register_approval(self._request())
        row = handler._db_approval('req-cross-1')
        self.assertIsNotNone(row)
        self.assertEqual(row['state'], 'asked')

    # ── 3. väntan får svaret ur DB ────────────────────────────────────

    def test_take_db_decision_returns_none_while_asked(self):
        handler = self._handler()
        handler.register_approval(self._request())
        self.assertIsNone(handler.take_db_decision('req-cross-1'),
                          'en obehandlad begäran är inget beslut')

    def test_take_db_decision_returns_the_decision(self):
        """Ett beslut i DB (från en annan worker) ska läsas av den väntande."""
        handler = self._handler()
        handler.register_approval(self._request())
        rec = self.env['ai.coworker.hitl'].search([
            ('session_id', '=', self.session.id),
            ('context_hash', '=', 'req-cross-1'),
        ], limit=1)
        rec.write({'state': 'approved', 'decision': 'ok'})
        decided = handler.take_db_decision('req-cross-1')
        self.assertIsNotNone(decided)
        self.assertTrue(decided['approved'])

    def test_wait_for_approval_uses_the_db_decision(self):
        """_wait_for_approval ska läsa take_db_decision, inte bara minnet."""
        from odoo.addons.ai_agent_core.controllers import stream as stream_mod
        src = textwrap.dedent(
            inspect.getsource(stream_mod._wait_for_approval))
        self.assertIn('take_db_decision', src,
                      'väntan måste läsa beslutet ur DB — svaret kan komma '
                      'till en annan worker')

    def test_wait_for_approval_returns_decision_from_db(self):
        """Beteende: ett beslut i DB ger svaret ut ur väntan."""
        from odoo.addons.ai_agent_core.controllers import stream as stream_mod

        handler = self._handler()
        handler.register_approval(self._request())
        rec = self.env['ai.coworker.hitl'].search([
            ('session_id', '=', self.session.id),
            ('context_hash', '=', 'req-cross-1'),
        ], limit=1)
        rec.write({'state': 'approved', 'decision': 'ok'})

        answer = asyncio.run(
            stream_mod._wait_for_approval(handler, 'req-cross-1', timeout=5))
        self.assertIsNotNone(answer,
                             'väntan ska hitta beslutet i DB')
        self.assertTrue(answer['approved'])

    # ── 4. tidsgränsen stänger posten ─────────────────────────────────

    def test_expire_approval_closes_the_row(self):
        """Tidsgränsen får inte lämna kvar en 'asked' rad i kön."""
        handler = self._handler()
        handler.register_approval(self._request())
        handler.expire_approval('req-cross-1')
        rec = self.env['ai.coworker.hitl'].search([
            ('session_id', '=', self.session.id),
            ('context_hash', '=', 'req-cross-1'),
        ], limit=1)
        self.assertEqual(rec.state, 'expired',
                         'en tidsutgången begäran ska stängas, annars '
                         'levereras den före nästa riktiga begäran')

    def test_timeout_expires_the_row(self):
        """_wait_for_approval ska expirera posten när tiden går ut."""
        from odoo.addons.ai_agent_core.controllers import stream as stream_mod

        handler = self._handler()
        handler.register_approval(self._request())
        answer = asyncio.run(
            stream_mod._wait_for_approval(handler, 'req-cross-1', timeout=0.3))
        self.assertIsNone(answer)
        rec = self.env['ai.coworker.hitl'].search([
            ('session_id', '=', self.session.id),
            ('context_hash', '=', 'req-cross-1'),
        ], limit=1)
        self.assertEqual(rec.state, 'expired')

    # ── 5. answer_approval i en annan worker (ingen minnespost) ───────

    def test_answer_works_without_in_memory_request(self):
        """Svaret kan landa i en worker som inte har begäran i minnet."""
        handler = self._handler()
        handler.register_approval(self._request())

        # Simulera en ANNAN worker: ny handler utan minnesposter.
        other = WebUIInterruptHandler(
            'tools-run-%s' % self.session.id, env=self.env)
        self.assertEqual(other.pending_approvals, {})
        ok = other.answer_approval('req-cross-1', True, args_digest='abc123')
        self.assertTrue(
            ok, 'en annan worker ska kunna svara — posten ligger i DB')

    def test_answer_refuses_mismatched_digest_from_db(self):
        """Avtrycket valideras även när begäran läses ur DB (fail-closed)."""
        handler = self._handler()
        handler.register_approval(self._request())

        other = WebUIInterruptHandler(
            'tools-run-%s' % self.session.id, env=self.env)
        self.assertFalse(
            other.answer_approval('req-cross-1', True, args_digest='fel'),
            'fel avtryck ska avvisas även från DB-vägen')
