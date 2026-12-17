# -*- coding: utf-8 -*-
"""ai.skill — agentskills.io-compatible skill model."""

import logging
from odoo import models, fields, api

_logger = logging.getLogger(__name__)


class AISkill(models.Model):
    _name = 'ai.skill'
    _description = 'AI Skill'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'category, name asc'

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    description = fields.Text(required=True,
        help='Max 1024 chars per agentskills.io standard.')

    # Visual
    image_128 = fields.Image('Image', max_width=128, max_height=128)
    color = fields.Integer(default=lambda self: __import__('random').randint(1, 11))

    # Source
    github_url = fields.Char('GitHub URL',
        help='URL to the original skill repository on GitHub')
    source_type = fields.Selection([
        ('odoo', 'Created in Odoo'),
        ('github', 'Imported from GitHub'),
        ('pi', 'Pi Agent Skill'),
    ], default='odoo')
    source_locator = fields.Char(
        'Source Locator',
        help='Path of the SKILL.md this record was imported from. '
             'Only set for source_type=pi.')
    source_hash = fields.Char(
        'Source Hash',
        help='SHA-256 hex digest of the source file content. Used to skip '
             'writes when the file is unchanged.')
    last_synced = fields.Datetime(
        'Last Synced',
        help='When the record was last successfully imported from disk.')

    def _compute_github_avatar(self):
        """Fetch GitHub user avatar when source_type is github."""
        for skill in self:
            if skill.source_type == 'github' and skill.github_url and not skill.image_128:
                import re, base64, urllib.request, ssl
                m = re.search(r'github\.com/([^/]+)', skill.github_url)
                if m:
                    user = m.group(1)
                    try:
                        ctx = ssl.create_default_context()
                        ctx.check_hostname = False
                        ctx.verify_mode = ssl.CERT_NONE
                        req = urllib.request.Request(
                            f'https://github.com/{user}.png',
                            headers={'User-Agent': 'Odoo'}
                        )
                        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
                            skill.image_128 = base64.b64encode(resp.read())
                    except Exception:
                        pass  # best-effort: tyst fallback — se etiketteringsregeln

    # Trigger
    trigger_keywords = fields.Char('Trigger Keywords',
        help='Comma-separated keywords')

    # Recipe
    recipe_text = fields.Text('Recipe',
        help='The canonical procedure. Agent reads this when activated.')

    # Compatibility
    compatibility = fields.Selection([
        ('any', 'Any Agent'),
        ('odoo', 'Odoo Agent'),
        ('pi_python', 'Pi Python Agent'),
        ('pi_node', 'Pi Node.js Agent'),
    ], default='any')

    # Required agents
    requires_agent_ids = fields.Many2many('ai.agent', 'ai_skill_required_agent_rel',
        'skill_id', 'agent_id', string='Required Agents',
        help='Agents that must exist for this skill to function. '
             'Auto-created when skill is activated on a coworker.')

    # Åtkomstgrupper (ai-agent-core-fault-remediation A4/5.4).
    # Tom = skillen är öppen för alla inloggade. Satt = bara användare som
    # delar minst en grupp får läsa `recipe_text` via /ai/skill/<id>.
    # Fältet fanns inte tidigare: rutten var publik och returnerade hela
    # receptet till vem som helst som kunde gissa ett id.
    group_ids = fields.Many2many(
        'res.groups', 'ai_skill_group_rel', 'skill_id', 'group_id',
        string='Access Groups',
        help='Only users sharing at least one of these groups may read the '
             "skill's recipe through the public /ai/skill endpoint.")

    # Verify
    success_cases = fields.Text('Success Cases')
    failure_cases = fields.Text('Failure Cases')

    # Category
    category = fields.Selection([
        ('accounting', 'Accounting'),
        ('development', 'Development'),
        ('infrastructure', 'Infrastructure'),
        ('analysis', 'Analysis'),
        ('communication', 'Communication'),
        ('research', 'Research'),
        ('general', 'General'),
    ], default='general')

    # Stats
    use_count = fields.Integer(default=0)
    version = fields.Integer(default=1)
    last_improved = fields.Datetime('Last Improved')
    agent_count = fields.Integer(compute='_compute_agent_count')
    session_line_count = fields.Integer(compute='_compute_session_line_count')
    session_tokens_last_30d = fields.Integer(
        compute='_compute_session_tokens_30d', string='Tokens (month)')

    # Improvement
    improvement_guidance = fields.Text('Improvement Guidance')
    improvement_references = fields.Text('Improvement References')
    improvement_suggested_recipe = fields.Text(
        'Suggested Recipe', readonly=True,
        help='A machine-generated suggestion for a new recipe_text, built on the skill own experience (success_cases/failure_cases). Review and apply with the button — nothing is overwritten automatically.')
    improvement_proposed_on = fields.Datetime(
        'Suggestion Created', readonly=True)

    @api.depends()
    def _compute_agent_count(self):
        for r in self:
            r.agent_count = self.env['ai.agent'].search_count([
                ('skill_ids', 'in', r.id)
            ])

    def _compute_session_line_count(self):
        for r in self:
            r.session_line_count = self.env['ai.coworker.session.line'].search_count(
                [('skill_ids', 'in', r.id)])

    def _compute_session_tokens_30d(self):
        for r in self:
            r.session_tokens_last_30d = self.env['ai.coworker.session.line']._tokens_this_month(
                extra=[('skill_ids', 'in', r.id)])

    def action_open_session_lines(self):
        """Open coworker session lines produced by this skill (stat button)."""
        return {
            'name': 'Agenter', 'type': 'ir.actions.act_window',
            'res_model': 'ai.coworker.session.line', 'view_mode': 'list,form',
            'views': [[False, 'list'], [False, 'form']],
            'domain': [('skill_ids', 'in', self.id)],
        }

    def action_improve(self):
        self.ensure_one()
        self.version += 1
        self.last_improved = fields.Datetime.now()
        self.improvement_guidance = False
        self.improvement_references = False

    def action_apply_kaizen_suggestion(self, suggested_recipe=None, notes=''):
        """Apply a kaizen-approved improvement to this skill (HITL).

        Called after a human approves a kaizen finding. Increments version
        and stores improvement history.

        Args:
            suggested_recipe: optional new recipe_text to apply
            notes: human notes about why the change was approved
        """
        self.ensure_one()
        if suggested_recipe:
            self.recipe_text = suggested_recipe
        self.version += 1
        self.last_improved = fields.Datetime.now()
        if notes:
            self.improvement_references = (
                (self.improvement_references or '') + f'\n[{fields.Datetime.now()}] {notes}'
            ).strip()
        self.improvement_guidance = False
        _logger.info('Skill %s improved to version %d', self.name, self.version)

    def action_use(self):
        self.use_count += 1

    # ── Erfarenheter (steg 2: fånga vad som hände) ───────────────────────

    def record_experience(self, note, verdict='success', source=''):
        """Anteckna en erfarenhet från en körning på denna skill.

        Erfarenheten hamnar i success_cases eller failure_cases — INTE i
        recipe_text. Receptet ändras bara via förbättringsloopen
        (improvement_guidance + action_apply_kaizen_suggestion, HITL), så att
        en enskild körning aldrig tyst skriver om en regel.

        Dedup sker på NOTEN (värd + trigger), inte på källan. 121 larm från
        samma värd+trigger ska bli EN rad med räknare — annars växer fältet
        obegränsat och skickas med i varje prompt (dyrare, inte smartare).
        Källhänvisningen i raden är bara den SENASTE.

        :param note:    vad som hände, en rad ('<värd>: <trigger>')
        :param verdict: 'success' (regeln stämde) | 'failure' (den stämde inte)
        :param source:  spårbarhet, t.ex. 'saltstack.alert 2237'
        :return: True om erfarenheten bokfördes
        """
        import re
        self.ensure_one()
        note = (note or '').strip().replace('\n', ' ')[:500]
        if not note:
            return False
        field_name = 'failure_cases' if verdict == 'failure' else 'success_cases'
        lines = [l for l in (self[field_name] or '').split('\n') if l.strip()]
        today = fields.Date.today().isoformat()

        # Redan känd erfarenhet? Öka räknaren och flytta fram källhänvisningen.
        for i, line in enumerate(lines):
            if note in line:
                m = re.search(r'\(seen (\d+) times', line)
                count = (int(m.group(1)) if m else 1) + 1
                lines[i] = '[%s] %s (seen %d times; last %s)' % (
                    today, note, count, source or '-')
                self[field_name] = '\n'.join(lines)
                return True

        lines.append('[%s] %s (last %s)' % (today, note, source or '-'))
        # Tak på antalet rader: fältet skickas med i prompten. Behåll de
        # senaste — äldre erfarenheter har lägre värde än de som är aktuella.
        if len(lines) > self._MAX_EXPERIENCE_LINES:
            lines = lines[-self._MAX_EXPERIENCE_LINES:]
        self[field_name] = '\n'.join(lines)
        _logger.info('Skill %s: experience (%s) logged', self.name, verdict)
        return True

    _MAX_EXPERIENCE_LINES = 40

    # ── Steg 4: förbättringsloopen (HITL) ────────────────────────────────

    _MIN_FAILURES_FOR_IMPROVEMENT = 2

    def _experience_lines(self, field_name):
        return [l for l in (self[field_name] or '').split('\n') if l.strip()]

    def propose_improvement(self, use_llm=True, max_iterations=2):
        """Föreslå ny recipe_text utifrån skillens egna erfarenheter.

        Bygger en ImprovementGuidance ur failure_cases (det regeln gjorde fel)
        och success_cases (det den gjorde rätt) och kör den genom
        core/improve.py. Resultatet hamnar i improvement_suggested_recipe —
        **inget skrivs över automatiskt**, människan applicerar.

        Faller tillbaka på ett deterministiskt förslag om LLM-vägen inte
        kan köras (ingen provider, asyncio-problem). Då får man ändå ett
        underlag att bedöma, och loopen är aldrig tyst.

        :return: True om ett förslag skapades
        """
        self.ensure_one()
        failures = self._experience_lines('failure_cases')
        successes = self._experience_lines('success_cases')
        if len(failures) < self._MIN_FAILURES_FOR_IMPROVEMENT:
            return False

        guidance_text = (
            'The rule in recipe_text triggers on cases that turned out to be false positives. Tighten recipe_text so it no longer matches those, only what it is actually meant to catch. Keep the structure and language of the recipe.'
        )
        suggested = None
        if use_llm:
            # LLM-vägen får aldrig fälla förslaget: ett kastat fel här
            # (provider nere, timeout, gateway som inte känner modellen)
            # ska ge det deterministiska underlaget i stället. Annars blir
            # loopen tyst — precis det som är farligast, eftersom ingen
            # erfarenhet då någonsin blir ett förslag.
            try:
                suggested = self._llm_improve_recipe(
                    guidance_text, failures, successes, max_iterations)
            except Exception:
                _logger.warning(
                    'The LLM path failed for %s — using the deterministic suggestion', self.name, exc_info=True)
                suggested = None
        if not suggested:
            suggested = self._fallback_recipe(failures, successes)

        self.write({
            'improvement_guidance': guidance_text,
            'improvement_references': (
                'Falska positiva (%d):\n%s\n\nLyckade fall (%d):\n%s'
                % (len(failures), '\n'.join(failures[:10]),
                   len(successes), '\n'.join(successes[:5]) or '(inga)')),
            'improvement_suggested_recipe': suggested,
            'improvement_proposed_on': fields.Datetime.now(),
        })
        _logger.info('Skill %s: improvement suggestion created (%d false positives)',
                     self.name, len(failures))
        return True

    def _fallback_recipe(self, failures, successes):
        """Deterministiskt förslag när LLM inte kan köras — inget tyst nolläge."""
        base = (self.recipe_text or '').rstrip()
        known = '\n'.join('- ' + f[:180] for f in failures[:10])
        return (
            base
            + '\n\n## Known false positives (learned)\n'
            + 'These patterns must NOT lead to action:\n'
            + known
        )

    def _improvement_coworker(self):
        """Hitta den medarbetare som äger skillen (för provider-uppslag).

        get_default_provider() kräver en HTTP-request och ger (None, None)
        från cron/shell — därför måste providern hämtas via en coworker, på
        samma sätt som run() gör.
        """
        Coworker = self.env['ai.coworker']
        cw = Coworker.search([('skill_ids', 'in', self.id)], limit=1)
        if cw:
            return cw
        return Coworker.search(
            [('identity_id.skill_ids', 'in', self.id)], limit=1)

    def _improvement_provider(self):
        """(provider, modell) för förbättringsloopen, eller (None, None)."""
        cw = self._improvement_coworker()
        if not cw:
            _logger.info(
                'No coworker owns skill %s — cannot resolve a provider',
                self.name)
            return None, None
        try:
            from odoo.addons.ai_agent_core.core.provider import ProviderFactory
            return ProviderFactory.from_coworker(cw)
        except Exception:
            _logger.warning('Provider lookup failed for %s', self.name,
                            exc_info=True)
            return None, None

    def _llm_improve_recipe(self, guidance_text, failures, successes,
                            max_iterations):
        """Kör core/improve.py synkront. Returnerar nytt recept eller None."""
        import asyncio
        try:
            from odoo.addons.ai_agent_core.core.improve import (
                ImprovementLoop, ImprovementGuidance)

            provider, model_rec = self._improvement_provider()
            if not provider:
                _logger.info('No provider for %s — using fallback',
                             self.name)
                return None
            model_name = None
            try:
                if model_rec:
                    model_name = (model_rec._get_api_name()
                                  if hasattr(model_rec, '_get_api_name')
                                  else model_rec.name)
            except Exception:
                model_name = None
            if not model_name:
                _logger.info('No model for %s — using fallback', self.name)
                return None

            guidance = ImprovementGuidance(
                text=guidance_text,
                false_positives=failures,
                false_negatives=successes[:5],
                severity='medium',
            )
            loop = ImprovementLoop(provider, max_iterations=max_iterations,
                                   model=model_name)

            # Kör i egen tråd med egen event-loop: vi kan stå inuti en
            # körande loop (cron/HTTP) där run_until_complete kastar.
            import threading
            box = {}

            def _worker():
                try:
                    box['run'] = asyncio.new_event_loop().run_until_complete(
                        loop.improve(self.recipe_text or '', guidance))
                except Exception as exc:  # noqa: BLE001
                    box['error'] = exc

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            t.join(timeout=120)
            if box.get('error') or not box.get('run'):
                _logger.warning('improve.py failed for %s: %s',
                                self.name, box.get('error'))
                return None
            result = box['run'].final_output
            return result if result and result.strip() else None
        except Exception:
            _logger.warning('LLM improvement could not run for %s',
                            self.name, exc_info=True)
            return None

    def action_apply_suggested_recipe(self):
        """HITL: applicera det föreslagna receptet (version++ + stämpel)."""
        self.ensure_one()
        suggested = (self.improvement_suggested_recipe or '').strip()
        if not suggested:
            return False
        self.action_apply_kaizen_suggestion(
            suggested_recipe=suggested,
            notes='Experience-based suggestion accepted %s'
                  % fields.Datetime.now().strftime('%Y-%m-%d %H:%M'))
        self.improvement_suggested_recipe = False
        self.improvement_proposed_on = False
        return True

    def action_discard_suggested_recipe(self):
        """HITL: kasta förslaget utan att röra receptet."""
        self.ensure_one()
        self.improvement_suggested_recipe = False
        self.improvement_proposed_on = False
        return True

    @api.model
    def _cron_propose_improvements(self, limit=20, commit=True):
        """Cron: skapa förbättringsförslag för skills med nog många erfarenheter.

        Rör aldrig recipe_text — bara improvement_suggested_recipe. Människan
        godkänner i skill-formuläret.

        :param commit: committa per förslag så ett fel inte rullar tillbaka
            hela körningen. Sätts till False i tester (Odoo tillåter inte
            commit inuti en testtransaktion).
        """
        candidates = self.search([
            ('improvement_suggested_recipe', '=', False),
            ('failure_cases', '!=', False),
        ], limit=limit)
        made = 0
        # I test är `cr.commit` patchad till Odoo:s `forbidden` (se
        # TransactionCase.setUpClass). Att anropa den fäller testet med
        # AssertionError — inte för att koden är fel, utan för att
        # testramverket äger transaktionen. Checkpoint-commit är en
        # driftoptimering; i test fyller den ingen funktion.
        in_test = getattr(self.env.cr.commit, '__name__', '') == 'forbidden'
        for skill in candidates:
            try:
                if skill.propose_improvement():
                    made += 1
                    if commit and not in_test:
                        self.env.cr.commit()
            except Exception:
                _logger.warning('Improvement suggestion failed for %s',
                                skill.name, exc_info=True)
                if commit and not in_test:
                    self.env.cr.rollback()
        _logger.info('Kaizen: %d improvement suggestions created', made)
        return made

    def action_open_skill_builder(self):
        """Open Skill Builder chat for this skill."""
        self.ensure_one()
        builder = self.env['ai.coworker'].search(
            [('name', '=', 'Skill Builder')], limit=1)
        if not builder:
            return {'type': 'ir.actions.act_url', 'url': '/ai/chat', 'target': 'new'}
        url = f'/ai/chat?coworker_id={builder.id}'
        if self.id:
            url += f'&context_skill={self.id}'
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}

    def action_export_skill_md(self):
        """Export skill to agentskills.io-compatible SKILL.md."""
        self.ensure_one()
        import re
        n = re.sub(r'[^a-z0-9-]', '', self.name.lower().replace(' ', '-'))[:64]
        d = (self.description or '')[:1024]
        md = f'''---
name: {n}
description: {d}
compatibility: {self.compatibility}
metadata:
  category: {self.category}
  trigger_keywords: {self.trigger_keywords or ''}
---

{self.recipe_text or ''}
'''
        return {
            'type': 'ir.actions.act_window',
            'name': f'Export {self.name}',
            'res_model': 'ai.skill.export.wizard',
            'view_mode': 'form',
            'views': [[False, 'form']],
            'target': 'new',
            'context': {'default_skill_md': md, 'default_skill_id': self.id},
        }

    # ─────────────────────────────────────────────────────────────
    # Import from the Pi skills filesystem
    #
    # The canonical source of a Pi skill is the filesystem:
    #   <root>/<name>/SKILL.md
    # maintained in the Salt repo and deployed to every minion. Odoo agents
    # read `recipe_text` from the database, so the two must be reconciled.
    # See openspec/changes/pi-skill-sync for the full design.
    # ─────────────────────────────────────────────────────────────

    SKILLS_DEFAULT_ROOT = '/usr/local/share/pi/skills'
    SKILLS_PATH_PARAM = 'ai_agent_core.pi_skills_path'

    @api.model
    def _skill_root(self):
        """Return the configured skill root directory.

        Configurable so the dev box, ledningssystem and a containerised
        Odoo can each point at their own mount without a code change.
        """
        return (self.env['ir.config_parameter'].sudo()
                .get_param(self.SKILLS_PATH_PARAM)
                or self.SKILLS_DEFAULT_ROOT)

    @api.model
    def _discover_skill_files(self, root):
        """Return {path: directory_name} for every <root>/*/SKILL.md.

        Only one level below the root. Hidden directories and deeper
        nesting are ignored.
        """
        import os
        found = {}
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            return found
        for entry in entries:
            if entry.startswith('.'):
                continue
            path = os.path.join(root, entry, 'SKILL.md')
            if os.path.isfile(path):
                found[path] = entry
        return found

    @api.model
    def _parse_skill_md(self, text, fallback_name):
        """Parse a SKILL.md into (name, description, body).

        The file opens with YAML frontmatter delimited by `---`. `name`
        and `description` are read from it; the body is everything after
        the closing delimiter. When `name` is absent the directory name is
        used.
        """
        name = fallback_name
        description = ''
        body = text or ''

        stripped = body.lstrip('\ufeff').lstrip()
        if stripped.startswith('---'):
            lines = stripped.split('\n')
            end = None
            for i in range(1, len(lines)):
                if lines[i].strip() == '---':
                    end = i
                    break
            if end is not None:
                # C (ai-agent-core-fault-remediation): frontmatter är YAML,
                # och YAML tillåter fortsättningsrader — en `description:`
                # som fortsätter på nästa rad (indenterad, eller som
                # block-scalar `>`/`|`). Den tidigare enfaldiga parsern
                # krävde att värdet stod på samma rad; annars blev
                # beskrivningen TOM och filen hoppades över i
                # `_sync_from_filesystem`. 28 av de installerade SKILL.md-
                # filerna har precis den formen.
                fields = {}
                current_key = None
                block_indent = None
                for line in lines[1:end]:
                    if not line.strip():
                        continue
                    indent = len(line) - len(line.lstrip())
                    stripped_line = line.strip()

                    # Fortsättningsrad till föregående nyckel?
                    if current_key and indent > 0 and (
                            block_indent is None or indent >= block_indent
                            or stripped_line[:1] not in ('-',)):
                        # Block-scalar-markörer (>, |, >-, |-) är inte text.
                        if stripped_line in ('>', '|', '>-', '|-', '>+', '|+'):
                            block_indent = None
                            continue
                        fields[current_key] = (
                            fields.get(current_key, '') + ' ' + stripped_line
                        ).strip()
                        continue

                    if ':' not in line:
                        continue
                    key, _, value = line.partition(':')
                    key = key.strip().lower()
                    value = value.strip().strip('"').strip("'")
                    current_key = key
                    block_indent = None
                    if value in ('>', '|', '>-', '|-', '>+', '|+'):
                        # Block-scalar: värdet kommer på följande rader.
                        fields[key] = ''
                        continue
                    if value:
                        fields[key] = value
                    else:
                        # Nyckel utan värde på samma rad — kan fortsätta.
                        fields[key] = ''

                if fields.get('name'):
                    name = fields['name']
                if fields.get('description'):
                    description = ' '.join(
                        fields['description'].split()).strip()
                body = '\n'.join(lines[end + 1:]).strip()

        return name, description, body

    @api.model
    def _skill_slug(self, name):
        """Return an xmlid-safe slug for a skill name."""
        import re
        slug = re.sub(r'[^a-z0-9]+', '_', (name or '').lower()).strip('_')
        return slug or 'unnamed'

    @api.model
    def _sync_from_filesystem(self):
        """Reconcile ai.skill records with the SKILL.md files on disk.

        Idempotent. Matches on `name`, writes the full body to
        `recipe_text`, and only ever touches `source_type='pi'` records.
        A record whose file disappeared is deactivated, never deleted.

        Returns a summary dict with counts and an error list.
        """
        import hashlib
        import os

        summary = {
            'root': '',
            'created': 0,
            'updated': 0,
            'unchanged': 0,
            'deactivated': 0,
            'reactivated': 0,
            'skipped': 0,
            'collisions': [],
            'errors': [],
        }

        root = self._skill_root()
        summary['root'] = root

        # Guard: a missing root must never be read as "everything was
        # deleted". Abort and change nothing.
        if not os.path.isdir(root):
            summary['errors'].append(
                f'Skill root does not exist: {root} — nothing changed')
            _logger.error('ai.skill sync: skill root does not exist: %s', root)
            return summary

        files = self._discover_skill_files(root)
        seen_ids = self.env['ai.skill']
        now = fields.Datetime.now()

        for path, dirname in sorted(files.items()):
            try:
                with open(path, 'r', encoding='utf-8') as fh:
                    content = fh.read()
            except (OSError, UnicodeDecodeError) as exc:
                summary['errors'].append(f'{path}: {exc}')
                _logger.warning('ai.skill sync: cannot read %s: %s', path, exc)
                continue

            name, description, body = self._parse_skill_md(content, dirname)

            if not description:
                summary['errors'].append(
                    f'{path}: no description in frontmatter — skipped')
                _logger.warning(
                    'ai.skill sync: %s has no description — skipped', path)
                continue

            digest = hashlib.sha256(content.encode('utf-8')).hexdigest()

            # active_test=False: a deactivated record must be found so it
            # can be reactivated, not duplicated.
            existing = self.with_context(active_test=False).search(
                [('name', '=', name)], limit=1)

            if existing and existing.source_type != 'pi':
                # Never overwrite a hand-authored skill. recipe_text is
                # agent-visible prompt content.
                #
                # A SKILL.md may still exist for such a skill (6 do today:
                # 5 youtube skills owned by ai_agent_core, and `saltstack`
                # owned by saltstack_ai). The module owns the record; the
                # file is a copy. We do not import it, but we DO report it
                # as a collision so drift between the two is visible
                # instead of silently ignored.
                summary['skipped'] += 1
                summary['collisions'].append({
                    'name': name,
                    'path': path,
                    'owner': existing.source_type,
                    'record_id': existing.id,
                    'in_sync': (existing.recipe_text or '').strip()
                               == body.strip(),
                })
                _logger.warning(
                    'ai.skill sync: COLLISION on "%s" — the record is owned '
                    'by source_type=%s (id=%s); the file %s is not imported',
                    name, existing.source_type, existing.id, path)
                continue

            if existing:
                seen_ids |= existing
                if existing.source_hash == digest and existing.active:
                    summary['unchanged'] += 1
                    continue
                was_active = existing.active
                existing.write({
                    'description': description,
                    'recipe_text': body,
                    'source_locator': path,
                    'source_hash': digest,
                    'last_synced': now,
                    'active': True,
                })
                if was_active:
                    summary['updated'] += 1
                else:
                    summary['reactivated'] += 1
                self._ensure_skill_xmlid(existing)
            else:
                skill = self.create({
                    'name': name,
                    'description': description,
                    'recipe_text': body,
                    'source_type': 'pi',
                    'source_locator': path,
                    'source_hash': digest,
                    'last_synced': now,
                })
                seen_ids |= skill
                summary['created'] += 1
                self._ensure_skill_xmlid(skill)

        # Deactivate pi records whose file is gone. Never delete: the row
        # carries history, statistics and M2M links from coworkers/agents.
        orphans = self.search([
            ('source_type', '=', 'pi'),
            ('active', '=', True),
            ('id', 'not in', seen_ids.ids),
        ])
        for skill in orphans:
            skill.write({'active': False})
            summary['deactivated'] += 1

        _logger.info(
            'ai.skill sync from %s: %s created, %s updated, %s unchanged, '
            '%s deactivated, %s collisions, %s errors',
            root, summary['created'], summary['updated'],
            summary['unchanged'], summary['deactivated'],
            summary['skipped'], len(summary['errors']))
        for c in summary['collisions']:
            _logger.info(
                'ai.skill sync: collision "%s" owned by %s (id=%s), '
                'file %s in sync: %s',
                c['name'], c['owner'], c['record_id'], c['path'],
                c['in_sync'])
        return summary

    def _ensure_skill_xmlid(self, skill):
        """Give a skill a stable xmlid: ai_agent_core.skill_<slug>.

        Created with noupdate=True so a later import cannot re-point an
        xmlid a module already references.
        """
        module = 'ai_agent_core'
        slug = self._skill_slug(skill.name)
        name = f'skill_{slug}'
        IMD = self.env['ir.model.data'].sudo()
        existing = IMD.search([
            ('module', '=', module),
            ('name', '=', name),
        ], limit=1)
        if existing:
            if existing.model == 'ai.skill' and existing.res_id == skill.id:
                return
            # Occupied by something else — do not clobber it.
            _logger.warning(
                'ai.skill sync: xmlid %s.%s already taken — skipped',
                module, name)
            return
        IMD._update_xmlids([{
            'xml_id': f'{module}.{name}',
            'record': skill,
            'noupdate': True,
        }])


class AISkillExportWizard(models.TransientModel):
    _name = 'ai.skill.export.wizard'
    _description = 'Export Skill to SKILL.md'

    skill_id = fields.Many2one('ai.skill', readonly=True)
    skill_md = fields.Text('SKILL.md', readonly=True)

    def action_copy(self):
        """Copy to clipboard hint."""
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Copied',
                'message': 'SKILL.md content ready — use Ctrl+C to copy',
                'type': 'success',
            }
        }
