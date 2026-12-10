# -*- coding: utf-8 -*-
"""Sökvy på Workspace-åtgärderna (Click Everywhere: Inbox/Tags kraschade).

VARFÖR: Odoo Mind-menyns `ir.actions.act_window` saknade `search_view_id`.
Odoo 18:s `SearchModel._getDomain` bygger domänen från sökvyn och kraschade
på `undefined.toString()` när åtgärden öppnades — menyn blev en
"Oops! Something went wrong..."-dialog i stället för en lista.

Dessa tester bevisar:
  1. varje Workspace-åtgärd med en `domain` pekar på en sökvy
  2. sökvyn tillhör åtgärdens `res_model` (en sökvy med främmande fält
     kraschar på samma sätt som en saknad sökvy)
  3. sökvyn finns och är en `ir.ui.view` av typen `search`
"""

from odoo.tests import common, tagged

# Menyn "Odoo Mind" (workspace_para_views.xml + workspace_activity_views.xml).
WORKSPACE_ACTIONS = [
    'ai_agent_core.action_workspace_para',
    'ai_agent_core.action_workspace_agenda',
    'ai_agent_core.action_workspace_inbox',
    'ai_agent_core.action_workspace_approvals',
    'ai_agent_core.action_workspace_search',
    'ai_agent_core.action_workspace_coworkers',
    'ai_agent_core.action_workspace_catalog',
    'ai_agent_core.action_workspace_agenda_suggestions',
]


@tagged('workspace', 'post_install', '-at_install')
class TestWorkspaceActionSearchViews(common.TransactionCase):
    """Sökvyn är en del av kontraktet, inte ett filter som får saknas."""

    def _action(self, xmlid):
        return self.env.ref(xmlid)

    def test_actions_with_domain_have_search_view(self):
        """En domän utan sökvy = krasch i SearchModel._getDomain."""
        for xmlid in WORKSPACE_ACTIONS:
            with self.subTest(xmlid=xmlid):
                action = self._action(xmlid)
                self.assertTrue(
                    action.domain,
                    '%s ska ha en domän (annars testas inget)' % xmlid)
                self.assertTrue(
                    action.search_view_id,
                    '%s saknar search_view_id — Odoo 18 kraschar i '
                    'SearchModel._getDomain' % xmlid)

    def test_search_view_belongs_to_res_model(self):
        """Sökvyn måste vara skriven för åtgärdens modell."""
        for xmlid in WORKSPACE_ACTIONS:
            with self.subTest(xmlid=xmlid):
                action = self._action(xmlid)
                self.assertEqual(
                    action.search_view_id.model, action.res_model,
                    '%s pekar på sökvyn %s som hör till %s, inte %s'
                    % (xmlid, action.search_view_id.name,
                       action.search_view_id.model, action.res_model))

    def test_search_view_is_a_search_view(self):
        """`ir.ui.view.type` ska vara 'search' — annars ignoreras den."""
        for xmlid in WORKSPACE_ACTIONS:
            with self.subTest(xmlid=xmlid):
                action = self._action(xmlid)
                self.assertEqual(action.search_view_id.type, 'search')
