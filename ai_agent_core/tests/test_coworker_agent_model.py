# -*- coding: utf-8 -*-
"""Tester för modell-override per coworker ↔ agent-koppling.

coworker-agent-model: `ai.coworker.agent.agent_model_id` är ett lagrat,
valfritt fält. Tomt = ärv agentens `model_id`. `_effective_model()` är den
enda uppslagsfunktionen — override → agentens modell → tom recordset.
"""

from odoo.tests.common import TransactionCase, tagged


@tagged('coworker_agent_model')
class TestCoworkerAgentModel(TransactionCase):
    """Fältet, ärvningen och uppslagsfunktionen."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Provider = cls.env['ai.provider']
        cls.Model = cls.env['ai.model']
        cls.Agent = cls.env['ai.agent']
        cls.Coworker = cls.env['ai.coworker']

        cls.provider = cls.Provider.create({
            'name': 'Testprovider (coworker-agent-model)',
            'provider_type': 'bifrost',
            'base_url': 'http://localhost:1',
        })
        cls.model_a = cls.Model.create({
            'name': 'test-model-a',
            'provider_id': cls.provider.id,
        })
        cls.model_b = cls.Model.create({
            'name': 'test-model-b',
            'provider_id': cls.provider.id,
        })
        cls.agent = cls.Agent.create({
            'name': 'Testagent (coworker-agent-model)',
            'model_id': cls.model_a.id,
        })
        cls.coworker = cls.Coworker.create({
            'name': 'Testcoworker (coworker-agent-model)',
            'status': 'active',
        })
        cls.link = cls.env['ai.coworker.agent'].create({
            'coworker_id': cls.coworker.id,
            'agent_id': cls.agent.id,
        })

    def test_override_wins_over_agent_model(self):
        """Override satt → override, inte agentens modell."""
        self.link.write({'agent_model_id': self.model_b.id})
        self.assertEqual(self.link._effective_model(), self.model_b)
        self.assertNotEqual(self.link._effective_model(), self.model_a)

    def test_effective_model_falls_back_to_agent(self):
        """Tom override → agentens model_id."""
        self.link.write({'agent_model_id': False})
        self.assertEqual(self.link._effective_model(), self.model_a)

    def test_effective_model_empty_when_both_missing(self):
        """Varken override eller agentmodell → tom recordset."""
        self.link.write({'agent_model_id': False})
        self.agent.write({'model_id': False})
        self.assertFalse(self.link._effective_model())
