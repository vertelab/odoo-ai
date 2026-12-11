# -*- coding: utf-8 -*-
"""Attribuering på `ai.coworker.session.line` (session-line-dimensions).

Fälten `agent_id`, `skill_ids` och `tool_id` fanns deklarerade länge med
help-texter som beskrev beteenden koden inte hade. Dessa tester bevakar att
de nu fylls där det går att fylla dem SANT — och att de lämnas tomma där
sanningen är okänd. Tomt är ett svar; en gissning är en lögn som ser ut som
data.
"""

from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class AttributionBase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Coworker = cls.env['ai.coworker']
        cls.Session = cls.env['ai.coworker.session']
        cls.Line = cls.env['ai.coworker.session.line']
        cls.Tool = cls.env['ai.tool']

        cls.coworker = cls.Coworker.create({
            'name': 'Attribution Test',
            'description': 'Attribuering',
            'status': 'active',
        })
        cls.session = cls.Session.create({
            'coworker_id': cls.coworker.id,
            'status': 'active',
        })

    def _tool(self, name):
        """Hämta eller skapa ett verktyg.

        `ai.tool.name` är UNIQUE och de inbyggda verktygen seedas av
        builtin_tools_seed.xml — `odoo_search` finns redan i databasen.
        Att skapa den igen ger UniqueViolation, inte ett testvärde.
        """
        tool = self.Tool.search([('name', '=', name)], limit=1)
        if not tool:
            tool = self.Tool.create({
                'name': name,
                'description': 'Testverktyg %s' % name,
            })
        return tool


@tagged('post_install', '-at_install')
class TestToolIdLookup(AttributionBase):
    """1.1 — uppslaget mot ai.tool."""

    def test_known_tool_gets_its_id(self):
        tool = self._tool('odoo_search')
        self.assertEqual(self.Line._lookup_tool_id('odoo_search'), tool.id)

    def test_unknown_tool_returns_false(self):
        self.assertFalse(self.Line._lookup_tool_id('pi_local_tool'))

    def test_empty_name_returns_false(self):
        self.assertFalse(self.Line._lookup_tool_id(''))
        self.assertFalse(self.Line._lookup_tool_id(None))

    def test_lookup_is_cached(self):
        self._tool('odoo_read')
        self.Line._lookup_tool_id('odoo_read')
        from odoo.addons.ai_agent_core.models import ai_session_line
        key = (self.env.cr.dbname, self.env.uid)
        self.assertIn('odoo_read', ai_session_line._TOOL_ID_CACHE[key])


@tagged('post_install', '-at_install')
class TestToolIdWrittenOnCreate(AttributionBase):
    """1.2 — create()-overriden fyller tool_id."""

    def test_tool_line_gets_tool_id(self):
        tool = self._tool('odoo_search')
        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'tool',
            'tool_name': 'odoo_search',
            'content': 'found 3 records',
        })
        self.assertEqual(line.tool_id, tool)

    def test_unknown_tool_line_is_still_written(self):
        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'tool',
            'tool_name': 'pi_local_tool',
            'content': 'ok',
        })
        self.assertTrue(line.exists(), 'raden ska skrivas även utan tool_id')
        self.assertFalse(line.tool_id)
        self.assertEqual(line.tool_name, 'pi_local_tool')

    def test_non_tool_line_gets_no_tool_id(self):
        self._tool('odoo_search')
        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'assistant',
            'tool_name': 'odoo_search',
            'content': 'jag använde odoo_search',
        })
        self.assertFalse(line.tool_id,
                         'bara verktygsrader ska få tool_id')

    def test_explicit_tool_id_is_respected(self):
        self._tool('odoo_search')
        other = self._tool('odoo_read')
        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'tool',
            'tool_name': 'odoo_search',
            'tool_id': other.id,
            'content': 'ok',
        })
        self.assertEqual(line.tool_id, other,
                         'ett explicit satt tool_id ska inte skrivas över')


@tagged('post_install', '-at_install')
class TestToolIdLookupFailure(AttributionBase):
    """1.3 — ett kastande uppslag får inte fälla skrivningen."""

    def test_failing_lookup_does_not_break_create(self):
        with patch.object(type(self.env['ai.tool']), 'search',
                          side_effect=Exception('boom')):
            line = self.Line.create({
                'session_id': self.session.id,
                'role': 'tool',
                'tool_name': 'odoo_search',
                'content': 'ok',
            })
        self.assertTrue(line.exists(), 'raden ska skrivas trots uppslagsfel')
        self.assertFalse(line.tool_id)
