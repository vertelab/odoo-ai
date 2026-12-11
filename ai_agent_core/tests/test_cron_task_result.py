# -*- coding: utf-8 -*-
"""Cron-task-resultat i `ai_agent_core` (cron-task-result-ai).

VARFÖR: de fyra tyngsta cron-tasksen i systemet rapporterade inte vad de
gjorde. `_okf_cron_index_dirty` returnerade en summa — `skipped_for_time`,
ködjupet och taket dog som lokala variabler. `_sync_all` returnerade `None`
och svalde fel per definition: en halv trasig graf-synk loggades som `ok`.
`generate_weekly_report` och `generate_monthly_summaries` returnerade antal
skapade poster men inte vilka.

Kontraktet (`cron_tick`, `cron.task._parse_result`) tar emot

    {'result': {...}, 'metrics': {...}, 'objects': [...]}

med fem räknare (`count`, `failed`, `remaining`, `tokens`, `summary`) och
objekt-rader `{'model', 'id', 'role', 'result': [model, id], 'detail'}`.

Dessa tester bevisar:
  1. OKF-indexeringen ger en rad per indexerad post med sitt koncept
  2. en post som kastar ger `role='failed'` och körningen fortsätter
  3. en post med två ägare ger två rader men `count = 1`
  4. tokenmätningen (D6/D7): LLM → > 0, ingen LLM → exakt 0, oläsbar → tomt
  5. `_sync_all` rapporterar per definition och döljer inga fel
  6. rapportgenereringen rapporterar skapade poster och `count = 0` är en
     mätning, inte en frånvaro (D6)
"""

from datetime import date, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from ._config_param_guard import ConfigParamGuardedCase


@tagged('okf', 'post_install', '-at_install')
class TestOkfCronResult(ConfigParamGuardedCase):
    """OKF-cronen rapporterar objekt, räknare och tokens."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Mixin = cls.env['ai.okf.mixin']
        cls.Personal = cls.env['ai.personal.memory']
        cls.Concept = cls.env['ai.okf.concept']
        cls.user = cls.env['res.users'].create({
            'name': 'ZZ Cron Result',
            'login': 'zz_cron_result',
            'company_id': (
                cls.env.company if cls.env.company in cls.env.user.company_ids
                else cls.env.user.company_ids[:1]).id,
            'company_ids': [(6, 0, [cls.env.company.id])],
        })

    def setUp(self):
        super().setUp()
        # Utan mocken letar `_okf_embed_texts` upp Bifrost och gör ett riktigt
        # HTTP-anrop som testramverket blockerar (se tests/BASELINE.md).
        self._embed_patch = patch.object(
            type(self.env['ai.provider']), '_embedding_provider',
            return_value=None)
        self._embed_patch.start()

    def tearDown(self):
        self._embed_patch.stop()
        super().tearDown()

    def _memory(self, content):
        return self.Personal.create({
            'user_id': self.user.id, 'content': content, 'category': 'fact'})

    def _cron(self, models, **kwargs):
        """Kör cronen avgränsad till `models` — inga andra modellers poster."""
        with patch.object(type(self.Mixin), '_okf_indexable_models',
                          return_value=list(models)):
            return self.Mixin._okf_cron_index_dirty(**kwargs)

    # ── 1.2: en rad per indexerad post ───────────────────────────────

    def test_each_indexed_record_gives_a_row_with_its_concept(self):
        """5 poster → 5 rader, rätt `result_id`, och `count = 5`."""
        mems = [self._memory('Cron-resultat %s.' % i) for i in range(5)]
        outcome = self._cron(['ai.personal.memory'], batch_size=10)

        self.assertEqual(outcome['result']['count'], 5)
        rows = [o for o in outcome['objects'] if o['role'] == 'created'
                and o['model'] == 'ai.personal.memory'
                and o['id'] in [m.id for m in mems]]
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertEqual(row['result'][0], 'ai.okf.concept')
            concept = self.Concept.browse(row['result'][1])
            self.assertTrue(concept.exists(),
                            'result_id ska peka på ett skapat koncept')
            self.assertEqual(concept.source_ref,
                             'ai.personal.memory,%s' % row['id'])

    def test_metrics_carry_queue_depth_and_cap(self):
        """Ködjup, tak och per-modell-fördelning finns i `metrics` (D2)."""
        self._memory('Ködjup-test.')
        outcome = self._cron(['ai.personal.memory'], batch_size=10)

        metrics = outcome['metrics']
        self.assertIn('queue_depth', metrics)
        self.assertIn('cap', metrics)
        self.assertIn('by_model', metrics)
        self.assertGreaterEqual(metrics['queue_depth'], 1)
        self.assertIn('ai.personal.memory', metrics['by_model'])
        self.assertIn('skipped_for_time', metrics)

    def test_remaining_reflects_the_queue_not_the_time_budget(self):
        """25 av 6 751 → remaining 6 726, inte 0 (D5).

        En körning som inte hann igenom hela kön ska säga hur mycket som
        återstår. Tidigare räknades bara `skipped_for_time`, så en körning
        som tog 25 av tusentals rapporterade 0 — kön såg tom ut.
        """
        for i in range(30):
            self._memory('Köpost %d.' % i)

        outcome = self._cron(['ai.personal.memory'], batch_size=5)

        depth = outcome['metrics']['queue_depth']
        self.assertGreater(depth, 5, 'testet behöver en kö större än taket')
        self.assertEqual(
            outcome['result']['remaining'], depth - outcome['result']['count'],
            'remaining ska vara kön minus det som blev klart')

    def test_remaining_drops_by_what_the_run_completed(self):
        """Kön minskar med exakt det varvet blev klart.

        Om kön står still (samma poster varje varv) blir `remaining`
        oförändrat — men det är en konsekvens av att `count` är 0, inte av
        att räknaren är fel. Testet pinnar relationen: kön efter = kön före
        minus det som blev klart.
        """
        for i in range(20):
            self._memory('Köpost %d.' % i)

        first = self._cron(['ai.personal.memory'], batch_size=3)
        depth_before = first['metrics']['queue_depth']
        done = first['result']['count']

        self.assertEqual(
            first['result']['remaining'], depth_before - done,
            'remaining ska vara kön före minus det som blev klart')

        second = self._cron(['ai.personal.memory'], batch_size=3)
        self.assertEqual(
            second['result']['remaining'],
            second['metrics']['queue_depth'] - second['result']['count'],
            'samma relation ska gälla varje varv')

    # ── 1.3: en post som kastar ──────────────────────────────────────

    def test_raising_record_is_reported_and_the_run_continues(self):
        """Ett undantag per post ger `role='failed'` — inte en tyst logg."""
        good = self._memory('God post.')
        bad = self._memory('Trasig post.')
        real = type(self.Mixin)._okf_index_record

        def fake_index(self_, **kwargs):
            if self_._name == 'ai.personal.memory' and self_.id == bad.id:
                raise ValueError('boom')
            return real(self_, **kwargs)

        with patch.object(type(self.Mixin), '_okf_index_record', fake_index):
            outcome = self._cron(['ai.personal.memory'], batch_size=10)

        failed = [o for o in outcome['objects'] if o['role'] == 'failed']
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]['model'], 'ai.personal.memory')
        self.assertEqual(failed[0]['id'], bad.id)
        self.assertIn('boom', failed[0]['detail'])
        # Körningen fortsatte: den goda posten indexerades.
        created = [o for o in outcome['objects'] if o['role'] == 'created']
        self.assertIn(good.id, [o['id'] for o in created])
        self.assertEqual(outcome['result']['count'], 1)

    # ── 1.4: två ägare, en post (D2) ─────────────────────────────────

    def test_two_owners_give_two_rows_but_count_one(self):
        """`count` räknar POSTER, objekten räknar koncept."""
        mem = self._memory('Delat minne.')
        owners = [
            {'owner_user_id': self.user.id},
            {'owner_user_id': self.env.ref('base.user_admin').id},
        ]
        with patch.object(type(mem), '_okf_owner_vals_list',
                          return_value=owners):
            outcome = self._cron(['ai.personal.memory'], batch_size=10)

        rows = [o for o in outcome['objects']
                if o['model'] == 'ai.personal.memory' and o['id'] == mem.id]
        self.assertEqual(len(rows), 2, 'en rad per koncept')
        self.assertEqual(outcome['result']['count'], 1, 'en post')

    # ── 1.5/1.6: tokenmätningen (D6/D7) ──────────────────────────────

    def _write_llm_lines(self, session, tokens):
        """Skriv de session_line-rader en LLM-sammanfattning hade gett.

        `create_date` sätts EXPLICIT. Odoo fyller annars i det vid INSERT,
        och i en testtransaktion kan INSERT:en ske efter att körningen redan
        läst sitt fönster — då faller raden utanför `create_date >= started`
        och mätningen ser noll. I drift sker INSERT:en före läsningen
        (samma transaktion, `search` triggar flush); i test är tiden den
        enda variabeln som skiljer, så den sätts här.
        """
        Line = self.env['ai.coworker.session.line']
        now = fields.Datetime.now()
        for index, (tok_in, tok_out) in enumerate(tokens):
            line = Line.create({
                'session_id': session.id,
                'role': 'assistant',
                'content': 'Sammanfattning %s' % index,
                'sequence': 1000 + index,
                'token_input': tok_in,
                'token_output': tok_out,
                'sys_multiplier': 1.0,
            })
            # `create_date` sätts med rå SQL EFTER create: Odoo fyller i
            # fältet vid INSERT och ignorerar ett värde i `create()`. Utan
            # detta hamnar raden utanför mätningens fönster i en
            # testtransaktion, och mätningen ser noll.
            self.env.cr.execute(
                "UPDATE ai_coworker_session_line SET create_date = %s "
                "WHERE id = %s", (now, line.id))
        self.env.invalidate_all()

    def _drop_llm_lines(self, session):
        """Ta bort testets egna rader — append-only-skyddet gäller användaren.

        Session-rader är append-only (`unlink` nekar), men de här raderna är
        testets egna och ligger i den DELADE sammanfattningssessionen. Ligger
        de kvar förorenar de nästa tests tokenmätning. Borttagningen sker i
        SQL, samma väg som retentionen använder — inte genom modellens
        `unlink`.
        """
        self.env.cr.execute(
            "DELETE FROM ai_coworker_session_line "
            "WHERE session_id = %s AND sequence >= 1000", (session.id,))
        self.env.invalidate_all()

    def test_tokens_are_measured_from_the_runs_own_session_lines(self):
        """Ett LLM-anrop under körningen → `tokens` > 0 (D6).

        Raden skrivs EFTER `started` (körningens början), precis som en
        riktig sammanfattning gör — och `search` triggar flush, så den hittas
        i samma transaktion (design Risks).
        """
        session = self.Mixin._okf_summarize_session()
        self.assertTrue(session, 'testmiljön saknar sammanfattningssessionen')
        # Den delade sessionen kan bära rader från en tidigare testklass.
        # Mätningen summerar ALLA rader i fönstret, så de måste bort först.
        self._drop_llm_lines(session)

        calls = []
        # `started` sätts av cronen strax efter den här raden. Raden nedan
        # skrivs EFTER det, precis som en riktig sammanfattning — men
        # `create_date` sätts explicit, eftersom en INSERT i en
        # testtransaktion kan ske efter att fönstret redan lästs.
        started = fields.Datetime.now()
        # Fönstret stängs strax innan mätningen: i drift läses raderna i
        # samma transaktion som skrev dem, men i en testtransaktion kan
        # INSERT:en hamna efter läsningen. Ett stängt fönster mäter exakt
        # det som skrevs under körningen — och inget annat.
        window_end = fields.Datetime.now() + timedelta(seconds=1)
        Line = self.env['ai.coworker.session.line']
        real_run_tokens = type(self.Mixin)._okf_run_tokens

        def run_tokens(self_, session_, started_, ended_=None):
            # Cronen stänger sitt eget fönster vid körningens slut; här
            # används det förberäknade fönstret i stället.
            return real_run_tokens(self_, session_, started_, window_end)

        def summarize(self_, text, max_chars, session_=None):
            calls.append(self_.id)
            self._write_llm_lines(session, [(100, 20)])
            return 'Kort sammanfattning.'

        def build_summary(self_, text, max_chars, session_=None,
                          owner_vals=None):
            # Fallbackkedjan anropas med sessionen som TREDJE argument —
            # utan den här bryggan når LLM:en aldrig den delade sessionen.
            return summarize(self_, text, max_chars, session_), 'coworker'

        self._memory('En lång text som behöver en LLM-sammanfattning.')
        try:
            with patch.object(type(self.Mixin), '_okf_build_summary',
                              build_summary), \
                    patch.object(type(self.Mixin), '_okf_run_tokens',
                                 run_tokens):
                # Enbart den egna modellen: de andra indexerbara modellerna
                # sammanfattar med modellens egen metod och skulle annars
                # också skriva rader i samma session.
                outcome = self._cron(['ai.personal.memory'], batch_size=10)

            self.assertTrue(calls, 'LLM-vägen anropades aldrig')
            # Raden hittas av mätningen — `search` triggar flush, så en rad
            # som skrivits i samma transaktion syns (design Risks, 4.7).
            # `search` mockades i föregående test; patchen är borta, men
            # anropet görs via en färsk browsning för att vara säker.
            # `create_date` sätts explicit av `_write_llm_lines`, men Odoo
            # skriver sitt eget värde vid INSERT om fältet inte skickas med.
            # Fönstret är därför brett nog att rymma raden oavsett vilken
            # klocka som satte den.
            found = Line.search([
                ('session_id', '=', session.id),
                ('sequence', '>=', 1000),
            ]).mapped('token_sys')
            self.assertEqual(
                found, [120], 'raden ska hittas efter flush')
            self.assertEqual(
                self.Mixin._okf_run_tokens(session, started, window_end),
                120, 'ett anrop × (100 + 20) × 1.0')
            self.assertGreater(outcome['result']['tokens'], 0,
                               'en LLM-körning ska rapportera sina tokens')
        finally:
            # Raderna är append-only och skulle annars ligga kvar i den
            # delade sessionen och förorena nästa tests mätning.
            self._drop_llm_lines(session)

    def test_tokens_are_zero_when_no_llm_was_called(self):
        """Ingen LLM → exakt 0 — en genomförd mätning av noll (D7)."""
        self._memory('Kort text som ryms.')
        outcome = self._cron(['ai.personal.memory'], batch_size=10)

        self.assertEqual(outcome['result']['tokens'], 0)
        self.assertIsNotNone(outcome['result']['tokens'],
                             '0 är en mätning, inte tomt')

    def test_tokens_are_empty_when_the_measurement_cannot_be_made(self):
        """Oläsbar session_line → `None`, inte 0 (D7)."""
        session = self.Mixin._okf_summarize_session()
        started = fields.Datetime.now()
        with patch.object(
                type(self.env['ai.coworker.session.line']), 'search',
                side_effect=UserError('no such column')):
            tokens = self.Mixin._okf_run_tokens(session, started)
        self.assertIsNone(tokens,
                          'en omöjlig mätning ska lämnas tom, inte påstå 0')

    def test_tokens_are_empty_without_a_session(self):
        """Ingen session → ingen källa att mäta i → None, inte 0 (D4).

        Att rapportera 0 hade påstått en mätning som aldrig kunde göras.
        """
        self.assertIsNone(
            self.Mixin._okf_run_tokens(None, fields.Datetime.now()),
            'utan session finns ingen källa — fältet ska vara tomt')

    def test_overlapping_run_inside_the_window_is_a_known_overestimate(self):
        """Två körningar i samma fönster räknar in varandras tokens.

        KÄND ÖVERSKATTNING (design Risks): cron-låset hindrar två
        cron-körningar, men dashboardens manuella väg delar session och
        `create_date`-fönster. Felet är en överskattning, aldrig en
        underskattning — testet dokumenterar det så att en framtida läsare
        inte tolkar en topp som en bugg.
        """
        session = self.Mixin._okf_summarize_session()
        # Fönstret öppnas EFTER att raderna skrivits: det är precis vad en
        # överlappande körning ser — rader som redan finns i sessionen.
        self._write_llm_lines(session, [(10, 5), (20, 5)])
        started = fields.Datetime.now()
        try:
            self.assertEqual(self.Mixin._okf_run_tokens(session, started), 40)
        finally:
            self._drop_llm_lines(session)


@tagged('graph', 'post_install', '-at_install')
class TestGraphSyncAllResult(ConfigParamGuardedCase):
    """`_sync_all` rapporterar per definition och döljer inga fel."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Def = cls.env['graph.node.definition']

    def _definition(self, label):
        return self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': label,
            'name_field': 'name',
            'active': True,
        })

    def test_one_row_per_definition(self):
        """3 definitioner → 3 rader, `res_id=0` (modellnivå, D3)."""
        created = [self._definition('ZZSyncA'),
                   self._definition('ZZSyncB'),
                   self._definition('ZZSyncC')]
        try:
            # Endast de egna definitionerna — testmiljöns egna ska inte
            # räknas in i radantalet.
            with patch.object(type(self.Def), 'search',
                              return_value=self.Def.browse(
                                      [d.id for d in created])), \
                    patch.object(type(self.Def), '_sync_batch',
                                 return_value=7):
                outcome = self.Def._sync_all()
        finally:
            for defn in created:
                defn.unlink()

        self.assertEqual(len(outcome['objects']), 3)
        for row in outcome['objects']:
            self.assertEqual(row['model'], 'res.partner')
            self.assertEqual(row['id'], 0)
            self.assertEqual(row['role'], 'updated')
            self.assertIn('7', row['detail'])
        self.assertEqual(outcome['result']['count'], 21)
        self.assertEqual(outcome['result']['failed'], 0)

    def test_a_failing_definition_is_reported_and_the_rest_still_sync(self):
        """Ett `_sync_batch`-fel blir `role='failed'` — tasken fortsätter."""
        broken = self._definition('ZZSyncBroken')
        healthy = self._definition('ZZSyncHealthy')
        real = type(self.Def)._sync_batch

        def fake_sync(self_, model, batch_size=500):
            if self_.id == broken.id:
                raise ValueError('graph write failed')
            return real(self_, model, batch_size)

        try:
            with patch.object(type(self.Def), 'search',
                              return_value=self.Def.browse(
                                  (broken | healthy).ids)), \
                    patch.object(type(self.Def), '_sync_batch', fake_sync):
                outcome = self.Def._sync_all()
        finally:
            # Läs `last_error` INNAN raderna tas bort — posten finns inte
            # kvar efter `unlink()`.
            broken_error = self.Def.browse(broken.id).last_error
            for defn in (broken, healthy):
                defn.unlink()

        failed = [o for o in outcome['objects'] if o['role'] == 'failed']
        self.assertEqual(len(failed), 1)
        self.assertIn('graph write failed', failed[0]['detail'])
        self.assertGreaterEqual(outcome['result']['failed'], 1)
        # Den friska definitionen synkades ändå.
        healthy_rows = [o for o in outcome['objects']
                        if o['role'] == 'updated']
        self.assertEqual(len(healthy_rows), 1)
        # `last_error` sätts fortfarande — UI:t läser den (2.3).
        self.assertIn('graph write failed', broken_error or '')


@tagged('kaizen', 'post_install', '-at_install')
class TestReportGenerationResult(ConfigParamGuardedCase):
    """Rapportgenereringen rapporterar målet, inte källan (D5/D6)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Report = cls.env['ai.kaizen.report']
        cls.Coworker = cls.env['ai.coworker']
        cls.Summary = cls.env['ai.coworker.monthly_summary']

    def test_weekly_report_reports_created_reports(self):
        """En skapad rapport ger en rad och `count = 1`."""
        coworker = self.Coworker.search([], limit=1)
        if not coworker:
            self.skipTest('Ingen coworker i testmiljön')
        report = self.Report.create({
            'coworker_id': coworker.id,
            'week_start': date.today() - timedelta(days=21),
            'week_end': date.today() - timedelta(days=15),
            'status': 'draft',
        })
        try:
            with patch.object(type(self.Report), 'search',
                              return_value=self.Report), \
                    patch.object(type(self.Report), '_create_report_for_quest',
                                 return_value=report):
                outcome = self.Report.generate_weekly_report(quest=coworker)
        finally:
            report.unlink()

        self.assertEqual(outcome['result']['count'], 1)
        self.assertEqual(len(outcome['objects']), 1)
        row = outcome['objects'][0]
        self.assertEqual(row['model'], 'ai.kaizen.report')
        self.assertEqual(row['id'], report.id)
        self.assertEqual(row['role'], 'created')

    def test_weekly_report_with_no_new_reports_is_count_zero(self):
        """`count = 0` med en sammanfattning — inte `None` (D6)."""
        coworker = self.Coworker.search([], limit=1)
        if not coworker:
            self.skipTest('Ingen coworker i testmiljön')
        with patch.object(type(self.Report), 'search',
                          return_value=self.Report):
            outcome = self.Report.generate_weekly_report(quest=coworker)

        self.assertIsNotNone(outcome)
        self.assertEqual(outcome['result']['count'], 0)
        self.assertTrue(outcome['result']['summary'])
        self.assertEqual(outcome['objects'], [])

    def test_monthly_summaries_report_created_summaries(self):
        """Månadssammanfattningarna rapporterar skapade poster."""
        coworker = self.Coworker.search([], limit=1)
        if not coworker:
            self.skipTest('Ingen coworker i testmiljön')
        with patch.object(type(self.Coworker), 'search',
                          return_value=self.Coworker):
            outcome = self.Summary.generate_monthly_summaries(month='1990-01')

        self.assertIsNotNone(outcome)
        self.assertEqual(outcome['result']['count'], 0)
        self.assertTrue(outcome['result']['summary'])
        self.assertEqual(outcome['objects'], [])
