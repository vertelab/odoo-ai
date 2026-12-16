# -*- coding: utf-8 -*-
"""res.company — Company memory integration."""

from odoo import models, fields, api
import hashlib
import logging

_logger = logging.getLogger(__name__)


class ResCompany(models.Model):
    _inherit = 'res.company'

    # ── Default coworker (organisation, inte medarbetaregenskap) ──
    #
    # Vilken AI-medarbetare som är förvald är ett BOLAGSBESLUT. Fältet låg
    # tidigare som `is_default` på ai.coworker, vilket gjorde en
    # organisationsinställning till en egenskap hos en medarbetare och
    # krävde att exakt en rad bar flaggan. Här är det ett fält per bolag.
    ai_default_coworker_id = fields.Many2one(
        'ai.coworker', string='Default AI Coworker',
        help='The AI Coworker preselected in the web chat and used by onboarding when no other is chosen. Per company.')

    # ── Company Identity (ported from ai_agent) ──
    company_mission = fields.Html(
        'Our Mission',
        help='The company mission statement. Displayed to AI agents '
             'as context for decision-making.')
    company_values = fields.Html(
        'Our Values',
        help='The company values. Displayed to AI agents '
             'as context for decision-making.')
    company_mission_last_review = fields.Datetime('Mission Last Reviewed')
    company_values_last_review = fields.Datetime('Values Last Reviewed')

    # ── Website RAG ──
    website_rag_attachment_id = fields.Many2one(
        'ir.attachment', string='Website RAG Attachment',
        readonly=True, copy=False,
        help='Latest website RAG index as ir.attachment on the partner record.')
    website_rag_last_index = fields.Datetime(
        'Website RAG Last Index', readonly=True, copy=False,
        help='When the website was last crawled for RAG.')

    # ── PWA (mobilapp) branding ──
    # pwa_icon/pwa_app_name/pwa_icon_bytes ligger nu i web_pwa_push
    # (odoo-web) — se /pwa/manifest/ai-chat och res.company där.

    # ── Company Memory ──
    company_memory_ids = fields.One2many(
        'ai.company.memory', 'company_id',
        string='Company Memories',
        help='All company memories.')
    company_memory_count = fields.Integer(
        string='Memory Count',
        compute='_compute_company_memory_count')

    # ── Företagsminne (LEVANDE väg: ai.okf.concept) ──
    okf_memory_count = fields.Integer(
        string='OKF Memory Count',
        compute='_compute_okf_memory_count',
        help='Number of live OKF concepts owned by the company (company scope). This is what is actually injected into the prompt.')

    @api.depends('company_memory_ids')
    def _compute_company_memory_count(self):
        for r in self:
            r.company_memory_count = len(r.company_memory_ids)

    @api.depends()
    def _compute_okf_memory_count(self):
        Concept = self.env['ai.okf.concept'].sudo()
        for r in self:
            r.okf_memory_count = Concept.search_count([
                ('scope', '=', 'company'),
                ('owner_company_id', '=', r.id),
                ('archived', '=', False),
            ])

    def _ai_default_coworker(self):
        """Bolagets förvalda coworker, eller None.

        Enda uppslagningen av default-coworkern (D6). Returnerar None när
        fältet är tomt, när posten raderats eller när den är avaktiverad —
        anroparen äger sin egen fallback (webbchatten: första tillgängliga
        web_ui-coworker; onboarding: ValidationError).
        """
        self.ensure_one()
        coworker = self.ai_default_coworker_id
        if coworker and coworker.active:
            return coworker
        return None

    def action_open_company_memory(self):
        """Smartknapp: öppna bolagets LEVANDE minne (ai.okf.concept).

        Company-scope ägt av bolaget — kunskap, partners, leverantörer,
        strategi, webbplats, mejl. Källan syns som kolumn/filter, inte som
        en egen knapp (samma koncept som det personliga minnet).
        """
        self.ensure_one()
        return {
            'name': 'Company Memory',
            'type': 'ir.actions.act_window',
            'res_model': 'ai.okf.concept',
            'view_mode': 'list,form',
            'views': [[False, 'list'], [False, 'form']],
            'target': 'current',
            'domain': [
                ('scope', '=', 'company'),
                ('owner_company_id', '=', self.id),
            ],
            'context': {
                'default_scope': 'company',
                'default_owner_company_id': self.id,
                'search_default_not_archived': 1,
            },
        }

    # ─────────────────────────────────────────────
    # Website RAG
    # ─────────────────────────────────────────────
    def _crawl_website(self, url, max_depth=3):
        """Crawl a website and return markdown with page content.

        Args:
            url (str): Starting URL
            max_depth (int): Max crawl depth

        Returns:
            str: All pages as markdown, one section per URL
        """
        import httpx
        from bs4 import BeautifulSoup
        from urllib.parse import urlparse, urljoin
        import re
        import asyncio

        visited = set()
        to_visit = [(url, 0)]
        pages = []
        domain = urlparse(url).netloc

        while to_visit and len(visited) < 100:
            page_url, depth = to_visit.pop(0)
            if page_url in visited or depth > max_depth:
                continue

            try:
                # Use existing sync HTTP client
                r = httpx.get(page_url, timeout=15, follow_redirects=True,
                            headers={'User-Agent': 'Vertel-OdooMind/1.0'})
                r.raise_for_status()
            except Exception as e:
                _logger.warning('Failed to fetch %s: %s', page_url, e)
                visited.add(page_url)
                continue

            visited.add(page_url)
            soup = BeautifulSoup(r.text, 'html.parser')

            # Remove script, style, nav, footer tags
            for tag in soup(['script', 'style', 'nav', 'footer', 'header',
                           'aside', 'noscript']):
                tag.decompose()

            # Extract text
            text = soup.get_text(separator='\n', strip=True)
            text = re.sub(r'\n{3,}', '\n\n', text)  # Normalize whitespace

            if text.strip():
                pages.append(f"## {page_url}\n\n{text}\n")

            # Find internal links
            if depth < max_depth:
                for link in soup.find_all('a', href=True):
                    href = urljoin(page_url, link['href'])
                    parsed = urlparse(href)
                    if parsed.netloc == domain and not parsed.fragment:
                        # Remove anchors
                        clean = href.split('#')[0]
                        if clean not in visited and clean not in [v[0] for v in to_visit]:
                            to_visit.append((clean, depth + 1))

            # Rate limit: 1 req/s
            import time
            time.sleep(1)

        return '\n\n'.join(pages) if pages else ''

    def _index_website(self):
        """Crawl company website and create RAG attachment."""
        self.ensure_one()
        partner = self.partner_id
        website = partner.website
        if not website:
            raise ValueError('No website URL configured for the company partner')

        # Ensure URL has scheme
        if not website.startswith(('http://', 'https://')):
            website = 'https://' + website

        # Crawl
        markdown_content = self._crawl_website(website)

        if not markdown_content:
            _logger.warning('Website crawl produced no content for %s', website)
            return

        # Create or update attachment on partner
        domain_name = website.replace('https://', '').replace('http://', '').split('/')[0]
        attachment_vals = {
            'name': f'website_rag_{domain_name}.md',
            'res_model': 'res.partner',
            'res_id': partner.id,
            'mimetype': 'text/markdown',
            'raw': markdown_content.encode('utf-8'),
            'description': f'Website RAG index for {website}, created {fields.Datetime.now()}',
        }

        # Archive previous attachment
        if self.website_rag_attachment_id:
            self.website_rag_attachment_id.sudo().unlink()

        attachment = self.env['ir.attachment'].sudo().create(attachment_vals)

        # Update company fields
        self.write({
            'website_rag_attachment_id': attachment.id,
            'website_rag_last_index': fields.Datetime.now(),
        })

        # Create/update company memory entry
        memory = self.env['ai.company.memory'].search([
            ('company_id', '=', self.id),
            ('source', '=', 'website'),
        ], limit=1)
        if memory:
            memory.write({
                'content': f'Website RAG updated: {website}\n\n{markdown_content[:500]}...',
                'source_url': website,
            })
        else:
            self.env['ai.company.memory'].create({
                'company_id': self.id,
                'content': f'Website RAG: {website}\n\n{markdown_content[:500]}...',
                'source': 'website',
                'source_url': website,
                'scope': 'public',
            })

        _logger.info('Website RAG index complete for %s (%d chars)',
                     website, len(markdown_content))

    def _identity_prompt(self, website_text):
        """Bygg prompten för mission/values ur en webbplatstext.

        Samma prompt som `_suggest_identity()` använde (RAG-bilagans text),
        men delad så att både knappen (RAG) och cronen (website.page) får
        samma formulering.
        """
        self.ensure_one()
        from odoo.tools import html2plaintext
        lines = ['You are a consultant helping companies formulate their '
                 'mission and values.']
        lines.append('')
        if self.company_mission:
            lines.append('## Nuvarande mission')
            lines.append(html2plaintext(self.company_mission))
            lines.append('')
        if self.company_values:
            lines.append('## Nuvarande values')
            lines.append(html2plaintext(self.company_values))
            lines.append('')
        lines.append('## Content from the company website')
        lines.append((website_text or '')[:8000])
        lines.append('')
        lines.append('Propose an updated mission and values based on the '
                     'website content.')
        lines.append('Build on the existing mission/values if they exist.')
        lines.append('')
        lines.append('Svara exakt i detta format:')
        lines.append('MISSION:')
        lines.append('<mission text>')
        lines.append('VALUES:')
        lines.append('<values text>')
        return '\n'.join(lines)

    def _suggest_identity_from_text(self, website_text):
        """Föreslå mission/values ur en text och skriv fälten.

        Returnerar antalet skrivna fält (0 när inget ändrades eller när
        ingen provider fanns).
        """
        self.ensure_one()
        if not website_text:
            return 0
        prompt = self._identity_prompt(website_text)
        try:
            from odoo.addons.ai_agent_core.core.provider import (
                Message, Role, _run_provider, get_default_provider,
                get_default_model_name)
            provider, model_rec = get_default_provider(self.env)
            if not provider:
                _logger.error('Identity proposal: no provider available')
                return 0
            raw = _run_provider(
                provider.chat(
                    model=(model_rec and model_rec._get_api_name())
                    or get_default_model_name(),
                    messages=[Message(role=Role.USER, content=prompt)],
                    max_tokens=2000),
                provider)
            response_text = (raw.text or '').strip()
        except Exception as e:  # noqa: BLE001 — best-effort
            _logger.error('Identity suggestion failed: %s', e)
            return 0

        mission = ''
        values = ''
        in_mission = False
        in_values = False
        for line in response_text.split('\n'):
            if line.strip().upper().startswith('MISSION:'):
                in_mission = True
                in_values = False
                mission = line.split(':', 1)[1].strip() if ':' in line else ''
            elif line.strip().upper().startswith('VALUES:'):
                in_mission = False
                in_values = True
                values = line.split(':', 1)[1].strip() if ':' in line else ''
            elif in_mission:
                mission += ' ' + line.strip()
            elif in_values:
                values += ' ' + line.strip()

        now = fields.Datetime.now()
        update_vals = {}
        if mission.strip():
            update_vals['company_mission'] = f'<p>{mission.strip()}</p>'
            update_vals['company_mission_last_review'] = now
        if values.strip():
            update_vals['company_values'] = f'<p>{values.strip()}</p>'
            update_vals['company_values_last_review'] = now
        if update_vals:
            self.write(update_vals)
            _logger.info('Identity suggestion applied for %s', self.name)
        return len(update_vals)

    def _suggest_identity(self):
        """Use AI to suggest updated mission and values from website RAG."""
        self.ensure_one()

        if not self.website_rag_attachment_id:
            raise ValueError('No website RAG found. Index the website first.')

        rag_attachment = self.website_rag_attachment_id.sudo()
        rag_content = (rag_attachment.raw.decode('utf-8')
                       if rag_attachment.raw else '')
        self._suggest_identity_from_text(rag_content)

    # ── Company identity over time (legacy-okf-indexer-duplicates D6) ──

    def _identity_website_text(self):
        """Webbplatsens innehåll att jämföra mission/values mot.

        Källor, i ordning:

        1. `website.page` — publicerade sidor (website_ai lägger
           `ai.okf.mixin` på modellen; okf_body är sidans text).
        2. `website_rag_attachment_id` — den crawlade RAG-filen på bolaget
           (res.company.website_rag_attachment_id, skapad av
           `_index_website()`).

        Returnerar en sträng (tom när ingen källa har innehåll).
        """
        self.ensure_one()
        parts = []
        if 'website.page' in self.env:
            pages = self.env['website.page'].sudo().search([
                ('is_published', '=', True),
                ('website_id.company_id', '=', self.id),
            ])
            for page in pages:
                body = page._okf_body_source() if hasattr(
                    page, '_okf_body_source') else ''
                if body:
                    parts.append(body.strip())
        if not parts and self.website_rag_attachment_id:
            try:
                raw = self.website_rag_attachment_id.sudo().raw or b''
                text = raw.decode('utf-8', errors='ignore')
                if text.strip():
                    parts.append(text.strip())
            except Exception as e:  # noqa: BLE001 — best-effort-källa
                _logger.warning(
                    'Company identity: could not read website RAG: %s', e)
        return '\n\n'.join(parts)

    @api.model
    def _cron_update_company_identity(self):
        """Uppdatera company_mission / company_values över tid (D6).

        Läser webbplatsens innehåll och bolagets tidigare värden i fälten
        och skriver bara när webbplatsens innehåll har ändrats sedan förra
        körningen. Jämförelsen sparas i `ir.config_parameter`
        (`ai_agent_core.identity_website_hash.<company_id>`) — en
        engångsspegling vore fel: fälten ska följa webbplatsen över tid.

        Returnerar {'updated': n, 'unchanged': n}.
        """
        updated = 0
        unchanged = 0
        Param = self.env['ir.config_parameter'].sudo()
        for company in self.sudo().search([]):
            text = company._identity_website_text()
            if not text:
                unchanged += 1
                continue
            digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
            key = 'ai_agent_core.identity_website_hash.%s' % company.id
            if Param.get_param(key) == digest:
                unchanged += 1
                continue
            company._suggest_identity_from_text(text)
            Param.set_param(key, digest)
            updated += 1
        _logger.info(
            'Company identity: %d updated, %d unchanged', updated, unchanged)
        return {'updated': updated, 'unchanged': unchanged}

    # ── Organization Goals (OKR) ──
    company_objective_ids = fields.One2many(
        'ai.org.goal', compute='_compute_company_objectives',
        string='Company Goals',
        help='Goals at company level (ai.org.goal level=company).')

    @api.depends('company_objective_ids')
    def _compute_company_objectives(self):
        for company in self:
            company.company_objective_ids = self.env['ai.org.goal'].search([
                ('level', '=', 'company'),
                ('company_id', '=', company.id),
            ])
