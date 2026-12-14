# -*- coding: utf-8 -*-
"""HITL-godkännandekanalen: `_handler_for_uuid` får inte anropa sig själv.

Bakgrund (upptäckt 2026-12-14): `_handler_for_uuid()` skulle slå i
`_webui_handlers` och skapa en handler på begäran (HITL-B, 2026-12-07).
Men den gjorde i stället ett rekursivt anrop till sig själv:

    handler = _handler_for_uuid(session_uuid)   # <-- sig själv

Följden var en oändlig rekursion → `RecursionError` → `/ai/interrupt/poll`
svarade HTTP 500. Godkännandekanalen för `/ai/v1/tools/run` blev därmed
obrukbar: verktyg som kräver mänskligt godkännande (`odoo_call_method`,
`odoo_unlink`) nekades alltid med "no approval channel connected", trots
att en människa satt vid tangentbordet och kunde ha godkänt.

Testerna bevakar två saker:
  1. Strukturell grind: `_handler_for_uuid` anropar INTE sig själv (AST).
  2. Beteende: en redan registrerad handler returneras direkt, utan
     rekursion.
"""

import ast
import inspect
import textwrap

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.ai_agent_core.controllers import stream as stream_mod


@tagged('ai_core', 'post_install', '-at_install')
class TestHandlerForUuidNoRecursion(TransactionCase):
    """Godkännandekanalen måste kunna skapa en handler — inte krascha."""

    def test_handler_for_uuid_does_not_call_itself(self):
        """Strukturell grind: inget självanrop i `_handler_for_uuid`."""
        src = textwrap.dedent(
            inspect.getsource(stream_mod._handler_for_uuid))
        tree = ast.parse(src)

        self_calls = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == '_handler_for_uuid'):
                self_calls.append(node.lineno)

        self.assertEqual(
            self_calls, [],
            '_handler_for_uuid anropar sig själv → oändlig rekursion → '
            '/ai/interrupt/poll svarar 500 och godkännandekanalen dör. '
            'Slå i _webui_handlers via _get_webui_handler() i stället.')

    def test_handler_for_uuid_consults_webui_handlers(self):
        """Den ska läsa den befintliga handlern ur `_webui_handlers`."""
        src = textwrap.dedent(
            inspect.getsource(stream_mod._handler_for_uuid))
        self.assertIn(
            '_get_webui_handler', src,
            '_handler_for_uuid ska hämta handlern via _get_webui_handler()')

    def test_registered_handler_returned_without_recursion(self):
        """En registrerad handler returneras direkt (ingen rekursion)."""
        key = 'test-recursion-guard'
        sentinel = object()
        stream_mod._register_webui_handler(key, sentinel)
        try:
            handler = stream_mod._handler_for_uuid(key)
        finally:
            stream_mod._unregister_webui_handler(key)
        self.assertIs(
            handler, sentinel,
            'en redan registrerad handler ska returneras som den är')
