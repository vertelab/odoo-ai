# -*- coding: utf-8 -*-
"""Veckostatistiken på `ai.kaizen.report` (kaizen-report-visibility 2.1–2.4).

Statistiken beräknas ur `ai.coworker.session.line` vid visning, inte när
rapporten skapas (design D1). Testerna mäter därför fälten, inte rapportens
skapandeflöde: en rad som skrivs EFTER att rapporten skapats ska synas i
statistiken, och det är hela poängen med compute.

Genomgående princip: `0` betyder INTE MÄTT — inte "noll sekunder". Ett test
som bara kontrollerar "0 vid tomt" hade inte fångat att 90 omätta rader drar
ner ett medelvärde till 0.2; därför testas det fallet uttryckligen.
"""

from datetime import datetime, timedelta

from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class KaizenStatisticsBase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Coworker = cls.env['ai.coworker']
        cls.Session = cls.env['ai.coworker.session']
        cls.Line = cls.env['ai.coworker.session.line']
        cls.Report = cls.env['ai.kaizen.report']

        cls.coworker = cls.Coworker.create({
            'name': 'Kaizen Statistics Test',
            'description': 'Veckostatistik',
            'status': 'active',
        })
        # En fast vecka: måndag 2026-12-01 till söndag 2026-12-07.
        cls.week_start = datetime(2026, 12, 1).date()
        cls.week_end = datetime(2026, 12, 7).date()
        # En tidpunkt mitt i veckan som raderna läggs på.
        cls.inside = datetime(2026, 12, 3, 12, 0, 0)

    def setUp(self):
        super().setUp()
        # UNIQUE(session_id, sequence) kräver unika sekvenser per session.
        self._seq = 1

    def _report(self):
        return self.Report.create({
            'coworker_id': self.coworker.id,
            'week_start': self.week_start,
            'week_end': self.week_end,
        })

    def _session(self, finish_reason='stop'):
        """Session inuti veckan — breakdown räknas ur sessions, inte rader."""
        return self._session_at(finish_reason=finish_reason)

    def _line(self, session, role='assistant', when=None, **vals):
        """Skapa en rad med en create_date inuti rapportens vecka.

        `create_date` är `_log_access` och Odoo IGNORERAR en write() mot den
        (verifierat: värdet står kvar efter skrivning). Fönsterfiltret i
        `_week_lines()` skulle därför aldrig träffa en rad skapad "nu".
        Rå SQL är den enda vägen — samma metod som test_injection_semantic
        använder för att lägga koncept i ett tidsfönster.
        """
        # Sekvensen måste vara unik per session (UNIQUE(session_id,
        # sequence)). Ett fast 10 fick plats så länge constrainten saknades
        # — den finns nu, och rätt beteende är att krocka.
        seq = self._seq
        self._seq += 1
        line = self.Line.create(dict(
            {'session_id': session.id, 'role': role, 'sequence': seq},
            **vals))
        stamp = when or self.inside
        self.env.cr.execute(
            'UPDATE ai_coworker_session_line SET create_date = %s WHERE id = %s',
            (stamp, line.id))
        line.invalidate_recordset()
        return line

    def _week_data(self, report):
        """`_gather_week_data` + de trendnycklar `_analyze_findings` läser.

        `_create_report_for_quest` fyller in `session_trend`/`cost_trend`/
        `error_trend` EFTER gather (de jämför mot förra veckan). Anropar man
        `_analyze_findings` direkt — som dessa tester gör, för att slippa
        skapa en riktig rapport — måste nycklarna finnas, annars KeyError.
        """
        data = report._gather_week_data(
            self.coworker, self.week_start, self.week_end)
        data.setdefault('session_trend', 0.0)
        data.setdefault('cost_trend', 0.0)
        data.setdefault('error_trend', 0.0)
        return data

    def _session_at(self, when=None, finish_reason='stop'):
        """Session med create_date inuti veckan (samma skäl som _line)."""
        session = self.Session.create({
            'coworker_id': self.coworker.id,
            'status': 'done',
            'finish_reason': finish_reason,
        })
        stamp = when or self.inside
        self.env.cr.execute(
            'UPDATE ai_coworker_session SET create_date = %s WHERE id = %s',
            (stamp, session.id))
        session.invalidate_recordset()
        return session


@tagged('post_install', '-at_install')
class TestVisibleTokenPercentiles(KaizenStatisticsBase):
    """2.1 — svarstider som percentiler över MÄTTA rader."""

    def test_percentiles_over_measured_lines(self):
        session = self._session()
        for value in (1.0, 2.0, 3.0, 40.0):
            self._line(session, first_visible_token_seconds=value)

        report = self._report()
        self.assertAlmostEqual(report.p50_visible_seconds, 2.5, places=2)
        # Linjär interpolering (percentile_cont): 3.0 + (40-3)*0.85
        self.assertAlmostEqual(report.p95_visible_seconds, 34.45, places=1)
        self.assertEqual(report.measured_line_count, 4)

    def test_unmeasured_lines_do_not_dilute_the_median(self):
        session = self._session()
        # 90 rader utan mätning + 10 med 2.0 s.
        for _ in range(90):
            self._line(session)
        for _ in range(10):
            self._line(session, first_visible_token_seconds=2.0)

        report = self._report()
        self.assertAlmostEqual(report.p50_visible_seconds, 2.0, places=2,
                               msg='omätta rader får inte dra ner medianen')
        self.assertEqual(report.measured_line_count, 10)

    def test_no_measurement_is_zero_not_fast(self):
        session = self._session()
        self._line(session, first_visible_token_seconds=0.0)

        report = self._report()
        self.assertEqual(report.p50_visible_seconds, 0.0)
        self.assertEqual(report.measured_line_count, 0)

    def test_lines_outside_the_week_are_excluded(self):
        session = self._session()
        self._line(session, first_visible_token_seconds=9.0,
                   when=datetime(2026, 11, 20, 12, 0))

        report = self._report()
        self.assertEqual(report.measured_line_count, 0)


@tagged('post_install', '-at_install')
class TestTurnDuration(KaizenStatisticsBase):
    """2.2 — leveranstid: user-rad → assistant-rad, i sekvensordning."""

    def test_median_turn_duration(self):
        session = self._session()
        # Tre turer: 2 s, 4 s, 9 s. Ordningen är sequence, inte create_date.
        for seq, (user_s, asst_s) in enumerate(
                [(0, 2), (0, 4), (0, 9)], start=1):
            user = self.Line.create({
                'session_id': session.id, 'role': 'user',
                'sequence': seq * 10, 'content': 'fråga'})
            assistant = self.Line.create({
                'session_id': session.id, 'role': 'assistant',
                'sequence': seq * 10 + 1, 'content': 'svar'})
            base = self.inside + timedelta(minutes=seq * 10)
            self.env.cr.execute(
                'UPDATE ai_coworker_session_line SET create_date = %s '
                'WHERE id = %s', (base, user.id))
            self.env.cr.execute(
                'UPDATE ai_coworker_session_line SET create_date = %s '
                'WHERE id = %s',
                (base + timedelta(seconds=asst_s), assistant.id))
            user.invalidate_recordset()
            assistant.invalidate_recordset()

        report = self._report()
        self.assertAlmostEqual(report.p50_turn_seconds, 4.0, places=1)

    def test_turn_without_assistant_is_ignored(self):
        session = self._session()
        self.Line.create({
            'session_id': session.id, 'role': 'user',
            'sequence': 10, 'content': 'fråga utan svar'})

        report = self._report()
        self.assertEqual(report.p50_turn_seconds, 0.0)


@tagged('post_install', '-at_install')
class TestFinishReasonBreakdown(KaizenStatisticsBase):
    """2.3 — utfallsfördelning, läsbar även när inget fynd utlöstes."""

    def test_breakdown_counts_each_reason(self):
        for _ in range(3):
            self._session('stop')
        for _ in range(2):
            self._session('tool_calls')
        self._session('max_rounds')

        report = self._report()
        self.assertEqual(report.finish_reason_breakdown,
                         {'stop': 3, 'tool_calls': 2, 'max_rounds': 1})

    def test_breakdown_survives_below_finding_threshold(self):
        # 38 stop / 5 tool_calls / 2 max_rounds = 4,4 % max_rounds, under
        # fynd-tröskeln 20 %. Fördelningen ska ändå vara läsbar.
        for _ in range(38):
            self._session('stop')
        for _ in range(5):
            self._session('tool_calls')
        for _ in range(2):
            self._session('max_rounds')

        report = self._report()
        self.assertEqual(report.finish_reason_breakdown.get('max_rounds'), 2)
        self.assertEqual(report.finish_reason_breakdown.get('stop'), 38)

    def test_sessions_without_finish_reason_are_not_counted(self):
        session = self.Session.create({
            'coworker_id': self.coworker.id, 'status': 'active'})
        self.env.cr.execute(
            'UPDATE ai_coworker_session SET create_date = %s WHERE id = %s',
            (self.inside, session.id))

        report = self._report()
        self.assertFalse(report.finish_reason_breakdown)


@tagged('post_install', '-at_install')
class TestToolStats(KaizenStatisticsBase):
    """2.4 — verktygsstatistik grupperad på tool_name-strängen."""

    def test_error_rate_per_tool(self):
        session = self._session()
        for _ in range(25):
            self._line(session, role='tool', tool_name='odoo_write',
                       content='{"ok": true}')
        for _ in range(6):
            self._line(session, role='tool', tool_name='odoo_write',
                       content='Error: record not found')

        report = self._report()
        stats = report.tool_stats['odoo_write']
        self.assertEqual(stats['calls'], 31)
        self.assertEqual(stats['errors'], 6)
        self.assertAlmostEqual(stats['error_rate'], 6 / 31, places=3)

    def test_grouping_works_with_and_without_tool_id(self):
        """Grupperingen står på `tool_name`, inte `tool_id`.

        Sedan session-line-dimensions fyller `tool_id` på kända verktyg —
        men statistiken får inte BERO på det: ett Pi-lokalt verktyg saknas
        i `ai.tool` och ska ändå räknas. Testar båda fallen.
        """
        session = self._session()
        for _ in range(3):
            self._line(session, role='tool', tool_name='odoo_search',
                       content='found 3 records')
        for _ in range(2):
            self._line(session, role='tool', tool_name='pi_local_tool',
                       content='ok')

        report = self._report()
        self.assertIn('odoo_search', report.tool_stats)
        self.assertEqual(report.tool_stats['odoo_search']['calls'], 3)
        # Ett verktyg utanför registret räknas ändå.
        self.assertIn('pi_local_tool', report.tool_stats)
        self.assertEqual(report.tool_stats['pi_local_tool']['calls'], 2)

        # Känt verktyg har fått tool_id; okänt har det inte.
        lines = session.session_line_ids
        self.assertTrue(lines.filtered(
            lambda l: l.tool_name == 'odoo_search').tool_id,
            'känt verktyg ska ha tool_id')
        self.assertFalse(lines.filtered(
            lambda l: l.tool_name == 'pi_local_tool').tool_id,
            'okänt verktyg ska lämnas tomt')

    def test_tool_without_errors_still_listed(self):
        session = self._session()
        for _ in range(4):
            self._line(session, role='tool', tool_name='task_get',
                       content='{"id": 1}')
        report = self._report()
        self.assertEqual(report.tool_stats['task_get']['errors'], 0)

    def test_tool_name_is_normalized(self):
        session = self._session()
        self._line(session, role='tool', tool_name='Odoo_Search',
                   content='ok')
        self._line(session, role='tool', tool_name='odoo_search',
                   content='ok')
        report = self._report()
        self.assertEqual(report.tool_stats['odoo_search']['calls'], 2)

    def test_non_tool_lines_are_not_counted(self):
        session = self._session()
        self._line(session, role='assistant', tool_name='odoo_search',
                   content='jag använde odoo_search')
        report = self._report()
        self.assertFalse(report.tool_stats)


@tagged('post_install', '-at_install')
class TestFieldsAreNotStored(KaizenStatisticsBase):
    """2.5 — inga lagrade fält, ingen migrering."""

    def test_statistics_fields_are_computed(self):
        for name in ('p50_visible_seconds', 'p95_visible_seconds',
                     'p50_turn_seconds', 'measured_line_count',
                     'finish_reason_breakdown', 'tool_stats'):
            field = self.Report._fields[name]
            self.assertTrue(field.compute, f'{name} ska vara compute')
            self.assertFalse(field.store, f'{name} får inte vara lagrat')


@tagged('post_install', '-at_install')
class TestToolErrorFindings(KaizenStatisticsBase):
    """3.2 — ett verktyg som felar ofta blir ett fynd."""

    def _report_with_tool(self, calls, errors):
        session = self._session()
        for _ in range(calls - errors):
            self._line(session, role='tool', tool_name='odoo_write',
                       content='{"ok": true}')
        for _ in range(errors):
            self._line(session, role='tool', tool_name='odoo_write',
                       content='Error: record not found')
        report = self._report()
        findings = report._analyze_findings(
            self.coworker, report, self._week_data(report))
        return report, [f for f in findings if f['category'] == 'error'
                        and 'odoo_write' in f['finding']]

    def test_high_error_rate_becomes_a_finding(self):
        # 7/31 = 22,6 % > tröskeln 20 %. (6/31 = 19,4 % ligger UNDER —
        # det fallet testas separat nedan. Exemplet i specen var tidigare
        # felräknat: det påstod ett fynd vid 19,4 % med en 20 %-tröskel.)
        _report, findings = self._report_with_tool(calls=31, errors=7)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'medium')
        self.assertIn('31', findings[0]['evidence'])
        self.assertIn('7', findings[0]['evidence'])

    def test_just_below_threshold_is_quiet(self):
        # 6/31 = 19,4 % — under tröskeln, men verktyget ska ändå synas
        # i statistiken. Ett fynd är en varning, inte en rapport.
        report, findings = self._report_with_tool(calls=31, errors=6)
        self.assertEqual(findings, [])
        self.assertEqual(report.tool_stats['odoo_write']['errors'], 6)

    def test_few_calls_never_become_a_finding(self):
        _report, findings = self._report_with_tool(calls=2, errors=1)
        self.assertEqual(findings, [],
                         '2 anrop / 1 fel (50 %) ska inte bli ett fynd')

    def test_low_rate_is_quiet(self):
        _report, findings = self._report_with_tool(calls=31, errors=1)
        self.assertEqual(findings, [])


@tagged('post_install', '-at_install')
class TestSlowResponseFinding(KaizenStatisticsBase):
    """3.3 — långsam p95 blir ett fynd, men bara med nog många mätpunkter."""

    def _analyze(self, visible_values):
        session = self._session()
        for value in visible_values:
            self._line(session, first_visible_token_seconds=value)
        report = self._report()
        findings = report._analyze_findings(
            self.coworker, report, self._week_data(report))
        return [f for f in findings if f['category'] == 'performance'
                and 'p95' in f['evidence']]

    def test_slow_p95_with_enough_samples(self):
        # 60 mätpunkter, de flesta snabba, några mycket långsamma.
        values = [1.0] * 55 + [42.0] * 5
        findings = self._analyze(values)
        self.assertEqual(len(findings), 1)
        self.assertIn('p95_visible_seconds', findings[0]['evidence'])

    def test_too_few_samples_is_quiet(self):
        findings = self._analyze([1.0, 2.0, 42.0])
        self.assertEqual(findings, [],
                         'en p95 ur tre mätpunkter är maximum, inte percentil')

    def test_fast_week_is_quiet(self):
        findings = self._analyze([1.0] * 60)
        self.assertEqual(findings, [])


@tagged('post_install', '-at_install')
class TestNewFindingsAreProposals(KaizenStatisticsBase):
    """3.4 — de nya fynden är förslag, aldrig automatiska åtgärder."""

    def test_findings_are_pending_after_report_creation(self):
        session = self._session()
        for _ in range(24):
            self._line(session, role='tool', tool_name='odoo_write',
                       content='{"ok": true}')
        for _ in range(7):
            self._line(session, role='tool', tool_name='odoo_write',
                       content='Error: boom')

        # _create_report_for_quest skapar sin EGEN rapport och returnerar
        # den — använd den, inte en search() som kan hitta en annan.
        report = self.Report.create({
            'coworker_id': self.coworker.id,
            'week_start': self.week_start,
            'week_end': self.week_end,
        })._create_report_for_quest(
            self.coworker, self.week_start, self.week_end)
        self.assertTrue(report, 'rapporten ska ha skapats')
        tool_findings = report.finding_ids.filtered(
            lambda f: 'odoo_write' in (f.finding or ''))
        self.assertTrue(tool_findings, 'fyndet ska ha skapats')
        for finding in tool_findings:
            self.assertEqual(finding.status, 'pending')
            self.assertFalse(finding.applied_at)


@tagged('post_install', '-at_install')
class TestReportTextStatistics(KaizenStatisticsBase):
    """4.1/4.2 — report_text läser samma fält som vyn."""

    def test_overview_numbers_match_the_fields(self):
        session = self._session()
        self._line(session, role='tool', tool_name='odoo_search',
                   content='ok')
        report = self._report()
        # Siffrorna i texten ska komma från rapportens egna fält.
        report.write({'session_count': 47, 'error_count': 12})
        text = report._render_report()
        self.assertIn('47 sessioner', text)
        self.assertIn('12 fel', text)

    def test_timing_is_omitted_when_nothing_measured(self):
        report = self._report()
        text = report._render_report()
        self.assertNotIn('Svarstider', text)
        # Ingen rad får påstå en tid: '0.0 s' specifikt, inte '0.0'
        # (overview har '0.0 systemtokens' som är ett annat mått).
        self.assertNotIn(' s\n', text.replace('0.0 systemtokens', ''))

    def test_timing_is_shown_when_measured(self):
        session = self._session()
        for value in (1.0, 2.0, 3.0):
            self._line(session, first_visible_token_seconds=value)
        report = self._report()
        text = report._render_report()
        self.assertIn('Svarstider', text)
        self.assertIn('p50', text)

    def test_tool_section_lists_top_tools(self):
        session = self._session()
        for _ in range(4):
            self._line(session, role='tool', tool_name='odoo_search',
                       content='ok')
        self._line(session, role='tool', tool_name='odoo_search',
                   content='Error: boom')
        report = self._report()
        text = report._render_report()
        self.assertIn('Verktyg', text)
        self.assertIn('odoo_search', text)

    def test_outcome_section_marks_unhealthy_outcomes(self):
        self._session('stop')
        self._session('max_rounds')
        report = self._report()
        text = report._render_report()
        self.assertIn('Utfall', text)
        self.assertIn('max_rounds', text)
        self.assertIn('⚠️', text)
