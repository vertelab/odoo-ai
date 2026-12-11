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
        # Cachen kan redan ha 'odoo_search' från ett tidigare test i samma
        # process — rensa den, annars träffar mocken aldrig.
        from odoo.addons.ai_agent_core.models import ai_session_line
        ai_session_line._TOOL_ID_CACHE.clear()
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


@tagged('post_install', '-at_install')
class TestAgentIdOnAssistantLine(AttributionBase):
    """2.1/2.2 — agent_id fylls bara när agenten är KÄND."""

    def _agent(self, name):
        return self.env['ai.agent'].create({
            'name': name,
            'ai_role': 'Test',
        })

    def _link(self, agent):
        return self.env['ai.coworker.agent'].create({
            'coworker_id': self.coworker.id,
            'agent_id': agent.id,
        })

    def test_sole_agent_is_filled(self):
        from odoo.addons.ai_agent_core.controllers.stream import _sole_agent_id
        agent = self._agent('Sole Agent')
        self._link(agent)
        self.assertEqual(_sole_agent_id(self.env, self.session.id), agent.id)

    def test_two_agents_leave_it_empty(self):
        from odoo.addons.ai_agent_core.controllers.stream import _sole_agent_id
        self._link(self._agent('Agent A'))
        self._link(self._agent('Agent B'))
        self.assertIsNone(_sole_agent_id(self.env, self.session.id),
                          'två agenter utan delegering = okänt, inte en gissning')

    def test_no_agent_returns_none(self):
        from odoo.addons.ai_agent_core.controllers.stream import _sole_agent_id
        self.assertIsNone(_sole_agent_id(self.env, self.session.id))

    def test_persist_stream_answer_writes_agent_id(self):
        from odoo.addons.ai_agent_core.controllers.stream import (
            _persist_stream_answer)
        agent = self._agent('Persist Agent')
        _persist_stream_answer(
            self.env, self.session.id, 'Ett svar', agent_id=agent.id)
        line = self.session.session_line_ids.filtered(
            lambda l: l.role == 'assistant')[-1:]
        self.assertEqual(line.agent_id, agent)
        self.assertFalse(line.informative)

    def test_persist_stream_answer_without_agent_leaves_empty(self):
        from odoo.addons.ai_agent_core.controllers.stream import (
            _persist_stream_answer)
        _persist_stream_answer(self.env, self.session.id, 'Ett svar')
        line = self.session.session_line_ids.filtered(
            lambda l: l.role == 'assistant')[-1:]
        self.assertFalse(line.agent_id)


@tagged('post_install', '-at_install')
class TestInformativeLineUnchanged(AttributionBase):
    """2.3 — den befintliga informative=True-raden är oförändrad."""

    def test_informative_line_still_carries_agent_id(self):
        agent = self.env['ai.agent'].create({
            'name': 'Usage Agent', 'ai_role': 'Test'})
        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'assistant',
            'agent_id': agent.id,
            'content': '[Usage Agent] tokens 10 in / 5 out',
            'token_input': 10,
            'token_output': 5,
            'informative': True,
        })
        self.assertEqual(line.agent_id, agent)
        self.assertTrue(line.informative)


@tagged('post_install', '-at_install')
class TestSkillInjection(AttributionBase):
    """3.4 — injicerade skills sparas på raden."""

    def _skill(self, name, triggers, recipe='Gör så här.'):
        return self.env['ai.skill'].create({
            'name': name,
            'description': 'Testskill %s' % name,
            'recipe_text': recipe,
            'trigger_keywords': triggers,
            'compatibility': 'any',
        })

    def _injected(self):
        from odoo.addons.ai_agent_core.models.ai_coworker import (
            _INJECTED_SKILLS)
        return _INJECTED_SKILLS.get(self.coworker.id, [])

    def _init_type(self):
        return self.env['ai.coworker.init_type'].create({
            'coworker_id': self.coworker.id,
            'init_type': 'openai_api',
            'enabled': True,
        })

    def test_matching_skills_are_injected_and_recorded(self):
        self._init_type()
        s1 = self._skill('skill-faktura', 'faktura, moms')
        s2 = self._skill('skill-kund', 'kund, kundvård')
        self.coworker.write({'skill_ids': [(6, 0, (s1 | s2).ids)]})

        instr = self.coworker._build_pi_instruction(
            self.session, prompt='Hur bokför jag en faktura?')
        injected = self._injected()
        self.assertIn(s1.id, injected, 'faktura-skillen matchar prompten')
        self.assertNotIn(s2.id, injected, 'kund-skillen matchar inte')
        self.assertIn('skill-faktura', instr)

    def test_two_matching_skills_are_both_recorded(self):
        self._init_type()
        s1 = self._skill('skill-a', 'faktura')
        s2 = self._skill('skill-b', 'moms')
        self.coworker.write({'skill_ids': [(6, 0, (s1 | s2).ids)]})

        self.coworker._build_pi_instruction(
            self.session, prompt='faktura och moms')
        injected = self._injected()
        self.assertIn(s1.id, injected)
        self.assertIn(s2.id, injected)

    def test_no_prompt_means_no_injection(self):
        self._init_type()
        s1 = self._skill('skill-x', 'faktura')
        self.coworker.write({'skill_ids': [(6, 0, s1.ids)]})
        self.coworker._build_pi_instruction(self.session)
        self.assertEqual(self._injected(), [])


@tagged('post_install', '-at_install')
class TestPiPathLeavesSkillsEmpty(AttributionBase):
    """3.5 — Pi-vägen gissar inte: tomt, inte katalogen."""

    def test_coworker_with_five_skills_gets_no_attribution_without_injection(self):
        skills = self.env['ai.skill']
        for i in range(5):
            skills |= self.env['ai.skill'].create({
                'name': 'pi-skill-%d' % i,
                'description': 'x',
                'recipe_text': 'y',
                'compatibility': 'any',
            })
        self.coworker.write({'skill_ids': [(6, 0, skills.ids)]})

        # Ingen prompt → ingen injektion → inget på raden.
        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'assistant',
            'content': 'Svar utan injektion',
        })
        self.assertFalse(line.skill_ids,
                         'katalogen är inte detsamma som använda skills')
        self.assertEqual(len(skills), 5, 'katalogen finns kvar, orörd')


@tagged('post_install', '-at_install')
class TestAttributionDoesNotAffectBudget(AttributionBase):
    """4.1/4.2 — attribuering är metadata, aldrig budget."""

    def test_attribution_leaves_sums_untouched(self):
        tool = self._tool('odoo_search')
        agent = self.env['ai.agent'].create({
            'name': 'Budget Agent', 'ai_role': 'Test'})
        skill = self.env['ai.skill'].create({
            'name': 'budget-skill', 'description': 'x',
            'recipe_text': 'y', 'compatibility': 'any'})

        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'tool',
            'tool_name': 'odoo_search',
            'content': 'ok',
            'token_input': 100,
            'token_output': 50,
            'sys_multiplier': 2.0,
        })
        before = (line.token_sys, line.cost_usd, line.informative)

        line.write({
            'agent_id': agent.id,
            'skill_ids': [(6, 0, skill.ids)],
            'tool_id': tool.id,
        })
        line.invalidate_recordset()
        after = (line.token_sys, line.cost_usd, line.informative)

        self.assertEqual(before[0], after[0], 'token_sys får inte ändras')
        self.assertEqual(before[1], after[1], 'cost_usd får inte ändras')
        self.assertEqual(before[2], after[2], 'informative får inte ändras')

    def test_session_counters_unchanged(self):
        self._tool('odoo_read')
        line = self.Line.create({
            'session_id': self.session.id,
            'role': 'tool',
            'tool_name': 'odoo_read',
            'content': 'ok',
            'token_input': 10,
            'token_output': 5,
        })
        # `session_line_count` och burn rate bor på COWORKERN, inte
        # sessionen — det är där budgettaket räknas.
        self.coworker.invalidate_recordset()
        before = (self.coworker.session_line_count,
                  self.coworker.burn_rate_mtokens_day)

        line.write({'agent_id': False})
        self.coworker.invalidate_recordset()
        after = (self.coworker.session_line_count,
                 self.coworker.burn_rate_mtokens_day)
        self.assertEqual(before, after)
