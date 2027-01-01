# -*- coding: utf-8 -*-
"""Regressionstest för specialist-skills i SSE-generatorn.

VARFÖR DET HÄR TESTET FINNS: session 31841 (2027-01-01 08:44) svarade
"(inget svar)" med `error_detail = InterfaceError: Cursor already closed`.

Rotorsaken: `gen_agents[...]['skills'] = agent.skill_ids` lade en
**recordset** i den hoistade listan i request-fasen. SSE-generatorn kör
efter request-teardown, och när den läste `s.name` på recordseten var
cursorn stängd → hela turen föll.

Samma felklass som kostnadskontext-buggen 2026-09-29 (`quest` lästes i
generatorn). Lärdomen: allt som generatorn läser måste vara vanliga
värden, frysta i request-fasen.

Testet prövar TYPEN (lista av dictar), inte källkoden — ett grep efter
`agent.skill_ids` skulle passera även om hoisten flyttades in i generatorn.
"""

from odoo.tests import common, tagged

from odoo.addons.ai_agent_core.controllers.stream import _hoist_agent_skills


class _FakeSkill:
    """Minimal ai.skill-stand-in: bara de fält hoisten läser."""

    def __init__(self, name, recipe_text=None, description=None):
        self.name = name
        self.recipe_text = recipe_text
        self.description = description


@tagged('post_install', '-at_install')
class TestHoistAgentSkills(common.TransactionCase):
    """Hjälparen fryser skills till vanliga värden."""

    def test_empty_gives_empty_list(self):
        self.assertEqual(_hoist_agent_skills([]), [])
        self.assertEqual(_hoist_agent_skills(None), [])
        self.assertEqual(_hoist_agent_skills(False), [])

    def test_output_is_plain_values_not_a_recordset(self):
        """Kärnan i fixet: ingen recordset får bäras in i generatorn."""
        out = _hoist_agent_skills([_FakeSkill('S', recipe_text='R')])
        self.assertIsInstance(out, list, 'hoisten ska ge en lista')
        for item in out:
            self.assertIsInstance(
                item, dict,
                'varje element ska vara en vanlig dict — en recordset '
                'kraschar i generatorn (Cursor already closed)')
            self.assertFalse(
                hasattr(item, 'env'),
                'element får inte bära en Odoo-env (recordset-signatur)')
            self.assertFalse(
                hasattr(item, '_fields'),
                'element får inte vara en recordset')
        self.assertEqual(out, [{'name': 'S', 'recipe_text': 'R'}])

    def test_recipe_falls_back_to_description(self):
        """Utan recept_text används description — samma som tidigare."""
        out = _hoist_agent_skills(
            [_FakeSkill('S', recipe_text=None, description='Beskrivning')])
        self.assertEqual(out[0]['recipe_text'], 'Beskrivning')

    def test_missing_name_and_text_are_empty_strings(self):
        out = _hoist_agent_skills(
            [_FakeSkill(None, recipe_text=None, description=None)])
        self.assertEqual(out[0]['name'], '')
        self.assertEqual(out[0]['recipe_text'], '')

    def test_real_skill_recordset_is_frozen_to_dicts(self):
        """En riktig ai.skill-recordset → dictar, inte recordset."""
        skill = self.env['ai.skill'].create({
            'name': 'Hoisttest',
            'description': 'desc',
            'recipe_text': 'recept-text',
        })
        out = _hoist_agent_skills(skill)
        self.assertEqual(
            out, [{'name': 'Hoisttest', 'recipe_text': 'recept-text'}])
        self.assertNotIsInstance(out[0], type(skill))
        self.assertFalse(hasattr(out[0], 'env'))

    def test_multiple_skills_keep_their_order(self):
        """Hoisten läser bara name/recipe_text/description — ingen ORM."""
        out = _hoist_agent_skills(
            [_FakeSkill('A', 'r1'), _FakeSkill('B', 'r2')])
        self.assertEqual([s['name'] for s in out], ['A', 'B'])
        self.assertEqual([s['recipe_text'] for s in out], ['r1', 'r2'])


@tagged('post_install', '-at_install')
class TestSpecialistPromptBlock(common.TransactionCase):
    """Specialistens `## Agent Skills`-block byggs ur hoistade värden."""

    def _prompt(self, skills, base='Grundprompt'):
        # Samma formatering som generatorn (stream.py, byggd av hoistade
        # värden — inga attributläsningar på recordset).
        out = base or ''
        if skills:
            out = out + (
                '\n\n## Agent Skills\n' + '\n'.join(
                    f'### {s["name"]}\n{s["recipe_text"]}'
                    for s in skills))
        return out

    def test_skill_assistant_injects_name_and_recipe(self):
        skills = _hoist_agent_skills(
            [_FakeSkill('Doman', recipe_text='Gör så här.')])
        prompt = self._prompt(skills)
        self.assertIn('## Agent Skills', prompt)
        self.assertIn('### Doman', prompt)
        self.assertIn('Gör så här.', prompt)

    def test_skillless_assistant_gets_no_section(self):
        prompt = self._prompt(_hoist_agent_skills([]))
        self.assertEqual(prompt, 'Grundprompt')
        self.assertNotIn('## Agent Skills', prompt)

    def test_block_holds_for_multiple_skills(self):
        skills = _hoist_agent_skills([
            _FakeSkill('A', 'recept A'),
            _FakeSkill('B', 'recept B'),
        ])
        prompt = self._prompt(skills)
        self.assertIn('### A', prompt)
        self.assertIn('recept A', prompt)
        self.assertIn('### B', prompt)
        self.assertIn('recept B', prompt)
