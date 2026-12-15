# -*- coding: utf-8 -*-
"""Tester för x-bf-session-id på de anropsvägar som saknade den (T/12802).

Bakgrund: `AgentLoop` skickade `x-bf-session-id` (från
`ai.coworker.session.gateway_session_id`), men Pi-proxyn
(`/ai/v1/chat/completions`), sessionsnamngivningen och eftermälet gjorde det
inte — gateway-loggen fick `session_id = NULL` och kostnaden gick inte att
knyta till sessionen.

Verifierar att:
  (a) `bifrost_session_headers` bygger `x-bf-session-id` av gateway-id:t,
  (b) en icke-gateway-provider (`is_bifrost=False`) inte får några headers,
  (c) en tom/saknad identitet ger None (ingen falsk nyckel),
  (d) eftermällets provider-anrop får headern med sessionens gateway-id.
"""

import asyncio
from unittest.mock import MagicMock, patch

from odoo.tests import common

from odoo.addons.ai_agent_core.core.provider import (
    ChatResponse, bifrost_session_headers,
)


def _run_coro(coro):
    """Kör en coroutine på en egen event-loop (utan att stänga providern)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class TestBifrostSessionHeaderWiring(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Session = cls.env['ai.coworker.session']
        cls.coworker = cls.env['ai.coworker'].create({
            'name': 'Header Wiring Coworker',
            'description': 'T/12802 header wiring',
            'status': 'active',
        })

    def test_header_built_from_gateway_session_id(self):
        """(a) Headern bär gateway-id:t oförändrat (under 64 tecken)."""
        gateway = MagicMock(is_bifrost=True)
        headers = bifrost_session_headers(
            '0fead9ad-a853-4e0f-9a11-2b2f5c0a1d22', gateway)
        self.assertEqual(
            headers,
            {'x-bf-session-id': '0fead9ad-a853-4e0f-9a11-2b2f5c0a1d22'})

    def test_no_headers_for_non_gateway_provider(self):
        """(b) En provider som inte är en gateway får inga x-bf-*-headers."""
        self.assertIsNone(bifrost_session_headers(
            '0fead9ad-a853-4e0f-9a11-2b2f5c0a1d22',
            MagicMock(is_bifrost=False)))

    def test_no_headers_without_identity(self):
        """(c) Utan identitet skickas ingen header (ingen gissning)."""
        gateway = MagicMock(is_bifrost=True)
        self.assertIsNone(bifrost_session_headers('', gateway))
        self.assertIsNone(bifrost_session_headers(None, gateway))

    def test_final_summary_sends_session_header(self):
        """(d) Eftermällets provider-anrop får sessionens gateway-id."""
        sess = self.Session.create({
            'coworker_id': self.coworker.id,
            'status': 'active',
            'name': 'Eftermäle header test',
        })
        captured = {}

        async def _chat(**kwargs):
            captured.update(kwargs)
            return ChatResponse(
                text='Slutsats.', input_tokens=1, output_tokens=1)

        provider = MagicMock(is_bifrost=True)
        provider.chat = _chat
        model_rec = MagicMock()
        model_rec._get_api_name.return_value = 'test-modell'

        with patch(
            'odoo.addons.ai_agent_core.core.provider.ProviderFactory'
            '.from_coworker',
            return_value=(provider, model_rec),
        ), patch(
            'odoo.addons.ai_agent_core.core.provider._run_provider',
            side_effect=lambda coro, prov=None: _run_coro(coro),
        ):
            sess._run_final_summary_llm('användare: hej')

        self.assertTrue(captured, 'provider.chat ska ha anropats')
        headers = captured.get('extra_headers')
        self.assertTrue(headers, 'extra_headers ska vara satt')
        self.assertEqual(headers.get('x-bf-session-id'),
                         sess.gateway_session_id)
