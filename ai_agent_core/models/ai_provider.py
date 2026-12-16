# -*- coding: utf-8 -*-
"""
ai.provider — LLM Provider definition.

Manages provider connection details and API keys.
Wizard: fetch provider info from name/URL.
Smart button: fetch available models with capabilities.
"""

import json, logging, re, time, urllib.request, urllib.error, ssl
# Modulniva kravs av _PermanentEmbeddingError, som arver
# requests.ConnectionError (se klassen nedan).
import requests
from datetime import timedelta
from typing import Optional

from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

PROVIDER_TYPES = [
    ('openai', 'OpenAI'),
    ('anthropic', 'Anthropic'),
    ('deepseek', 'DeepSeek'),
    ('google', 'Google'),
    ('cerebras', 'Cerebras'),
    ('groq', 'Groq'),
    ('ollama', 'Ollama'),
    ('openrouter', 'OpenRouter'),
    ('bifrost', 'Bifrost Gateway'),
    ('custom', 'Custom (OpenAI-compatible)'),
]

# ── Processglobala tabeller för gateway-hälsa (gateway-anropseffektivitet) ──
#
# VARFÖR PÅ MODULNIVÅ, INTE SOM KLASSATTRIBUT: Odoo:s testramverk jämför
# modellklassens attribut före och efter varje test och failar om ett nytt
# tillkommit ('Found unexpected attributes on ai.provider'). En lat
# klassattribut-initiering skapade `_catalog_cache_table` mitt under ett
# test och fällde hela sviten. Modulnivå ligger utanför den kontrollen.
#
# Båda är flyktiga hälsosignaler, inte affärsdata — de ska inte i databasen.
_CATALOG_CACHE = {}
_BREAKER_TABLE = {}
# Senaste HTTP-status per provider-id för embedding-anropet. Flyktig som
# breaker-tabellen ovan: detta är en hälsosignal, inte affärsdata.
# Behövs för att kunna skilja "providern svarar inte just nu" (429) från
# "raden kunde inte vektoriseras" — `_get_embedding_batch` sväljer felet
# och returnerar [None] * n, så statuskoden kommer annars aldrig tillbaka
# till anroparen.
_EMBED_STATUS_TABLE = {}
# Breaker per (provider_id, model) för embeddings. En modell kan vara slut medan
# en annan i samma providers kedja är ledig — chat-breakern (`_BREAKER_TABLE`)
# är nycklad på provider.id och kan därför inte användas här.
_EMBED_BREAKER = {}


class _PermanentEmbeddingError(requests.exceptions.ConnectionError):
    """Embedding-fel som ALDRIG kan lyckas vid omforsok.

    Arver requests.exceptions.ConnectionError MED FLIT -- inte den
    inbyggda ConnectionError. De tva ar orelaterade klasser (verifierat:
    issubclass ger False at bada hall), sa `except requests.ConnectionError`
    i _embedding_post fangar bara den forra. Att arva den inbyggda gjorde
    att undantaget foll igenom till `except Exception` och retryades.

    FYND 2026-11-02 slog fast att ett fel som inte kan lyckas ska kastas
    vidare utan retry. Den regeln galler aven HTTP-status -- ett 401 blir
    inte giltigt av att vanta 1,5 sekund.
    """
class AIProvider(models.Model):
    _name = 'ai.provider'
    @api.constrains('api_key')
    def _check_api_key_sane(self):
        """Förhindra att flerradig text klistras in som API-nyckel (skulle
        krascha HTTP-headers med 'Illegal header value')."""
        for rec in self:
            if rec.api_key and any(c in rec.api_key for c in '\r\n'):
                raise ValidationError(
                    'The API key must not contain line breaks — paste only the key itself.'
                )


    _description = 'AI Provider'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'name asc'

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    provider_type = fields.Selection(PROVIDER_TYPES, required=True, default='custom')
    base_url = fields.Char('API Base URL', help='e.g. https://api.openai.com/v1')
    api_key = fields.Char('API Key')
    is_key_required = fields.Boolean(default=True)

    # Datadrivna skillnader (fix-provider-resolution): allt som skiljer en
    # provider från en annan lagras på recordet — aldrig hårdkodat i koden.
    # Ingen pillar/env-koppling: api_key ligger på recordet, fylls i via UI.
    is_bifrost = fields.Boolean(
        'Bifrost-gateway',
        help='Use the X-Virtual-Key header (Bifrost LLM Gateway).',
        default=False,
    )
    api_style = fields.Selection([
        ('openai', 'OpenAI-kompatibel (/chat/completions)'),
        ('anthropic', 'Anthropic (/v1/messages)'),
    ], default='openai', string='API-stil')

    # Sessionskorrelation (bifrost-session-lankning): mall för de
    # dimensions-headers (`x-bf-dim-*`) som följer varje anrop till gatewayen.
    # Platshållare expanderas av loopen ur sessionens kontext, t.ex.
    # `coworker={coworker};agent={agent};init={init}`. Tomt värde → inga
    # `x-bf-dim-*`-headers (krav 3.1).
    bifrost_dim_template = fields.Char(
        'Bifrost dimension-mall',
        help='Template for the x-bf-dim-* headers, e.g. "coworker={coworker};agent={agent};init={init}". Empty = no dimension headers.',
    )

    # Status
    status = fields.Selection([
        ('draft', 'Draft'),
        ('confirmed', 'Confirmed'),
        ('error', 'Error'),
    ], default='draft')

    # Config-styrd (bifrost-client-provisioning): providern provisioneras via
    # odoo.conf (ai_provider_endpoint/api_key/list) och synkas automatiskt av
    # cron — generiskt, ingen Bifrost-hårdkodning i modulen.
    auto_sync = fields.Boolean(
        'Config-styrd (auto-sync)',
        help='Provisionerad via odoo.conf — cron synkar modeller automatiskt.',
        default=False,
    )

    # Stats
    model_count = fields.Integer(compute='_compute_model_count')
    model_ids = fields.One2many('ai.model', 'provider', string='Models')
    last_checked = fields.Datetime('Last Model Sync')

    # Image
    image_128 = fields.Binary(string='Image', attachment=True)

    # Config
    timeout = fields.Integer('Timeout (s)', default=120)
    retry_count = fields.Integer('Max Retries', default=3)

    # Circuit breaker (gateway-anropseffektivitet D3). Ett avslag
    # (402/403/404) betyder att providern sagt nej NU — att proba samma
    # döda endpoint för nästa modell gör ingen nytta och triggar
    # självförvållade 429-vågor. Fältet är transient: det lever i minnet
    # under processens livstid och nollställs vid omstart, vilket är rätt
    # — en omstart är ett naturligt tillfälle att pröva igen.
    unavailable_until = fields.Datetime(
        'Unavailable Until', compute='_compute_unavailable_until',
        store=False,
        help='When a breaker period expires. Empty = the provider is not disconnected.')

    # OBS: ingen @api.depends — Odoo tillåter inte att en compute beror på
    # `id` ('Compute method cannot depend on field id'). Fältet är
    # icke-lagrat och härlett ur en processglobal tabell, så det räknas om
    # vid varje läsning. Det är rätt: breaker-tillståndet ändras utan att
    # providern skrivs.
    def _compute_unavailable_until(self):
        now = fields.Datetime.now()
        for r in self:
            until = self._breaker_get(r.id)
            r.unavailable_until = until if until and until > now else False

    #: Breaker-fönstrets längd i sekunder. Kort med flit: en provider som
    #: återhämtat sig ska tas i bruk igen utan manuellt ingrepp, men inte
    #: så kort att en storm hinner upprepa sig.
    BREAKER_SECONDS = 120

    @classmethod
    def _breaker_get(cls, provider_id):
        """Läs breaker-tidpunkten för en provider (eller None)."""
        return _BREAKER_TABLE.get(provider_id)

    def _breaker_trip(self, status_code=None, reason=''):
        """Koppla bort providern under en avgränsad period.

        Anropas när ett gateway-avslag (402/403/404) setts. Loggar orsaken
        så att avslagstyperna går att skilja åt i driften — "slut på
        kredit", "obehörig modell" och "modell saknas" kräver olika
        åtgärder men ger samma HTTP-status.
        """
        self.ensure_one()
        until = fields.Datetime.now() + timedelta(
            seconds=self.BREAKER_SECONDS)
        _BREAKER_TABLE[self.id] = until
        _logger.warning(
            'Gateway rejection from %s (HTTP %s%s) — the provider is disconnected until %s. No new calls are made during the period.',
            self.name, status_code or '?',
            (' — %s' % reason) if reason else '', until)
        return until

    def _breaker_active(self):
        """Är providern bortkopplad just nu?"""
        self.ensure_one()
        until = self._breaker_get(self.id)
        if not until:
            return False
        if until <= fields.Datetime.now():
            # Perioden har löpt ut — rensa och släpp igenom igen.
            _BREAKER_TABLE.pop(self.id, None)
            return False
        return True

    def _breaker_clear(self):
        """Släpp providern fri (anropet lyckades)."""
        self.ensure_one()
        _BREAKER_TABLE.pop(self.id, None)

    @staticmethod
    def _rejection_reason(http_error):
        """Läs gatewayens orsak ur ett HTTPError-svar.

        Skiljer de avslag som ger samma HTTP-status men kräver olika
        åtgärder: slut på kredit, obehörig modell, modell saknas. Läser
        `type`/`code`/`message` ur JSON-kroppen och berikar med
        `extra_fields.provider` + `extra_fields.error_type` — de två
        senare finns bara i gatewayens svar (D5) och gör att en obehörig
        modell (403 `policy_model_blocked`) går att skilja från ett
        generiskt `combo_forbidden`.

        Returnerar en sträng: `type` (eller `code`/`message`) med
        `provider`/`error_type` som `key=value`-suffix när de finns.
        Fri text används bara som sista utväg, och bara för loggning.
        """
        try:
            body = http_error.read().decode('utf-8', 'replace')
        except Exception:
            return ''
        try:
            payload = json.loads(body)
        except (ValueError, TypeError):
            return body[:120]
        if not isinstance(payload, dict):
            return ''
        err = payload.get('error')
        if not isinstance(err, dict):
            err = payload
        reason = ''
        for key in ('type', 'code', 'message'):
            val = err.get(key)
            if val:
                reason = str(val)[:120]
                break
        # extra_fields kan ligga på toppnivån eller i error-objektet.
        extra = payload.get('extra_fields')
        if not isinstance(extra, dict):
            extra = err.get('extra_fields')
        if not isinstance(extra, dict):
            extra = {}
        provider = extra.get('provider')
        error_type = extra.get('error_type')
        suffix = []
        if provider:
            suffix.append('provider=%s' % str(provider)[:60])
        if error_type:
            suffix.append('error_type=%s' % str(error_type)[:60])
        if suffix:
            base = reason or 'gateway_rejection'
            return ('%s (%s)' % (base, ', '.join(suffix)))[:200]
        return reason

    @api.depends('model_ids')
    def _compute_model_count(self):
        for r in self:
            r.model_count = len(r.model_ids)

    # -- Datadrivna flaggor (fix-provider-resolution) --
    @api.onchange('provider_type')
    def _onchange_provider_type(self):
        """Sätt datadrivna flaggor (is_bifrost/api_style) när
        provider_type ändras. Överskrivs av action_discover vid auto-detection.
        """
        if not self.provider_type:
            return
        flags = self._flags_from_type(self.provider_type)
        self.is_bifrost = flags['is_bifrost']
        self.api_style = flags['api_style']

    @staticmethod
    def _flags_from_type(provider_type: str) -> dict:
        """Default-flaggorna för en provider_type (data-nära, i modellen).

        Bifrost → X-Virtual-Key-header; anthropic → /v1/messages;
        övriga → bearer/openai.
        """
        type_lower = (provider_type or '').lower()
        if type_lower == 'bifrost':
            return {'is_bifrost': True, 'api_style': 'openai'}
        if type_lower == 'anthropic':
            return {'is_bifrost': False, 'api_style': 'anthropic'}
        return {'is_bifrost': False, 'api_style': 'openai'}

    # -- Config-styrd provisionering (bifrost-client-provisioning) --
    # Läser odoo.conf (ai_provider_*) — mönster user_scim (odoo_config.get +
    # ir.config_parameter-fallback). Generiska nyckelnamn: modulen vet inget
    # om Bifrost; Salt mappar pillar → dessa nycklar.

    @staticmethod
    def _config_get(key: str, default: str = ''):
        try:
            from odoo.tools import config as odoo_config
            return odoo_config.get(key, '') or default
        except Exception:
            return default

    # -- Effektiv API-nyckel (provider-key-fallback) --
    #
    # Generisk för ALLA providertyper — ingen leverantör nämns i uppslaget:
    #
    #   1. api_key på recordet      (satt via UI vinner alltid)
    #   2. ai_provider_api_key      (odoo.conf, Salt/keykeep-ägt)
    #   3. ingen nyckel → fel om providern kräver en
    #
    # Uppslaget är HÄRLETT, aldrig en kopia: en rotation i odoo.conf slår
    # igenom utan att recordet skrivs om. Reconcile kopierar därför inte
    # config-nyckeln till api_key — en kopia i databasen skulle vinna över
    # en nyare config-nyckel.

    @staticmethod
    def _config_key():
        """Nyckeln ur odoo.conf (`ai_provider_api_key`), eller tom sträng."""
        return AIProvider._config_get('ai_provider_api_key') or ''

    @staticmethod
    def _config_model_list():
        """Modell-/combolistan ur odoo.conf (`ai_provider_list`).

        Kommaseparerad, t.ex. `OR+deepseek,OR+deepseek1`. Salt skriver den
        från kundens `combo_entitlements` — den är alltså kundens AVSEDDA
        uppsättning, inte en härledning ur gatewayens katalog.

        VARFÖR DEN MÅSTE LÄSAS (drift 2026-11-16): `/v1/models` på en
        combo-adapter är entitlement-filtrerad och kan svara 200 med en TOM
        lista fastän nyckeln har combos. Utan listan blev resultatet
        "0 modeller" trots att conf uttryckligen angav två combos. Att
        härleda kundens modeller ur en filtrerad katalog är att gissa;
        conf är kontraktet.
        """
        raw = AIProvider._config_get('ai_provider_list') or ''
        return [m.strip() for m in raw.split(',') if m.strip()]

    def _effective_api_key(self):
        """Providerns nyckel — eller tom sträng när den inte används.

        `is_key_required` GATAR användningen: är flaggan av används ingen
        nyckel alls, varken från recordet eller odoo.conf. Det är hela
        poängen med flaggan — en lokal Ollama ska inte skicka en
        Bifrost-nyckel till localhost, och en provider som inte använder
        nyckel ska inte tvingas ha en.

        Är flaggan på: recordets `api_key` först, annars `odoo.conf`.
        Returnerar en sträng — aldrig False/None.
        """
        self.ensure_one()
        if not self.is_key_required:
            return ''
        return self.api_key or self._config_key() or ''

    def _key_source(self):
        """Varifrån den effektiva nyckeln kommer — för UI, aldrig värdet.

        `record` | `config` | `none`. Loggning och badge använder detta;
        nyckelvärdet får aldrig hamna i loggen.
        """
        self.ensure_one()
        if not self.is_key_required:
            return 'not-required'
        if self.api_key:
            return 'record'
        if self._config_key():
            return 'config'
        return 'none'

    def _require_api_key(self):
        """Kastar UserError om providern kräver en nyckel som inte finns.

        Regeln är `is_key_required` — är flaggan av krävs ingen nyckel och
        inget fel ges. Ett ställe för regeln; anropas av importen. Felet
        namnger båda källorna, eftersom "API key required" utan kontext
        skickade utredningen i två dagar i FYND 2026-10-02.
        """
        self.ensure_one()
        if not self.is_key_required:
            return
        if self._effective_api_key():
            return
        raise UserError(_(
            "No API key for provider '%(provider)s' — set it on the provider "
            "or as ai_provider_api_key in odoo.conf.",
            provider=self.name))

    #: Källan som badge/etikett i formuläret (provider-key-fallback D4).
    #: Ett tomt api_key-fält med en nyckel i odoo.conf fick tidigare se ut
    #: som "ingen nyckel" — det var därför felet kunde stå i månader.
    KEY_STATES = [
        ('record', 'På providern'),
        ('config', 'odoo.conf (ai_provider_api_key)'),
        ('none', 'Ingen nyckel'),
        ('not-required', 'Används inte'),
    ]

    # OBS: ingen @api.depends — källan härleds ur odoo.conf (utanför ORM:en).
    # Ett beroende på `api_key` skulle vara vilseledande, eftersom fältet
    # ändras när config ändras utan att recordet skrivs.
    key_state = fields.Selection(
        KEY_STATES, compute='_compute_key_state', store=False,
        string='Nyckelns källa',
        help='Varifrån providerns API-nyckel hämtas: providern eller '
             'odoo.conf. Värdet visas aldrig.',
    )

    def _compute_key_state(self):
        for rec in self:
            rec.key_state = rec._key_source()

    @api.model
    def _reconcile_from_config(self):
        """Find-or-create provider från odoo.conf-params (idempotent).

        Generisk OpenAI-kompatibel provider (Bearer) — auto_sync=True,
        status=confirmed. Returnerar (provider_or_False, changed: bool).
        """
        endpoint = self._config_get('ai_provider_endpoint')
        if not endpoint:
            return self.browse(), False
        endpoint = endpoint.rstrip('/')
        # provider-key-fallback D6: nyckeln läses HÄR bara för att avgöra om
        # providern är nyckelförsedd (is_key_required) — den skrivs ALDRIG
        # till api_key. Tidigare kopierades den hit, vilket gjorde att en
        # manuellt satt nyckel tyst försvann vid nästa highstate och att en
        # gammal kopia kunde vinna över en ny config-nyckel.
        api_key = self._config_get('ai_provider_api_key')
        provider = self.search([('base_url', '=', endpoint)], limit=1)
        if not provider:
            provider = self.create({
                'name': self._config_get('ai_provider_name', 'AI Provider (config)'),
                'provider_type': 'custom',
                'base_url': endpoint,
                # api_key sätts MEDVETET INTE här (D6): nyckeln löses ur
                # config vid anropet. Att skriva den hit vore att lagra
                # samma hemlighet på två ställen — och den kopia som ligger
                # i databasen vinner över en nyare config-nyckel.
                'api_style': 'openai',
                'is_key_required': bool(api_key),
                'auto_sync': True,
                'status': 'confirmed',
            })
            _logger.info('Provider created from config: %s (%s)', provider.name, endpoint)
            return provider, True
        vals = {}
        # Config-nyckel → providern ÄR nyckelförsedd (D7). Sätt flaggan så att
        # formuläret inte döljer nyckelfältet och importen inte avvisas.
        if api_key and not provider.is_key_required:
            vals['is_key_required'] = True
        if not provider.auto_sync:
            vals['auto_sync'] = True
        if provider.status != 'confirmed':
            vals['status'] = 'confirmed'
        if vals:
            provider.write(vals)
        return provider, bool(vals)

    @api.model
    def _cron_sync_from_config(self):
        """cron.task entry point: sync models from config-managed providers.

        Converted from an `ir.cron` whose code block did this inline. A
        `cron.task` calls a model method without arguments, so the loop
        lives here. Order matters: reconcile first (the provider row must
        exist), then fetch models, then apply the default model.
        """
        self._reconcile_from_config()
        for provider in self.search([
            ('auto_sync', '=', True), ('status', '=', 'confirmed'),
        ]):
            try:
                provider.action_fetch_models()
            except Exception:
                _logger.exception(
                    'Model sync failed for provider %s', provider.name)
        self._apply_default_model_from_config()

    @api.model
    def _apply_default_model_from_config(self):
        """Sätt ai_agent_core.default_model_id från ai_default_model (name/api_name)."""
        default_model = self._config_get('ai_default_model')
        if not default_model:
            return False
        model = self.env['ai.model'].sudo().search([
            '|', ('name', '=', default_model), ('api_name', '=', default_model),
        ], limit=1)
        if not model:
            return False
        param = self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent_core.default_model_id')
        if str(model.id) != param:
            self.env['ir.config_parameter'].sudo().set_param(
                'ai_agent_core.default_model_id', model.id)
            return True
        return False

    # -- Actions --
    def action_fetch_models(self):
        """Smart button: fetch available models from this provider."""
        self.ensure_one()
        if not self.base_url:
            raise UserError(_('Set a base URL first'))
        # Validera mot den EFFEKTIVA nyckeln (record → odoo.conf), inte mot
        # recordets tomma fält. Här låg buggen: en provider vars nyckel bara
        # fanns i odoo.conf avvisades med "API key required" — importen
        # kördes aldrig och felet pekade på fältet i stället för conf.
        self._require_api_key()

        # Fetch from provider API
        count = self._fetch_models_from_api()
        self.last_checked = fields.Datetime.now()
        self.status = 'confirmed'

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Models Synced'),
                'message': _('%d models imported from %s') % (count, self.name),
                'type': 'success',
            }
        }

    @api.model
    def _bifrost_base_url(self):
        """Bifrost-gatewayens bas-URL från konfiguration (8081 = combo-adapter)."""
        url = (
            self.env['ir.config_parameter'].get_param('bifrost.combo_adapter_url')
            or self.env['ir.config_parameter'].get_param('bifrost.api_url')
            or 'http://192.168.11.150:8081'
        )
        return url.rstrip('/') + '/v1'

    def _fetch_models_from_api(self):
        """Fetch models from provider's /v1/models endpoint.

        Bifrost returns models in format "provider/model_name"
        (e.g., "openrouter/anthropic/claude-sonnet-4").
        These are upstream provider names — the provider IS Bifrost,
        the prefix is the upstream routing hint.
        Importen kanonicaliserar: name = identitet (prefix-strippat),
        api_name = full path (wire), source_provider = tillverkaren.
        """
        self.ensure_one()
        if self._breaker_active():
            raise UserError(_(
                'Provider %s is temporarily disconnected after a gateway rejection. Try again in a while.') % self.name)
        url = self.base_url.rstrip('/') + '/models'
        headers = {}
        # Nyckeln löses enligt provider-key-fallback D1 (record → odoo.conf →
        # bifrost-admin). Samma uppslag som chatt/embeddings/TTS använder —
        # att läsa `self.api_key` här gav en annan nyckel än anropet och
        # gjorde att importen avvisades trots att config hade nyckeln.
        key = self._effective_api_key()
        if self.provider_type == 'bifrost':
            # /v1/models på combo-adaptern är entitlement-baserad — returnerar
            # de combos/modeller som NYCKELN har rätt till. Admin-nyckeln är
            # bara för /admin/* och ger tom lista här (0 modeller), men den
            # ligger sist i uppslaget: en kund-VK vinner alltid.
            if key:
                headers['Authorization'] = f'Bearer {key}'
            else:
                headers['X-Virtual-Key'] = ''
        elif key:
            headers['Authorization'] = f'Bearer {key}'

        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.Request(url, headers=headers)
            # Probe-timeout, inte providerns generella (gateway-
            # anropseffektivitet D4): en död endpoint ska inte kunna
            # blockera importen i 30 s. Inferensanrop har egen timeout.
            with urllib.request.urlopen(req, timeout=self._probe_timeout(),
                                        context=ctx) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            # Strukturerat avslag: koppla bort providern så nästa modell
            # inte probar samma döda endpoint (D3).
            if e.code in (402, 403, 404):
                reason = self._rejection_reason(e)
                self._breaker_trip(e.code, reason)
                _logger.warning(
                    'Gateway rejection during model import from %s: HTTP %s — %s',
                    self.name, e.code, reason or 'unknown reason')
            _logger.error("Failed to fetch models from %s: %s", self.name, e)
            raise UserError(_('Failed to fetch models: %s') % str(e))
        except Exception as e:
            _logger.error("Failed to fetch models from %s: %s", self.name, e)
            raise UserError(_('Failed to fetch models: %s') % str(e))
        else:
            self._breaker_clear()

        models = data.get('data', data if isinstance(data, list) else [])

        # ── `ai_provider_list` är kontraktet (drift 2026-11-16) ─────────
        #
        # `/v1/models` på en combo-adapter är entitlement-filtrerad och kan
        # svara 200 med en TOM lista fastän nyckeln har combos. Att härleda
        # kundens uppsättning ur den katalogen är att gissa.
        #
        # `ai_provider_list` i odoo.conf är Salt-skriven från kundens
        # `combo_entitlements` — den säger vad kunden SKA ha. Därför:
        #   • tom katalog + lista i conf → importera listan (conf vinner)
        #   • katalog finns               → filtrera på listan om den är satt
        #   • ingen lista, ingen katalog  → fel (nyckeln är oregistrerad)
        catalog_ids = [
            m.get('id', '') for m in models
            if isinstance(m, dict) and m.get('id')]
        configured = self._config_model_list()

        if not catalog_ids and configured:
            _logger.info(
                'Empty catalog from %s but ai_provider_list names %d '
                'model(s) — importing from odoo.conf: %s',
                self.name, len(configured), ', '.join(configured))
            catalog_ids = configured
        elif configured and catalog_ids:
            # Listan är kundens avsedda uppsättning — filtrera bort allt
            # annat som gatewayen råkar exponera för nyckeln.
            filtered = [m for m in catalog_ids if m in configured]
            if filtered:
                if len(filtered) != len(catalog_ids):
                    _logger.info(
                        'Catalog from %s had %d model(s); ai_provider_list '
                        'narrows it to %d',
                        self.name, len(catalog_ids), len(filtered))
                catalog_ids = filtered
            else:
                _logger.warning(
                    'ai_provider_list names %s but the catalog from %s has '
                    'none of them — using ai_provider_list anyway',
                    ', '.join(configured), self.name)
                catalog_ids = configured
        elif not catalog_ids and key:
            # Varken katalog eller lista, men providern har en nyckel:
            # nyckeln autentiserar men är oregistrerad. Det ska sägas rakt ut
            # i stället för att tyst rapportera "0 modeller" (FYND 2026-10-02).
            source = self._key_source() if hasattr(
                self, '_key_source') else 'record'
            _logger.warning(
                'Empty model catalog from %s (HTTP 200, 0 models) and no '
                'ai_provider_list in odoo.conf. key_source=%s',
                self.name, source)
            raise UserError(_(
                'The provider answered but returned no models.\n\n'
                'The catalog is empty and odoo.conf has no '
                'ai_provider_list — there is nothing to import.\n\n'
                'Key source: %(key_source)s.\n'
                'Either register the combos on the key (a model call would '
                'answer 403 "combo is not entitled for this virtual key"), '
                'or set ai_provider_list in odoo.conf.',
                key_source=source))

        # Ersätt den råa listan med den (eventuellt conf-styrda) uppsättningen.
        models = [{'id': mid} for mid in catalog_ids]

        # Cacha katalognamnen så driftkontrollen delar denna hämtning (D2).
        self._catalog_cache_set(
            'catalog_names',
            [m.get('id', '') for m in models
             if isinstance(m, dict) and m.get('id')])
        # Berika varje modell med context/pris från providerns rika
        # /v1/config-katalog (där sådan finns — t.ex. combo-adaptern).
        # /v1/models ger bara modell-id:n; /v1/config ger contextWindow,
        # maxTokens och cost.pris. Utan detta behåller ai.model-posterna
        # fältdafaulten (128k / ingen kostnad).
        config_map = self._fetch_config_map()
        count = 0
        for m in models:
            model_id = m.get('id', '')
            if not model_id or model_id.startswith('ft:'):
                continue
            self._import_model(model_id, config_map.get(model_id))
            count += 1
        return count

    def _fetch_config_map(self):
        """Hämta providerns rika /v1/config-katalog som {model_id: dict}.

        Returnerar en map med context/maxOutput/cost per modell-id. Tyst
        fallback till {} om endpointen saknas / misslyckas (ej kritiskt).

        Cachas per provider i körkontexten (gateway-anropseffektivitet D2):
        importen hämtar katalogen en gång och återanvänder den för alla
        modeller från samma provider i stället för ett anrop per modell.
        """
        cached = self._catalog_cache_get('config_map')
        if cached is not None:
            return cached
        headers = {}
        key = self._effective_api_key()
        if self.provider_type == 'bifrost':
            if key:
                headers['Authorization'] = f'Bearer {key}'
            else:
                headers['X-Virtual-Key'] = ''
        elif key:
            headers['Authorization'] = f'Bearer {key}'
        url = self.base_url.rstrip('/') + '/config'
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=self._probe_timeout(),
                                        context=ctx) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (402, 403, 404):
                reason = self._rejection_reason(e)
                self._breaker_trip(e.code, reason)
                _logger.warning(
                    'Gateway rejection at /v1/config for %s: HTTP %s — %s',
                    self.name, e.code, reason or 'unknown reason')
            _logger.debug("No /v1/config catalog for %s: %s", self.name, e)
            self._catalog_cache_set('config_map', {})
            return {}
        except Exception as e:
            _logger.debug("No /v1/config catalog for %s: %s", self.name, e)
            self._catalog_cache_set('config_map', {})
            return {}
        models = data.get('models', data.get('data', data if isinstance(data, list) else []))
        out = {}
        for m in models:
            mid = m.get('id') or m.get('name')
            if not mid:
                continue
            cost_in = None
            cost_out = None
            cost = m.get('cost') or {}
            if isinstance(cost, dict):
                if cost.get('input') is not None:
                    cost_in = float(cost['input'])
                if cost.get('output') is not None:
                    cost_out = float(cost['output'])
            out[mid] = {
                'context': m.get('contextWindow'),
                'max_output': m.get('maxTokens') or m.get('max_output_tokens'),
                'cost_input': cost_in,
                'cost_output': cost_out,
            }
        self._catalog_cache_set('config_map', out)
        return out

    # -- Katalogcache per provider (gateway-anropseffektivitet D2) --

    #: Kort timeout för probe-/kataloganrop. Skild från providerns
    #: `timeout` (120 s) som är rätt för ett LLM-svar men fel för en
    #: nåbarhetskontroll: en död endpoint ska inte kunna blockera i 30 s.
    PROBE_TIMEOUT = 5

    def _probe_timeout(self):
        """Timeout för probe-/kataloganrop (kort, ej inferens)."""
        return self.PROBE_TIMEOUT

    def _catalog_cache_get(self, slot):
        """Läs en cachad katalogdel (eller None om den inte hämtats).

        Cachen är en processglobal dict nycklad på provider-id (se
        `_CATALOG_CACHE`). Den lever per körning i praktiken: en
        cron-körning eller ett importvarv är kortlivat, och en provider
        vars katalog ändras fångas av driftkontrollen.
        """
        self.ensure_one()
        store = _CATALOG_CACHE.get(self.id)
        if not isinstance(store, dict):
            return None
        return store.get(slot)

    def _catalog_cache_set(self, slot, value):
        """Skriv en cachad katalogdel för denna provider.

        VARFÖR INTE env.context: `self.env.context` är en fryst dict, och
        att byta ut `self.env` slår inte igenom på anroparens recordset —
        nästa anrop läste därför en tom cache (testet fångade det: 2
        hämtningar i stället för 1). En dict på modulnivå delas av alla
        recordsets i processen och ger det vi faktiskt vill: en hämtning
        per provider och körning.
        """
        self.ensure_one()
        store = _CATALOG_CACHE.setdefault(self.id, {})
        store[slot] = value

    # -- Maker-upplösning (provider-model-offering) --

    def _is_gateway(self) -> bool:
        """Är denna provider en gateway/återförsäljare (inte tillverkare)?"""
        return self.provider_type in ('bifrost', 'openrouter') or bool(self.is_bifrost)

    def _fetch_catalog_names(self, timeout=5):
        """Hämta gatewayens modellkatalog som en namnlista.

        Returnerar (names, ok):
          names — lista av modell-id:n, eller None om katalogen inte kunde
                  hämtas (gateway nere, timeout, nätverksfel)
          ok    — True om katalogen hämtades, False annars

        Skiljer "katalogen kunde inte hämtas" från "katalogen hämtades och
        är tom" — annars larmar en nere gateway falskt som drift.
        Kort timeout: detta körs i validering och cron, inte i körvägen.

        Cachas per provider i körkontexten (D2): en driftkontroll över tio
        modeller gör ett anrop, inte tio.
        """
        self.ensure_one()
        cached = self._catalog_cache_get('catalog_names')
        if cached is not None:
            return cached, True
        if not self.base_url:
            return None, False
        # Respektera breakern: en bortkopplad provider ska inte probas igen
        # (D3). Returnera "kunde inte hämtas" — inte "tom katalog" — så
        # att en bortkopplad provider inte larmar falskt som drift.
        if self._breaker_active():
            return None, False
        url = self.base_url.rstrip('/') + '/models'
        headers = {}
        # provider-key-fallback D1: samma nyckel som importen använder. Utan
        # detta saknade driftkontrollen fallback helt och tystnade (checked=
        # False) för varje provider vars nyckel bara fanns i odoo.conf.
        key = self._effective_api_key()
        if key:
            headers['Authorization'] = f'Bearer {key}'
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            reason = self._rejection_reason(e) if e.code in (402, 403, 404) else ''
            if e.code in (402, 403, 404):
                self._breaker_trip(e.code, reason)
            _logger.warning(
                'Catalog fetch failed for %s: HTTP %s — %s',
                self.name, e.code, reason or str(e))
            return None, False
        except Exception as e:
            _logger.info(
                'Catalog fetch failed for %s: %s', self.name, e)
            return None, False
        else:
            self._breaker_clear()
        items = data.get('data', data if isinstance(data, list) else [])
        names = [m.get('id', '') for m in items if isinstance(m, dict)]
        names = [n for n in names if n]
        # Tom katalog på en nyckelförsedd provider = nyckeln är oregistrerad,
        # inte "inget att jämföra". Returnera ok=False så att driftkontrollen
        # säger "kunde inte kontrollera" i stället för att felaktigt rapportera
        # HELA registret som borta ur katalogen (drift 2026-11-16).
        if not names and key:
            _logger.warning(
                'Empty catalog from %s on the drift check (HTTP 200, 0 '
                'models) — the key is not entitled to anything '
                '(key_source=%s). Skipping the drift comparison.',
                self.name,
                self._key_source() if hasattr(self, '_key_source') else '?')
            return None, False
        # Cacha resultatet så driftkontrollen och importen delar en hämtning
        # per provider i stället för ett anrop per modell (D2).
        self._catalog_cache_set('catalog_names', names)
        return names, True

    def _catalog_drift(self):
        """Jämför registret mot gatewayens katalog.

        Returnerar en dict:
          checked        — True om katalogen hämtades
          missing_in_catalog — aktiva ai.model-namn som saknas i katalogen
          missing_in_register — katalognamn utan ai.model-post (informativt)

        En otillhämtad katalog ger checked=False och inga driftlistor —
        "gateway nere" är inte drift.
        """
        self.ensure_one()
        names, ok = self._fetch_catalog_names()
        if not ok:
            return {'checked': False, 'missing_in_catalog': [],
                    'missing_in_register': []}
        catalog = set(names)
        Model = self.env['ai.model'].sudo()
        active = Model.search([
            ('provider', '=', self.id), ('active', '=', True)])
        reg_names = set()
        for m in active:
            for cand in (m.api_name, m.name):
                if cand:
                    reg_names.add(cand)
        return {
            'checked': True,
            'missing_in_catalog': sorted(reg_names - catalog),
            'missing_in_register': sorted(catalog - reg_names),
        }

    @api.model
    def _run_drift_check(self):
        """Cron: kontrollera modell-drift för alla aktiva gateways.

        Skiljer "katalog otillgänglig" från "drift" — en nere gateway
        larmar inte falskt. Loggar en sammanfattning och returnerar en
        rapport så en anropare (cron/Zabbix) kan agera.
        """
        providers = self.search([('active', '=', True)])
        report = []
        for p in providers:
            if not p._is_gateway():
                continue
            drift = p._catalog_drift()
            if not drift['checked']:
                _logger.info(
                    'Operational check: the catalog for %s could not be fetched.',
                    p.name)
                continue
            if drift['missing_in_catalog']:
                _logger.warning(
                    'Modell-drift hos %s: %d namn i registret saknas i '
                    'katalogen: %s',
                    p.name, len(drift['missing_in_catalog']),
                    ', '.join(drift['missing_in_catalog'][:10]))
            report.append({'provider': p.name, **drift})
        return report

    def _resolve_maker(self, model_id: str):
        """Resolve maker (tillverkare) + kanoniskt namn från ett model-id.

        Längsta prefix-match mot kända DIREKTA provider-record (gateways
        exkluderas — annars matchar 'openrouter' i
        'openrouter/anthropic/claude-sonnet-4' felaktigt). Fallback för
        gateways: näst sista segmentet (find-or-create label-record).

        Returns:
            (maker_or_False, canonical_name)
        """
        if '/' not in (model_id or ''):
            return False, model_id
        parts = model_id.split('/')
        gateway_types = ('bifrost', 'openrouter')
        known = self.env['ai.provider'].search([
            ('provider_type', 'not in', list(gateway_types)),
            ('is_bifrost', '=', False),
        ])
        # Längst prefix först
        for i in range(len(parts) - 1, 0, -1):
            prefix = '/'.join(parts[:i]).lower()
            for p in known:
                if p.name and p.name.lower() == prefix:
                    return p, '/'.join(parts[i:])
        # Fallback (bara för gateways): sista segmentet före modellnamnet
        if self._is_gateway() and len(parts) >= 2:
            maker_name = parts[-2]
            maker = self.env['ai.provider'].search(
                [('name', 'ilike', maker_name)], limit=1)
            if not maker:
                maker = self.env['ai.provider'].create({
                    'name': maker_name.capitalize(),
                    'provider_type': 'custom',
                    'is_key_required': False,
                    'status': 'draft',
                })
            return maker, parts[-1]
        return False, model_id

    def _import_model(self, model_id: str, config_meta: Optional[dict] = None):
        """Create or update ai.model from provider data (kanonicaliserat).

        - name = kanoniskt identitetsnamn (prefix-strippat)
        - api_name = full path (wire-id)
        - source_provider = tillverkare (gateway) / tom (direkt)
        - find-or-update på (name, provider) — UNIQUE-safe, idempotent
        - context_window / max_output_tokens / kostnad: berikas från
          config_meta (rik /v1/config-katalog) när tillgänglig.
        For NEW models: sets default sys_multiplier based on model name heuristics.
        For EXISTING models: preserves manually set context/pris (endast
          kvantiteter som admin ännu inte angivet — 0/NULL — fylls på).
        """
        maker, canonical = self._resolve_maker(model_id)
        name = canonical or model_id
        source_provider = maker.id if maker and maker.id != self.id else False

        existing = self.env['ai.model'].search([
            ('name', '=', name),
            ('provider', '=', self.id),
        ], limit=1)

        vals = {
            'name': name,
            'api_name': model_id,
            'provider': self.id,
            'source_provider': source_provider,
            'status': 'active',
        }

        # Berika med providerns rika config (context/pris).
        # fix-context-sync: för Bifrost-gateway är /v1/config AUKTORITATIV
        # (katalogen ägs av combo-adaptern, inte admin här) — uppdatera alltid
        # context/max från config, inkl. 0. Direkta providers (OpenAI etc.)
        # behåller admin-manuella värden: bara fyll på 0/default.
        DEFAULT_CTX = 128000
        DEFAULT_MAXOUT = 16384
        if config_meta:
            ctx = config_meta.get('context')
            mo = config_meta.get('max_output')
            if self.provider_type == 'bifrost':
                if ctx is not None:
                    vals['context_window'] = int(ctx)
                if mo is not None:
                    vals['max_output_tokens'] = int(mo)
            else:
                if ctx:
                    cur = existing.context_window if existing else 0
                    if not cur or cur == DEFAULT_CTX:
                        vals['context_window'] = int(ctx)
                if mo:
                    cur = existing.max_output_tokens if existing else 0
                    if not cur or cur == DEFAULT_MAXOUT:
                        vals['max_output_tokens'] = int(mo)
            # Pris per token (adaptern) → per 1K-token (ai.model).
            ci = config_meta.get('cost_input')
            co = config_meta.get('cost_output')
            if ci is not None:
                if not existing or not existing.cost_input_1k:
                    vals['cost_input_1k'] = ci * 1000
                # Admin-insyn: provider $/1M-token (input).
                if not existing or not existing.provider_cost_1M:
                    vals['provider_cost_1M'] = ci * 1_000_000
            if co is not None:
                if not existing or not existing.cost_output_1k:
                    vals['cost_output_1k'] = co * 1000

        # Detect capabilities from model name
        name_lower = model_id.lower()
        if any(k in name_lower for k in ('vision', 'gpt-4o', 'gemini', 'claude-3', 'claude-4')):
            vals['is_vision'] = True
        if any(k in name_lower for k in ('embed', 'text-embedding')):
            vals['is_embedded'] = True
        if any(k in name_lower for k in ('whisper', 'tts', 'audio')):
            vals['is_asr'] = True
        if any(k in name_lower for k in ('dall-e', 'imagen')):
            vals['is_text2image'] = True

        if existing:
            # Uppdatera befintlig — `sys_multiplier` ägs av compute:n
            # (systemtoken-calibration D5) och skrivs inte här.
            existing.write(vals)
        else:
            # Ny modell — `sys_multiplier` räknas ur priset av
            # `_compute_sys_multiplier`. Ingen namnheuristik.
            self.env['ai.model'].create(vals)

    def action_view_models(self):
        """Smart button: open models linked to this provider."""
        self.ensure_one()
        return {
            'name': _('Models — %s') % self.name,
            'type': 'ir.actions.act_window',
            'res_model': 'ai.model',
            'view_mode': 'list,kanban,form',
            'views': [[False, 'list'], [False, 'kanban'], [False, 'form']],
            'target': 'current',
            'domain': [('provider', '=', self.id)],
            'context': {'default_provider': self.id},
        }

    def action_test_connection(self):
        """Test provider connection."""
        self.ensure_one()
        try:
            self._fetch_models_from_api()
            self.status = 'confirmed'
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Connection OK'),
                    'message': _('%s is reachable') % self.name,
                    'type': 'success',
                }
            }
        except Exception as e:
            self.status = 'error'
            raise UserError(_('Connection failed: %s') % str(e))

    def _text_to_speech(self, text, model=None, voice=None):
        """Text → ljud (TTS) via providern (OpenAI-kompatibel /v1/audio/speech).

        Anropas av pbx_ai för samtals-coworker (receptionist): texten som
        AI:n vill säga → ljud-bytes → ARI playback.

        Args:
            text: texten att tala
            model: tts-modell (default: första is_asr-modellen, fallback
                   'tts-1')
            voice: röst (default 'alloy')

        Returns:
            bytes: ljudinnehåll (mp3) eller b'' vid fel
        """
        self.ensure_one()
        import requests
        try:
            base = (self.base_url or '').rstrip('/')
            url = base + '/audio/speech'
            if not base:
                return b''
            if not model:
                # Hitta första is_asr-modellen, annars tts-1
                asr_model = self.env['ai.model'].search([
                    ('provider', '=', self.id),
                    ('is_asr', '=', True),
                ], limit=1)
                model = (asr_model.api_name or asr_model.name
                         if asr_model else 'tts-1')
            headers = {'Content-Type': 'application/json'}
            # provider-key-fallback D1: samma nyckel som chatt/import använder.
            tts_key = self._effective_api_key()
            if tts_key:
                headers['Authorization'] = 'Bearer %s' % tts_key
            if self.is_bifrost:
                headers['X-Virtual-Key'] = tts_key
            resp = requests.post(
                url,
                json={
                    'model': model,
                    'input': text,
                    'voice': voice or 'alloy',
                    'response_format': 'mp3',
                },
                headers=headers,
                timeout=60,
            )
            if resp.status_code == 200:
                return resp.content
            _logger.warning('TTS failed %s: %s', resp.status_code,
                            resp.text[:200])
            return b''
        except Exception as e:
            _logger.warning('TTS error: %s', e)
            return b''

    # ════════════════════════════════════════════
    # EMBEDDINGS (okf-recall-path, D2/D3)
    # ════════════════════════════════════════════
    # Dimensionen är en enda sanning och måste matcha kolumnen
    # ai_okf_concept.embedding = vector(1024). Skickas explicit till API:t
    # (text-embedding-3-small stödjer Matryoshka-trunkering). Att inte skicka
    # den gav 1536 dim mot en 1024-kolumn → tystnat i try/except → tom kolumn.

    DEFAULT_EMBEDDING_MODEL = 'text-embedding-3-small'

    # ── Embedding-kapabilitet (okf-recall-path §17, väg 2) ──────────────
    # Fältet är den ENDA sanningen om vilken provider som får embedda.
    # Bakgrund: sju anropsställen gjorde `search([('active','=',True)],
    # limit=1)` — ett obundet val som i drift landade på Anthropic (id 2),
    # vars /embeddings ger HTTP 404. Vektorn uteblev, `embedding_state`
    # stod kvar på 'pending' för alla 110 koncept, och den semantiska
    # signalen var tyst död medan BM25 såg ut att fungera.
    #
    # Ett fält (inte en lista i koden) för samma skäl som
    # `_known_backends()` i ai.search.source: två listor glider isär.
    can_embed = fields.Boolean(
        'Kan skapa embeddings',
        default=False,
        help='The provider may be used to create vectors. Set on the provider whose /embeddings actually answers (verified, not assumed).',
    )
    embedding_model = fields.Char(
        'Embedding-modell',
        help='Model id sent to the provider. Must be an explicit model id — Bifrost rejects generative combo models with "Generative combos cannot be used for embeddings".',
    )
    embedding_models = fields.Char(
        'Embedding models (chain)',
        help='Comma-separated embedding models in priority order. The first one that answers is used; a model that rejects (402/403/404/429) is skipped for a breaker period. Empty = use embedding_model alone.',
    )
    embedding_dim = fields.Integer(
        'Embedding-dimension',
        help='The dimension the provider returns. Must match the column ai_okf_concept.embedding = vector(1024).',
    )

    @api.model
    def _embedding_provider(self):
        """Den provider som ska skapa vektorer — en enda sanning.

        Ersätter sju obundna `search([('active','=',True)], limit=1)`.
        Ordningen är avsiktlig:

          1. En aktiv provider som uttryckligen markerats `can_embed`.
          2. En aktiv provider som har en effektiv nyckel (en nyckellös
             provider ger 401, inte en vektor).
          3. Ingen — anroparen ska då hoppa över vektorn och säga varför.

        Att returnera en provider som saknar `can_embed` vore att upprepa
        ursprungsbuggen: en provider som 'finns' men inte kan embedda.
        """
        Provider = self.env['ai.provider'].sudo()
        explicit = Provider.search([
            ('active', '=', True), ('can_embed', '=', True)], limit=1)
        if explicit:
            return explicit
        # Fallback: första provider med en effektiv nyckel — generiskt, inte
        # Bifrost-specifikt (provider-key-fallback). `_effective_api_key()`
        # läser recordet och odoo.conf, så en nyckel som bara finns i conf
        # räknas.
        for cand in Provider.search([('active', '=', True)]):
            if cand._effective_api_key():
                return cand
        return Provider.browse()

    # Fältet vinner över konstanten: DEFAULT_EMBEDDING_MODEL pekar på
    # 'text-embedding-3-small', som Bifrost avvisar (000/401). Att låta
    # konstanten vinna hade gjort inställningen till dekoration.
    def _effective_embedding_model(self, model=None):
        """Modell-id med rätt prioritet: argument → kedjan → fält → konstant."""
        self.ensure_one()
        if model:
            return model
        chain = self._embedding_model_chain()
        if chain:
            return chain[0]
        return self.embedding_model or self.DEFAULT_EMBEDDING_MODEL

    def _embedding_model_chain(self):
        """Modellerna i prioritetsordning: `embedding_models`, annars `embedding_model`.

        Kommaseparerad sträng → lista, trimmad, tomma element borttagna.
        En tom lista betyder att den gamla enskilda modellen används.
        """
        self.ensure_one()
        chain = [m.strip() for m in (self.embedding_models or '').split(',')
                 if m.strip()]
        if chain:
            return chain
        return [self.embedding_model] if self.embedding_model else []

    # ── Breaker per modell (embedding-fallback D3) ──────────────────────
    # Nyckel (provider_id, model): en modell kan vara slut medan en annan i
    # samma kedja är ledig. Samma fönster som chat-breakern.

    @classmethod
    def _embedding_breaker_get(cls, provider_id, model):
        return _EMBED_BREAKER.get((provider_id, model))

    def _embedding_breaker_active(self, model):
        """Är modellen bortkopplad just nu?"""
        self.ensure_one()
        until = self._embedding_breaker_get(self.id, model)
        if not until:
            return False
        if until <= fields.Datetime.now():
            _EMBED_BREAKER.pop((self.id, model), None)
            return False
        return True

    def _embedding_breaker_trip(self, model, status_code=None, reason=''):
        """Koppla bort EN modell under en avgränsad period."""
        self.ensure_one()
        until = fields.Datetime.now() + timedelta(
            seconds=self.BREAKER_SECONDS)
        _EMBED_BREAKER[(self.id, model)] = until
        _logger.warning(
            'Embedding rejection from %s (model=%s, HTTP %s%s) — the model is disconnected until %s.',
            self.name, model, status_code or '?',
            (' — %s' % reason) if reason else '', until)
        return until

    def _embedding_breaker_clear(self, model):
        """Släpp modellen fri (anropet lyckades)."""
        self.ensure_one()
        _EMBED_BREAKER.pop((self.id, model), None)

    # Statusar som betyder "den här modellen kan inte svara nu" — kedjan
    # kopplar bort modellen (breaker) och går vidare till nästa. 400 är
    # UTESLUTET: det är batchstorleken, inte modellen.
    _EMBEDDING_REJECTION_STATUS = frozenset((402, 403, 404, 429))

    @classmethod
    def _embedding_rejection_status(cls, error):
        """HTTP-statusen ur ett `_embedding_post`-fel, eller None.

        `_embedding_post` kastar ValueError('HTTP 402: ...') för en
        icke-permanent status och `_PermanentEmbeddingError` (samma text)
        för en permanent. Statusen står i början av strängen.
        """
        m = re.match(r'HTTP (\d{3})', str(error))
        return int(m.group(1)) if m else None

    def _effective_embedding_dim(self):
        """Dimension: providerns eget fält om satt, annars kolumnens."""
        self.ensure_one()
        return self.embedding_dim or self._embedding_dim()

    def _embedding_dim(self):
        """Kolumnens dimension — importeras från OKF för en enda sanning."""
        self.ensure_one()
        from .ai_okf_concept import EMBEDDING_DIM
        return EMBEDDING_DIM

    def _embedding_headers(self):
        """HTTP-headers för embeddings — gatewayens riktiga protokoll.

        Bifrost kräver `x-bf-vk` (virtual key) för /embeddings. Den headern
        används av den fungerande Pi-klienten (`~/.pi/agent/extensions/
        bifrost.ts:89`) och är den gatewayen faktiskt svarar på.

        HISTORIK: koden skickade tidigare `X-Virtual-Key` — en header
        gatewayen accepterar men ignorerar. Det gav inte 401 utan ett tyst
        avbrott, vilket är precis det mönster detta change arbetar bort.
        `x-bf-vk` är det namn som bevisats fungera.

        VK:n löses enligt provider-key-fallback D1 (record → odoo.conf →
        bifrost-admin) — samma uppslag som chatt och import. Tidigare lästes
        bara `api_key` + admin-nyckeln, vilket gav tom VK för en provider vars
        nyckel bara fanns i `odoo.conf`.
        """
        self.ensure_one()
        headers = {'Content-Type': 'application/json'}
        vk = self._effective_api_key()
        if self.provider_type == 'bifrost':
            headers['x-bf-vk'] = vk
        elif vk:
            headers['Authorization'] = 'Bearer %s' % vk
        return headers

    def _embedding_endpoint(self):
        self.ensure_one()
        base = (self.base_url or '').rstrip('/')
        return base + '/embeddings' if base else ''

    # HTTP-status som ALDRIG kan lyckas vid omforsok. Samma request ger
    # samma svar varje gang: en saknad nyckel blir inte plotsligt giltig,
    # och en okand modell blir inte plotsligt kand.
    #
    # Fynd 2026-12-01: ett 401 (virtual_key_required) retryades tre ganger
    # med backoff. 531 embedding-anrop x 2 misslyckade forsok x 1,5 s =
    # 814 s, alltsa 13,5 minuter blockerad cron for ett fel som var
    # konstant fran forsta sekunden. Samma resonemang som FYND 2026-11-02
    # (ConnectionError/InvalidURL retryas inte) -- det var bara inte
    # tillampat pa statuskoder.
    #
    # Transienta status (408, 429, 5xx) retryas fortfarande: de KAN lyckas
    # nasta gang.
    #
    # 402 ("planens kvot är slut") tillagd 2026-12-16: den är inte tillfällig
    # för den här modellen under månaden — att retrya två gånger per anrop
    # gav 11 105 st 402 på ett dygn. Kedjan går i stället vidare till nästa
    # modell (embedding-fallback D5).
    PERMANENT_HTTP_STATUS = frozenset((400, 401, 402, 403, 404, 405, 422))

    def _embedding_post(self, url, payload, headers, timeout=None):
        """Utför HTTP-anropet och returnera det tolkade svaret.

        Egen metod av två skäl:
          1. Testbarhet — Odoo:s testramverk blockerar extern HTTP, så
             anropet måste kunna mockas på en nivå som ÄR koden.
          2. Ett ställe för timeout/headers/retry — annars glider de isär
             mellan singel- och batch-vägen.

        RETRY (mätt 2026-09-14): Bifrost svarar normalt på 0,2–0,5 s men
        hänger intermittently i exakt samma anrop. Uppmätt över 6 anrop
        från Odoo: 4 svarade på 0,3–0,4 s, 2 hängde till timeout. Samma
        payload, samma header, samma sekund — alltså är det inte vår
        request det är fel på. Utan retry förlorar en tredjedel av alla
        koncept sin vektor till en övergående hängning.

        Därför: kort timeout per försök + retry. En hängning kostar då
        ~3×timeout i värsta fall i stället för att blockera 120 s per
        post (110 poster × 120 s = 3,7 timmar för en cron-körning).

        FYND 2026-11-02: en anslutning som ALDRIG nådde fram försöktes om
        tre gånger. `requests.ConnectionError` ärvs av Odoos
        `BlockedRequest`, som testramverket kastar för varje extern
        förfrågan — så i testsviten betydde retryn bara tre väntetider per
        post. Samma sak gäller en provider vars `base_url` saknas eller
        pekar fel: nätet svarar "nej" direkt, och då är ett omförsök bara
        mer väntan. De felen kastas därför vidare direkt. HTTP-fel och
        timeout gör det fortfarande — de är övergående.

        Kastar vidare nätverksfel till anroparen, som loggar och ger None.
        """
        import requests

        attempts = self._embedding_retry_attempts()
        per_try = timeout or self._embedding_timeout()
        last_error = None

        for attempt in range(1, attempts + 1):
            try:
                resp = requests.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=per_try,
                )
                _EMBED_STATUS_TABLE[self.id] = resp.status_code
                if resp.status_code != 200:
                    err = ValueError('HTTP %s: %s' % (
                        resp.status_code, resp.text[:200]))
                    # Permanent fel: kasta vidare direkt, utan retry.
                    # Se PERMANENT_HTTP_STATUS ovan.
                    if resp.status_code in self.PERMANENT_HTTP_STATUS:
                        # Eget undantag som ARVER ConnectionError: den
                        # kastas redan vidare utan retry nedan (FYND
                        # 2026-11-02). Ett ValueError hade fastnat i
                        # `except Exception` och retryats.
                        raise _PermanentEmbeddingError(str(err)) from err
                    raise err
                return resp.json()
            except (requests.ConnectionError,
                    requests.exceptions.InvalidURL) as e:
                # Ingen anslutning, ingen retry: nästa försök möter samma
                # stängda dörr. Se FYND 2026-11-02 ovan.
                raise e
            except Exception as e:  # requests.RequestException + ValueError
                last_error = e
                if attempt < attempts:
                    _logger.info(
                        'Embedding: attempt %s/%s failed (%s) — retrying', attempt, attempts, str(e)[:120])
                    time.sleep(self._embedding_retry_delay(attempt))

        raise last_error

    def _embedding_rate_limited(self):
        """Svarade embedding-providern 429 senast? (kortlivad signal)

        `_get_embedding_batch` fångar alla fel och returnerar [None] * n —
        anroparen ser inte om kvoten tog slut eller om raden var trasig.
        Denna metod läser den senaste HTTP-statusen som `_embedding_post`
        registrerade. En 200 rensar flaggan automatiskt (statusen sätts om
        vid varje anrop).

        Används av efterfyllnaden: en 429 är en egenskap hos kvoten, inte
        hos raden — körningen ska avbrytas, inte upprepas per rad.
        """
        self.ensure_one()
        return _EMBED_STATUS_TABLE.get(self.id) == 429

    def _embedding_timeout(self):
        """Timeout per försök. Kortare än providerns generella timeout.

        Providerns `timeout` är 120 s (rätt för LLM-svar, som kan ta lång
        tid). En embedding ska svara på under en sekund — att vänta 120 s
        på något som antingen kommer direkt eller aldrig kommer är att
        göra en övergående hängning till ett dygnsproblem.
        """
        self.ensure_one()
        return min(self.timeout or 120, 20)

    def _embedding_retry_attempts(self):
        """Antal försök totalt (inte antal omförsök)."""
        self.ensure_one()
        return 3

    def _embedding_retry_delay(self, attempt):
        """Linjär backoff i tiondelar — gatewayen behöver ingen lång vila."""
        self.ensure_one()
        return 0.5 * attempt

    def _embedding_payload(self, model, inputs, dim, input_type=None):
        """Payload för /embeddings — med de fält gatewayen KRÄVER.

        `input_type` är inte valfritt för alla modeller. Mätt mot Bifrost
        (2026-09-14):

          embed-multilingual-v3.0 + input_type  → HTTP 200 på 0,5 s
          embed-multilingual-v3.0 UTAN input_type → HTTP 000 efter 45 s

        Det är den farligaste sortens fel: ingen felkod, bara en tyst
        timeout. `_get_embedding` fångar den och returnerar None, så
        vektorn försvinner utan spår i loggen utom den generiska
        "Embedding-fel". Att utelämna fältet är därför inte ett alternativ
        — men att ALLTID skicka det är inte heller rätt: OpenAI-modeller
        avvisar okända fält. Därför skickas `input_type` bara när modellen
        känner igen det (Cohere-familjen och andra som deklarerar det).

        input_type-semantiken (fråga vs dokument) är inte kosmetisk:
        asymmetriska embeddingsmodeller lägger frågor och dokument i olika
        delar av rummet. Att embedda en sökfråga som ett dokument ger
        sämre träff — och det syns inte som ett fel, bara som sämre svar.

        Args:
            model: modell-id
            inputs: str eller list[str]
            dim: dimensionen att begära
            input_type: 'search_query' | 'search_document' | None

        Returns:
            dict — redo att JSON-kodas
        """
        self.ensure_one()
        payload = {'model': model, 'input': inputs}
        # Dimensionen skickas bara till modeller som stödjer trunkering.
        # embed-multilingual-v3.0 hänger på dimensions=512 → skicka bara
        # den dimension vi faktiskt vill ha (1024 = kolumnens).
        #
        # MÄTT 2026-09-22: mistral/mistral-embed hänger på `dimensions`
        # (HTTP 000 efter 20 s, 3/3 försök) men svarar på 0,2 s utan
        # (8/8). Samma tysta timeout som docstringen ovan varnar för.
        # Modellen ger ändå exakt 1024 dimensioner — kolumnens — så
        # fältet behövs inte.
        if dim and self._accepts_dimensions(model):
            payload['dimensions'] = dim
        if input_type and self._accepts_input_type(model):
            payload['input_type'] = input_type
        return payload

    # Modeller som kräver input_type. Listan är avsiktligt kort och explicit:
    # ett fält som heter samma sak hos flera leverantörer betyder inte samma
    # sak, och att gissa ger tysta 45-sekunderstimeouter (se ovan).
    _INPUT_TYPE_MODELS = ('embed-multilingual', 'embed-english', 'embed-v3',
                          'cohere')

    def _accepts_input_type(self, model):
        """Kräver modellen `input_type`? (mätt, inte antaget)"""
        self.ensure_one()
        name = (model or '').lower()
        return any(k in name for k in self._INPUT_TYPE_MODELS)

    # Modeller som TÅL `dimensions`. Fältet är en OpenAI-utökning som inte
    # alla leverantörer implementerar; de som inte gör det svarar inte med
    # ett fel utan med en tyst timeout. Listan är därför explicit — att
    # skicka fältet på måfå är precis den bugg docstringen ovan beskriver.
    _DIMENSION_MODELS = ('text-embedding-3', 'text-embedding-ada')

    def _accepts_dimensions(self, model):
        """Tål modellen `dimensions`? (mätt, inte antaget)

        OpenAI:s text-embedding-3-* stödjer trunkering. Mistral, Cohere
        och de flesta andra gör det inte — de hänger på fältet.
        """
        self.ensure_one()
        name = (model or '').lower()
        return any(k in name for k in self._DIMENSION_MODELS)

    def _get_embedding(self, model=None, input=None, input_type=None):
        """Embedda EN text → rå lista av float (D2).

        Returnerar list[float] med exakt `EMBEDDING_DIM` element, eller None
        om ingen embedding kunde skapas. Anroparen får aldrig en tyst None
        utan att orsaken loggats på `warning`-nivå.

        Args:
            model: embeddingsmodell (default: providerns fält, annars
                DEFAULT_EMBEDDING_MODEL)
            input: texten att embedda
            input_type: 'search_query' när texten är en SÖKFRÅGA,
                'search_document' när den är ett DOKUMENT som ska hittas.
                Anroparen vet vilket — providern kan inte gissa.

        Returns:
            list[float] | None
        """
        self.ensure_one()
        if input is None or not str(input).strip():
            _logger.warning(
                'Embedding: tom input (provider=%s)', self.name)
            return None

        url = self._embedding_endpoint()
        if not url:
            _logger.warning(
                'Embedding: provider %s has no base_url — cannot create vectors (semantic search does not run)', self.name)
            return None

        models = [model] if model else self._embedding_model_chain()
        if not models:
            models = [self._effective_embedding_model()]
        dim = self._effective_embedding_dim()
        tried = []
        for candidate in models:
            if self._embedding_breaker_active(candidate):
                tried.append('%s (breaker)' % candidate)
                continue
            tried.append(candidate)
            try:
                data = self._embedding_post(
                    url,
                    self._embedding_payload(
                        candidate, str(input)[:8192], dim, input_type),
                    self._embedding_headers(),
                )
                vector = data['data'][0]['embedding']
            except Exception as e:
                status = self._embedding_rejection_status(e)
                if status in self._EMBEDDING_REJECTION_STATUS:
                    self._embedding_breaker_trip(candidate, status)
                _logger.warning(
                    'Embedding-fel (provider=%s, modell=%s): %s',
                    self.name, candidate, e)
                continue

            vector = self._validate_embedding(vector, candidate, dim)
            if vector:
                self._embedding_breaker_clear(candidate)
                return vector
            # Fel dimension: vektorn avvisad — kedjan fortsätter (D4).

        _logger.warning(
            'Embedding: no model in the chain answered (provider=%s, tried=%s)',
            self.name, ', '.join(tried))
        return None

    def _get_embedding_batch(self, model=None, inputs=None, input_type=None):
        """Embedda flera texter → lista av råa float-listor (D2).

        Anropas av ai_personal_memory.py:828 och ai_memory_mixin.py:285.

        Args:
            model: embeddingsmodell (default: providerns fält, annars
                DEFAULT_EMBEDDING_MODEL)
            inputs: lista av texter
            input_type: 'search_query' | 'search_document' — se
                `_get_embedding`. En batch är i praktiken alltid
                'search_document' (minnen som ska indexeras), men fältet
                skickas vidare så att anroparen bestämmer.

        Returns:
            list[list[float] | None] — en post per input, i samma ordning
        """
        self.ensure_one()
        if not inputs:
            return []

        url = self._embedding_endpoint()
        if not url:
            _logger.warning(
                'Embedding (batch): provider %s saknar base_url', self.name)
            return [None] * len(inputs)

        models = [model] if model else self._embedding_model_chain()
        if not models:
            models = [self._effective_embedding_model()]
        dim = self._effective_embedding_dim()
        truncated = [str(t)[:8192] for t in inputs]
        tried = []
        for candidate in models:
            if self._embedding_breaker_active(candidate):
                tried.append('%s (breaker)' % candidate)
                continue
            tried.append(candidate)
            try:
                data = self._embedding_post(
                    url,
                    self._embedding_payload(
                        candidate, truncated, dim, input_type),
                    self._embedding_headers(),
                )
                # API:t returnerar {index, embedding} — sortera på index så att
                # ordningen matchar anroparens lista (kontraktet: samma ordning).
                rows = sorted(data.get('data', []),
                              key=lambda d: d.get('index', 0))
                if len(rows) != len(inputs):
                    _logger.warning(
                        'Embedding (batch): got %s vectors for %s texts (provider=%s) — all rejected (empty rather than mismatched)',
                        len(rows), len(inputs), self.name)
                    return [None] * len(inputs)
                vectors = [self._validate_embedding(r.get('embedding'),
                                                    candidate, dim)
                           for r in rows]
            except Exception as e:
                status = self._embedding_rejection_status(e)
                # Bara 402/403/404/429 kopplar bort modellen. Ett 400 är
                # batchstorleken ("too many tokens") och hanteras av
                # `_okf_backfill_embed`-halvningen — modellen är frisk.
                if status in self._EMBEDDING_REJECTION_STATUS:
                    self._embedding_breaker_trip(candidate, status)
                _logger.warning(
                    'Embedding-fel (batch, provider=%s, modell=%s): %s',
                    self.name, candidate, e)
                continue

            if any(vectors):
                self._embedding_breaker_clear(candidate)
                return vectors
            # Fel dimension på alla rader: avvisad — kedjan fortsätter.

        _logger.warning(
            'Embedding (batch): no model in the chain answered '
            '(provider=%s, tried=%s)', self.name, ', '.join(tried))
        return [None] * len(inputs)

    def _validate_embedding(self, vector, model, dim):
        """Längdvalidering FÖRE INSERT (D3 / okf-recall krav 2).

        En vektor med fel dimension avvisas och loggas —
        `expected 1024 dimensions, not 1536` ska aldrig kunna uppstå vid
        INSERT. Returnerar list[float] eller None.
        """
        if not vector:
            _logger.warning(
                'Embedding: tom vektor (provider=%s, modell=%s)',
                self.name, model)
            return None
        try:
            values = [float(x) for x in vector]
        except (TypeError, ValueError) as e:
            _logger.warning(
                'Embedding: icke-numerisk vektor (provider=%s, modell=%s): %s',
                self.name, model, e)
            return None
        if len(values) != dim:
            _logger.warning(
                'Embedding: wrong dimension — got %s, expected %s (provider=%s, model=%s). The vector is rejected; the concept is saved without an embedding.',
                len(values), dim, self.name, model)
            return None
        return values


class AIProviderWizard(models.TransientModel):
    _name = 'ai.provider.wizard'
    _description = 'Discover Provider'

    name = fields.Char('Provider Name')
    url = fields.Char('URL or Domain')

    def action_discover(self):
        """Auto-detect provider type and base URL from name/URL."""
        self.ensure_one()
        vals = {
            'name': self.name,
            'status': 'draft',
        }

        url_lower = (self.url or '').lower()
        name_lower = (self.name or '').lower()

        # Auto-detect provider type
        if 'bifrost' in name_lower or '192.168.11.150' in url_lower:
            vals['provider_type'] = 'bifrost'
            vals['base_url'] = self._bifrost_base_url()
            # provider-key-fallback D7: Bifrost KRÄVER en nyckel (VK). Att
            # sätta False här gjorde att formuläret dolde nyckelfältet för
            # varje provider som skapades via wizarden — samma fälla som den
            # seedade data-raden hade.
            vals['is_key_required'] = True
        elif 'berget' in url_lower or 'berget' in name_lower:
            vals['provider_type'] = 'custom'
            vals['base_url'] = 'https://berget.ai/v1'
        elif 'openrouter' in url_lower or 'openrouter' in name_lower:
            vals['provider_type'] = 'openrouter'
            vals['base_url'] = 'https://openrouter.ai/api/v1'
        elif 'openai' in url_lower or 'openai' in name_lower:
            vals['provider_type'] = 'openai'
            vals['base_url'] = 'https://api.openai.com/v1'
        elif 'anthropic' in url_lower or 'claude' in name_lower:
            vals['provider_type'] = 'anthropic'
            vals['base_url'] = 'https://api.anthropic.com/v1'
        elif 'deepseek' in url_lower or 'deepseek' in name_lower:
            vals['provider_type'] = 'deepseek'
            vals['base_url'] = 'https://api.deepseek.com/v1'
        elif 'google' in url_lower or 'gemini' in name_lower:
            vals['provider_type'] = 'google'
            vals['base_url'] = 'https://generativelanguage.googleapis.com/v1beta'
        elif 'cerebras' in url_lower or 'cerebras' in name_lower:
            vals['provider_type'] = 'cerebras'
            vals['base_url'] = 'https://api.cerebras.ai/v1'
        elif 'groq' in url_lower or 'groq' in name_lower:
            vals['provider_type'] = 'groq'
            vals['base_url'] = 'https://api.groq.com/openai/v1'
        elif 'ollama' in url_lower or 'ollama' in name_lower:
            vals['provider_type'] = 'ollama'
            vals['base_url'] = 'http://localhost:11434/v1'
            vals['is_key_required'] = False
        elif self.url:
            vals['provider_type'] = 'custom'
            vals['base_url'] = self.url.rstrip('/') + '/v1' if '/v1' not in self.url else self.url

        # Datadrivna flaggor (is_bifrost/api_style) från typen
        flags = self.env['ai.provider']._flags_from_type(
            vals.get('provider_type', 'custom'))
        vals['is_bifrost'] = flags['is_bifrost']
        vals['api_style'] = flags['api_style']

        provider = self.env['ai.provider'].create(vals)

        return {
            'type': 'ir.actions.act_window',
            'res_model': 'ai.provider',
            'res_id': provider.id,
            'view_mode': 'form',
            'views': [[False, 'form']],
            'target': 'current',
        }
