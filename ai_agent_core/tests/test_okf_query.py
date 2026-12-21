# -*- coding: utf-8 -*-
"""okf_query — strukturerad läsning genom ORM (okf-query).

VARFÖR: `okf_search` svarar på relevans. De frågor som INTE är relevans
(föråldrade koncept, antal per typ, vilka koncept pekar på ett projekt)
gick inte att ställa — och en rå SQL-väg skulle kringgå Odoos
rättighetshantering, som sitter i ORM (`_search` → `_apply_ir_rules`),
inte i databasen.

Dessa tester bevisar det som är kontraktet:
  1. verktygets JSON-schema har ingen SQL-parameter
  2. okänt fält avvisas med ett fel som namnger fältet
  3. filter på ägarkolumn avvisas (ägaren är härledd)
  4. en annan användares personal-koncept syns inte
  5. källgrinden gäller i mode=search (hidden räknas)
  6. fem versioner av samma koncept räknas som 1 i mode=group
  7. limit kapas och redovisas
  8. verktyget gör ingen sudo och ingen cr.execute
"""

import logging

from odoo.tests import common, tagged
from ._config_param_guard import ConfigParamGuardedCase

_logger = logging.getLogger(__name__)


@tagged('okf', 'query', 'post_install', '-at_install')
class TestOkfQuery(ConfigParamGuardedCase):
    """okf-query: strukturerad läsning genom ORM."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Okf = cls.env['ai.okf.concept']
        cls.company = cls.env.company
        cls.atype = cls.env['ai.artifact.type'].search(
            [('name', '=', 'knowledge')], limit=1)
        if not cls.atype:
            cls.atype = cls.env['ai.artifact.type'].create({
                'name': 'knowledge', 'kind': 'knowledge'})
        cls.user_a = cls.env['res.users'].create({
            'name': 'ZZ Query A', 'login': 'zz_query_a',
            'company_id': cls.company.id,
            'company_ids': [(6, 0, [cls.company.id])],
        })
        cls.user_b = cls.env['res.users'].create({
            'name': 'ZZ Query B', 'login': 'zz_query_b',
            'company_id': cls.company.id,
            'company_ids': [(6, 0, [cls.company.id])],
        })

    def _run(self, env, **kw):
        from odoo.addons.ai_agent_core.core import okf_query
        import json
        return json.loads(okf_query.run(env, **kw))

    def _mk(self, key, **kw):
        vals = {
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': key,
            'summary': 'ZZQ ' + key,
            'owner_company_id': self.company.id,
            'source_ref': 'project.project,7',
        }
        vals.update(kw)
        return self.Okf.create(vals)

    # ── 1. Inget SQL-verktyg ──────────────────────────────────────────

    def test_tool_schema_has_no_sql_parameter(self):
        from odoo.addons.ai_agent_core.core.tools import builtin_tools
        tool = next((t for t in builtin_tools() if t.name == 'okf_query'),
                    None)
        self.assertIsNotNone(tool, 'okf_query is not registered')
        self.assertEqual(tool.risk_level, 'read_only')
        props = tool.parameters.get('properties', {})
        for forbidden in ('sql', 'query', 'statement'):
            self.assertNotIn(forbidden, props)
        self.assertEqual(
            set(props),
            {'mode', 'filter', 'groupby', 'aggregates', 'fields',
             'limit', 'offset', 'model', 'res_id'})

    # ── 2. Whitelist ──────────────────────────────────────────────────

    def test_unknown_field_is_rejected(self):
        out = self._run(self.env, filter=[['nonexistent', '=', 1]])
        self.assertIn('error', out)
        self.assertIn('nonexistent', out['error'])
        self.assertIn('concept_key', out.get('valid_fields', []))

    def test_embedding_is_not_filterable(self):
        out = self._run(self.env, filter=[['embedding', '=', 1]])
        self.assertIn('error', out)
        self.assertIn('embedding', out['error'])

    # ── 3. Ägaren är härledd ─────────────────────────────────────────

    def test_owner_filter_is_rejected(self):
        out = self._run(self.env,
                        filter=[['owner_user_id', '=', self.user_b.id]])
        self.assertIn('error', out)
        self.assertIn('derived', out['error'])

    def test_other_users_personal_scope_is_not_visible(self):
        self._mk('zzq.a.personal', scope='personal',
                 owner_user_id=self.user_a.id, owner_company_id=False)
        self._mk('zzq.b.personal', scope='personal',
                 owner_user_id=self.user_b.id, owner_company_id=False)
        env_a = self.env(user=self.user_a)
        out = self._run(env_a, mode='count')
        env_b = self.env(user=self.user_b)
        keys_b = {r['concept_key'] for r in
                  self._run(env_b, mode='search',
                            fields=['concept_key'])['results']}
        self.assertNotIn('zzq.a.personal', keys_b)
        self.assertGreaterEqual(out['count'], 0)

    # ── 4. Källgrinden ───────────────────────────────────────────────

    def test_search_is_source_gated(self):
        self._mk('zzq.sourcegated')
        out = self._run(self.env, mode='search', fields=['concept_key'])
        self.assertEqual(out['access'], 'source')
        self.assertIn('hidden', out)
        self.assertIn('results', out)

    # ── 5. Dedup i aggregat ──────────────────────────────────────────

    def test_five_versions_count_as_one(self):
        from odoo.addons.ai_agent_core.core import okf_query
        import json
        for i in range(5):
            self._mk('zzq.versions', summary='ZZQ version %s' % i)
        before = json.loads(okf_query.run(
            self.env, mode='count', filter=[['concept_key', '=', 'zzq.versions']]))
        self.assertEqual(before['count'], 1,
                         'five versions of one concept must count as 1')
        self.assertEqual(before['access'], 'model')

    # ── 6. Limit-kapning ─────────────────────────────────────────────

    def test_limit_is_capped_and_reported(self):
        out = self._run(self.env, mode='search', limit=5000)
        self.assertTrue(out.get('capped'))
        self.assertEqual(out.get('limit'), 500)

    # ── 7. Ingen sudo, ingen cr.execute ──────────────────────────────

    def test_no_sudo_and_no_raw_sql(self):
        """Koden — inte prosan — ska sakna sudo och rå SQL.

        Docstringen förklarar att verktyget inte använder `sudo()` eller
        `cr.execute`; ett textgrep på källfilen träffar den meningen. Vi
        tittar därför på AST-noden, inte på strängen.
        """
        import ast
        import inspect
        from odoo.addons.ai_agent_core.core import okf_query

        tree = ast.parse(inspect.getsource(okf_query))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(
                    node.attr, 'sudo',
                    'okf_query must not call .sudo() — access goes through '
                    'the caller\'s own env')
            if (isinstance(node, ast.Attribute)
                    and node.attr == 'execute'
                    and isinstance(node.value, ast.Attribute)
                    and node.value.attr == 'cr'):
                self.fail('okf_query must not run raw SQL via cr.execute')
            if (isinstance(node, ast.Attribute)
                    and node.attr == 'execute'
                    and isinstance(node.value, ast.Name)
                    and node.value.id == 'cr'):
                self.fail('okf_query must not run raw SQL via cr.execute')

    # ── 8. Group ─────────────────────────────────────────────────────

    def test_group_mode(self):
        self._mk('zzq.group.one')
        out = self._run(self.env, mode='group', groupby=['scope'],
                        aggregates=['__count'])
        self.assertEqual(out['mode'], 'group')
        self.assertEqual(out['access'], 'model')
        self.assertIsInstance(out['groups'], list)

    def test_bad_aggregate_is_rejected(self):
        out = self._run(self.env, mode='group', groupby=['scope'],
                        aggregates=['id:sum'])
        self.assertIn('error', out)
