# -*- coding: utf-8 -*-
"""Tester för OKF-dokumentvyn (okf-document-view).

Ett OKF-koncept ska kunna läsas som ett dokument — med en stabil adress
(`doc_path`), en frontmatter och en brödtext — i stället för som en rad i en
tabell. Vyn `okf_documents` är lagret som gör det; ingen fil exporteras.

Dessa tester bevisar:
  1. `doc_path` är `docs/<concept_key>.md` och stabilt över en summary-ändring
  2. `okf_markdown` har YAML-frontmatter + summary + source_text
  3. taggar och länkar syns i frontmattern (länkar som doc_path-adresser)
  4. `needs_review` är jämförelsen write_date > reviewed_at — ingen flagga
  5. en enskild rad via doc_path är snabb (index på concept_key)
  6. verktyget `read_okf_document(doc_path)` läser dokumentet och följer länkar
  7. L1-injektionen går fortfarande via `_okf_search`
"""

from unittest.mock import patch
import json

from odoo.tests import common, tagged


@tagged('okf', 'document_view', 'post_install', '-at_install')
class TestOkfDocumentView(common.TransactionCase):
    """okf-document-view: vyn, verktyget och granskningsjämförelsen."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Concept = cls.env['ai.okf.concept']
        cls.atype = cls.env['ai.artifact.type'].search(
            [('name', '=', 'knowledge')], limit=1)
        if not cls.atype:
            cls.atype = cls.env['ai.artifact.type'].create({
                'name': 'knowledge', 'kind': 'knowledge',
            })
        cls.company = cls.env.company

    def _mk(self, key, summary='En sammanfattning.', title=None,
            source_text=None, okf_links=None, tags=None):
        """Skapa ett koncept direkt via SQL — styr write_date själva.

        `_okf_upsert` försöker producera en embedding (extern provider) och
        sätter write_date till nu; testet behöver kunna styra båda.
        """
        self.env.cr.execute("""
            INSERT INTO ai_okf_concept
                (concept_key, summary, title, source_text, okf_links,
                 scope, status, archived, artifact_type_id,
                 owner_company_id, source_ref, create_date, write_date)
            VALUES (%s, %s, %s, %s, %s::jsonb, 'company', 'stable', false,
                    %s, %s, %s, now(), now())
            RETURNING id
        """, (key, summary, title, source_text,
              json.dumps(okf_links) if okf_links is not None else None,
              self.atype.id, self.company.id, key))
        rec_id = self.env.cr.fetchone()[0]
        if tags:
            for name in tags:
                tag = self.env['ai.okf.tag'].search(
                    [('name', '=', name)], limit=1)
                if not tag:
                    tag = self.env['ai.okf.tag'].create({'name': name})
                self.env.cr.execute("""
                    INSERT INTO ai_okf_concept_tag_rel (concept_id, tag_id)
                    VALUES (%s, %s)
                """, (rec_id, tag.id))
        return self.Concept.browse(rec_id)

    def _doc(self, concept_id):
        """Läs raden ur vyn (doc_path, okf_markdown, needs_review)."""
        self.env.cr.execute("""
            SELECT doc_path, okf_markdown, needs_review
              FROM okf_documents WHERE concept_id = %s
        """, (concept_id,))
        return self.env.cr.fetchone()

    # ── 1. doc_path ────────────────────────────────────────────────────

    def test_doc_path_is_derived_from_concept_key(self):
        """doc_path är docs/<concept_key>.md — inte titeln."""
        rec = self._mk('res.partner,405', title='Kund 405')
        row = self._doc(rec.id)
        self.assertTrue(row, 'konceptet saknas i okf_documents')
        self.assertEqual(row[0], 'docs/res.partner,405.md')

    def test_doc_path_is_stable_across_summary_change(self):
        """En summary-ändring flyttar inte adressen."""
        rec = self._mk('res.partner,406', summary='Före.')
        before = self._doc(rec.id)[0]
        rec.write({'summary': 'Efter — helt annan text.'})
        after = self._doc(rec.id)[0]
        self.assertEqual(before, after)

    # ── 2. okf_markdown ────────────────────────────────────────────────

    def test_markdown_has_frontmatter_and_body(self):
        """Dokumentet börjar med --- och följs av summary + source_text."""
        rec = self._mk('res.partner,407', summary='Sammanfattning här.',
                       title='Kund 407', source_text='Brödtext här.')
        md = self._doc(rec.id)[1]
        self.assertTrue(md.startswith('---\n'), md[:40])
        self.assertIn('title: Kund 407', md)
        self.assertIn('Sammanfattning här.', md)
        self.assertIn('Brödtext här.', md)

    # ── 3. taggar och länkar ───────────────────────────────────────────

    def test_tags_and_links_are_in_the_frontmatter(self):
        """Taggar och länkar syns i frontmattern — länkar som doc_path."""
        rec = self._mk(
            'res.partner,408', summary='Med länkar.',
            okf_links=[{'ref': 'res.partner,409', 'kind': 'reference'}],
            tags=['kund'])
        md = self._doc(rec.id)[1]
        self.assertIn('  - kund', md)
        self.assertIn('  - docs/res.partner,409.md', md)

    # ── 4. needs_review ────────────────────────────────────────────────

    def test_needs_review_is_a_comparison(self):
        """write_date > reviewed_at — satt reviewed_at ger falsk."""
        rec = self._mk('res.partner,410')
        self.assertTrue(self._doc(rec.id)[2], 'utan reviewed_at behövs granskning')
        self.env.cr.execute(
            "UPDATE ai_okf_concept SET reviewed_at = now() + interval '1 day' "
            "WHERE id = %s", (rec.id,))
        self.assertFalse(self._doc(rec.id)[2],
                         'reviewed_at senare än write_date → ingen granskning')
        self.env.cr.execute(
            "UPDATE ai_okf_concept SET write_date = now() + interval '2 day' "
            "WHERE id = %s", (rec.id,))
        self.assertTrue(self._doc(rec.id)[2],
                        'write_date senare än reviewed_at → granskning behövs')

    # ── 5. index på concept_key ────────────────────────────────────────

    def test_single_row_lookup_uses_an_index(self):
        """En enskild rad via concept_key ska inte vara Seq Scan.

        Testdatabasen är tom (0 rader) — då väljer planeraren alltid en Seq
        Scan oavsett index. Vi stänger av seqscan för sessionen så planen
        visar vilken indexväg som FINNS (idx_ai_okf_concept_scope_key eller
        det unika (scope, ägare, concept_key)-indexet).
        """
        rec = self._mk('res.partner,411')
        self.env.cr.execute("SET LOCAL enable_seqscan = off")
        self.env.cr.execute("""
            EXPLAIN SELECT okf_markdown FROM okf_documents
             WHERE concept_key = %s
        """, (rec.concept_key,))
        plan = '\n'.join(r[0] for r in self.env.cr.fetchall())
        self.env.cr.execute("SET LOCAL enable_seqscan = on")
        self.assertIn('concept_key', plan,
                      'doc_path-uppslaget ska gå via index:\n' + plan)
        self.assertTrue(
            'Index Scan' in plan or 'Index Only Scan' in plan
            or 'Bitmap Index Scan' in plan,
            'ingen indexväg i planen:\n' + plan)

    # ── 6. verktyget read_okf_document ─────────────────────────────────

    def test_tool_reads_document_by_doc_path(self):
        """read_okf_document('docs/res.partner,412.md') → Markdown."""
        from odoo.addons.ai_agent_core.core.tools import _tool_read_okf_document
        self._mk('res.partner,412', summary='Läsbar text.',
                 title='Kund 412')
        out = _tool_read_okf_document(self.env, 'docs/res.partner,412.md')
        data = json.loads(out)
        self.assertEqual(data['doc_path'], 'docs/res.partner,412.md')
        self.assertIn('Läsbar text.', data['okf_markdown'])
        self.assertIn('title: Kund 412', data['okf_markdown'])

    def test_tool_follows_a_link(self):
        """Dokument A länkar till B — verktyget läser målet med samma adress."""
        from odoo.addons.ai_agent_core.core.tools import _tool_read_okf_document
        self._mk('res.partner,413', summary='A-text.',
                 okf_links=[{'ref': 'res.partner,414'}])
        self._mk('res.partner,414', summary='B-text.')
        a = json.loads(_tool_read_okf_document(
            self.env, 'docs/res.partner,413.md'))
        self.assertIn('docs/res.partner,414.md', a['okf_markdown'])
        b = json.loads(_tool_read_okf_document(
            self.env, 'docs/res.partner,414.md'))
        self.assertIn('B-text.', b['okf_markdown'])

    def test_tool_accepts_bare_concept_key(self):
        """concept_key utan docs/-prefix och .md fungerar också."""
        from odoo.addons.ai_agent_core.core.tools import _tool_read_okf_document
        self._mk('res.partner,415', summary='Nyckelform.')
        data = json.loads(_tool_read_okf_document(
            self.env, 'res.partner,415'))
        self.assertIn('Nyckelform.', data['okf_markdown'])

    # ── 7. L1-injektionen går fortfarande via _okf_search ──────────────

    def test_injection_still_goes_through_okf_search(self):
        """_build_injection_prompt anropar _okf_search — inte vyn."""
        Coworker = self.env['ai.coworker']
        scope = self.env['ai.memory.scope'].search(
            [('code', '=', 'company')], limit=1)
        if not scope:
            scope = self.env['ai.memory.scope'].create({
                'code': 'company', 'name': 'Company memory'})
        coworker = Coworker.create({
            'name': 'Dokumentvy-injektionstest',
            'memory_scopes': [(6, 0, scope.ids)],
            'memory_level': 'L1',
            'context_injection_enabled': False,
            'use_time_context': False,
            'use_company_info': False,
            'graph_enrichment': False,
            'hybrid_search': True,
            'search_strategy': 'balanced',
        })
        seen = []
        original = type(self.Concept)._okf_search

        def _spy(self_, query, **kw):
            seen.append(query)
            return original(self_, query, **kw)

        with patch.object(type(self.Concept), '_okf_search', _spy):
            coworker._build_injection_prompt(
                user=self.env.user, prompt='dokumentvyterm')
        self.assertTrue(seen, '_build_injection_prompt anropade aldrig _okf_search')
