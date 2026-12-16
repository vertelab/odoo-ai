# -*- coding: utf-8 -*-
"""Tester för embedding-produktion och efterfyllnad (okf-recall-path fas 3).

Täcker fas 1 (metoderna finns och beter sig) och fas 3 (kolumnen blir
levande, efterfyllnad fungerar, markeringen är sanningsenlig).

VARFÖR DESSA TESTER FINNS: hela ändringen handlar om att något SÅG byggt ut
men var tomt i drift. Ett test som bara kontrollerar att koden kör utan
krasch hade inte fångat det — därför kontrollerar dessa tester den faktiska
markeringen (`embedding_state`) och att en efterfyllnad faktiskt ändrar
databasen.
"""

from contextlib import ExitStack as _ExitStack
from datetime import timedelta
from unittest.mock import patch

from odoo.tests import common, tagged

import logging
_logger = logging.getLogger(__name__)



def mock_response(status, payload=None, text=''):
    """Minimal requests-liknande respons för `_embedding_post`-testerna."""
    from unittest.mock import MagicMock
    resp = MagicMock()
    resp.status_code = status
    resp.text = text or ('{"data": []}' if payload is None else str(payload))
    resp.json.return_value = payload
    return resp


@tagged('okf', 'post_install', '-at_install')
class TestEmbeddingProduction(common.TransactionCase):
    """Fas 1 + 3: vektorn ska UPPSTÅ, inte kräva att någon kommer ihåg den."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.ref('base.main_company')
        cls.Concept = cls.env['ai.okf.concept']
        cls.Provider = cls.env['ai.provider']
        cls.atype = cls.env['ai.artifact.type'].search(
            [('name', '=', 'knowledge')], limit=1)
        if not cls.atype:
            cls.atype = cls.env['ai.artifact.type'].create({
                'name': 'knowledge', 'kind': 'knowledge',
            })

    def _fake_vector(self, dim=1024, value=0.1):
        return [value] * dim

    def _patch_embedding(self, vector=None):
        """Mocka BÅDE provider-valet och själva anropet.

        `_okf_cron_backfill_embeddings` gör två saker i tur och ordning:
          1. `_embedding_provider()` — väljer provider (returnerar None i en
             test-DB utan `can_embed`-provider, och då avbryter cronen med
             "ingen provider som kan embedda" INNAN `_get_embedding` nås).
          2. `_get_embedding()` — det faktiska HTTP-anropet.

        Att bara mocka (2) räcker inte: cronen faller på (1). Det var
        därför test_backfill_* FAILade i ren nyinstallation (FYND 2026-09-23).

        Returnerar en context manager som mockar båda.
        """
        from contextlib import ExitStack
        vec = vector if vector is not None else self._fake_vector()
        provider = self.env['ai.provider'].create({
            'name': 'Test-embedding-provider',
            'provider_type': 'bifrost',
            'can_embed': True,
            'api_key': 'test-key',
        })
        stack = ExitStack()
        stack.enter_context(patch.object(
            type(self.env['ai.provider']), '_embedding_provider',
            return_value=provider))
        stack.enter_context(patch.object(
            type(self.env['ai.provider']), '_get_embedding',
            return_value=vec))
        return stack

    # ── fas 1.3/1.3b: metoderna finns och validerar ──

    def test_get_embedding_returns_raw_list(self):
        """`_get_embedding` ska ge en RÅ lista, inte ett langchain-objekt.

        Detta är kärnan i D2: den gamla koden returnerade olika saker i
        olika moduler, vilket gjorde API:et omöjligt att lita på.
        """
        provider = self.Provider.search([('provider_type', '=', 'openai')],
                                        limit=1)
        if not provider:
            self.skipTest('ingen openai-provider i testdatabasen')
        vec = [0.1] * 1024
        payload = {"data": [{"index": 0, "embedding": vec}]}
        with patch.object(type(provider), '_embedding_post',
                          return_value=payload):
            result = provider._get_embedding(model='text-embedding-3-small',
                                             input='test')
        self.assertIsInstance(result, list)
        self.assertEqual(len(result), 1024)
        self.assertEqual(result, vec)

    def test_get_embedding_batch_sorts_by_index(self):
        """Batch-svaret ska sorteras på `index` — ordningen är ett kontrakt.

        Utan sortering kan vektor N hamna på koncept M, vilket är tyst
        datakorruption som är omöjlig att upptäcka i efterhand.
        """
        provider = self.Provider.search([('provider_type', '=', 'openai')],
                                        limit=1)
        if not provider:
            self.skipTest('ingen openai-provider i testdatabasen')
        # Avsiktligt i OORDNING — api:et lovar inte ordningen
        vec_a, vec_b = [0.1] * 1024, [0.2] * 1024
        payload = {"data": [
            {"index": 1, "embedding": vec_b},
            {"index": 0, "embedding": vec_a}]}
        with patch.object(type(provider), '_embedding_post',
                          return_value=payload):
            result = provider._get_embedding_batch(
                model='text-embedding-3-small', inputs=['a', 'b'])
        self.assertEqual(result[0], vec_a)
        self.assertEqual(result[1], vec_b)

    def test_get_embedding_batch_wrong_count_returns_all_none(self):
        """Fel antal vektorer → alla None. Hellre tomt än felkopplat."""
        provider = self.Provider.search([('provider_type', '=', 'openai')],
                                        limit=1)
        if not provider:
            self.skipTest('ingen openai-provider i testdatabasen')
        payload = {"data": [{"index": 0, "embedding": [0.1] * 1024}]}
        with patch.object(type(provider), '_embedding_post',
                          return_value=payload):
            result = provider._get_embedding_batch(
                model='text-embedding-3-small', inputs=['a', 'b', 'c'])
        self.assertEqual(result, [None, None, None])

    def test_embedding_post_returns_body_on_200(self):
        """Ett 200-svar med vektor ska returneras — och anropet göras EN gång.

        Regress (87ada557): returen `return resp.json()` togs bort när
        permanenta HTTP-fel slutade retryas. HTTP 200 föll igenom loopen och
        `raise last_error` kastade TypeError ("exceptions must derive from
        BaseException") — inga vektorer kunde skapas alls.
        """
        provider = self.Provider.search([], limit=1)
        if not provider:
            self.skipTest('ingen provider i testdatabasen')
        vec = [0.1] * 1024
        resp = mock_response(200, {"data": [{"index": 0, "embedding": vec}]})
        with patch('requests.post', return_value=resp) as post:
            data = provider._embedding_post(
                'http://test.invalid/v1/embeddings', {}, {})
        self.assertEqual(post.call_count, 1, '200 ska inte göras om')
        self.assertEqual(data['data'][0]['embedding'], vec)

    def test_embedding_post_retries_429(self):
        """429 är transient: tre försök, sedan fel till anroparen."""
        provider = self.Provider.search([], limit=1)
        if not provider:
            self.skipTest('ingen provider i testdatabasen')
        resp = mock_response(429, None, text='{"error":"rate limit"}')
        with patch('requests.post', return_value=resp) as post, \
                patch('time.sleep'):
            with self.assertRaises(Exception):
                provider._embedding_post(
                    'http://test.invalid/v1/embeddings', {}, {})
        self.assertEqual(post.call_count, 3)

    def test_validate_embedding_rejects_wrong_dimension(self):
        """Fel dimension ska underkännas — annars blir kolumnen korrupt tyst."""
        provider = self.Provider.search([], limit=1)
        if not provider:
            self.skipTest('ingen provider i testdatabasen')
        self.assertTrue(
            provider._validate_embedding(self._fake_vector(1024),
                                         model='text-embedding-3-small',
                                         dim=1024))
        self.assertFalse(
            provider._validate_embedding(self._fake_vector(1536),
                                         model='text-embedding-3-small',
                                         dim=1024))

    # ── fas 3.1/3.2: upsert producerar vektor och märker raden ──

    def test_okf_upsert_without_embedding_arg_sets_state(self):
        """`_okf_upsert` utan `embedding`-arg ska ALLTID sätta en markering.

        Testet kräver inte att en vektor skapas (testmiljön har ingen
        gateway) — det kräver att raden är ärlig om vad som hände. Det är
        skillnaden mellan att veta och att gissa.
        """
        with patch.object(type(self.env['ai.okf.concept']),
                          '_produce_embedding',
                          return_value=(self._fake_vector(), 'ready')):
            concept = self.Concept._okf_upsert(
                artifact_type=self.atype,
                concept_key='test.embedding.ready',
                summary='Testkoncept för vektormarkering',
                title='Testkoncept',
                owner_company_id=self.company.id,
            )
        self.assertEqual(concept.embedding_state, 'ready')
        self.assertIsNotNone(concept.embedding)

    def test_okf_upsert_marks_pending_when_provider_fails(self):
        """Provider utan svar → 'pending' (inte en tyst tom rad).

        Poängen är ärligheten: en rad utan vektor ska SÄGA att den saknar
        vektor. Tidigare blev `embedding` tyst None utan att någon kunde
        skilja "aldrig försökt" från "försökte och misslyckades".
        """
        with patch.object(type(self.env['ai.provider']), '_get_embedding',
                          return_value=None):
            concept = self.Concept._okf_upsert(
                artifact_type=self.atype,
                concept_key='test.embedding.pending',
                summary='Koncept utan tillgänglig provider',
                title='Pending-koncept',
                owner_company_id=self.company.id,
            )
        self.assertEqual(concept.embedding_state, 'pending')
        self.assertFalse(concept.embedding)

    def test_explicit_wrong_dimension_marks_failed(self):
        """Explicit vektor med fel dimension → 'failed' + ingen vektor sparas."""
        provider = self.Provider.search([], limit=1)
        if not provider:
            self.skipTest('ingen provider i testdatabasen')
        concept = self.Concept._okf_upsert(
            artifact_type=self.atype,
            concept_key='test.embedding.failed',
            summary='Koncept med felaktig vektor',
            title='Failed-koncept',
            owner_company_id=self.company.id,
            embedding=self._fake_vector(1536),
        )
        self.assertEqual(concept.embedding_state, 'failed')
        self.assertFalse(concept.embedding)

    def test_empty_summary_marks_skipped(self):
        """Ingen text att vektorisera → 'skipped', inte 'failed'."""
        concept = self.Concept._okf_upsert(
            artifact_type=self.atype,
            concept_key='test.embedding.skipped',
            summary='',
            title='',
            owner_company_id=self.company.id,
        )
        self.assertEqual(concept.embedding_state, 'skipped')


@tagged('okf', 'post_install', '-at_install')
class TestEmbeddingBackfill(common.TransactionCase):
    """Fas 3.3/3.5: efterfyllnaden ska vara idempotent och sanningsenlig."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.ref('base.main_company')
        cls.Concept = cls.env['ai.okf.concept']
        cls.atype = cls.env['ai.artifact.type'].search(
            [('name', '=', 'knowledge')], limit=1)
        if not cls.atype:
            cls.atype = cls.env['ai.artifact.type'].create({
                'name': 'knowledge', 'kind': 'knowledge',
            })

    def _patch_embedding(self, vector=None):
        """Mocka BÅDE provider-valet och själva anropet.

        `_okf_cron_backfill_embeddings` gör två saker i tur och ordning:
          1. `_embedding_provider()` — väljer provider (returnerar None i en
             test-DB utan `can_embed`-provider, och då avbryter cronen med
             "ingen provider som kan embedda" INNAN `_get_embedding` nås).
          2. `_get_embedding()` — det faktiska HTTP-anropet.

        Att bara mocka (2) räcker inte: cronen faller på (1). Det var
        därför test_backfill_* FAILade i ren nyinstallation (FYND 2026-09-23).
        """
        from contextlib import ExitStack
        vec = vector if vector is not None else [0.1] * 1024
        # OBS: providern måste vara TRUTHY. `browse()` utan id är ett tomt
        # recordset = falsy, och cronen gör `if not provider: return 0` —
        # mocken skulle då tysta testet i stället för att driva det.
        # En riktig (men overifierad) provider-rad duger: _get_embedding
        # är ändå mockad, så ingen HTTP-trafik sker.
        provider = self.env['ai.provider'].create({
            'name': 'Test-embedding-provider',
            'provider_type': 'bifrost',
            'can_embed': True,
            'api_key': 'test-key',
        })
        stack = ExitStack()
        stack.enter_context(patch.object(
            type(self.env['ai.provider']), '_embedding_provider',
            return_value=provider))
        stack.enter_context(patch.object(
            type(self.env['ai.provider']), '_get_embedding',
            return_value=vec))
        # Efterfyllnaden kör batch-vägen först (okf-embedding-backfill-batch
        # D2). Utan denna mock skulle den föreslås att gå på riktiga
        # nätverket — och falla tillbaka på `_get_embedding`-mocken.
        stack.enter_context(patch.object(
            type(self.env['ai.provider']), '_get_embedding_batch',
            side_effect=lambda *a, **kw: [vec] * len(kw.get('inputs') or [])))
        return stack

    def test_backfill_fills_pending_and_clears_marker(self):
        """En 'pending'-rad ska få sin vektor ifylld på SAMMA rad (fas 3.5).

        (Före 2026-10-26 skapades en ny version eftersom raderna var
        ADD-only. Nu är konceptet en spegel — vektorn skrivs in direkt.)
        """
        concept = self.Concept.create({
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': 'test.backfill.fills',
            'title': 'Backfill-koncept',
            'summary': 'Text som ska vektoriseras av cron',
            'owner_company_id': self.company.id,
            'embedding_state': 'pending',
        })

        with self._patch_embedding([0.5] * 1024):
            filled = self.env['ai.okf.concept']._okf_cron_backfill_embeddings(
                batch_size=50)

        self.assertGreaterEqual(filled, 1)
        rows = self.Concept.search([
            ('concept_key', '=', 'test.backfill.fills'),
            ('scope', '=', 'company'),
        ])
        self.assertEqual(len(rows), 1, 'ingen ny rad ska skapas')
        concept.invalidate_recordset()
        self.assertIsNotNone(concept.embedding)
        self.assertEqual(concept.embedding_state, 'ready')

    def test_backfill_does_not_touch_ready_rows(self):
        """En 'ready'-rad ska aldrig röras (fas 3.3).

        Immutabilitet + ADD-only gör detta extra viktigt: en felaktig
        efterfyllnad skulle annars skapa oändliga versioner av oförändrade
        koncept.
        """
        self.Concept.create({
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': 'test.backfill.idempotent',
                        'title': 'Redan klar',
            'summary': 'Ska inte röras',
            'owner_company_id': self.company.id,
            'embedding_state': 'ready',
            'embedding': [0.2] * 1024,
        })

        before = self.Concept.search_count([
            ('concept_key', '=', 'test.backfill.idempotent')])
        with self._patch_embedding([0.9] * 1024):
            self.env['ai.okf.concept']._okf_cron_backfill_embeddings(batch_size=50)
        after = self.Concept.search_count([
            ('concept_key', '=', 'test.backfill.idempotent')])
        self.assertEqual(before, after, 'en klar rad ska inte röras')

    def test_backfill_leaves_pending_when_provider_fails(self):
        """Provider utan svar → raden förblir 'pending'.

        Skillnaden är viktig: 'pending' betyder "försök igen", 'failed'
        betyder "något är fel, titta på det". Och eftersom rader är
        Ett misslyckande får ALDRIG skriva en tom vektor.
        """
        concept = self.Concept.create({
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': 'test.backfill.stays_pending',
                        'title': 'Försök igen',
            'summary': 'Providern svarar inte just nu',
            'owner_company_id': self.company.id,
            'embedding_state': 'pending',
        })

        with _ExitStack() as stack:
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_embedding_provider',
                return_value=self.env['ai.provider'].create({
                    'name': 'Test-embedding-provider-fail',
                    'provider_type': 'bifrost',
                    'can_embed': True,
                    'api_key': 'test-key',
                })))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding',
                return_value=None))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding_batch',
                side_effect=lambda *a, **kw: [None] * len(kw.get('inputs') or [])))
            self.env['ai.okf.concept']._okf_cron_backfill_embeddings(batch_size=50)

        concept.invalidate_recordset()
        self.assertEqual(concept.embedding_state, 'pending')
        self.assertFalse(concept.embedding)
        # Ingen vektor skrevs av ett misslyckat försök
        self.assertEqual(
            self.Concept.search_count([
                ('concept_key', '=', 'test.backfill.stays_pending')]), 1)

    def test_backfill_marks_skipped_for_empty_text(self):
        """Rad utan text → 'skipped' (inte evig 'pending'-loop)."""
        concept = self.Concept.create({
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': 'test.backfill.empty_text',
                        'title': '',
            'summary': '',
            'owner_company_id': self.company.id,
            'embedding_state': 'pending',
        })

        with self._patch_embedding([0.1] * 1024):
            self.env['ai.okf.concept']._okf_cron_backfill_embeddings(batch_size=50)

        concept.invalidate_recordset()
        self.assertEqual(concept.embedding_state, 'skipped')

    # ── okf-embedding-backfill-batch ──

    def test_backfill_uses_one_batch_call(self):
        """20 väntande koncept ska ge ETT batch-anrop, inte 20.

        Mätt i drift: efterfyllnaden tog 35 s för 20 rader (ett anrop per
        koncept). Samma 20 texter i ett anrop är ~0,5 s.
        """
        from contextlib import ExitStack
        vec = [0.4] * 1024
        keys = ['test.batch_call.%02d' % i for i in range(20)]
        for key in keys:
            self.Concept.create({
                'artifact_type_id': self.atype.id,
                'scope': 'company',
                'concept_key': key,
                'title': 'Batch',
                'summary': 'Text ' + key,
                'owner_company_id': self.company.id,
                'embedding_state': 'pending',
            })
        provider = self.env['ai.provider'].create({
            'name': 'Test-batch-provider',
            'provider_type': 'bifrost',
            'can_embed': True,
            'api_key': 'test-key',
        })
        calls = []

        def fake_batch(*a, **kw):
            inputs = kw.get('inputs') or []
            calls.append(len(inputs))
            return [vec] * len(inputs)

        with ExitStack() as stack:
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_embedding_provider',
                return_value=provider))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding_batch',
                side_effect=fake_batch))
            filled = self.env['ai.okf.concept']._okf_cron_backfill_embeddings(
                batch_size=20)

        self.assertEqual(len(calls), 1, 'ett batch-anrop för tjugo texter')
        self.assertEqual(calls[0], 20)
        self.assertGreaterEqual(filled, 20)

    def test_backfill_skips_superseded_rows(self):
        """En superseded-rad får inte äta kön (id lägre än alla aktuella)."""
        old = self.Concept.create({
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': 'test.backfill.old_superseded',
            'title': 'Gammal rad',
            'summary': 'Ska inte plockas upp',
            'owner_company_id': self.company.id,
            'embedding_state': 'pending',
        })
        # `superseded` ligger utanför Selection (det sattes före 2026-10-26),
        # så värdet kan bara finnas i data som skrivits direkt i SQL. Testet
        # skriver därför samma sak.
        self.env.cr.execute(
            "UPDATE ai_okf_concept SET status = 'superseded' WHERE id = %s",
            [old.id])
        self.env.invalidate_all()
        new = self.Concept.create({
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': 'test.backfill.actual_after_old',
            'title': 'Aktuell rad',
            'summary': 'Ska plockas upp',
            'owner_company_id': self.company.id,
            'embedding_state': 'pending',
        })
        with self._patch_embedding([0.3] * 1024):
            filled = self.env['ai.okf.concept']._okf_cron_backfill_embeddings(
                batch_size=20)
        old.invalidate_recordset()
        new.invalidate_recordset()
        self.assertGreaterEqual(filled, 1)
        self.assertEqual(new.embedding_state, 'ready')
        self.assertEqual(old.embedding_state, 'pending',
                         'superseded-raden ska inte röras av efterfyllnaden')

    def test_backfill_stops_on_rate_limit(self):
        """En 429 avbryter körningen — inga fler anrop i samma tick."""
        from contextlib import ExitStack
        self.Concept.create({
            'artifact_type_id': self.atype.id,
            'scope': 'company',
            'concept_key': 'test.backfill.rate_limited.1',
            'title': 'Limit 1',
            'summary': 'Text',
            'owner_company_id': self.company.id,
            'embedding_state': 'pending',
        })
        provider = self.env['ai.provider'].create({
            'name': 'Test-ratelimit-provider',
            'provider_type': 'bifrost',
            'can_embed': True,
            'api_key': 'test-key',
        })
        calls = []

        def fake_batch(*a, **kw):
            calls.append(1)
            return [None] * len(kw.get('inputs') or [])

        with ExitStack() as stack:
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_embedding_provider',
                return_value=provider))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding_batch',
                side_effect=fake_batch))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_embedding_rate_limited',
                return_value=True))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding',
                side_effect=AssertionError(
                    'per-koncept-anrop ska inte goras nar kvoten ar slut')))
            self.env['ai.okf.concept']._okf_cron_backfill_embeddings(
                batch_size=20)

        self.assertEqual(len(calls), 1,
                         'enbart det inledande batch-anropet')

    # ── batchstorleken är konfigurerbar (cron anropar utan argument) ──

    def test_backfill_default_batch_is_the_embed_cap(self):
        """Utan argument ska efterfyllnaden ta samma tak som ett batch-anrop.

        `cron.task._run` gör `method()` — utan argument — så defaulten är
        den enda ratten. 20 per 30 min räckte inte för 13 000 väntande.
        """
        from odoo.addons.ai_agent_core.models.ai_okf_concept import (
            OKF_EMBED_BATCH_MAX)
        self.assertEqual(self.Concept._okf_backfill_batch_size(),
                         OKF_EMBED_BATCH_MAX)

    def test_backfill_batch_size_is_capped_and_configurable(self):
        """Systemparametern kan sänka takten men inte höja över chunk-taket."""
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('ai_agent_core.okf_backfill_batch_size', '7')
        self.assertEqual(self.Concept._okf_backfill_batch_size(), 7)
        ICP.set_param('ai_agent_core.okf_backfill_batch_size', '10000')
        self.assertEqual(self.Concept._okf_backfill_batch_size(), 64)
        ICP.set_param('ai_agent_core.okf_backfill_batch_size', 'nonsense')
        self.assertEqual(self.Concept._okf_backfill_batch_size(), 64)
        ICP.set_param('ai_agent_core.okf_backfill_batch_size', '0')
        self.assertEqual(self.Concept._okf_backfill_batch_size(), 1)

    def test_backfill_without_argument_uses_the_default_window(self):
        """Ett anrop utan argument plockar upp standardfönstret (64)."""
        from contextlib import ExitStack
        vec = [0.25] * 1024
        for i in range(64):
            self.Concept.create({
                'artifact_type_id': self.atype.id,
                'scope': 'company',
                'concept_key': 'test.default_window.%02d' % i,
                'title': 'Default',
                'summary': 'Text %d' % i,
                'owner_company_id': self.company.id,
                'embedding_state': 'pending',
            })
        provider = self.env['ai.provider'].create({
            'name': 'Test-default-window-provider',
            'provider_type': 'bifrost',
            'can_embed': True,
            'api_key': 'test-key',
        })
        sizes = []

        def fake_batch(*a, **kw):
            inputs = kw.get('inputs') or []
            sizes.append(len(inputs))
            return [vec] * len(inputs)

        with ExitStack() as stack:
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_embedding_provider',
                return_value=provider))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding_batch',
                side_effect=fake_batch))
            filled = self.env['ai.okf.concept']._okf_cron_backfill_embeddings()

        self.assertGreaterEqual(filled, 64)
        self.assertEqual(sizes, [64], 'ett batch-anrop med standardfönstret')

    # ── en avvisad batch delas i halvor i stället för per koncept ──

    def test_backfill_halves_a_rejected_batch(self):
        """64 texter avvisas → 32 → 16 → 8 … tills det går igenom.

        FYND 2026-12-15 i drift: mistral-embed svarar HTTP 400 "Too many
        tokens overall, split into more batches." på 64 texter. Den gamla
        vägen föll tillbaka på ett anrop PER KONCEPT (64 anrop i rad) och
        18 hann igenom innan 429. Nu delas batchen i halvor.
        """
        from contextlib import ExitStack
        vec = [0.15] * 1024
        for i in range(64):
            self.Concept.create({
                'artifact_type_id': self.atype.id,
                'scope': 'company',
                'concept_key': 'test.halve.%02d' % i,
                'title': 'Halv',
                'summary': 'Text %d' % i,
                'owner_company_id': self.company.id,
                'embedding_state': 'pending',
            })
        provider = self.env['ai.provider'].create({
            'name': 'Test-halve-provider',
            'provider_type': 'bifrost',
            'can_embed': True,
            'api_key': 'test-key',
        })
        sizes = []

        def fake_batch(*a, **kw):
            inputs = kw.get('inputs') or []
            sizes.append(len(inputs))
            if len(inputs) > 16:
                # Samma svar som `_get_embedding_batch` ger när providern
                # avvisar: den sväljer felet och returnerar [None] * n.
                # En lista av None är TRUTHY — därför måste halvningen
                # jämföra innehållet, inte bara längden.
                return [None] * len(inputs)
            return [vec] * len(inputs)

        with ExitStack() as stack:
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_embedding_provider',
                return_value=provider))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding_batch',
                side_effect=fake_batch))
            stack.enter_context(patch.object(
                type(self.env['ai.provider']), '_get_embedding',
                side_effect=AssertionError('ska inte falla till per koncept')))
            filled = self.env['ai.okf.concept']._okf_cron_backfill_embeddings()

        self.assertGreaterEqual(filled, 64)
        self.assertIn(16, sizes, 'halvningen ska nå 16')
        self.assertNotIn(1, sizes, 'aldrig per koncept när halvningen räcker')
        # Efter första lyckade 16 ska nästa chunk börja på 16, inte 64.
        self.assertEqual(sizes[-1], 16)


@tagged('okf', 'post_install', '-at_install')
class TestEmbeddingFallbackChain(common.TransactionCase):
    """embedding-fallback: prioriterad lista, breaker per modell, 402 vidare.

    Mätt 2026-12-16: mistral-embed svarade HTTP 402 (kvot slut) 11 105 gånger
    på ett dygn och kön stod still — trots att två andra modeller gav exakt
    1024 dimensioner och svarade 200.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Provider = cls.env['ai.provider']

    def _provider(self, models=None, model=None):
        vals = {
            'name': 'Test-chain-provider',
            'provider_type': 'bifrost',
            'can_embed': True,
            'api_key': 'test-key',
            'base_url': 'http://test.invalid/v1',
        }
        if models is not None:
            vals['embedding_models'] = models
        if model is not None:
            vals['embedding_model'] = model
        provider = self.Provider.create(vals)
        # Breaker-tabellen är processglobal — rensa den här raden så ett
        # tidigare test inte påverkar.
        from odoo.addons.ai_agent_core.models import ai_provider as mod
        for key in [k for k in mod._EMBED_BREAKER if k[0] == provider.id]:
            mod._EMBED_BREAKER.pop(key, None)
        return provider

    def _vec(self, dim=1024, value=0.1):
        return [value] * dim

    def _payload(self, vec):
        return {"data": [{"index": 0, "embedding": vec}]}

    def _post_side_effect(self, responses):
        """`_embedding_post`-mock som svarar per modell i payloaden."""
        def fake(url, payload, headers, timeout=None):
            model = payload['model']
            status = responses.get(model)
            if status == 200:
                return self._payload(self._vec())
            raise ValueError('HTTP %s: nope' % status)
        return fake

    # ── 1.1–1.3: fältet och kedjan ──

    def test_embedding_models_field_exists(self):
        provider = self._provider(models='a,b')
        self.assertEqual(provider.embedding_models, 'a,b')

    def test_effective_model_reads_first_of_chain(self):
        provider = self._provider(models='a,b', model='gammal')
        self.assertEqual(provider._effective_embedding_model(), 'a')

    def test_effective_model_falls_back_to_single_field(self):
        provider = self._provider(model='gammal')
        self.assertEqual(provider._effective_embedding_model(), 'gammal')

    def test_chain_trims_and_drops_empty(self):
        provider = self._provider(models='a, b ,,c')
        self.assertEqual(provider._embedding_model_chain(), ['a', 'b', 'c'])

    def test_chain_empty_uses_embedding_model(self):
        provider = self._provider(model='mistral/mistral-embed')
        self.assertEqual(provider._embedding_model_chain(),
                         ['mistral/mistral-embed'])

    # ── 2.1: _get_embedding prövar kedjan ──

    def test_get_embedding_falls_through_402_to_next_model(self):
        provider = self._provider(models='first,b')
        calls = []
        fake = self._post_side_effect({'first': 402, 'b': 200})

        def spy(url, payload, headers, timeout=None):
            calls.append(payload['model'])
            return fake(url, payload, headers, timeout)

        with patch.object(type(provider), '_embedding_post',
                          side_effect=spy):
            result = provider._get_embedding(input='hej')
        self.assertEqual(result, self._vec())
        self.assertEqual(calls, ['first', 'b'])

    def test_get_embedding_first_model_answers_no_second_call(self):
        provider = self._provider(models='first,b')
        calls = []
        fake = self._post_side_effect({'first': 200, 'b': 200})

        def spy(url, payload, headers, timeout=None):
            calls.append(payload['model'])
            return fake(url, payload, headers, timeout)

        with patch.object(type(provider), '_embedding_post',
                          side_effect=spy):
            result = provider._get_embedding(input='hej')
        self.assertEqual(result, self._vec())
        self.assertEqual(calls, ['first'])

    # ── 2.2: batch — 400 är batchstorlek, inte modellen ──

    def test_batch_400_does_not_trip_breaker(self):
        provider = self._provider(models='a,b')
        with patch.object(type(provider), '_embedding_post',
                          side_effect=ValueError('HTTP 400: too many tokens')):
            result = provider._get_embedding_batch(inputs=['x', 'y'])
        self.assertEqual(result, [None, None])
        self.assertFalse(provider._embedding_breaker_active('a'))
        self.assertFalse(provider._embedding_breaker_active('b'))

    def test_batch_402_trips_breaker_and_tries_next(self):
        provider = self._provider(models='a,b')

        def fake(url, payload, headers, timeout=None):
            if payload['model'] == 'a':
                raise ValueError('HTTP 402: quota')
            return {"data": [{"index": 0, "embedding": self._vec()},
                             {"index": 1, "embedding": self._vec()}]}

        with patch.object(type(provider), '_embedding_post',
                          side_effect=fake):
            result = provider._get_embedding_batch(inputs=['x', 'y'])
        self.assertEqual(len(result), 2)
        self.assertTrue(all(result))
        self.assertTrue(provider._embedding_breaker_active('a'))
        self.assertFalse(provider._embedding_breaker_active('b'))

    # ── 2.3: alla uttömda → None ──

    def test_all_models_rejected_returns_none(self):
        provider = self._provider(models='a,b')
        with patch.object(type(provider), '_embedding_post',
                          side_effect=ValueError('HTTP 402: quota')):
            with self.assertLogs('odoo.addons.ai_agent_core.models.ai_provider',
                                 level='WARNING') as logs:
                result = provider._get_embedding(input='hej')
        self.assertIsNone(result)
        self.assertTrue(any('tried=a, b' in line for line in logs.output),
                        logs.output)

    # ── 3.1–3.2: breaker per modell ──

    def test_breaker_trip_and_expiry(self):
        provider = self._provider(models='a,b')
        provider._embedding_breaker_trip('a', 402)
        self.assertTrue(provider._embedding_breaker_active('a'))
        from odoo import fields
        from odoo.addons.ai_agent_core.models import ai_provider as mod
        key = (provider.id, 'a')
        mod._EMBED_BREAKER[key] = fields.Datetime.now() - timedelta(seconds=1)
        self.assertFalse(provider._embedding_breaker_active('a'))

    def test_breaker_skips_model_without_calling_it(self):
        provider = self._provider(models='a,b')
        provider._embedding_breaker_trip('a', 402)
        calls = []
        fake = self._post_side_effect({'a': 200, 'b': 200})

        def spy(url, payload, headers, timeout=None):
            calls.append(payload['model'])
            return fake(url, payload, headers, timeout)

        with patch.object(type(provider), '_embedding_post',
                          side_effect=spy):
            result = provider._get_embedding(input='hej')
        self.assertEqual(result, self._vec())
        self.assertEqual(calls, ['b'], 'a ska inte anropas under breaker')

    # ── 4.1–4.2: 402 permanent, 429 retryas ──

    def test_embedding_post_402_raises_without_retry(self):
        provider = self._provider()
        resp = mock_response(402, None, text='{"error":"quota"}')
        with patch('requests.post', return_value=resp) as post, \
                patch('time.sleep'):
            with self.assertRaises(Exception):
                provider._embedding_post(
                    'http://test.invalid/v1/embeddings', {}, {})
        self.assertEqual(post.call_count, 1)

    # ── 5.1–5.2: dimensionen ──

    def test_dimensions_sent_only_for_truncating_models(self):
        provider = self._provider()
        p3 = provider._embedding_payload('opencode-go3/text-embedding-3-small',
                                         'x', 1024)
        self.assertEqual(p3.get('dimensions'), 1024)
        pm = provider._embedding_payload('mistral/mistral-embed', 'x', 1024)
        self.assertNotIn('dimensions', pm)

    def test_wrong_dimension_rejected_and_chain_continues(self):
        provider = self._provider(models='a,b')

        def fake(url, payload, headers, timeout=None):
            if payload['model'] == 'a':
                return self._payload(self._vec(1536))
            return self._payload(self._vec(1024))

        with patch.object(type(provider), '_embedding_post',
                          side_effect=fake):
            result = provider._get_embedding(input='hej')
        self.assertEqual(len(result), 1024)
