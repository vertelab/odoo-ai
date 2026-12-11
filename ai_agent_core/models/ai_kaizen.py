# -*- coding: utf-8 -*-
"""
Kaizen — Weekly self-review agent (KAIZEN-001, Hole 1).

Per-quest weekly analysis of performance, errors, costs, and feedback.
Proposes improvements with evidence. Requires human approval.
"""

import json
import logging
from datetime import date, timedelta, datetime
from odoo import models, fields, api, _

_logger = logging.getLogger(__name__)


class AIKaizenReport(models.Model):
    _name = 'ai.kaizen.report'
    _description = 'Kaizen Weekly Report'
    _order = 'week_start desc'
    _inherit = ['mail.thread']

    coworker_id = fields.Many2one('ai.coworker', required=True, ondelete='cascade',
                                string='Quest')
    week_start = fields.Date('Week Starting', required=True)
    week_end = fields.Date('Week Ending', required=True)
    display_name = fields.Char(compute='_compute_display_name', store=True)

    # Metrics
    session_count = fields.Integer('Sessions', default=0)
    total_sys_tokens = fields.Float('Systemtokens', default=0)
    total_input_tokens = fields.Integer('Input Tokens', default=0)
    total_output_tokens = fields.Integer('Output Tokens', default=0)
    error_count = fields.Integer('Errors', default=0)
    feedback_count = fields.Integer('Feedback Items', default=0)
    avg_response_tokens = fields.Integer('Avg Response Tokens', default=0)

    # Previous week comparison
    session_trend = fields.Float('Session Trend %', default=0.0)
    cost_trend = fields.Float('Cost Trend %', default=0.0)
    error_trend = fields.Float('Error Trend %', default=0.0)

    # Eval-accuracy (wire-orphaned-core-mechanisms 3.4/5.5): skrivs av
    # `ai.eval.run._write_accuracy_to_kaizen()` när ett eval-run skapas.
    # 0.0 = ingen mätning — inte "noll rätt".
    eval_accuracy_trend = fields.Float(
        'Eval Accuracy', digits=(5, 4),
        help='Accuracy from the coworker latest eval run. 0.0 means no run exists, not that every case failed.')

    # Status
    status = fields.Selection([
        ('draft', 'Draft'), ('generated', 'Generated'),
        ('reviewed', 'Reviewed'), ('applied', 'Applied'),
    ], default='draft')

    # Report text (rendered markdown)
    report_text = fields.Text('Report')
    actions_json = fields.Text('Actions Taken',
        help='JSON: [{finding_id, approved, applied, result}]')

    # Findings
    finding_ids = fields.One2many('ai.kaizen.finding', 'report_id',
                                   string='Findings')

    # Nudge metrics (strategy-nudge-engine)
    nudge_metrics = fields.Json('Nudge Metrics',
        help='Per-department nudge effectiveness data: '
             '{department: {nudge_type: {delivered, opened, converted, trend}}}')

    # ── Veckostatistik (kaizen-report-visibility 2.1–2.4) ──────────────
    # Beräknas ur session-lines vid visning, inte när rapporten skapas.
    # Varför compute och inte lagrade fält: en rapport läses ofta veckor
    # senare, och rader skrivs även efter veckans slut (sena retry-anrop,
    # Pi:s delta-persistering). Ett lagrat fält hade varit en ögonblicksbild
    # som tyst driver isär från raderna. Fönstret är sju dagar och
    # `_PERF_INDEXES` har (coworker_id, create_date) — frågan är indexerad.
    #
    # 0.0 betyder INTE MÄTT, inte "noll sekunder" — samma princip som
    # `eval_accuracy_trend` och `first_visible_token_seconds`.
    p50_visible_seconds = fields.Float(
        'p50 Time to First Visible Token (s)', digits=(12, 3),
        compute='_compute_week_statistics', store=False,
        help='Median seconds to the first VISIBLE token, over the lines that '
             'measured it. 0 = nothing measured. A turn that reasons for 40 s '
             'looks fast in this number — use p50_turn_seconds for delivery.')
    p95_visible_seconds = fields.Float(
        'p95 Time to First Visible Token (s)', digits=(12, 3),
        compute='_compute_week_statistics', store=False,
        help='95th percentile of the same measure. The tail is what the user '
             'remembers. 0 = nothing measured.')
    p50_turn_seconds = fields.Float(
        'p50 Turn Duration (s)', digits=(12, 3),
        compute='_compute_week_statistics', store=False,
        help='Median wall-clock time from a user line to the assistant line '
             'that answers it. This is DELIVERY time, not perceived wait — '
             'shown beside p50_visible_seconds because one alone misleads.')
    measured_line_count = fields.Integer(
        'Measured Lines', compute='_compute_week_statistics', store=False,
        help='How many lines carried a timing measurement. A percentile over '
             'three samples is the maximum of three, not a percentile — the '
             'view uses this to decide whether to show the numbers at all.')
    finish_reason_breakdown = fields.Json(
        'Outcome Breakdown', compute='_compute_week_statistics', store=False,
        help='Sessions per finish_reason within the week: '
             '{"stop": 38, "tool_calls": 5, ...}. Readable even when no '
             'finding fired.')
    tool_stats = fields.Json(
        'Tool Statistics', compute='_compute_week_statistics', store=False,
        help='Per tool_name: {calls, errors, error_rate, p50_seconds, '
             'tokens}. Grouped on the tool_name STRING, so an empty tool_id '
             'does not make the statistics wrong.')

    # ── Fynd-trösklar (kaizen-report-visibility 3.1) ───────────────────
    # Klasskonstanter, samma mönster som `VERIFICATION_THRESHOLD` på
    # ai.kaizen.finding: en tröskel ska gå att läsa och motivera, inte gömma
    # sig i ett uttryck — och den ska gå att testa utan att mocka data i
    # exakt rätt storlek.
    #
    # 20 % och 5 anrop: 1 fel av 3 är 33 %, men säger ingenting.
    TOOL_ERROR_RATE_THRESHOLD = 0.20
    TOOL_MIN_CALLS = 5
    # 30 s p95: en användare som väntar en halv minut på var tjugonde tur
    # märker det. 10 mätpunkter: en p95 ur tre sampel är maximum, inte en
    # percentil.
    SLOW_P95_SECONDS = 30.0
    SLOW_MIN_SAMPLES = 10

    @api.depends('coworker_id.name', 'week_start')
    def _compute_display_name(self):
        for r in self:
            quest_name = r.coworker_id.name if r.coworker_id else '?'
            week = r.week_start.isoformat() if r.week_start else '?'
            r.display_name = f'Kaizen: {quest_name} — vecka {week}'

    # ── Veckostatistik (kaizen-report-visibility 2.1–2.4) ──────────────

    @staticmethod
    def _percentile(values, pct):
        """Percentil med linjär interpolering (samma som `percentile_cont`).

        Görs i Python, inte i SQL: `ai_agent_core` är domän-ren och äger inte
        `ai_coworker_session_line` — rå SQL mot en annan modells tabell hade
        brutit den gränsen. Veckans rader hämtas ändå för `_gather_week_data`.

        Tom lista → 0.0 (inte mätt).
        """
        if not values:
            return 0.0
        ordered = sorted(values)
        if len(ordered) == 1:
            return float(ordered[0])
        pos = (len(ordered) - 1) * (pct / 100.0)
        low = int(pos)
        high = min(low + 1, len(ordered) - 1)
        frac = pos - low
        return float(ordered[low] + (ordered[high] - ordered[low]) * frac)

    def _week_lines(self):
        """Veckans rader för rapportens coworker (alla, även informative).

        `informative=True`-rader är spårbarhet (per-agent usage), inte
        budget — men de bär `agent_id` och ska synas i statistiken. De har
        `role='assistant'` och `content` som börjar med "[agent] tokens",
        så de kan inte förväxlas med verktygsanrop.
        """
        self.ensure_one()
        if not self.coworker_id or not self.week_start or not self.week_end:
            return self.env['ai.coworker.session.line']
        start = datetime.combine(self.week_start, datetime.min.time())
        end = datetime.combine(self.week_end, datetime.max.time())
        return self.env['ai.coworker.session.line'].search([
            ('coworker_id', '=', self.coworker_id.id),
            ('create_date', '>=', start),
            ('create_date', '<=', end),
        ])

    @api.depends('coworker_id', 'week_start', 'week_end')
    def _compute_week_statistics(self):
        """Fyll veckans statistikfält ur session-lines.

        En hämtning, flera mått. `0` betyder INTE MÄTT genomgående — vyn
        utelämnar raden hellre än att påstå "0 s".
        """
        for report in self:
            lines = report._week_lines()

            # 2.1 — svarstider. Bara rader som faktiskt mätte något.
            visible = [l.first_visible_token_seconds for l in lines
                       if (l.first_visible_token_seconds or 0) > 0]
            report.p50_visible_seconds = self._percentile(visible, 50)
            report.p95_visible_seconds = self._percentile(visible, 95)
            report.measured_line_count = len(visible)

            # 2.2 — leveranstid per tur: user-rad → nästa assistant-rad,
            # i `sequence`-ordning (inte create_date-ordning — två rader kan
            # ha samma tidsstämpel, men sekvensen är unik per session).
            turn_seconds = []
            by_session = {}
            for line in lines.sorted(lambda l: (l.session_id.id, l.sequence)):
                by_session.setdefault(line.session_id.id, []).append(line)
            for session_lines in by_session.values():
                pending_user = None
                for line in session_lines:
                    if line.role == 'user':
                        pending_user = line
                    elif (line.role == 'assistant' and pending_user is not None
                          and line.create_date and pending_user.create_date):
                        delta = (line.create_date
                                 - pending_user.create_date).total_seconds()
                        if delta >= 0:
                            turn_seconds.append(delta)
                        pending_user = None
            report.p50_turn_seconds = self._percentile(turn_seconds, 50)

            # 2.3 — utfallsfördelning. Räknas ur sessionernas typade
            # finish_reason, så den går att läsa även när inget fynd utlöstes.
            sessions = self.env['ai.coworker.session'].search([
                ('coworker_id', '=', report.coworker_id.id),
                ('create_date', '>=', datetime.combine(
                    report.week_start, datetime.min.time())),
                ('create_date', '<=', datetime.combine(
                    report.week_end, datetime.max.time())),
            ])
            breakdown = {}
            for s in sessions:
                if s.finish_reason:
                    breakdown[s.finish_reason] = (
                        breakdown.get(s.finish_reason, 0) + 1)
            report.finish_reason_breakdown = breakdown

            # 2.4 — verktygsstatistik. Grupperas på `tool_name` (strängen),
            # inte `tool_id`: fältet får vara tomt utan att statistiken blir
            # felaktig (session-line-dimensions fyller det senare).
            from odoo.addons.ai_agent_core.core.loop import is_tool_error
            stats = {}
            for line in lines:
                if line.role != 'tool' or not line.tool_name:
                    continue
                key = line.tool_name.strip().lower()
                entry = stats.setdefault(key, {
                    'calls': 0, 'errors': 0, 'error_rate': 0.0,
                    'p50_seconds': 0.0, 'tokens': 0,
                    '_durations': [],
                })
                entry['calls'] += 1
                if is_tool_error(line.content):
                    entry['errors'] += 1
                entry['tokens'] += ((line.token_input or 0)
                                    + (line.token_output or 0))
                # Verktygets egen varaktighet finns inte som fält; vi mäter
                # turen (user → tool-rad). Det är den tid användaren väntade
                # på att verktyget skulle bli klart, vilket är vad som syns.
                if line.first_tool_seconds:
                    entry['_durations'].append(line.first_tool_seconds)
            for entry in stats.values():
                entry['error_rate'] = (
                    entry['errors'] / entry['calls'] if entry['calls'] else 0.0)
                entry['p50_seconds'] = self._percentile(
                    entry.pop('_durations'), 50)
            report.tool_stats = stats

    def generate_weekly_report(self, quest=None):
        """Cron: generate kaizen reports for all (or one) active quests.

        Returns the contract shape (cron-task-result-ai D5/D6): one object
        row per created report and `count` = reports created. A run that
        created nothing returns `count = 0` with a summary — that is a
        completed run, not an absence of measurement.

        No source is examined (the row is the CREATED report, not an object
        the run acted on), so `model`/`res_id` are the target and
        `result_model`/`result_id` stay empty.
        """
        if quest:
            coworkers = quest
        else:
            coworkers = self.env['ai.coworker'].search([('status', '=', 'active')])

        today = date.today()
        week_start = today - timedelta(days=today.weekday() + 7)  # Last Monday
        week_end = week_start + timedelta(days=6)  # Last Sunday

        objects = []
        for q in coworkers:
            # Skip if already generated this week
            existing = self.search([
                ('coworker_id', '=', q.id),
                ('week_start', '=', week_start),
            ], limit=1)
            if existing:
                continue

            report = self._create_report_for_quest(q, week_start, week_end)
            if report:
                objects.append({
                    'model': 'ai.kaizen.report', 'id': report.id,
                    'role': 'created',
                })

        created = len(objects)
        _logger.info('Kaizen: generated %d reports for week %s',
                     created, week_start.isoformat())
        return {
            'result': {
                'count': created,
                'summary': '%d reports for week %s' % (
                    created, week_start.isoformat()),
            },
            'objects': objects,
        }

    def _create_report_for_quest(self, quest, week_start, week_end):
        """Create a single kaizen report for one coworker."""
        # Gather data
        week_data = self._gather_week_data(quest, week_start, week_end)
        prev_data = self._gather_previous_week(quest, week_start)

        if not week_data['session_count'] and not week_data['feedback_count']:
            return False  # No activity, skip

        # Calculate trends
        #
        # Trendnycklarna sätts ALLTID — även när förra veckan saknas eller
        # var tom. Tidigare sattes de bara i `if`-grenen, och
        # `_analyze_findings` läser `data['cost_trend']` ovillkorligt: en
        # medarbetare i sin första vecka fick KeyError, hela analysen
        # svaldes av `except` i `_create_report_for_quest`, och rapporten
        # skrevs med NOLL fynd. Tyst — felet syntes bara som en WARNING.
        # Mätt 2026-12-11: ny coworker → 'cost_trend' i loggen, 0 findings.
        # 0.0 = ingen jämförelse gjord, inte "oförändrat".
        week_data['session_trend'] = 0.0
        week_data['cost_trend'] = 0.0
        week_data['error_trend'] = 0.0
        if prev_data and prev_data['session_count']:
            week_data['session_trend'] = _trend(
                week_data['session_count'], prev_data['session_count'])
            week_data['cost_trend'] = _trend(
                week_data['total_sys_tokens'], prev_data['total_sys_tokens'])
            week_data['error_trend'] = _trend(
                week_data['error_count'], prev_data['error_count'])

        # Create report
        report = self.create({
            'coworker_id': quest.id,
            'week_start': week_start,
            'week_end': week_end,
            'status': 'draft',
            **{k: v for k, v in week_data.items()
               if k in self._fields},
        })

        # Generate findings (uses cheap LLM for analysis)
        try:
            findings = self._analyze_findings(quest, report, week_data)
            for f in findings:
                finding = self.env['ai.kaizen.finding'].create({
                    'report_id': report.id,
                    **f,
                })
                # HITL: propose orchestration skill improvement
                try:
                    report._generate_skill_suggestion(f)
                except Exception as se:
                    _logger.warning('Skill suggestion failed: %s', se)
        except Exception as e:
            _logger.warning('Kaizen analysis failed for %s: %s', quest.name, e)
            # Still create the report even if analysis fails

        # Generate report text
        report.report_text = report._render_report()
        report.status = 'generated'

        # Post to quest
        if quest:
            quest.message_post(
                body=report.report_text,
                message_type='notification',
            )

        # Mark ONBOARD candidates as presented (Hole 2)
        onboard_candidates = self.env['ai.onboard.candidate'].search([
            ('status', '=', 'new'),
        ])
        if onboard_candidates:
            onboard_candidates.write({
                'status': 'presented',
                'presented_at_kaizen': report.id,
            })
            # Append ONBOARD section to report
            onboard_text = _render_onboard_section(onboard_candidates)
            report.report_text = (report.report_text or '') + onboard_text
            report.coworker_id.message_post(
                body=onboard_text,
                message_type='notification',
            )

        _logger.info('Kaizen report for %s: %d sessions, %d errors, %d findings',
                     quest.name, week_data['session_count'],
                     week_data['error_count'], len(report.finding_ids))
        return report

    def _gather_week_data(self, quest, week_start, week_end):
        """Gather metrics for the specified week.

        ── Cross-user-läsning (odoo-mind-memory-scope-isolation) ──────────
        Kaizen läser AVSIKTLIGT alla användares sessioner för coworkern inom
        veckofönstret — det är hela poängen med veckoträningen. Detta är det
        ENDA sanktionerade undantaget från ägarisoleringen, och det är:

          * bundet till coworkern (inte globalt)
          * tidsbegränsat till veckan
          * läsning för aggregering — aldrig injektion i en enskild
            användares prompt

        Lärdomar skrivs tillbaka som coworker-globala koncept
        (`source_user_id = NULL`), inte som en användares minne.
        """
        week_start_dt = datetime.combine(week_start, datetime.min.time())
        week_end_dt = datetime.combine(week_end, datetime.max.time())

        lines = self.env['ai.coworker.session.line'].search([
            ('session_id.coworker_id', '=', quest.id),
            ('create_date', '>=', week_start_dt),
            ('create_date', '<=', week_end_dt),
            # informative=True = spårbarhet (per-agent), inte budget
            # (utfall-och-tokenmatning 5.3). Utan detta matchar inte
            # veckosummorna budgeten.
            ('informative', '=', False),
        ])

        sessions = self.env['ai.coworker.session'].search([
            ('coworker_id', '=', quest.id),
            ('create_date', '>=', week_start_dt),
            ('create_date', '<=', week_end_dt),
        ])

        # Spårbarhet (task 3.3): logga varje cross-user-läsning.
        _logger.info(
            'Kaizen cross-user read: coworker=%s week %s..%s — %d sessions from %d users',
            quest.name, week_start, week_end, len(sessions),
            len(set(sessions.mapped('user_id').ids)))

        error_sessions = sessions.filtered(lambda s: s.status == 'error')

        # Feedback from ai.memory
        feedback = self.env['ai.memory'].search([
            ('quest_id', '=', quest.id),
            ('category', '=', 'feedback'),
            ('create_date', '>=', week_start_dt),
            ('create_date', '<=', week_end_dt),
        ])

        total_tokens = sum(l.token_input + l.token_output for l in lines)
        total_sys = sum(l.token_sys or 0 for l in lines)

        # Utfalls-fördelning (utfall-och-tokenmatning 5.6): räknas ur
        # sessionernas typade finish_reason, så kaizen kan larma på
        # loop-trötthet (max_rounds), trunkering (length) och omätt usage.
        finish_counts = {}
        for s in sessions:
            fr = s.finish_reason or ''
            if fr:
                finish_counts[fr] = finish_counts.get(fr, 0) + 1
        n_sessions = len(sessions) or 1

        return {
            'session_count': len(sessions),
            'total_sys_tokens': total_sys,
            'total_input_tokens': sum(l.token_input for l in lines),
            'total_output_tokens': sum(l.token_output for l in lines),
            'error_count': len(error_sessions),
            'feedback_count': len(feedback),
            'avg_response_tokens': (total_tokens // len(lines)) if lines else 0,
            'max_rounds_rate': finish_counts.get('max_rounds', 0) / n_sessions,
            'length_rate': finish_counts.get('length', 0) / n_sessions,
            'usage_unreported': sum(
                1 for l in lines if not l.usage_reported),
        }

    def _gather_previous_week(self, quest, current_week_start):
        """Gather previous week's data for trend comparison."""
        prev_start = current_week_start - timedelta(days=7)
        prev_end = current_week_start - timedelta(days=1)
        return self._gather_week_data(quest, prev_start, prev_end)

    def _analyze_findings(self, quest, report, data):
        """Generate findings from week data. Uses cheap LLM for analysis."""
        findings = []

        # Rule-based findings (fast, no LLM cost)
        if data['error_count'] > 0:
            pct = (data['error_count'] / data['session_count'] * 100) if data['session_count'] else 0
            if pct > 10:
                findings.append({
                    'severity': 'high',
                    'category': 'error',
                    'finding': f"{data['error_count']} of {data['session_count']} sessions ({pct:.0f}%) had errors",
                    'recommendation': f"Review the error causes. Common causes: timeout, tool crash, LLM refusal. "
                                     f"Consider adding error handling or adjusting the timeout.",
                    'evidence': f"Errors: {data['error_count']}/{data['session_count']} sessions",
                })

        if data['cost_trend'] > 20:
            findings.append({
                'severity': 'medium',
                'category': 'cost',
                'finding': f"System token usage increased by {data['cost_trend']:.0f}% compared with last week",
                'recommendation': "Consider switching to a cheaper model for routine tasks, or setting a monthly cap.",
                'evidence': f"This week: {data['total_sys_tokens']:,} tokens. Trend: +{data['cost_trend']:.0f}%",
            })

        if data['feedback_count'] > 0:
            findings.append({
                'severity': 'low',
                'category': 'feedback',
                'finding': f"{data['feedback_count']} improvement suggestions were received this week",
                'recommendation': "Review the improvement suggestions and update the coworker description or skills.",
                'evidence': f"Feedback count: {data['feedback_count']}",
            })

        # Eval-regel (wire-orphaned-core-mechanisms 6.1): sjunker accuracy
        # mellan två run är det den enda signalen som svarar på "blev det
        # bättre?" — sessionstrenden mäter aktivitet, inte förmåga. Fyndet
        # är ett FÖRSLAG (status='pending'): det appliceras aldrig av sig
        # självt.
        if report.eval_accuracy_trend:
            previous = self._previous_eval_accuracy(quest, report)
            if previous is not None and report.eval_accuracy_trend < previous:
                findings.append({
                    'severity': 'medium',
                    'category': 'performance',
                    'finding': (
                        f"Eval accuracy dropped from {previous:.0%} to "
                        f"{report.eval_accuracy_trend:.0%}"),
                    'recommendation': (
                        'Review the cases that failed in the latest eval run and fix the cause before next week — otherwise we only measure that it got worse.'),
                    'evidence': (
                        f"previous_accuracy={previous:.4f}, "
                        f"current_accuracy={report.eval_accuracy_trend:.4f}"),
                })

        # Utfalls-regler (utfall-och-tokenmatning 5.6): en session som gav upp
        # efter max_rounds ser frisk ut (status='done') men är ett
        # kapacitetsproblem. Samma för trunkering och omätt usage.
        if data.get('max_rounds_rate', 0) > 0.2:
            findings.append({
                'severity': 'medium',
                'category': 'outcome',
                'finding': (f"{data['max_rounds_rate']*100:.0f}% of the sessions "
                            f"hit max_rounds without finishing"),
                'recommendation': ("Simplify the task or raise max_iterations. Repeated max_rounds means the loop gives up, not that the model finished."),
                'evidence': f"max_rounds_rate={data['max_rounds_rate']:.2f}",
            })

        if data.get('length_rate', 0) > 0.1:
            findings.append({
                'severity': 'medium',
                'category': 'outcome',
                'finding': (f"{data['length_rate']*100:.0f}% av sessionerna "
                            f"trunkerades av modellens max_tokens"),
                'recommendation': ("Raise the model max_tokens or ask for shorter answers. Truncation loses the end of the answer."),
                'evidence': f"length_rate={data['length_rate']:.2f}",
            })

        if data.get('usage_unreported', 0) > 0:
            findings.append({
                'severity': 'low',
                'category': 'cost',
                'finding': (f"{data['usage_unreported']} lines had no "
                            f"token usage — the cost is unmeasured"),
                'recommendation': ("Check the provider usage reporting. Unmeasured is not free."),
                'evidence': f"usage_unreported={data['usage_unreported']}",
            })

        # Retention-regel (memory-retention-enforcement 6.2): en cron som
        # slutar köra är TYST — inget fel, inget larm, bara koncept som
        # aldrig gallras. `_cron_enforce_retention()` mäter därför antalet
        # FÖRFALLNA MEN EJ ARKIVERADE koncept. Växer den siffran mellan två
        # körningar har verkställigheten slutat fungera, och det är först då
        # det syns. Oförändrat eller minskande tal är inget fynd (6.3): en
        # konstant eftersläpning är inte en regression.
        retention = self._retention_backlog_finding()
        if retention:
            findings.append(retention)

        # Verktygs- och svarstidsregler (kaizen-report-visibility 3.2/3.3).
        # Båda läser rapportens compute-fält — samma siffror som vyn visar,
        # så ett fynd aldrig kan påstå något annat än tabellen bredvid det.
        findings.extend(self._tool_findings(report))
        slow = self._slow_response_finding(report)
        if slow:
            findings.append(slow)

        return findings

    def _tool_findings(self, report):
        """Ett fynd per verktyg med hög felkvot (3.2).

        Trösklarna är avsiktligt höga (20 % och 5 anrop): 1 fel av 3 är
        33 %, men säger ingenting om verktyget — det säger att det kördes
        tre gånger. Fyndet är ett FÖRSLAG (status='pending'), precis som
        alla andra kaizen-fynd.
        """
        findings = []
        for tool_name, stats in (report.tool_stats or {}).items():
            calls = stats.get('calls', 0)
            rate = stats.get('error_rate', 0.0)
            if calls < self.TOOL_MIN_CALLS or rate <= self.TOOL_ERROR_RATE_THRESHOLD:
                continue
            errors = stats.get('errors', 0)
            findings.append({
                'severity': 'medium',
                'category': 'error',
                'finding': (
                    f"The tool '{tool_name}' failed in {errors} of {calls} "
                    f"calls ({rate:.0%})"),
                'recommendation': (
                    f"Review the {tool_name} calls that failed — the "
                    'arguments and the error text are on the tool lines. A '
                    'tool that fails one call in five is not a model problem.'),
                'evidence': (
                    f"tool={tool_name}, calls={calls}, errors={errors}, "
                    f"error_rate={rate:.3f}"),
            })
        return findings

    def _slow_response_finding(self, report):
        """Fynd när p95-svarstiden är lång (3.3).

        Tyst när för få rader är mätta: en p95 ur tre mätpunkter är den
        högsta av tre, inte en percentil. `measured_line_count` bär det
        antalet, så grinden är mätbar och inte en gissning.
        """
        if report.measured_line_count < self.SLOW_MIN_SAMPLES:
            return None
        if report.p95_visible_seconds <= self.SLOW_P95_SECONDS:
            return None
        return {
            'severity': 'medium',
            'category': 'performance',
            'finding': (
                f"Every twentieth answer waited "
                f"{report.p95_visible_seconds:.0f} s for the first visible "
                f"token (p95)"),
            'recommendation': (
                'Check the slowest turns: a turn that reasons before '
                'answering shows up here while p50 looks fine. Consider a '
                'faster model for routine tasks, or fewer rounds per turn.'),
            'evidence': (
                f"p95_visible_seconds={report.p95_visible_seconds:.1f}, "
                f"p50_visible_seconds={report.p50_visible_seconds:.1f}, "
                f"measured_lines={report.measured_line_count}"),
        }

    def _retention_backlog_finding(self):
        """Fynd när eftersläpningen av utgångna koncept växer (6.2/6.3).

        Läser mätvärdet som `ai.okf.concept._cron_enforce_retention()`
        skriver. Saknas det (cronen har aldrig kört) finns ingenting att
        jämföra med — och då ska kaizen inte larma om sin egen frånvaro.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.retention_metrics')
        if not raw:
            return None
        try:
            metrics = json.loads(raw)
        except (TypeError, ValueError):
            _logger.warning(
                'Kaizen: ai_agent_core.retention_metrics is not JSON: %r',
                raw)
            return None
        history = metrics.get('history') or []
        if len(history) < 2:
            return None
        previous = history[-2].get('overdue', 0)
        current = history[-1].get('overdue', 0)
        if current <= previous:
            return None
        return {
            'severity': 'high',
            'category': 'error',
            'finding': (
                f"The retention backlog is growing: {previous} → {current} "
                f"expired concepts not yet archived"),
            'recommendation': (
                'Check that ai_retention_enforce runs. A growing number of expired concepts means the archiving cron is not enforcing retention — and then the purge deadline is once again only a declaration.'),
            'evidence': (
                f"previous_overdue={previous}, current_overdue={current}, "
                f"runs={len(history)}"),
        }

    def _previous_eval_accuracy(self, quest, report):
        """Accuracy från runnet FÖRE det senaste (None om det saknas).

        Två run krävs för att kunna säga något om riktning (samma krav som
        `core.eval.analyze_trend`: `len(runs) < 2` → tom trend). Det
        senaste runnet är det som skrevs till `report.eval_accuracy_trend`,
        så jämförelsen görs mot näst senaste.
        """
        runs = self.env['ai.eval.run'].search(
            [('coworker_id', '=', quest.id)],
            order='run_date desc, id desc', limit=2)
        if len(runs) < 2:
            return None
        return runs[1].accuracy

    def _generate_skill_suggestion(self, finding):
        """Generate an orchestration skill improvement suggestion (HITL).

        Looks for the coworker's orchestration skill and proposes a
        recipe_text update based on the finding. Stored as JSON on the
        finding so the human can review and apply via action_apply_to_skill().
        """
        coworker = self.coworker_id
        skill = None
        for s in coworker.skill_ids:
            if s.name and 'orchestration' in s.name.lower():
                skill = s
                break
        if not skill:
            return

        import json
        suggested_recipe = skill.recipe_text
        notes = ''
        ftext = (finding.get('finding') or '').lower()

        # Heuristics: propose recipe additions based on finding category
        if 'fel' in ftext or 'error' in ftext:
            suggested_recipe += (
                '\n\n## Error handling\n- On a failed delegation, try another specialist or return to the user.\n- Log errors for kaizen analysis.'
            )
            notes = f"Lade till felhantering: {finding.get('finding', '')[:200]}"
        elif 'kostnad' in ftext or 'cost' in ftext or 'token' in ftext:
            suggested_recipe += (
                '\n\n## Cost efficiency\n- Delegate only when the specialist adds value; otherwise answer directly.\n- Limit the context per delegation.'
            )
            notes = f"Lade till kostnadsoptimering: {finding.get('finding', '')[:200]}"
        elif 'feedback' in ftext or 'improvement' in ftext:
            notes = f"Feedback att beakta: {finding.get('finding', '')[:200]}"

        if suggested_recipe != skill.recipe_text:
            self.env['ai.kaizen.finding'].create({
                'report_id': self.id,
                'severity': 'low',
                'category': 'skill_gap',
                'finding': f"Suggests an improvement to the orchestration skill '{skill.name}'",
                'recommendation': 'Review and apply the suggestion to the skill.',
                'evidence': finding.get('evidence', ''),
                'skill_suggestion': json.dumps({
                    'skill_id': skill.id,
                    'suggested_recipe': suggested_recipe,
                    'notes': notes,
                }),
            })

    def _render_statistics(self):
        """Statistikavsnittet i `report_text` (4.1/4.2).

        Returnerar en lista av rader, eller tom lista när inget finns att
        visa. Varje del utelämnas för sig: en vecka kan ha verktygsdata men
        ingen svarstidsmätning, och då ska bara verktygen visas.
        """
        self.ensure_one()
        lines = []

        # Svarstider — bara om något faktiskt mättes.
        if self.measured_line_count:
            parts = [f"p50 {self.p50_visible_seconds:.1f} s",
                     f"p95 {self.p95_visible_seconds:.1f} s"]
            if self.p50_turn_seconds:
                parts.append(f"hela turen {self.p50_turn_seconds:.1f} s")
            lines.append("## ⏱️ Svarstider")
            lines.append(f"- {' · '.join(parts)} "
                         f"({self.measured_line_count} mätta turer)")

        # Utfallsfördelning — läsbar även när inget fynd utlöstes.
        breakdown = self.finish_reason_breakdown or {}
        if breakdown:
            total = sum(breakdown.values()) or 1
            lines.append("")
            lines.append("## 🎯 Utfall")
            for reason, count in sorted(breakdown.items(),
                                        key=lambda kv: -kv[1]):
                pct = count / total * 100
                # ⚠️ på de utfall som ser friska ut men inte är det
                # (utfall-och-tokenmatning 5.6).
                flag = ' ⚠️' if reason in ('max_rounds', 'length') else ''
                lines.append(f"- {reason}: {count} ({pct:.0f}%){flag}")

        # Verktyg — topp 5 på anrop, med felkvot.
        tool_stats = self.tool_stats or {}
        if tool_stats:
            lines.append("")
            lines.append("## 🔧 Verktyg")
            ordered = sorted(tool_stats.items(),
                             key=lambda kv: -kv[1].get('calls', 0))[:5]
            for name, s in ordered:
                rate = s.get('error_rate', 0.0)
                flag = ' ⚠️' if rate > self.TOOL_ERROR_RATE_THRESHOLD else ''
                lines.append(
                    f"- {name}: {s.get('calls', 0)} anrop, "
                    f"{rate:.0%} fel{flag}")

        return lines

    def _render_report(self):
        """Render kaizen report as text."""
        self.ensure_one()
        quest_name = self.coworker_id.name

        lines = [
            f"📊 **Kaizen-rapport: {quest_name}**",
            f"Vecka {self.week_start.isoformat()} — {self.week_end.isoformat()}",
            "",
            "## 📈 Overview",
            f"- {self.session_count} sessioner",
            f"- {self.total_sys_tokens:,} systemtokens",
            f"- {self.error_count} fel",
            f"- {self.feedback_count} improvement suggestions",
        ]

        if self.session_trend:
            lines.append(f"- Session-trend: {self.session_trend:+.0f}%")
        if self.cost_trend:
            lines.append(f"- Kostnadstrend: {self.cost_trend:+.0f}%")
        # 4.1 — veckans mätpunkt. Utelämnas när inget run finns: 0.0 är
        # "ingen mätning", inte "noll rätt" (samma princip som fältets
        # help-text).
        if self.eval_accuracy_trend:
            lines.append(
                f"- Eval-accuracy: {self.eval_accuracy_trend:.0%}")

        # ── Statistik (kaizen-report-visibility 4.1/4.2) ────────────────
        # Läser SAMMA compute-fält som form-vyn, inte `week_data`-dictet.
        # Annars kan notisen och posten säga olika saker om samma vecka —
        # och den som bara läser notisen ser då fel tal.
        #
        # Svarstider utelämnas helt när inget är mätt (4.2): "0 s" är en
        # lögn om att något gick snabbt. Samma regel som fältets help-text.
        stats = self._render_statistics()
        if stats:
            lines.append("")
            lines.extend(stats)

        # Findings by severity
        findings = self.finding_ids.sorted('severity', reverse=True)
        if findings:
            lines.append("")
            lines.append("## 🔍 Fynd")

            for f in findings:
                icon = {'high': '🔴', 'medium': '⚠️', 'low': '💡'}.get(f.severity, '•')
                lines.append(f"\n{icon} **{f.finding}** ({f.severity})")
                if f.recommendation:
                    lines.append(f"  → {f.recommendation}")
                if f.evidence:
                    lines.append(f"  *Evidens:* {f.evidence}")
                # 4.2 — utfall av åtgärden, bara för applicerade fynd som
                # verifierats. Ett fynd utan `verification` har inte mätts
                # ännu, och ska inte se ut som om det gjort det.
                if f.verification:
                    outcome_icon = {
                        'improved': '✅',
                        'unchanged': '➖',
                        'worse': '❌',
                    }.get(f.verification, '•')
                    outcome_label = dict(
                        f._fields['verification'].selection).get(
                            f.verification, f.verification)
                    detail = (
                        f" ({f.verification_evidence})"
                        if f.verification_evidence else '')
                    lines.append(
                        f"  {outcome_icon} **Utfall:** {outcome_label}"
                        f"{detail}")

        if not findings:
            lines.append("\n✅ No remarks this week.")

        return '\n'.join(lines)


class AIKaizenFinding(models.Model):
    _name = 'ai.kaizen.finding'
    _description = 'Kaizen Finding'
    _order = 'severity desc, id asc'

    report_id = fields.Many2one('ai.kaizen.report', required=True,
                                 ondelete='cascade', string='Report')
    severity = fields.Selection([
        ('low', '💡 Suggestion'),
        ('medium', '⚠️ Varning'),
        ('high', '🔴 Kritisk'),
    ], required=True, default='low')
    category = fields.Selection([
        ('cost', 'Kostnad'),
        ('error', 'Fel'),
        ('performance', 'Prestanda'),
        ('skill_gap', 'Kompetensgap'),
        ('feedback', 'Feedback'),
    ], required=True, default='error')
    finding = fields.Text('Finding', required=True)
    recommendation = fields.Text('Recommendation')
    evidence = fields.Text('Evidence')
    # Orchestration skill suggestion (JSON: {skill_id, suggested_recipe, notes})
    skill_suggestion = fields.Text('Skill Suggestion',
        help='JSON: {skill_id, suggested_recipe, notes} for HITL skill update.')
    status = fields.Selection([
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('applied', 'Applied'),
    ], default='pending')

    # ── Utfallsverifiering (kaizen-eval-learning-loop 3.1–3.5) ────────
    # Ett applicerat fynd får ett VERIFIERAT utfall: eval-accuracy före
    # och efter `applied_at`. Fälten är tomma tills en körning skett efter
    # appliceringen — bättre tomt än fel (proposal, Risk).
    applied_at = fields.Datetime(
        'Applied At', readonly=True,
        help='When the suggestion was applied to the skill. The measurement point the verification compares before and after.')
    verification = fields.Selection([
        ('improved', 'Improved'),
        ('unchanged', 'Unchanged'),
        ('worse', 'Worse'),
    ], string='Verification',
        help='The outcome of the action, measured as eval accuracy before and after applied_at. Empty = no run has happened since the application yet.')
    verification_evidence = fields.Text(
        'Verification Evidence',
        help='T.ex. "accuracy 0.62 → 0.81". Skrivs samtidigt som '
             'verification och fryses sedan.')

    def action_approve(self):
        self.status = 'approved'

    def action_reject(self):
        self.status = 'rejected'

    def action_apply_to_skill(self):
        """Apply approved skill suggestion to the orchestration skill (HITL)."""
        self.ensure_one()
        if self.status != 'approved':
            raise ValueError('Only approved findings can be applied to skills.')
        if not self.skill_suggestion:
            return False
        import json
        try:
            data = json.loads(self.skill_suggestion)
        except json.JSONDecodeError:
            return False
        skill = self.env['ai.skill'].browse(data.get('skill_id', 0))
        if not skill.exists():
            return False
        skill.action_apply_kaizen_suggestion(
            suggested_recipe=data.get('suggested_recipe'),
            notes=data.get('notes', '') or f'Kaizen finding: {self.finding[:200]}')
        self.status = 'applied'
        # 3.1 — mätpunkten. Sätts när status blir 'applied', inte när
        # fyndet skapas: verifieringen jämför accuracy FÖRE och EFTER
        # åtgärden, och åtgärden sker här.
        self.applied_at = fields.Datetime.now()
        return True

    def action_apply(self):
        """Apply the recommended fix."""
        self.ensure_one()
        quest = self.report_id.coworker_id

        if self.category == 'skill_gap':
            # Try to add a skill
            pass  # Complex — needs skill matching
        elif self.category == 'cost':
            # TODO: suggest model change
            pass
        elif self.category == 'error':
            # TODO: adjust timeout or error handling
            pass

        self.status = 'applied'
        self.applied_at = fields.Datetime.now()

    # ── Utfallsverifiering (kaizen-eval-learning-loop 3.3–3.5) ────────

    #: Tröskel för "förbättrad"/"försämrad" i accuracy. Mindre rörelser än
    #: så är brus: ett enskilt fall av tio väger 0.1, och att kalla det en
    #: förbättring hade gjort fältet till en slumpgenerator.
    VERIFICATION_THRESHOLD = 0.05

    @api.model
    def _verify_applied_findings(self):
        """Sätt `verification` på applicerade fynd (3.3–3.5).

        Anropas från `_cron_run_evals()` EFTER att runnet skrivits (3.6) —
        inte från `generate_weekly_report`. Skälet är att mätpunkten är
        körningen, inte rapporten: ett fynd som applicerats ska verifieras
        nästa gång fallen faktiskt körs.

        Ett fynd verifieras EN gång: `verification` frystes vid första
        mätningen (design D2, "en mätpunkt"). Uppföljning över flera
        veckor är ett separat change.

        Returns:
            int: antal fynd som fick ett utfall.
        """
        findings = self.search([
            ('status', '=', 'applied'),
            ('applied_at', '!=', False),
            ('verification', '=', False),
        ])
        verified = 0
        for finding in findings:
            if finding._verify_outcome():
                verified += 1
        if verified:
            _logger.info('Kaizen: %d applicerade fynd verifierade', verified)
        return verified

    def _verify_outcome(self):
        """Jämför accuracy före och efter `applied_at` för ett fynd.

        "Före" = senaste `ai.eval.run` för medarbetaren med
        `run_date < applied_at`. "Efter" = första run med
        `run_date > applied_at`.

        Saknas någon av dem → inget utfall (3.4). Tyst, inte `unchanged`:
        en vecka utan körning säger ingenting om åtgärden, och att skriva
        "oförändrat" hade påstått en mätning som inte gjorts.

        `worse` skapar ett nytt fynd med `severity='high'` (3.5) som
        refererar det ursprungliga fyndet i `evidence`.

        Returns:
            bool: True om ett utfall sattes.
        """
        self.ensure_one()
        coworker = self.report_id.coworker_id
        if not coworker or not self.applied_at:
            return False

        Run = self.env['ai.eval.run']
        before = Run.search([
            ('coworker_id', '=', coworker.id),
            ('run_date', '<', self.applied_at),
            # Ett run utan fall mäter ingenting — accuracy 0.0 där är
            # frånvaro av data, inte ett nederlag.
            ('total_cases', '>', 0),
        ], order='run_date desc, id desc', limit=1)
        after = Run.search([
            ('coworker_id', '=', coworker.id),
            ('run_date', '>', self.applied_at),
            ('total_cases', '>', 0),
        ], order='run_date asc, id asc', limit=1)
        if not before or not after:
            return False

        delta = after.accuracy - before.accuracy
        if delta > self.VERIFICATION_THRESHOLD:
            outcome = 'improved'
        elif delta < -self.VERIFICATION_THRESHOLD:
            outcome = 'worse'
        else:
            outcome = 'unchanged'

        evidence = (
            f"accuracy {before.accuracy:.2f} → {after.accuracy:.2f} "
            f"({delta:+.2f}), run {before.id} → {after.id}")
        self.write({
            'verification': outcome,
            'verification_evidence': evidence,
        })
        _logger.info(
            'Kaizen: fynd %s verifierat — %s (%s)',
            self.id, outcome, evidence)

        if outcome == 'worse':
            self._create_regression_finding(before, after, evidence)
        return True

    def _create_regression_finding(self, before, after, evidence):
        """Skapa ett high-fynd när åtgärden gjorde det sämre (3.5).

        Fyndet hamnar på SAMMA rapport som det ursprungliga: det är samma
        veckas kedja (fynd → åtgärd → utfall), och rapporten är den plats
        en människa läser. `evidence` namnger det ursprungliga fyndet så
        kedjan går att följa bakåt.
        """
        self.ensure_one()
        return self.env['ai.kaizen.finding'].create({
            'report_id': self.report_id.id,
            'severity': 'high',
            'category': 'performance',
            'finding': (
                'The action made it worse: eval accuracy dropped after the '
                f'finding was applied ({evidence})'),
            'recommendation': (
                'Revert or reconsider the change. An applied suggestion that lowers accuracy is a regression, not an improvement.'),
            'evidence': (
                f'original_finding={self.id}: {self.finding[:200]} | '
                f'{evidence}'),
        })


def _trend(current, previous):
    """Calculate percentage change, avoiding division by zero."""
    if not previous:
        return 0.0
    return ((current - previous) / previous) * 100


def _render_onboard_section(candidates):
    """Render ONBOARD findings as kaizen report section."""
    if not candidates:
        return ''

    lines = [
        "",
        "## 🆕 Opportunities found (ONBOARD)",
    ]
    for c in candidates:
        icon = {
            'data_quality': '📊',
            'repetitive_task': '🔄',
            'module_gap': '🧩',
            'error_pattern': '❌',
            'integration': '🔌',
        }.get(c.source, '•')
        lines.append(f"\n{icon} **{c.description}**")
        lines.append(f"  Typ: {c.suggested_quest_type} | Confidence: {c.confidence:.0%}")
        if c.record_count:
            lines.append(f"  Antal: {c.record_count} poster")

    return '\n'.join(lines)
