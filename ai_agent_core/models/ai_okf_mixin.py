# -*- coding: utf-8 -*-
"""ai.okf.mixin — generiskt OKF-fältkontrakt.

Vad mixinen är
--------------
OKF (Open Knowledge Format) beskriver kunskap som Markdown med ett enkelt
YAML-huvud: `tags`, `[[länkar]]` och en textkropp. Den här mixinen ger en
Odoo-modell de fälten — och en flagga som säger när de måste genereras om.

Vad mixinen INTE är
-------------------
Den är **inte** en sökmotor (det är `ai.memory.mixin`s halva), och den
känner **ingen domän**. `_okf_body_source()` och `_okf_summary_source()`
implementeras av modellen; mixinen läser aldrig ett fält den inte fick.

    ai.okf.mixin          okf_body · okf_summary · okf_tags · okf_links
                          okf_dirty · okf_indexed_at
         |
         +-- ai.memory.mixin      (ärver, behåller sökhalvan)
         +-- domänbryggorna       (website_ai, hr_ai, crm_ai, ...)

Två fält, inte ett
------------------
    okf_body      HELA kopian av modellens text (description, notes, arch_db)
    okf_summary   DERIVATET — det som embeddas och söks (OKF: description)
    okf_tags      ETIKETTER (OKF: tags) — many2many mot ai.okf.tag
    okf_links     REFERENSER (OKF §6.1) — otypade, '<modell>,<id>'

`summary` går in i `search_vector` och i embeddingen. Ett enda fält som både
källa och summary gör att en 40 000-teckens sida antingen får en skev
`search_vector` eller tappar innehåll. Med två fält är klippningen en
sammanfattning, inte en amputation — och originalet finns kvar.

Flaggan
-------
`okf_dirty` sätts av `create()` och av `write()` när ett fält i
`_okf_dirty_fields()` ändras. Den rensas av `_clear_okf_dirty()` — **direkt i
SQL**, aldrig via `write()`. Att rensa via `write()` tänder hooken igen och
nästa cron-varv (5 min) gör om arbetet: den självåtertändning som gav 38
versioner av `ai.memory,257` innan den fixades 2026-09-21.
"""

import logging
import time
import json

import re

from odoo import api, fields, models
from psycopg2.extras import Json

_logger = logging.getLogger(__name__)

#: Modeller som bryggor registrerat för dirty-indexering.
#: Modulglobal, inte ett klassattribut: Odoos testramverk fäller varje nytt
#: klassattribut på en modell ("Found unexpected attributes on
#: ai.okf.mixin: _okf_extra_indexable_models"), och `type(self)._x = []`
#: skapar ett nytt attribut på den ÄRVDA modellen, inte på basen.
#: Processvid är rätt livstid: registreringen görs en gång per register.
_OKF_EXTRA_INDEXABLE = []

#: Systemparameter för sammanfattningens maxlängd.
#: Default 2000 — samma tal `ai.memory.mixin` redan använde, så att
#: ärvningen är beteende-bevarande.
SUMMARY_MAX_CHARS_PARAM = 'ai_agent_core.okf_summary_max_chars'
SUMMARY_MAX_CHARS_DEFAULT = 2000


class AIOkfMixin(models.AbstractModel):
    """Generiskt OKF-fältkontrakt. Ingen domän, ingen sökmotor."""

    _name = 'ai.okf.mixin'
    _description = 'OKF Mixin — generic knowledge-format fields'
    _auto = False
    # Format-fälten (okf_body, okf_summary, okf_links) bor i
    # ai.okf.format.mixin sedan ai-memory-okf-format (2026-10-30).
    # Den här mixinen lägger till INDEXERINGSKONTRAKTET på dem.
    _inherit = ['ai.okf.format.mixin']

    # -- Fälten ---------------------------------------------------------
    # okf_body, okf_summary och okf_links ärvdes från ai.okf.format.mixin.
    #
    # OBS: `okf_tags` är INTE deklarerat här.
    #
    # FYND 2026-09-23: en many2many på en ABSTRAKT modell ger SAMMA
    # relationstabell för alla ärvande modeller:
    #
    #   TypeError: Many2many fields ai.company.memory.okf_tags and
    #              ai.personal.memory.okf_tags use the same table
    #
    # Odoo kräver en egen tabell per konkret modell. Fältet deklareras
    # därför av varje modell som bär mixinen:
    #
    #   okf_tags = fields.Many2many(
    #       'ai.okf.tag', '<modell>_okf_tag_rel', 'res_id', 'tag_id')
    #
    # Mixinen äger LÄSNINGEN (_okf_tags_source) och skrivningen
    # (_okf_index_record sätter relationen om fältet finns).
    okf_dirty = fields.Boolean(
        'OKF Dirty', default=True, index=True, copy=False,
        help='Set when the OKF fields are stale and must be regenerated. '
             'Set by create()/write(), cleared by the indexer.')
    okf_indexed_at = fields.Datetime(
        'OKF Indexed At', readonly=True, copy=False,
        help='When the OKF fields were last generated.')

    # ==================================================================
    # NOTIFY-trigger — en dirty-post väcker indexeraren direkt
    # ==================================================================

    #: PostgreSQL-kanalen som triggern skickar på och lyssnaren lyssnar på.
    OKF_NOTIFY_CHANNEL = 'okf_dirty'

    @api.model
    def _auto_init(self):
        """Skapa NOTIFY-triggern per modell (idempotent).

        Triggern skickar `pg_notify('okf_dirty', '<tabell>:<id>')` när
        `okf_dirty` övergår till True — så indexeraren plockar upp posten
        inom sekunder i stället för att vänta på nästa cron-varv.

        `_auto_init` anropas av Odoo för varje konkret modell som ärver
        mixinen, med `self._table` = den konkreta tabellen. Samma plats
        som GIN-indexen (ai_graph_node._ensure_graph_indexes).
        """
        res = super()._auto_init()
        self._okf_ensure_notify_trigger()
        return res

    def _register_hook(self):
        """Starta NOTIFY-lyssnaren vid varje registry-load.

        `_auto_init` körs bara vid moduluppgradering (`init_models`) — inte
        vid normal serverstart. `_register_hook` körs vid varje registry-
        load (registry.py:361, när `self.ready`), alltså en gång per
        worker-process vid start.

        Lyssnaren är en daemon-tråd med en egen DB-anslutning (samma
        mönster som `bus.ImDispatch` och `jobrunner`). `start_listener` är
        idempotent via `is_alive()` — en tråd per process.

        Kraschar lyssnaren → cronen (1 h) tar över. Ingen retry-loop.
        """
        res = super()._register_hook()
        try:
            from odoo.addons.ai_agent_core.core.okf_notify_listener import (
                start_listener)
            start_listener(self.env.cr.dbname)
        except Exception:  # noqa: BLE001 — cronen tar över
            _logger.debug(
                'OKF notify listener could not start — the hourly cron '
                'is the safety net', exc_info=True)
        return res

    @api.model
    def _okf_ensure_notify_trigger(self):
        """Skapa funktionen + triggern på `self._table` (idempotent).

        Varje DDL ligger i en SAVEPOINT: en tabell som inte finns än eller
        en roll utan rättighet får inte förgifta transaktionen och stoppa
        hela modulinladdningen.
        """
        cr = self.env.cr
        table = self._table
        if not table:
            return

        # En abstrakt modell har `_auto = False` och ingen tabell —
        # `_auto_init` anropas ändå för den (ai.memory.mixin), och ett
        # CREATE TRIGGER på en tabell som inte finns förgiftar
        # transaktionen (mätt 2026-12-18: "relation ai_memory_mixin does
        # not exist" i loggen). Hoppa över om tabellen inte finns.
        cr.execute(
            'SELECT 1 FROM information_schema.tables '
            'WHERE table_name = %s AND table_schema = current_schema()',
            (table,))
        if not cr.fetchone():
            return

        def _q(name):
            return '"%s"' % name.replace('"', '""')

        def _run(sql, label):
            cr.execute('SAVEPOINT okf_notify')
            try:
                cr.execute(sql)
                cr.execute('RELEASE SAVEPOINT okf_notify')
                return True
            except Exception as e:  # noqa: BLE001
                cr.execute('ROLLBACK TO SAVEPOINT okf_notify')
                _logger.debug(
                    'OKF notify trigger skipped for %s: %s', label, e)
                return False

        # Funktionen är generisk (en för alla tabeller): kanalnamnet är
        # fast, payloaden bär tabell + id.
        _run(
            "CREATE OR REPLACE FUNCTION okf_dirty_notify() RETURNS trigger "
            "AS $$ "
            "BEGIN "
            "    IF TG_OP = 'DELETE' THEN RETURN NULL; END IF; "
            "    IF NEW.okf_dirty IS TRUE AND (TG_OP = 'INSERT' "
            "            OR OLD.okf_dirty IS NOT TRUE) THEN "
            "        PERFORM pg_notify('%s', "
            "            TG_TABLE_NAME || ':' || NEW.id); "
            "    END IF; "
            "    RETURN NULL; "
            "END; "
            "$$ LANGUAGE plpgsql" % self.OKF_NOTIFY_CHANNEL,
            'okf_dirty_notify()')

        # Triggern: bara flaggans övergång False→True är en notis. En
        # vanlig UPDATE på raden (write_date) ska inte väcka indexeraren.
        _run(
            'DROP TRIGGER IF EXISTS okf_dirty_notify ON %s' % _q(table),
            table)
        _run(
            'CREATE TRIGGER okf_dirty_notify '
            'AFTER INSERT OR UPDATE OF okf_dirty ON %s '
            'FOR EACH ROW EXECUTE FUNCTION okf_dirty_notify()' % _q(table),
            table)

    # ==================================================================
    # Källmetoder — modellen svarar, mixinen läser aldrig själv
    # ==================================================================

    #: Fält som aldrig blir en del av okf_body — oavsett typ.
    #: okf_* är våra egna (cirkulärt), *_search är sökindex,
    #: och Odoo:s tekniska fält bär ingen kunskap.
    OKF_BODY_SKIP = (
        'id', 'display_name', 'create_uid', 'create_date',
        'write_uid', 'write_date', '__last_update',
    )

    def _okf_body_source(self):
        """Modellens text — hela materialet (OKF:s body).

        GENERISK DEFAULT: alla HTML- och Text-fält, plus `name`.
        Modellen överrider när standarden inte räcker (t.ex. website.page,
        där texten bor på `view_id.arch_db`).

        Varför just HTML + Text + name:
          - HTML/Text är där fritexten bor (description, content, notes)
          - `name` bär mest information per tecken och finns på nästan allt
          - CHAR i övrigt utesluts: e-postkopior, sökindex och koder
            (email_cc, phone_mobile_search, referred) är inte innehåll
        """
        self.ensure_one()
        parts = []
        for fname, field in self._fields.items():
            if fname in self.OKF_BODY_SKIP or fname.startswith('okf_'):
                continue
            # Lagrade compute-fält är läsbara; se _okf_links_source.
            if (field.compute or field.related) and not field.store:
                continue
            if fname.endswith('_search'):
                continue
            # Integritet: fält med gruppbegränsning får ALDRIG indexeras.
            # hr.employee bär ssnid, private_email, private_phone m.fl. —
            # att kopiera dem till ett koncept gör dem sökbara för alla.
            if field.groups:
                continue
            if field.type not in ('html', 'text') and fname != 'name':
                continue
            value = self[fname]
            if not value:
                continue
            if field.type == 'html':
                value = self._okf_html_to_text(value)
            value = str(value).strip()
            if value:
                parts.append(value)
        return '\n\n'.join(parts)

    def _okf_call_summary_source(self, owner_vals=None):
        """Anropa `_okf_summary_source()` — med ägaren bara om den tar emot den.

        BAKÅTKOMPATIBILITET (calendar-events-okf-scoping D3): åtta bryggor
        implementerade `_okf_summary_source(self)` utan argument. Att skicka
        `owner_vals=` som nyckelord hade kraschat samtliga med `TypeError`.
        Vi inspekterar därför signaturen och anropar med argumentet bara när
        metoden faktiskt accepterar det.

        FYND (2026-10-07): den första versionen cachade svaret i ett
        KLASSATTRIBUT som sattes dynamiskt (`type(self)._x = ...`). Odoo:s
        testramverk fäller nya klassattribut på modeller —
        "Found unexpected attributes on ai.company.memory:
        _okf_summary_takes_owner". Samma fälla som `_okf_extra_indexable_models`
        redan dokumenterar. Signaturen inspekteras därför varje gång: den
        ligger i klassens `__dict__` och kostar ett uppslag, inte ett anrop.
        """
        self.ensure_one()
        if owner_vals is None:
            return self._okf_summary_source()
        try:
            import inspect
            params = inspect.signature(
                type(self)._okf_summary_source).parameters
        except (TypeError, ValueError):
            # Inbyggd eller C-implementerad — anta att den inte tar den.
            return self._okf_summary_source()
        takes_owner = ('owner_vals' in params or
                       any(p.kind == p.VAR_KEYWORD
                           for p in params.values()))
        if takes_owner:
            return self._okf_summary_source(owner_vals=owner_vals)
        return self._okf_summary_source()

    def _okf_summary_source(self, owner_vals=None):
        """Modellens EGEN sammanfattning, om den har en.

        Returnerar None när modellen inte kan sammanfatta — då tar
        indexerarens fallbackkedja vid (LLM, sedan trunkering).

        Varför den finns trots att en coworker kan sammanfatta: en blog.post
        har redan `subtitle` + `teaser`. Den behöver ingen LLM för att veta
        vad som sammanfattar den, och en deterministisk sammanfattning är
        bättre än en som varierar mellan körningar.

        `owner_vals` (calendar-events-okf-scoping D3): ägaren konceptet byggs
        för, eller None. En modell som indexeras för flera ägare kan använda
        den för att sammanfatta olika per ägare. Valfritt med default `None`,
        så en modell som inte bryr sig om ägaren är oförändrad — och en
        befintlig implementation som inte tar argumentet kraschar inte (den
        anropas med nyckelordet bara om den accepterar det).
        """
        return None

    def _okf_field_readable(self, fname):
        """Får den här användaren läsa fältet?

        Används av modeller som vill läsa ett gruppbegränsat fält när
        användaren HAR gruppen — den generiska källan hoppar över alla
        gruppbegränsade fält, men en hr-användare ska kunna indexera
        `notes` medan en säljare inte ska det.

        Odoo filtrerar redan värdet vid läsning (self[fname] är tom utan
        gruppen), så detta är ett andra skydd: vi kontrollerar behörigheten
        uttryckligen i stället för att lita på att fältet råkade vara tomt.
        """
        self.ensure_one()
        field = self._fields.get(fname)
        if not field or not field.groups:
            return True
        try:
            return self.user_has_groups(field.groups)
        except Exception:
            return False

    # Modeller som är ETIKETTER men inte har 'tag' i namnet.
    # Odoo kallar dem 'category' eller 'industry'; semantiskt är de taggar:
    # en etikett utan innehåll, kopplad till en post för att gruppera den.
    #
    # FYND 2026-09-24: `res.partner.category` är Odoo:s TAG för partners,
    # men fältet heter `category_id` och målmodellen `category` — regel C
    # missade den helt, och en VIP-kund blev ingen tagg.
    #
    # FYND 2026-09-30 (F4.4): listan innehöll domänmodeller
    # (`blog.tag.category`, `event.tag.category`, `prd.*`) — kärnan namngav
    # bryggor. De två första var dessutom REDUNDANTA (de matchar redan
    # `_okf_is_tag_name` via 'tag'-delen). Kvar här är bara de modeller
    # KÄRNAN äger (base/hr ur Odoo:s egen kärna). Bryggornas egna etikett-
    # modeller registreras via `_okf_register_label_model()` (samma D11-
    # mönster som `_okf_register_indexable`).
    #
    # MEDVETET UTESLUTNA (de ÄR inte taggar):
    #   crm.stage, event.stage, utm.stage, project.project.stage
    #       — etapper är en POSITION i en process, inte en etikett
    #   uom.category — måttenheter
    #   ir.module.category — teknisk klassificering
    OKF_LABEL_MODELS = {
        'res.partner.category',
        'res.partner.industry',
        'hr.employee.category',
    }

    #: Bryggregistrerade etikett-modeller (D11-mönstret). Sätts lazy.
    _okf_extra_label_models = None

    @api.model
    def _okf_register_label_model(self, model_name):
        """Registrera en etikett-modell (kallas av bryggor).

        Idempotent. Samma skäl som `_okf_register_indexable`: `OKF_LABEL_MODELS`
        är en klasskonstant på den ABSTRAKTA modellen — en ärvande brygga kan
        inte påverka den. Registrering är vägen.
        """
        if self._okf_extra_label_models is None:
            type(self)._okf_extra_label_models = []
        if model_name not in self._okf_extra_label_models:
            self._okf_extra_label_models.append(model_name)
            _logger.info('OKF: registrerade %s som etikett-modell', model_name)
        return True

    @api.model
    def _okf_label_models(self):
        """Kärnans etikett-modeller + bryggregistrerade."""
        models = set(self.OKF_LABEL_MODELS)
        models.update(self._okf_extra_label_models or [])
        return models

    @staticmethod
    def _okf_is_tag_name(name):
        """Är `name` ett tagg-namn — på ordgräns?

        `tag_ids` → True. `personal_stage_type_ids` → False.
        `project.tags` → True. `project.task.type` → False.

        Utan ordgräns matchar 'tag' inuti 'stage', och varje etappfält
        i Odoo blir en taggkälla.
        """
        for part in re.split(r'[._]', name or ''):
            if part in ('tag', 'tags'):
                return True
        return False

    def _okf_tags_source(self):
        """Modellens taggar (OKF:s `tags:`).

        GENERISK DEFAULT: fält vars namn innehåller 'tag', vars målmodell
        innehåller 'tag', eller vars målmodell står i OKF_LABEL_MODELS.
        Modellen kan överrida.

        En tagg är en ETIKETT — den har inget innehåll att indexera.
        Därför blir den aldrig en länk, och får ingen egen mixin.
        """
        self.ensure_one()
        names = []
        for fname, field in self._fields.items():
            if field.type not in ('many2one', 'many2many'):
                continue
            # Lagrade compute-fält är läsbara; se _okf_links_source.
            if (field.compute or field.related) and not field.store:
                continue
            # Integritet: gruppbegränsade fält indexeras aldrig.
            if field.groups:
                continue
            comodel = field.comodel_name or ''
            # Regel C: fältnamnet, målmodellen, eller etikett-listan.
            #
            # OBS: `'tag' in 'stage'` är True — bokstäverna t-a-g ligger
            # inuti s-t-a-g-e. En naiv delsträngskontroll gjorde därför
            # `personal_stage_type_ids` till en taggkälla, och etapperna
            # ['Inbox', 'Done'] hamnade i okf_tags (mätt 2026-09-24).
            #
            # Vi matchar därför på ORDGRÄNSER: 'tag' eller 'tags' som
            # eget ord i fältnamnet, eller i målmodellens sista led.
            if (not self._okf_is_tag_name(fname)
                    and not self._okf_is_tag_name(comodel)
                    and comodel not in self._okf_label_models()):
                continue
            value = self[fname]
            if not value:
                continue
            if field.type == 'many2one':
                value = value.exists()
            names.extend(n for n in value.mapped('name') if n)
        return names

    def _okf_links_source(self):
        """Modellens länkar (OKF:s [[länkar]]).

        GENERISK DEFAULT: samtliga relationsfält (many2one, many2many,
        one2many) DÄR MÅLETS MODELL BÄR `ai.okf.mixin`.

        Varför bara de med mixinen: en länk är koncept → koncept. En
        referens till en post som aldrig kan bli ett koncept är ingen
        länk — den är brus. (OKF tillåter trasiga länkar, men vi länkar
        bara dit kunskap faktiskt kan uppstå.)

        Formen är `'<modell>,<id>'` — samma som `source_ref`, så en
        konsument kan slå upp målet direkt.

        Regeln är SJÄLVREGISTRERANDE: när partner_ai byggs och lägger
        mixinen på res.partner, blir `crm.lead.partner_id` automatiskt en
        länk. Ingen ändring i crm_ai behövs.
        """
        self.ensure_one()
        refs = []
        for fname, field in self._fields.items():
            if field.type not in ('many2one', 'many2many', 'one2many'):
                continue
            # Ett OBERÄKNAT fält är alltid läsbart. Ett BERÄKNAT fält är
            # läsbart bara om det är lagrat — `project.task.project_id` är
            # compute+store i Odoo 18, och att hoppa över det tappade
            # länken till projektet (mätt 2026-09-23).
            if (field.compute or field.related) and not field.store:
                continue
            # Integritet: en länk till en post användaren inte får se
            # är fortfarande en avslöjad relation.
            if field.groups:
                continue
            comodel = field.comodel_name or ''
            if not self._okf_model_is_indexable(comodel):
                continue
            value = self[fname]
            if not value:
                continue
            for rid in value.ids:
                refs.append(self._okf_link_entry(comodel, rid))
        # Bryggan kan lägga länkar relationsfältet inte bär (t.ex. ett
        # mails object_model/object_res_id). Posterna kommer i samma form.
        refs.extend(self._okf_links_extra() or [])
        # Dedup men behåll ordningen. Nyckeln är `ref` — samma mål får
        # inte dyka upp två gånger bara för att det nås via två fält.
        # Vid dubblett vinner den STARKARE basen: explicit slår temporal.
        seen = {}
        for entry in refs:
            key = entry.get('ref') if isinstance(entry, dict) else entry
            if not key:
                continue
            prev = seen.get(key)
            if prev is None:
                seen[key] = entry
                continue
            if isinstance(prev, dict) and isinstance(entry, dict):
                if entry.get('basis') == 'explicit' and \
                        prev.get('basis') != 'explicit':
                    seen[key] = entry
        return list(seen.values())

    def _okf_link_entry(self, model_name, res_id):
        """En typad länkpost för `(model_name, res_id)`.

        Formen (okf-temporal-recall D9):

            {'ref': 'project.task,42', 'kind': 'project_task',
             'date': '2026-11-12T00:00:00', 'basis': 'explicit'}

        `kind` ur målmodellen, `date` ur MÅLETS eget källdatum — inte ur
        källans. En uppgifts deadline säger något om uppgiften; källans
        ankomsttid gör det inte (design D9).
        """
        entry = {
            'ref': '%s,%s' % (model_name, res_id),
            'kind': self._okf_link_kind(model_name),
            'date': None,
            'basis': 'explicit',
        }
        try:
            Target = self.env[model_name].sudo().browse(res_id)
            if Target.exists() and hasattr(Target, '_okf_source_date'):
                target_date, target_role = Target._okf_source_date()
                if target_date:
                    entry['date'] = target_date.isoformat()
                if target_role:
                    entry['role'] = target_role
        except Exception as e:  # noqa: BLE001 — en trasig länk är tillåten
            _logger.debug('OKF: no source date for %s,%s: %s',
                          model_name, res_id, e)
        return entry

    def _okf_link_kind(self, model_name):
        """Relationstypen för en länk — modellnamnet utan punkt.

        `project.task` → `project_task`. Bryggan kan överrida via
        `_okf_artifact_type()` om den har en egen typ.
        """
        try:
            Target = self.env[model_name]
            if hasattr(Target, '_okf_artifact_type'):
                return Target._okf_artifact_type()
        except Exception:  # noqa: BLE001 — best-effort: a bridge that cannot
            # answer falls back to the model name below; the link kind is
            # cosmetic and must never break the indexing.
            pass
        return model_name.replace('.', '_')

    def _okf_links_extra(self):
        """Länkar bryggan lägger utöver relationsfälten (överridbar).

        Returnerar en lista poster i samma form som `_okf_link_entry()`.
        Default: tom — mixinen lägger inget eget.
        """
        return []

    @api.model
    def _okf_model_is_indexable(self, model_name):
        """Bär modellen `ai.okf.mixin`?

        FYND 2026-11-10 (okf-temporal-recall 7.2): den här metoden läste
        `_inherit` — och `_inherit` är INTE sanningen om en abstrakt mixin.

        Mätt i drift: `res.partner` och `user_mail_ai.mail` deklarerar
        `_inherit = ['res.partner', 'ai.okf.mixin']` i källkoden, men
        registret visar `_inherit = ['res.partner']`. Odoo normaliserar
        bort den abstrakta modellen när den redan finns i MRO:n. Följden
        var att metoden svarade **False** för två modeller som bevisligen
        bär mixinen (de har `okf_dirty`, `okf_body` och
        `_okf_body_source`).

        Konsekvensen var tyst och allvarlig: `_okf_links_source()` länkar
        bara till modeller som "är indexerbara" — så **inga** länkar till
        `res.partner` eller `user_mail_ai.mail` skapades någonsin. En
        kalenderhändelses `partner_ids` blev aldrig länkar, och ett mails
        `partner_id` blev det inte heller.

        Rätt källa är MRO:n: bär klassens arvskedja mixin-klassen?
        `_inherit` behålls som första prövning (den är billig och rätt för
        modeller som inte ärver via `_name`), men MRO:n avgör.
        """
        if model_name not in self.env:
            return False
        Model = self.env[model_name]
        inherit = Model._inherit
        if isinstance(inherit, str):
            inherit = [inherit]
        if 'ai.okf.mixin' in inherit:
            return True
        # MRO:n är sanningen: Odoo tar bort abstrakta modeller ur
        # `_inherit` när de redan ingår i arvskedjan.
        from .ai_okf_mixin import AIOkfMixin
        return any(issubclass(cls, AIOkfMixin) for cls in type(Model).__mro__)

    @staticmethod
    def _okf_html_to_text(html):
        """HTML → text. Använder ai.memory.mixins parser om den finns."""
        if not html:
            return ''
        try:
            from .ai_memory_mixin import AIMemoryMixin
            return AIMemoryMixin._html_to_text(html)
        except Exception:  # noqa: BLE001 — fallback är ett giltigt utfall
            return html

    # ==================================================================
    # Källdatum (okf-temporal-recall D1)
    # ==================================================================

    def _okf_source_date(self):
        """Postens KÄLDDATUM och vad det betyder — `(datetime, role)`.

        VARFÖR EN EGEN METOD OCH INTE ETT FÄLTNAMN: kärnan får inte känna
        till `received_at`, `start` eller något annat domänfält. Bryggan
        pekar ut sin tid, precis som den pekar ut sin text via
        `_okf_body_source()`.

        GENERISK DEFAULT: inget datum. Vi gissar ALDRIG ur ett fältnamn —
        en gissning hade gett `create_date` (indexeringstid) för varje
        modell som glömde implementera metoden, och då vore hela axeln
        meningslös (det är exakt den buggen ändringen botar).

        Returnerar:
            (datetime|None, str|None) där rollen är en av `received`,
            `event_start`, `event_stop`, `modified`.
        """
        return None, None

    #: Registrerade tidsdefault per artefakttyp. En brygga lägger till sin:
    #:
    #:     _okf_register_temporal_default('mail', days=7, direction='backward')
    #:
    #: Bor i `ir.config_parameter` (inte ett klassattribut): Odoos testramverk
    #: fäller nya klassattribut på modeller, och en systemparameter delas
    #: korrekt mellan processer — samma skäl som `okf_priority_models`.
    TEMPORAL_DEFAULT_PARAM = 'ai_agent_core.okf_temporal_defaults'

    @api.model
    def _okf_register_temporal_default(self, artifact_type, days,
                                       direction='backward'):
        """Registrera en artefakttyps tidsdefault (kallas av bryggor).

        `days` är fönstrets halva bredd i dygn; `direction` säger åt vilket
        håll det sträcker sig från nu (`backward` för mail, `forward` för
        möten). Båda riktningarna är giltiga för båda typerna — en fråga om
        "senaste veckan" på kalender är lika rimlig som "i veckan".

        Idempotent: samma typ skriver över sin egen post.
        """
        if not artifact_type:
            return False
        try:
            days = int(days)
        except (TypeError, ValueError):
            _logger.warning(
                'OKF: temporal default for %s is not a number (%r) — '
                'ignored', artifact_type, days)
            return False
        if direction not in ('backward', 'forward'):
            direction = 'backward'
        current = self._okf_temporal_defaults()
        current[artifact_type] = {'days': max(0, days),
                                  'direction': direction}
        self.env['ir.config_parameter'].sudo().set_param(
            self.TEMPORAL_DEFAULT_PARAM, json.dumps(current))
        _logger.info('OKF: temporal default for %s = %s days %s',
                     artifact_type, days, direction)
        return True

    @api.model
    def _okf_temporal_defaults(self):
        """Läs de registrerade tidsdefaultarna (`{typ: {days, direction}}`)."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self.TEMPORAL_DEFAULT_PARAM, '{}')
        try:
            data = json.loads(raw or '{}')
        except (TypeError, ValueError):
            _logger.warning(
                'OKF: %s is not valid JSON (%r) — treating as empty',
                self.TEMPORAL_DEFAULT_PARAM, raw)
            return {}
        return data if isinstance(data, dict) else {}

    # ── Berikning med relaterade objekt (okf-temporal-recall D11) ──────
    #
    # En brygga registrerar sin modell; kärnan itererar listan. Kärnan
    # känner inte till `project.task`, `joplin.note` eller `mail` — den
    # känner bara till FORMEN (kind, datumfält, etikettfält, partfält).
    # Samma registreringsmönster som `_okf_register_indexable`, av samma
    # skäl: `@api.model`-uppslagningen sker på den abstrakta modellen.
    RELATED_PARAM = 'ai_agent_core.okf_related_models'

    @api.model
    def _okf_register_related(self, kind, model, date_field=None,
                              label_field='name', partner_field=None):
        """Registrera en modell för tidsnära berikning (kallas av bryggor).

        Args:
            kind: relationstypen som presenteras (`project_task`, `mail`, …)
            model: modellnamnet (`project.task`)
            date_field: fältet som bär modellens EGET datum. `None` =
                modellen deltar bara som gemensam part, aldrig som
                tidskandidat (t.ex. `res.partner`).
            label_field: fältet som ger en läsbar rad (`name`)
            partner_field: fältet som binder posten till en kund. Utan det
                kan modellen bara nås via en explicit länk — ensam
                tidsnärhet är för svagt för att vara en träff.

        Idempotent: samma modell skriver över sin egen post.
        """
        if not kind or not model:
            return False
        current = self._okf_related_models()
        current[model] = {'kind': kind, 'model': model,
                          'date_field': date_field,
                          'label_field': label_field,
                          'partner_field': partner_field}
        self.env['ir.config_parameter'].sudo().set_param(
            self.RELATED_PARAM, json.dumps(current))
        _logger.info('OKF: registered %s (%s) for temporal enrichment',
                     model, kind)
        return True

    @api.model
    def _okf_related_models(self):
        """Läs de registrerade berikningsmodellerna (`{model: config}`)."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self.RELATED_PARAM, '{}')
        try:
            data = json.loads(raw or '{}')
        except (TypeError, ValueError):
            _logger.warning(
                'OKF: %s is not valid JSON (%r) — treating as empty',
                self.RELATED_PARAM, raw)
            return {}
        return data if isinstance(data, dict) else {}

    # ── Vikt (tool-call-quality D5) ────────────────────────────────────
    #
    # `interest_score` mäter INTRESSE — hur mycket innehållet berör en
    # användare. Det är inte samma sak som VIKT. Session 28097 visade
    # följden: nyhetsbreven hade högst intressepoäng (5) och fakturan
    # lägst (1), så "viktigaste mail" gav fel svar.
    #
    # Kärnan definierar SIGNALERNA, inte fälten. Bryggan registrerar hur
    # dess modell fyller dem — kärnan förblir domän-ren (samma mönster som
    # `_okf_register_related`).
    IMPORTANCE_PARAM = 'ai_agent_core.okf_importance_signals'

    @api.model
    def _okf_register_importance(self, model, signals):
        """Registrera hur en modell fyller vikt-signalerna.

        Args:
            model: modellnamnet (`user_mail_ai.mail`)
            signals: `{'action_required': 'action_needed',
                       'due': 'follow_up_at',
                       'customer': 'partner_id'}` — signaltyp → fältnamn.

        Signaltyperna är generiska (`action_required`, `due`, `customer`);
        fältnamnen är bryggans. Kärnan namnger aldrig ett domänfält.
        """
        if not model or not signals:
            return False
        current = self._okf_importance_signals()
        current[model] = dict(signals)
        self.env['ir.config_parameter'].sudo().set_param(
            self.IMPORTANCE_PARAM, json.dumps(current))
        _logger.info('OKF: importance signals for %s = %s', model, signals)
        return True

    @api.model
    def _okf_importance_signals(self):
        """Läs de registrerade vikt-signalerna (`{model: {kind: field}}`)."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self.IMPORTANCE_PARAM, '{}')
        try:
            data = json.loads(raw or '{}')
        except (TypeError, ValueError):
            _logger.warning(
                'OKF: %s is not valid JSON (%r) — treating as empty',
                self.IMPORTANCE_PARAM, raw)
            return {}
        return data if isinstance(data, dict) else {}

    #: Vikt per signaltyp. `action_required` väger tyngst: ett objekt som
    #: kräver en handling är viktigare än ett som bara har en deadline.
    IMPORTANCE_WEIGHTS = {
        'action_required': 3.0,
        'due': 2.0,
        'customer': 1.0,
    }

    @api.model
    def _okf_importance_of(self, record):
        """Vikt för en post, med orsaker — `(score, [reason, ...])`.

        Vikten byggs ur de signaler bryggan registrerat för postens modell.
        En post utan registrering får vikt 0 och ingen orsak: vi gissar
        inte, och intressepoängen räknas ALDRIG in (D5).
        """
        signals = (self._okf_importance_signals() or {}).get(
            record._name) or {}
        if not signals:
            return 0.0, []
        score = 0.0
        reasons = []
        for kind, fname in signals.items():
            if fname not in record._fields:
                continue
            value = record[fname]
            if not value:
                continue
            weight = self.IMPORTANCE_WEIGHTS.get(kind, 1.0)
            score += weight
            if kind == 'action_required':
                reasons.append('needs action')
            elif kind == 'due':
                reasons.append('has a due date')
            elif kind == 'customer':
                reasons.append('has a customer')
            else:
                reasons.append(kind)
        return score, reasons

    def _okf_dirty_fields(self):
        """Fält vars ändring gör OKF-fälten inaktuella.

        Default: tom mängd — en modell som inte deklarerar några fält
        flaggas bara av create(). Överridd med modellens egna fältnamn.
        """
        return set()

    # ==================================================================
    # Flaggan — sätts och rensas utanför write()-vägen
    # ==================================================================

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        # Nya poster ska genereras — men bara om modellen har något att
        # indexera. Samma kontrakt som `write()`: en tom
        # `_okf_dirty_fields()` betyder att modellen inte indexeras, och då
        # ska `default=True` inte heller sätta flaggan. Utan den kontrollen
        # fylldes kön på igen med varje ny post för modeller som medvetet
        # avregistrerat sig (t.ex. `mail.message`).
        if not self._okf_dirty_fields():
            # `default=True` på fältet har redan satt flaggan i
            # `super().create()`. En modell utan dirty-fält indexeras inte,
            # så flaggan måste bort — annars fylls kön på igen med varje ny
            # post för modeller som medvetet avregistrerat sig.
            flagged = records.filtered('okf_dirty')
            if flagged:
                # `_write_okf_fields`, inte `_clear_okf_dirty`: den senare
                # stämplar `okf_indexed_at`, och posten har aldrig
                # indexerats. Bara flaggan ska bort.
                flagged._write_okf_fields({'okf_dirty': False})
            return records
        # `filtered` undviker en skrivning när flaggan redan är satt.
        stale = records.filtered(lambda r: not r.okf_dirty)
        if stale:
            stale._set_okf_dirty()
        return records

    def write(self, vals):
        """Sätt flaggan när ett innehållsfält ändras — utan AI-arbete.

        Flaggan sätts via `_set_okf_dirty()` (direkt SQL), inte via
        `write()`: att skriva den genom samma hook blir rekursion, och
        ORM:ens buffert kan skriva över den efter vårt UPDATE.
        """
        result = super().write(vals)
        dirty_fields = self._okf_dirty_fields()
        if dirty_fields and (dirty_fields & set(vals)):
            self._set_okf_dirty()
        return result

    def _lock_rows_in_order(self):
        """Ta radlås på `self.ids` i stigande id-ordning.

        VARFÖR (T/12475): `_set_okf_dirty()` och `_write_okf_fields()` gör rå
        SQL-`UPDATE` utanför ORM:en. Två Odoo-workers som sparade samma post
        samtidigt tog båda ett tuple-lås på samma rad och väntade sedan på
        varandra — en evig väntan, eftersom `lock_timeout` var 0. Posten gick
        inte att spara och skärmen "fastnade i uppdateringen" utan ett enda
        felmeddelande.

        `SELECT ... ORDER BY id FOR UPDATE` ger en deterministisk låsordning:
        två transaktioner som rör samma rader tar dem alltid i samma följd och
        kan därför inte låsa varandra i en cirkel. Det är samma grepp Odoo
        själv använder i `_flush_update`.

        PostgreSQL stödjer INTE `UPDATE ... ORDER BY` — därför ett separat
        `SELECT ... FOR UPDATE` före UPDATE:en. Låsen hålls till
        transaktionens slut, så de täcker den efterföljande UPDATE:en.

        `FOR UPDATE` på en rad som redan är låst väntar — men nu är väntan
        alltid enkelriktad (lägre id först), så den kan inte bli cirkulär.
        Skulle en rad ändå vara låst länge tar `lock_timeout` (10s på
        postgres16) över och ger ett tydligt fel i stället för en hangning.
        """
        if not self:
            return
        self.env.cr.execute(
            'SELECT id FROM %s WHERE id = ANY(%%s) ORDER BY id FOR UPDATE'
            % self._table,
            (list(self.ids),))

    def _set_okf_dirty(self):
        """Sätt okf_dirty direkt i SQL — kringgår write()-hooken.

        `flush_recordset()` först: annars kan ORM:ens ännu icke-skrivna
        buffert skrivas EFTER vårt `UPDATE` och skriva över flaggan med det
        gamla värdet. Det var precis vad som hände i testet — flaggan sattes
        och försvann i samma andetag.

        LÅSORDNING (T/12475): två Odoo-workers som sparade samma post
        samtidigt tog båda ett tuple-lås på samma rad och väntade sedan på
        varandra — en evig väntan, eftersom `lock_timeout` var 0. Posten gick
        inte att spara och skärmen "fastnade i uppdateringen" utan ett enda
        felmeddelande.

        Låsen tas av `_lock_rows_in_order()` innan UPDATE:en körs — se den
        metoden för varför.
        """
        if not self:
            return
        self.flush_recordset(['okf_dirty'])
        self._lock_rows_in_order()
        self.env.cr.execute(
            'UPDATE %s SET okf_dirty = TRUE WHERE id = ANY(%%s)' % self._table,
            (list(self.ids),))
        self.invalidate_recordset(['okf_dirty'])

    def _clear_okf_dirty(self, extra_vals=None):
        """Rensa flaggan direkt i SQL — spegelbild av `_set_okf_dirty()`.

        Indexeraren skriver `okf_body`/`okf_summary` och rensar flaggan i
        SAMMA anrop. Går den genom `write()` tänder hooken flaggan igen och
        nästa varv (5 min) gör om arbetet — självåtertändningen som gav 38
        versioner av `ai.memory,257` (fixad 2026-09-21).

        Args:
            extra_vals (dict, optional): fält att skriva i samma UPDATE,
                t.ex. `{'okf_body': ..., 'okf_summary': ...}`.
        """
        if not self:
            return
        vals = dict(extra_vals or {})
        vals['okf_dirty'] = False
        vals.setdefault('okf_indexed_at', fields.Datetime.now())
        self._write_okf_fields(vals)

    def _write_okf_fields(self, vals):
        """Skriv OKF-fält direkt i SQL, utan att röra flaggan.

        Delas av `_clear_okf_dirty()` (som lägger på `okf_dirty = False`)
        och av `_okf_index_record_one()` när anroparen äger rensningen
        (okf-owner-and-access-scoping D5: N ägare ska ge EN rensning, inte
        N — annars kan flaggan återtända mellan ägarna).

        Rå SQL är avsiktligt: vägen genom `write()` tänder dirty-hooken
        igen, vilket är självåtertändningen som gav 38 versioner av
        `ai.memory,257`.
        """
        if not self or not vals:
            return
        self.flush_recordset(list(vals))
        # jsonb-fält (okf_links) måste serialiseras — rå SQL går
        # förbi ORM:ens typkonvertering, och psycopg2 tolkar en Python-lista
        # som text[]. psycopg2.extras.Json är samma omslag Odoo själv
        # använder (odoo/models.py importerar det därifrån).
        params = []
        for name, value in vals.items():
            field = self._fields.get(name)
            if field and field.type == 'json' and value is not None:
                params.append(Json(value))
            else:
                params.append(value)
        assignments = ', '.join('%s = %%s' % f for f in vals)
        # Samma låsordning som `_set_okf_dirty()` — annars kan en
        # indexerings-cron och en användares sparning låsa samma rader i olika
        # följd och dödläges-krascha (T/12475).
        self._lock_rows_in_order()
        self.env.cr.execute(
            'UPDATE %s SET %s WHERE id = ANY(%%s)' % (self._table, assignments),
            params + [list(self.ids)],
        )
        self.invalidate_recordset(list(vals))

    # ==================================================================
    # Sammanfattningskedjan
    # ==================================================================

    @api.model
    def _okf_summary_max_chars(self):
        """Gränsen för okf_summary. Läst EN gång per cron-varv av anroparen.

        Default 2000 — samma tal `ai.memory.mixin` använde, så ärvningen är
        beteende-bevarande.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            SUMMARY_MAX_CHARS_PARAM, SUMMARY_MAX_CHARS_DEFAULT)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            _logger.warning(
                'OKF: the parameter %s is not a number (%r) — using %s',
                SUMMARY_MAX_CHARS_PARAM, raw, SUMMARY_MAX_CHARS_DEFAULT)
            return SUMMARY_MAX_CHARS_DEFAULT
        return value if value > 0 else SUMMARY_MAX_CHARS_DEFAULT

    @api.model
    def _okf_summarize_session(self):
        """Cronens delade session för sammanfattningar.

        Skapas en gång och återanvänds. Sessionen är spårbar i loggen (vem
        sammanfattade vad, med vilken token-förbrukning); en session per post
        hade gett 1000 skräpsessioner och gjort felsökning omöjlig — och
        `_write_final_summary()` hade returnerat None för var och en
        (`MIN_SUMMARY_LINES = 4`), så de blev skräp utan värde.
        """
        coworker = self.env.ref('ai_agent_core.coworker_default_assistent',
                                raise_if_not_found=False)
        if not coworker:
            _logger.warning(
                'OKF: coworker_default_assistent is missing — cannot '
                'summarise long texts')
            return None
        session = self.env['ai.coworker.session'].sudo().search([
            ('coworker_id', '=', coworker.id),
            ('name', '=', 'OKF-sammanfattning'),
        ], limit=1)
        if not session:
            session = self.env['ai.coworker.session'].sudo().create({
                'coworker_id': coworker.id,
                'name': 'OKF-sammanfattning',
            })
        return session

    def _okf_build_summary(self, text, max_chars, session=None,
                           owner_vals=None):
        """Fallbackkedjan för sammanfattning.

            1. Modellens egen sammanfattning   (gratis, deterministisk)
            2. Text inom gränsen               (gratis)
            3. Allmän assistent                (LLM)
            4. Trunkering + loggad varning     (sista utväg)

        `owner_vals` (calendar-events-okf-scoping D3): ägaren konceptet byggs
        för, vidare till `_okf_summary_source()`. En post som indexeras för
        flera ägare kan därmed sammanfattas olika per ägare — t.ex. genom att
        utelämna uppgifter som bara hör till en delad vy. Valfritt med
        default `None`, så en modell som inte tar argumentet är oförändrad.

        Returnerar `(summary, source)` där source är 'model' | 'text' |
        'coworker' | 'truncated'.
        """
        self.ensure_one()
        text = text or ''

        # 1. Modellens egen
        own = self._okf_call_summary_source(owner_vals)
        if own:
            return own[:max_chars], 'model'

        # 2. Ryms inom gränsen
        if len(text) <= max_chars:
            return text, 'text'

        # 3. Allmän assistent
        summary = self._okf_summarize_with_coworker(text, max_chars, session)
        if summary:
            return summary[:max_chars], 'coworker'

        # 4. Trunkering — sista utväg. Loggas: tyst trunkering är samma
        #    felklass som `except: pass`.
        _logger.warning(
            'OKF: could not summarise %s,%s (%d characters) — truncating at '
            '%d. The record gets an incomplete concept.',
            self._name, self.id, len(text), max_chars)
        return text[:max_chars], 'truncated'

    def _okf_summarize_with_coworker(self, text, max_chars, session=None):
        """Anropa Allmän assistent för att sammanfatta. None vid fel."""
        coworker = self.env.ref('ai_agent_core.coworker_default_assistent',
                                raise_if_not_found=False)
        if not coworker:
            return None
        if session is None:
            session = self._okf_summarize_session()
        prompt = (
            'Summarise the text below in at most %d characters.\n'
            'Keep facts, names, numbers and dates. Lose no meaning.\n'
            'Answer with ONLY the summary — no preamble, no '
            'explanation, no heading.\n\n'
            '---\n%s' % (max_chars, text)
        )
        try:
            # `context_injection=False`: sammanfattningen ska sammanfatta
            # ETT dokument — inte bygga hela injektionsprompten (L2+L3+L1).
            # Mätt 2026-12-16: `_okf_search` med hela systemprompten som
            # query tog 6,5 s, 20 gånger per LLM-anrop = 130 s av 138 s.
            # `commit_checkpoint=False`: `coworker.run()` committar vid
            # varje checkpoint. En COMMIT tar bort ALLA savepoints i
            # transaktionen — inklusive cron-postens egen. Nästa
            # `RELEASE SAVEPOINT` svarar "does not exist" och gör
            # transaktionen DÖD (`InFailedSqlTransaction`), vilket inte
            # går att fånga; hela varvet rullas tillbaka (mätt
            # 2026-12-17: `remaining` stod still på 157 i timmar).
            result = coworker.sudo().run(
                prompt, session=session, context_injection=False,
                commit_checkpoint=False)
        except Exception as e:  # noqa: BLE001 — felvägen är ett giltigt utfall
            _logger.warning(
                'OKF: summarisation via the General Assistant failed for '
                '%s,%s: %s', self._name, self.id, e)
            return None
        if not result or not str(result).strip():
            return None
        return str(result).strip()

    # ==================================================================
    # Indexerarens ingång — EN väg, delad av cron och debug-knappen
    # ==================================================================

    def _okf_is_ready(self):
        """Är posten mogen att indexeras nu? Default: alltid.

        TRE UTVALL, INTE TVÅ. `_okf_skip_reason()` svarar på "ska posten
        avföras?" — men en post kan också vara "ännu inte mogen" (ett mail
        som väntar på klassificering). Det läget kunde inte uttryckas:
        `None` betyder "indexera", så en omogen post indexerades direkt och
        kön tömdes innan den hade sitt innehåll.

        Bryggor som har ett mognadsläge överrider denna. En post som inte är
        redo BEHÅLLER sin `okf_dirty`-flagga och plockas upp nästa varv.
        """
        return True

    def _okf_skip_reason(self):
        """Varför posten inte ska indexeras — eller None.

        Skiljer "tomt för alltid" (ADD-only-minnen: rensa flaggan) från
        "tomt just nu" (webbinnehåll: behåll flaggan och försök igen).
        Default: tomt är "just nu" — behåll flaggan.
        """
        return None

    def _okf_artifact_type(self):
        """Konceptets artefakttyp — överridbar av varje modell.

        Default `'knowledge'`: en modell som inte deklarerar en egen typ
        får den generiska. En bryggmodul registrerar sin egen typ i
        `ai.artifact.type` (med `bridge_module` satt) och returnerar dess
        namn här, så taxonomin går att spåra tillbaka till bryggan.
        """
        return 'knowledge'

    def _okf_langs(self):
        """Språk att indexera per post (okf-website-mixin 1.4b).

        DEFAULT: `[None]` — EN språklös indexering. Det bevarar dagens
        nyckelformat EXAKT (`<modell>,<id>`) och rör inte legacy-minnena
        (`ai.personal.memory`, `ai.company.memory`), som är enspråkiga
        oavsett hur många språk databasen har installerat.

        En modell med ÖVERSÄTTBART innehåll (website.page, blog.post, …)
        överrider denna och returnerar de installerade språken — bara då
        blir en översättning ett syskon-koncept (D4).
        """
        return [None]

    def _okf_installed_langs(self):
        """De installerade språken — hjälpare för översättbara modeller.

        Returnerar `[None]` när bara ett språk är installerat, så en
        enspråkig installation får exakt dagens nyckelformat även för
        webbinnehåll.
        """
        try:
            installed = self.env['res.lang'].get_installed()
        except Exception:  # noqa: BLE001
            return [None]
        codes = [c for c, _name in installed if c]
        if len(codes) <= 1:
            return [None]
        return codes

    def _okf_owner_id(self, owner_vals):
        """Ägar-id ur ett `_okf_owner_vals()`-dict, för nyckeln.

        Returnerar `user.<uid>`-ledet bara när ägaren är en ANVÄNDARE
        (okf-owner-and-access-scoping D6): en post kan bli N personliga
        koncept (ett per användare), och då måste nyckeln bära användaren
        så att två användares koncept för samma post aldrig delar nyckel.

        Företags- och coworker-ägare är redan entydiga per (scope, nyckel)
        och får inget ägarled — deras nyckelformat är oförändrat.
        """
        if not owner_vals:
            return None
        uid = owner_vals.get('owner_user_id')
        if uid:
            return 'user.%s' % (uid.id if hasattr(uid, 'id') else uid)
        return None

    def _okf_concept_key(self, lang=None, owner_id=None):
        """Konceptets stabila nyckel — överridbar, språk- och ägarmedveten.

        Default `'<modell>,<id>'`. Nyckeln MÅSTE vara stabil över
        innehållsändringar: härled den aldrig ur text, längd eller radantal.
        En ändrad nyckel startar en ny kedja i stället för en ny version.

        Med ett språk: `'<modell>,<id>,<lang>'`. En svensk översättning blir
        då ett SYSKON (eget koncept), inte en ny version — annars skulle
        `superseded` arkivera engelskt innehåll som fortfarande är giltigt.

        Med en ägare (okf-owner-and-access-scoping D6):
        `'<modell>,<id>,user.<uid>'`, och med båda
        `'<modell>,<id>,user.<uid>,<lang>'`. Leden skiljs åt av prefixet
        `user.` — `<lang>` (t.ex. `sv_SE`) har det aldrig.
        """
        self.ensure_one()
        key = '%s,%s' % (self._name, self.id)
        if owner_id:
            key = '%s,%s' % (key, owner_id)
        if lang:
            key = '%s,%s' % (key, lang)
        return key

    def _okf_owner_vals(self):
        """Exakt EN ägare. `_okf_upsert` kastar ValidationError på noll/flera."""
        self.ensure_one()
        return {'owner_company_id': self.env.company.id}

    def _okf_owner_vals_list(self):
        """Ägare att indexera posten för. Default: EN (dagens beteende).

        En post som tillhör flera ägare (t.ex. en kalenderhändelse med flera
        deltagare) överrider denna och returnerar en post per ägare — och får
        därmed ett koncept per ägare. Default-listan har exakt ett element, så
        en modell utan egen implementation indexeras EXAKT som före ändringen
        (okf-owner-and-access-scoping D5).

        Flaggan `okf_dirty` är per POST, inte per ägare: den rensas EN gång
        efter att samtliga ägare skrivits (av `_okf_index_record`). Att rensa
        den mellan ägarna skulle återtända via write-hooken — samma bugg som
        en gång gav 38 versioner av `ai.memory,257`.

        Kvarvarande begränsning (dokumenterad, accepterad): en post som
        indexeras för N ägare kan inte uttrycka "ägare 3 är fortfarande
        dirty". Ett fel mitt i loopen lämnar posten dirty och hela loopen körs
        om — idempotent, men slösar.
        """
        return [self._okf_owner_vals()]

    #: Tak for hur manga texter ett batch-anrop far innehalla
    #: (batched-okf-embedding D1). Bifrost tog 256 i ett anrop i matningen
    #: 2026-10-08, men gransen ar INTE dokumenterad — och en post med manga
    #: agare ska inte riskera ett anrop som faller. 64 ar val bevisat och
    #: ger 4 anrop for 256 texter.
    OKF_EMBED_BATCH_MAX = 64

    def _okf_embed_texts(self, texts):
        """Embedda flera texter i ett (eller nagra) batch-anrop.

        Returnerar en lista i SAMMA ordning som `texts`, dar en post ar
        vektorn eller None. None betyder "kunde inte" — anroparen skickar
        da None vidare till `_okf_upsert`, som producerar vektorn sjalv
        (fallbacken, D3).

        VARFOR HÄR OCH INTE I `_okf_upsert` (D1): `_okf_upsert` anropas en
        gang per (agare, sprak) och embeddar inne i sig. Det finns ingen
        plats i den kedjan dar flera texter ar kanda samtidigt — utom hos
        anroparen. `_okf_index_record` ar den platsen.
        """
        if not texts:
            return []
        provider = self.env['ai.provider']._embedding_provider()
        if not provider:
            # Ingen provider: lat `_okf_upsert` markera pending som forut.
            return [None] * len(texts)
        out = []
        limit = self.OKF_EMBED_BATCH_MAX
        for start in range(0, len(texts), limit):
            chunk = texts[start:start + limit]
            try:
                got = provider._get_embedding_batch(
                    inputs=chunk, input_type='search_document')
            except Exception as e:  # noqa: BLE001
                _logger.warning(
                    'OKF: batch-embedding misslyckades (%d texter) — '
                    'faller tillbaka pa per-koncept: %s', len(chunk), e)
                got = [None] * len(chunk)
            if not got or len(got) != len(chunk):
                # `_get_embedding_batch` avvisar HELA batchen vid fel antal
                # (hellre tomt an felkopplat). Da embeddas varje koncept
                # sjalv — exakt dagens beteende.
                _logger.warning(
                    'OKF: batch gav %s vektorer for %s texter — '
                    'faller tillbaka pa per-koncept',
                    len(got) if got else 0, len(chunk))
                got = [None] * len(chunk)
            out.extend(got)
        return out

    def _okf_index_record(self, max_chars=None, session=None):
        """Generera OKF-fälten och skriv konceptet. EN väg.

        Anropas av cronen OCH av debug-knappen — ingen separat
        implementation finns. Returnerar en recordset med de koncept som
        skapades eller uppdaterades (en per ägare × språk), eller en tom
        recordset om posten hoppades över.

        Listan, inte det första konceptet (cron-task-result-ai D1): en post
        med N ägare ger N koncept, och cronen ska rapportera dem ALLA som
        objekt-rader. Anropare som bara vill veta OM något skapades prövar
        listans sanning; en som vill ha ett koncept tar `[0]`.

        Returnerar en recordset av `ai.okf.concept` (tom när posten hoppades
        över). En recordset beter sig som en lista för anroparen — `if`,
        `len()` och `[0]` fungerar — men bär också modell och id för den som
        ska bygga en objekt-rad.

        Med fler än ett språk indexeras posten EN gång per språk, som
        syskon-koncept (okf-website-mixin D4/4.3b). Innehållet läses via
        `with_context(lang=...)`, aldrig ur rå jsonb — då hanteras alla tre
        översättningslägen (jsonb per fält, html_translate, xml_translate)
        likadant.

        Med fler än en ägare (`_okf_owner_vals_list()`) indexeras posten en
        gång per ägare (okf-owner-and-access-scoping D5). Ägaren är YTTERST
        och språket innerst: samma språkuppsättning gäller varje ägare.
        """
        self.ensure_one()
        if max_chars is None:
            max_chars = self._okf_summary_max_chars()

        concepts = []
        owners = self._okf_owner_vals_list()
        # Ägaren hamnar i NYCKELN bara när posten indexeras för FLER ÄN EN
        # ägare (okf-owner-and-access-scoping D6, rättat under
        # implementationen 2026-10-06).
        #
        # VARFÖR: en post med EN ägare har redan en entydig nyckel —
        # `ai.personal.memory,42` tillhör exakt en användare. Att suffixa
        # ägaren där vore redundant och skulle byta nyckelformat för VARJE
        # befintligt personligt koncept (churn utan vinst). Ägarläget behövs
        # bara när SAMMA post ger N koncept, t.ex. en kalenderhändelse med
        # flera deltagare: då är `<modell>,<id>` inte längre entydigt.
        #
        # Detta bevarar designens löfte: en modell utan egen implementation
        # indexeras EXAKT som före ändringen.
        multi_owner = len(owners) > 1

        # ── Batched-okf-embedding D1: bygg texterna FORE, embedda i ETT ──
        # anrop, skriv sedan koncepten. Utan detta betalade en post med N
        # agare N embedding-anrop (matt 9,1x dyrare an ett batch-anrop).
        #
        # Textformen ar EXAKT `_produce_embedding`s: ' '.join([title,
        # summary]) — samma text som den enskilda vagen skulle embeddat, sa
        # vektorerna blir identiska (verifierat i task 1.1).
        plans = []
        for owner_vals in owners:
            key_owner = self._okf_owner_id(owner_vals) if multi_owner \
                else None
            for lang in self._okf_langs():
                rec = self.with_context(lang=lang) if lang else self
                body = rec._okf_body_source() or ''
                summary = None
                if body.strip() and not rec._okf_skip_reason():
                    summary, _src = rec._okf_build_summary(
                        body, max_chars, session, owner_vals=owner_vals)
                plans.append({
                    'owner_vals': owner_vals,
                    'key_owner': key_owner,
                    'lang': lang,
                    'summary': summary,
                })

        texts = []
        for p in plans:
            if p['summary'] is None:
                texts.append('')
                continue
            title = (self.display_name or '')[:120]
            texts.append(' '.join(filter(None, [title, p['summary']])).strip())

        # Embedda bara de texter som finns; tomma far None utan anrop.
        to_embed = [t for t in texts if t]
        vectors = self._okf_embed_texts(to_embed)
        it = iter(vectors)
        for p, t in zip(plans, texts):
            p['embedding'] = next(it) if t else None

        for p in plans:
            rec = self.with_context(lang=p['lang']) if p['lang'] else self
            concept = rec._okf_index_record_one(
                lang=p['lang'], max_chars=max_chars, session=session,
                owner_vals=p['owner_vals'], clear_dirty=False,
                key_owner_id=p['key_owner'], embedding=p['embedding'],
                summary=p['summary'])
            if concept:
                # Läs ut id:t NU: ett koncept kan bli ogiltigt efter
                # `invalidate_all()` (design Risks). Listan bär id, inte
                # en recordset som kan peka på en död cache.
                concepts.append(concept.id)

        # Flaggan rensas EN gång, efter samtliga ägare och språk. Anroparen
        # äger rensningen just för att N ägare inte ska ge N rensningar (som
        # var och en kunde återtända flaggan).
        #
        # MEN INTE när posten är "oklassificerad": `_okf_skip_reason()` säger
        # uttryckligen "oklassificerat → BEHÅLL flaggan, försök igen efter
        # klassificering" (returnerar None, inte en orsak). Den här raden
        # rensade ändå ovillkorligt, så ett oklassificerat mail tappades
        # permanent ur kön — det blev aldrig indexerat, och ingenstans syntes
        # att det hänt. Mätt på luke18 2026-11-05: tre ingesterade mail
        # (status='new') försvann ur kön utan att ge koncept.
        #
        # Rensningen sker därför bara när posten antingen gav ett koncept,
        # avfördes med en ORSAK (`skip`), eller har tom kropp. Ett tomt mail
        # ska inte blockera kön för evigt ("tombstone"), och en avförd post
        # ska inte heller försöka igen — men en post som väntar på
        # klassificering ska ligga kvar.
        #
        # OBS: `_clear_okf_dirty` bor på MIXINEN (källposten) — inte på
        # `ai.okf.concept`. Att anropa den på det returnerade konceptet
        # kastar AttributeError (fångat av testet 2026-10-06).
        if concepts or self._okf_skip_reason() or not (
                self._okf_body_source() or '').strip() \
                or not self._okf_is_ready():
            # `_okf_is_ready()` False → rensningen sker INTE; posten väntar.
            if self._okf_is_ready():
                self._clear_okf_dirty()
        return self.env['ai.okf.concept'].browse(concepts)

    def _okf_index_record_one(self, lang=None, max_chars=None, session=None,
                              owner_vals=None, clear_dirty=True,
                              key_owner_id=None, embedding=None,
                              summary=None):
        """Indexera posten för ETT språk och EN ägare.

        `owner_vals` (okf-owner-and-access-scoping D5): ägaren att skriva
        konceptet för. `None` → `_okf_owner_vals()` (dagens beteende för
        direktanrop, t.ex. från tester).

        `clear_dirty` (D5): om False rensas INTE flaggan här — anroparen
        (`_okf_index_record`) gör det en gång efter alla ägare. Default True
        bevarar beteendet för den som anropar metoden direkt.

        `key_owner_id` (D6): ägarläget att lägga i `concept_key`, eller None.
        Sätts av `_okf_index_record` BARA när posten har fler än en ägare —
        en enägd post behåller sitt nyckelformat.

        `embedding` (batched-okf-embedding D1): en färdig vektor från en
        batch, eller None. `None` betyder "producera själv" — dagens
        beteende — så en direktanropare är oförändrad. Batchen embeddar
        alla (ägare × språk)-texter i ETT anrop och skickar hit resultatet.

        `summary` (samma ändring): en redan byggd sammanfattning för just
        denna (ägare, språk). Batchen måste bygga texterna INNAN den
        embeddar, så anroparen skickar tillbaka dem i stället för att
        bygga dem två gånger.
        """
        self.ensure_one()
        if max_chars is None:
            max_chars = self._okf_summary_max_chars()
        if owner_vals is None:
            owner_vals = self._okf_owner_vals()

        body = self._okf_body_source() or ''
        skip = self._okf_skip_reason()

        if not skip and not self._okf_is_ready():
            # Mognar senare (t.ex. mail före klassificering) — behåll
            # flaggan, rör inget. Utan detta indexerades posten med tom
            # kategori, och kön tömdes innan innehållet fanns.
            _logger.debug(
                'OKF: %s,%s is not mature yet — keeping the flag',
                self._name, self.id)
            return None

        if skip:
            # "Tomt för alltid" — rensa så posten inte blockerar kön.
            if clear_dirty:
                self._clear_okf_dirty(
                    {'okf_body': body, 'okf_summary': ''})
            _logger.info('OKF: removes %s,%s (%s)', self._name, self.id, skip)
            return None

        if not body.strip():
            # "Tomt just nu" — behåll flaggan, försök nästa körning.
            # Annars tappar vi poster permanent (D5-fällan: "vägen är byggd"
            # utan att ha sett den köra).
            _logger.debug('OKF: %s,%s has no text yet — keeping the flag',
                          self._name, self.id)
            return None

        if summary is None:
            summary, source = self._okf_build_summary(
                body, max_chars, session, owner_vals=owner_vals)
        else:
            source = 'batch'
        links = self._okf_links_source() or []

        # Fälten skrivs och flaggan rensas i SAMMA SQL-anrop (D3).
        # Taggar sätts separat: de är en many2many och kan inte gå via
        # rå SQL på samma sätt.
        #
        # `clear_dirty=False` (D5): anroparen `_okf_index_record` rensar
        # flaggan EN gång efter samtliga ägare. Här skrivs bara fälten.
        if clear_dirty:
            self._clear_okf_dirty({
                'okf_body': body,
                'okf_summary': summary,
                'okf_links': links,
            })
        else:
            self._write_okf_fields({
                'okf_body': body,
                'okf_summary': summary,
                'okf_links': links,
            })

        # Taggar: hitta/skapa ai.okf.tag. Fältet deklareras av modellen
        # (en many2many kan inte ligga på en abstrakt mixin — den ger
        # samma tabell för alla ärvande modeller), och konceptet får dem
        # via _okf_upsert.
        tag_ids = []
        if 'okf_tags' in self._fields:
            tag_names = self._okf_tags_source() or []
            if tag_names:
                Tag = self.env['ai.okf.tag'].sudo()
                for name in tag_names:
                    tag = Tag.search([('name', '=', name)], limit=1)
                    if not tag:
                        tag = Tag.create({'name': name})
                    tag_ids.append(tag.id)
                self.sudo().write({'okf_tags': [(6, 0, tag_ids)]})

        source_ref = '%s,%s' % (self._name, self.id)
        # Källdatumet frågas FÖRST här — efter `_okf_skip_reason()`: en post
        # som avförts ska inte kosta ett datumuppslag. Bryggan äger
        # tolkningen; kärnan gissar aldrig (okf-temporal-recall D1).
        source_date, temporal_role = self._okf_source_date()
        vals = {
            'artifact_type': self._okf_artifact_type(),
            'concept_key': self._okf_concept_key(
                lang=lang, owner_id=key_owner_id),
            'summary': summary,
            'title': (self.display_name or source_ref)[:120],
            'source_ref': source_ref,
            'source_date': source_date,
            'temporal_role': temporal_role,
            # Länkarna följer med till KONCEPTET (okf-temporal-recall D9).
            # Att bara skriva dem på källposten gjorde bakåtuppslaget
            # omöjligt — konceptet hade inget att fråga på.
            'okf_links': links,
            'sources': [{'resource': source_ref, 'lang': self.env.lang}],
            'attribution': [{'line': 1, 'source_ref': source_ref}],
            'generated_by': 'cron',
            # D5: källan styr versionen, inte derivatet.
            'source_text': body,
            'okf_tags': tag_ids,
        }
        vals.update(owner_vals)
        # Batched-okf-embedding D2: en fardig vektor fran batchen. `None`
        # lamnar faltet osatt -> `_okf_upsert` producerar sjalv (fallbacken).
        if embedding is not None:
            vals['embedding'] = embedding

        concept = self.env['ai.okf.concept']._okf_upsert(**vals)
        _logger.info(
            'OKF: indexed %s (summary source: %s, %d -> %d characters)',
            source_ref, source, len(body), len(summary))
        return concept

    def action_okf_index_now(self):
        """Debug-knapp: kör indexeringen för denna post.

        Anropar SAMMA `_okf_index_record()` som cronen. Ingen tredje
        indexeringsväg finns (dashboardens `_run_okf_index()` är den andra,
        och den tas bort i F2.5).
        """
        self.ensure_one()
        # `_okf_index_record` returnerar ALLA koncept (en per ägare × språk);
        # knappen svarar bara på om något skapades.
        concepts = self._okf_index_record()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'type': 'success' if concepts else 'warning',
                'title': 'OKF',
                'message': (
                    'Concept saved.'
                    if concepts else
                    'No concept was created — the text is empty or the '
                    'record was removed. See the log.'),
                'sticky': False,
            },
        }

    # ==================================================================
    # Indexeringslistan — utökningsbar av bryggor
    # ==================================================================

    #: Modeller som ska dirty-indexeras, utöver kärnans egna.
    #: En bryggmodul lägger till sina i sin `_register_hook()`:
    #:
    #:     class WebsitePage(models.Model):
    #:         _inherit = ['website.page', 'ai.okf.mixin']
    #:
    #:         def _register_hook(self):
    #:             res = super()._register_hook()
    #:             self.env['ai.okf.mixin']._okf_register_indexable('website.page')
    #:             return res
    #:
    #: VARFÖR REGISTRERING OCH INTE ÖVERRIDNING: `_okf_indexable_models()`
    #: är `@api.model` på en ABSTRAKT modell. En brygga som ärver mixinen på
    #: `website.page` kan inte påverka vad `ai.okf.mixin._okf_indexable_models()`
    #: returnerar — `@api.model`-uppslagningen sker på den abstrakta modellen,
    #: inte på den ärvande. Mätt i test på luke18 2026-09-22: en överridning
    #: på `website.page` hade ingen verkan på cronen.
    # INGEN klassattribut-deklaration: Odoos testramverk fäller varje nytt
    # klassattribut på en modell ("Found unexpected attributes on
    # ai.okf.mixin"). Registreringen bor därför i en modulglobal — den är
    # processvid, vilket är rätt: registreringen görs en gång per register.
    # Se `_OKF_EXTRA_INDEXABLE` nedanför klassdefinitionen.

    @api.model
    def _okf_register_indexable(self, model_name):
        """Registrera en modell för dirty-indexering (kallas av bryggor).

        Idempotent. Modellen behöver inte finnas än — listan filtreras mot
        `self.env` när cronen kör.

        MUTATION PÅ KLASSEN, INTE PÅ INSTANSEN: `type(self)._x = []` skapar
        ett NYTT klassattribut, och Odoos testramverk fäller det
        ("Found unexpected attributes on ai.okf.mixin:
        _okf_extra_indexable_models"). Attributet finns redan i klassens
        `__dict__` (deklarerat `= None`), så vi muterar listan in-place i
        stället för att sätta ett nytt attribut. Samma fälla som
        `_okf_summary_takes_owner` redan dokumenterar.
        """
        extra = _OKF_EXTRA_INDEXABLE
        if model_name not in extra:
            extra.append(model_name)
            _logger.info('OKF: registered %s for dirty indexing',
                         model_name)
        return True

    @api.model
    def _okf_indexable_models(self):
        """Modeller som bär mixinen och ska dirty-indexeras.

        Basen returnerar de modeller KÄRNAN äger (legacy-minnena) plus de
        bryggor har registrerat via `_okf_register_indexable()`. Kärnan
        namnger aldrig en domänmodell.

        Modeller som inte finns i miljön hoppas över utan fel.
        """
        models = ['ai.personal.memory', 'ai.company.memory']
        for name in list(_OKF_EXTRA_INDEXABLE):
            if name not in models:
                models.append(name)
        return models

    #: Hur länge cronen får arbeta innan den ger tillbaka. Sätts under
    #: Odoos egen gräns (limit_time_real=1200 s) med god marginal, så att
    #: körningen hinner avslutas innan nästa startar.
    #:
    #: VARFÖR EN TIDSBUDGET OCH INTE BARA batch_size: cronen kör var 5:e
    #: minut. Om en körning tar längre tid än så startar nästa medan den
    #: förra arbetar — och då håller två transaktioner ir_cron-låset
    #: samtidigt. Mätt på social 2026-09-23: fyra sessioner "idle in
    #: transaction" i upp till 8 minuter, ir_cron låst 60/60 stickprov.
    OKF_CRON_TIME_BUDGET = 240  # sekunder (4 min < 5 min intervall)

    #: Adaptivt tak (D3, 2026-10-21). `batch_size` är ett GOLV, inte ett tak:
    #: när kön är djupare än vad som hinner tömmas på `OKF_CRON_VARV` varv
    #: höjs taket — men aldrig över `OKF_CRON_TAK_MAX`, och aldrig så att
    #: tidsbudgeten överskrids (deadline-kontrollen i loopen gäller alltid).
    #:
    #: VARFÖR: mätt i drift 2026-10-21 stod `mail_message` för 83 959 av
    #: 108 378 köade poster (77,5 %). Med `batch_size=25` fördelat på 10
    #: köande modeller fick mail ~1 % av kapaciteten — 146 dygn att tömma.
    #: Ett fast tak kan inte både vara snällt mot cronen och hinna ifatt en
    #: kö som växer snabbare än den töms.
    OKF_CRON_TAK_MAX = 500

    #: Antal cron-varv kön antas behöva för att tömmas. 5 minuters intervall
    #: × 288 varv = ett dygn. Används bara för att räkna fram det adaptiva
    #: taket — aldrig som ett löfte om att kön är tom då.
    #:
    #: MÄTT 2026-12-15 (ledningssystem): med 288 varv krävde taket
    #: `queue_depth / 288 > 25` → `queue_depth > 7 200` för att engagera
    #: sig. Kön låg på 2 500 → `behov = 9` → `cap = 25` (golvet) varje
    #: varv, i veckor. Adaptionen var alltså död i hela det intervall där
    #: den behövdes. 48 varv = 4 timmar: engagerar sig vid kö > 1 200.
    OKF_CRON_VARV = 48

    #: Systemparameter för batch-golvet. Läses en gång per varv (D7) —
    #: 1000 poster ska inte ge 1000 get_param-anrop. Default 25.
    OKF_CRON_BATCH_PARAM = 'ai_agent_core.okf_cron_batch'
    OKF_CRON_BATCH_DEFAULT = 25

    #: Modeller som driver ett interaktivt sökfält och därför garanteras en
    #: minimiandel av varje körning, oavsett hur kön ser ut i övrigt (D4).
    #: Sätts av bryggan via `_okf_register_priority_indexable()`, så kärnan
    #: förblir domän-agnostisk — den känner inte till `user_mail_ai.mail`.
    #:
    #: Listan bor i `ir.config_parameter`, inte i ett klassattribut: Odoos
    #: testramverk fäller nya klassattribut på modeller ("Found unexpected
    #: attributes on ai.okf.mixin"), och en systemparameter delas korrekt
    #: mellan processer — samma skäl som `okf_cron_rotation` ovan.
    OKF_PRIORITY_PARAM = 'ai_agent_core.okf_priority_models'

    @api.model
    def _okf_stall_warn_hours(self):
        """Timmar innan en kvarvarande dirty-post räknas som stillestånd.

        `ir_cron.failure_count` är oanvändbar som larmsignal: indexeringen
        fångar felet PER POST (se `except Exception` i
        `_okf_cron_index_dirty`), så cronen "lyckas" varje varv medan
        ingenting blir indexerat. Mätt i drift 2026-10-25: 3 dygn 3 timmar
        utan en enda personal-post, `failure_count 0`.

        Den ärliga signalen är åldern på den äldsta post som fortfarande
        är dirty. Default 24 timmar — ett dygn utan framsteg är stillestånd.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'odoomind.personal_memory.stall_warn_hours', '24')
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 24

    def _okf_check_stall(self, model_name):
        """Varna när äldsta dirty-posten i en modell passerat tröskeln.

        Dedupliceras per modell och dygn: cronen kör var 5:e minut, och en
        varning som upprepas 288 gånger per dygn är brus, inte larm.
        """
        hours = self._okf_stall_warn_hours()
        if hours <= 0:
            return
        Model = self.env[model_name].sudo().with_context(active_test=False)
        oldest = Model.search(
            [('okf_dirty', '=', True)], order='write_date asc', limit=1)
        if not oldest or not oldest.write_date:
            return
        age = fields.Datetime.now() - oldest.write_date
        age_hours = age.total_seconds() / 3600.0
        if age_hours < hours:
            return
        # En varning per modell och dygn — inte per cron-varv.
        key = 'ai_agent_core.okf_stall_warned.%s' % model_name
        today = fields.Date.today().isoformat()
        params = self.env['ir.config_parameter'].sudo()
        if params.get_param(key, '') == today:
            return
        params.set_param(key, today)
        remaining = Model.with_context(active_test=False).search_count(
            [('okf_dirty', '=', True)])
        _logger.warning(
            'OKF standstill: %s has %d records left to index, the oldest '
            'is %.1f hours old (threshold %d h). No record has been indexed '
            'in that time — check whether the indexing raises per record '
            '(failure_count is 0 even then).',
            model_name, remaining, age_hours, hours)

    @api.model
    def _okf_register_priority_indexable(self, model_name):
        """Märk en modell som sökdrivande (garanterad andel varje varv).

        Idempotent. Parametern lagrar en kommaseparerad lista, så
        registreringen överlever omstart och delas mellan workers.
        """
        current = self._okf_priority_indexable()
        if model_name not in current:
            current.append(model_name)
            self.env['ir.config_parameter'].sudo().set_param(
                self.OKF_PRIORITY_PARAM, ','.join(current))
            _logger.info('OKF: %s gets a guaranteed share (search-driven)',
                         model_name)
        return True

    @api.model
    def _okf_priority_indexable(self):
        """Modeller med garanterad minimiandel."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self.OKF_PRIORITY_PARAM, '')
        return [m.strip() for m in raw.split(',') if m.strip()]

    @api.model
    def _okf_queue_stats(self):
        """Ködjupet per indexerad modell — för dashboard och felsökning (d5).

        Returnerar en lista av dictar, en per modell som finns i miljön:

            {'model': 'user_mail_ai.mail', 'dirty': 992,
             'total': 1051, 'oldest_age_s': 43200, 'priority': True}

        `oldest_age_s` är åldern på den äldsta flaggade posten i sekunder
        (`write_date`), eller `None` när kön är tom. Det är talet som
        avslöjar en kö som inte töms: ett konstant högt värde betyder att
        indexeraren aldrig hinner fram, oavsett hur litet `dirty` ser ut.

        EN `search_count` + EN `search` per modell — inte per post. Anropas
        från dashboarden, som öppnas sällan; cronen räknar sitt eget ködjup
        i `_okf_cron_index_dirty` och använder inte denna metod.

        D5 (2026-10-25): `oldest_age_s` är också grunden för
        stilleståndsvarningen. En nyckel `ai_agent_core.okf_stall_warned.<model>`
        lagrar vilket dygn en varning har skickats för modellen, så en
        varning kommer högst en gång per dygn per modell — inte varje
        cron-varv (288 gånger i dygnet är brus, inte ett larm).
        """
        now = fields.Datetime.now()
        priority = set(self._okf_priority_indexable())
        out = []
        for model_name in self._okf_indexable_models():
            if model_name not in self.env:
                continue
            model = self.env[model_name].sudo().with_context(
                active_test=False)
            dirty = model.search_count([('okf_dirty', '=', True)])
            oldest_age = None
            if dirty:
                oldest = model.search(
                    [('okf_dirty', '=', True)],
                    limit=1, order='write_date asc')
                if oldest and oldest.write_date:
                    delta = now - oldest.write_date
                    oldest_age = int(delta.total_seconds())
            out.append({
                'model': model_name,
                'dirty': dirty,
                'total': model.search_count([]),
                'oldest_age_s': oldest_age,
                'priority': model_name in priority,
            })
        return out

    @api.model
    def _okf_cron_batch_floor(self):
        """Batch-golvet ur `ir.config_parameter` (D4).

        En systemparameter och inte ett klassattribut: Odoos testramverk
        fäller nya klassattribut på modeller ("Found unexpected attributes
        on ai.okf.mixin"), och en parameter delas korrekt mellan processer.

        Ett ogiltigt värde (< 1 eller inte ett tal) loggas och faller
        tillbaka på default — en trasig parameter ska inte stoppa cronen.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self.OKF_CRON_BATCH_PARAM, self.OKF_CRON_BATCH_DEFAULT)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            _logger.warning(
                'OKF cron: %s=%r is not a number — using %s',
                self.OKF_CRON_BATCH_PARAM, raw, self.OKF_CRON_BATCH_DEFAULT)
            return self.OKF_CRON_BATCH_DEFAULT
        if value < 1:
            _logger.warning(
                'OKF cron: %s=%r is less than 1 — using %s',
                self.OKF_CRON_BATCH_PARAM, raw, self.OKF_CRON_BATCH_DEFAULT)
            return self.OKF_CRON_BATCH_DEFAULT
        return value

    @api.model
    def _okf_adaptive_cap(self, batch_size, queue_depth):
        """Räkna fram körningens tak ur ködjupet (D3).

        `batch_size` är ett GOLV: taket blir aldrig lägre. Det höjs bara
        när kön är djupare än vad som hinner tömmas på `OKF_CRON_VARV`
        varv, och stannar på `OKF_CRON_TAK_MAX`. Tidsbudgeten är orörd —
        loopen avbryter fortfarande vid deadline, så ett höjt tak förläng
        aldrig körningen.
        """
        if queue_depth <= 0:
            return batch_size
        behov = -(-queue_depth // self.OKF_CRON_VARV)  # ceil
        return max(batch_size, min(self.OKF_CRON_TAK_MAX, behov))

    #: Ikapp-körningens batchstorlek (D5). Kön växer när varvet tar 25
    #: poster och tiden räcker till 25 — ikapp körningen tar ett STORT
    #: batch med samma tidsbudget. Sätts via `ir.config_parameter` så den
    #: kan sänkas utan deploy.
    OKF_CRON_CATCHUP_PARAM = 'ai_agent_core.okf_cron_catchup_batch'
    OKF_CRON_CATCHUP_DEFAULT = 250

    @api.model
    def _okf_cron_catchup(self):
        """Ikapp-körning: ett stort batch, samma tidsbudget, stänger av sig.

        `cron.task` anropar metoden UTAN argument (`_run` gör `method()`),
        så en tunn wrapper behövs för att ge `_okf_cron_index_dirty()` ett
        stort batch. Den här körningen är ett VERKTYG, inte en ständig
        cron: den skapas `active=False` och slår av sig själv när kön är
        tom.

        VARFÖR EN EGEN CRON: `ai_okf_index_dirty` kör var 5:e minut med
        golvet 25 poster och tidsbudgeten 240 s. När kön vuxit ifrån den
        (mätt 2026-12-15: 2 500 poster, ~5 mail/varv) tar det månader att
        komma ifatt. Ett stort batch med samma budget tar 10× fler per
        varv — men bara så länge tiden räcker, och den avbryter alltid vid
        deadline (samma loop, samma kontroll).

        AVSTÄNGNINGEN: när `queue_depth == 0` sätter körningen sin egen
        `cron.task` `active=False`. Att lämna den på en tom kö hade gjort
        ett varv per minut som gör ingenting — och syns som brus i loggen.

        Returnerar kontraktsformen från `_okf_cron_index_dirty()` (med
        `metrics['catchup'] = True`) så cron.task-loggen visar vad som
        hände.
        """
        batch_size = self._okf_cron_catchup_batch()
        outcome = self._okf_cron_index_dirty(batch_size=batch_size)
        metrics = outcome.get('metrics') or {}
        metrics['catchup'] = True
        metrics['catchup_batch'] = batch_size
        queue_depth = metrics.get('queue_depth') or 0
        if queue_depth <= 0:
            self._okf_cron_catchup_deactivate()
            _logger.info(
                'OKF catchup: the queue is empty — deactivating the task')
        else:
            _logger.info(
                'OKF catchup: queue_depth %s, batch %s, cap %s',
                queue_depth, batch_size, metrics.get('cap'))
        return outcome

    @api.model
    def _okf_cron_catchup_batch(self):
        """Ikapp-körningens batchstorlek ur `ir.config_parameter`."""
        raw = self.env['ir.config_parameter'].sudo().get_param(
            self.OKF_CRON_CATCHUP_PARAM, self.OKF_CRON_CATCHUP_DEFAULT)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            _logger.warning(
                'OKF catchup: %s=%r is not a number — using %s',
                self.OKF_CRON_CATCHUP_PARAM, raw,
                self.OKF_CRON_CATCHUP_DEFAULT)
            return self.OKF_CRON_CATCHUP_DEFAULT
        return value if value > 0 else self.OKF_CRON_CATCHUP_DEFAULT

    @api.model
    def _okf_cron_catchup_deactivate(self):
        """Stäng av ikapp-körningen (kön är tom). Idempotent, aldrig fällande.

        Uppslaget går via `technical_name`, inte via xmlid: xmlid kan saknas
        i en databas där posten skapats manuellt, och en trasig avstängning
        får aldrig fälla körningen.
        """
        try:
            task = self.env['cron.task'].sudo().search([
                ('technical_name', '=', 'ai_okf_catchup'),
            ], limit=1)
            if task and task.active:
                # `disabled_reason` är obligatorisk när `active` är False
                # (cron_tick 18.0.2.6.0, T/51526). Utan den kastar write()
                # ValidationError och avstängningen sker aldrig.
                task.write({
                    'active': False,
                    'disabled_reason': (
                        'Deactivated itself: the OKF queue is empty '
                        '(queue_depth 0). Activate it again to catch up a '
                        'queue that has grown past the 25-record floor.'),
                })
        except Exception:  # noqa: BLE001 — avstängning får inte fälla körningen
            _logger.exception(
                'OKF catchup: could not deactivate the catchup task')

    @api.model
    def _okf_cron_index_dirty(self, batch_size=None, time_budget=None):
        """Lätt cron: plocka upp flaggade poster, generera OKF-fälten.

        Tungt arbete (LLM-sammanfattning, embedding) sker HÄR — aldrig i
        write()-vägen. Flaggan rensas av `_clear_okf_dirty()` efter lyckad
        körning.

        `batch_size=None` (default) → golvet läses ur
        `ai_agent_core.okf_cron_batch` (D4, default 25). En explicit siffra
        (tester, dashboarden, ikapp-wrappern) vinner.

        Parametern läses EN gång per varv (D7): 1000 poster ska inte ge
        1000 get_param-anrop. Sessionen skapas EN gång (D6).

        **`batch_size` är ett TAK, inte en kvot.** Tidigare tillämpades det
        per modell — med sex registrerade modeller blev det 6 × 50 = 300
        poster per körning. Nu räknas det mot ett gemensamt tak.
        Taket fördelas dock RÄTTVIST (F4.2, mätt 2026-09-30): varje modell
        garanteras minst en plats innan någon får sin andra. Utan det svalt
        modeller sist i listan permanent — `res.partner` (10) +
        `res.company` (1) + `res.users` (1) + `hr.employee` (9) = 21 > 20,
        så `website.page` (sist) fick aldrig en plats och förblev dirty.

        **`time_budget` (sekunder)** gör att cronen ger tillbaka innan
        nästa körning startar. Utan den kan två körningar överlappa och
        hålla `ir_cron`-låset samtidigt (mätt 2026-09-23).

        **Returvärdet är kontraktsformen** (cron-task-result-ai):

            {'result': {'count', 'remaining', 'tokens'},
             'metrics': {'queue_depth', 'cap', 'by_model'},
             'objects': [{'model', 'id', 'role', 'result': [...]}, ...]}

        `count` räknar POSTER, inte koncept: en post med två ägare är en
        post och två objekt-rader (D2). `tokens` är körningens egen
        debitering (D6) — 0 när inga LLM-anrop gjordes, tomt när mätningen
        inte gick att göra (D7).
        """
        if time_budget is None:
            time_budget = self.OKF_CRON_TIME_BUDGET
        deadline = time.monotonic() + time_budget
        if batch_size is None:
            # Golvet läses EN gång per varv ur systemparametern (D4).
            batch_size = self._okf_cron_batch_floor()

        # Tokenmätningens startpunkt (D6). Sätts FÖRE sessionen skapas så
        # att en session som skapas under körningen inte kan ha rader före
        # fönstret. Mätningen summerar `token_sys` på session_line-rader
        # med `create_date >= started` — sessionens `token_sys` är en summa
        # över allt sedan sessionen skapades och duger inte.
        started = fields.Datetime.now()

        max_chars = self._okf_summary_max_chars()
        session = self._okf_summarize_session()
        total = 0
        skipped_for_time = 0
        objects = []

        # FYND 2026-09-30 (F4.2): taket fördelas RÄTTVIST mellan modellerna.
        # Tidigare fyllde de första modellerna hela taket och de sista svalt:
        # mätt på okf_ark var res.partner (10) + res.company (1) +
        # res.users (1) + hr.employee (9) = 21 > batch_size 20, så
        # `website.page` (sist) fick aldrig en plats och förblev dirty varje
        # varv. Nu får varje modell en garanterad andel
        # (`batch_size // antal modeller`, minst 1) — summan håller sig nära
        # taket, men ingen modell lämnas utan.
        #
        # Rotationen gör dessutom att varvet börjar på olika modeller mellan
        # körningar, så en modell med många poster inte alltid ligger först.
        # Den bor i `ir.config_parameter`, inte i ett klassattribut: Odoo:s
        # testramverk fäller nya klassattribut på modeller ("Found unexpected
        # attributes on ai.okf.mixin"), och en systemparameter delas korrekt
        # mellan processer.
        rotation_param = 'ai_agent_core.okf_cron_rotation'
        models = [m for m in self._okf_indexable_models() if m in self.env]
        start = 0
        if models:
            raw = self.env['ir.config_parameter'].sudo().get_param(
                rotation_param, '0')
            try:
                start = int(raw) % len(models)
            except (TypeError, ValueError):
                start = 0
        ordered = models[start:] + models[:start]
        consumed = 0

        # D3 (2026-10-21): `batch_size` är ett GOLV. Taket räknas fram ur
        # ködjupet en gång per varv — en COUNT per modell, inte per post.
        # Tidsbudgeten är orörd: loopen nedan avbryter fortfarande vid
        # deadline, så ett höjt tak förlänger aldrig körningen.
        queue_depth = 0
        by_model = {}
        for model_name in ordered:
            # `active_test=False`: en arkiverad post med `okf_dirty` ska
            # fortfarande indexeras. `search_count` filtrerar annars på
            # `active=True` och posten blir osynlig för kön för alltid
            # (mätt 2026-12-17: 50 arkiverade crm.lead låg kvar som dirty
            # medan `remaining` visade 1).
            dirty_count = self.env[model_name].sudo().with_context(
                active_test=False).search_count([('okf_dirty', '=', True)])
            queue_depth += dirty_count
            by_model[model_name] = dirty_count
        cap = self._okf_adaptive_cap(batch_size, queue_depth)
        if cap != batch_size:
            _logger.info(
                'OKF cron: queue depth %s -> cap %s (floor %s, max %s)',
                queue_depth, cap, batch_size, self.OKF_CRON_TAK_MAX)

        # Garanterad andel per modell — aldrig mindre än 1, och minst en
        # fjärdedel av taket så en modell med många poster inte fastnar på
        # en enda post per varv.
        per_model = max(1, cap // 4) if ordered else 0

        # D4 (2026-10-21): sökdrivande modeller garanteras en andel oavsett
        # hur kön ser ut i övrigt. Rättvis fördelning antar att alla modeller
        # är lika viktiga — det är de inte. `user_mail_ai.mail` driver
        # sökfältet; en modell som bara fyller ett arkiv kan vänta.
        priority = [m for m in ordered if m in self._okf_priority_indexable()]
        priority_share = {}
        if priority:
            # Varje prioriterad modell får minst en fjärdedel av taket,
            # delat mellan dem — men aldrig mer än cap totalt.
            each = max(1, cap // 4 // len(priority))
            for name in priority:
                priority_share[name] = each

        # Kvarvarande platser efter att alla fått sin andel, att ge bort
        # när en modell har mer att indexera än sin andel.
        spare = max(0, cap - per_model * len(ordered))

        # D5 (2026-10-25): stilleståndsvarning. `failure_count` är 0 även
        # när indexeringen kastar fel per post, så den enda ärliga signalen
        # är åldern på den äldsta kvarvarande dirty-posten. Körs före loopen
        # — en varning ska komma även det varv som tar slut på tiden.
        for model_name in ordered:
            self._okf_check_stall(model_name)

        for idx, model_name in enumerate(ordered):
            # En PRIORITERAD modell får aldrig hoppas över för att taket
            # redan är nått. `_okf_priority_indexable()` finns just för att
            # en modell som driver en yta (sökfältet) inte ska svälta bakom
            # ett arkiv — men `total >= cap: break` körde först, så låg den
            # prioriterade modellen sist i ordningen fick den aldrig en
            # plats. Mätt på luke18 2026-11-05: `res.partner` (145 dirty)
            # åt hela taket och `user_mail_ai.mail` (position 11 av 12)
            # indexerades aldrig, trots att den är prioriterad.
            #
            # Ordningen roterar per varv, så "sist" är inte permanent — men
            # ett varv där den prioriterade modellen uteblir är ett varv för
            # mycket. Prioriterade modeller får därför gå före taket.
            is_priority = model_name in priority_share
            if total >= cap and not is_priority:
                continue
            consumed += 1
            # Egen andel + eventuell outnyttjad reserv från tidigare modeller.
            remaining = per_model + spare
            # Prioriterad modell: minst sin garanterade andel, även om
            # rättvisefördelningen annars skulle ge den mindre.
            remaining = max(remaining, priority_share.get(model_name, 0))
            if remaining > cap - total:
                remaining = cap - total
            if is_priority:
                # Den prioriterade modellen får sin andel ÄVEN om taket är
                # nått — annars blir `remaining = cap - total = 0` och
                # `search(limit=0)` hittar ingenting. Taket är ett mål för
                # det totala antalet, inte ett tak som får svälta en
                # prioriterad modell.
                remaining = max(remaining, priority_share.get(model_name, 1))
            # `active_test=False`: se kommentaren vid `queue_depth` ovan.
            Model = self.env[model_name].sudo().with_context(
                active_test=False)
            dirty = Model.search(
                [('okf_dirty', '=', True)], limit=remaining,
                order='write_date asc')
            for rec in dirty:
                if time.monotonic() >= deadline:
                    skipped_for_time += 1
                    continue
                try:
                    # EN SAVEPOINT PER POST (mätt 2026-12-17). Indexeringen
                    # sammanfattar via `coworker.run()`, vars checkpoint-
                    # callback COMMITTAR transaktionen (ai_coworker.py
                    # `_commit_checkpoint`). En COMMIT tar bort ALLA
                    # savepoints i transaktionen — inklusive cron_tick:s
                    # egen. `RELEASE SAVEPOINT "<uuid>"` svarar då "does not
                    # exist", och motorn tolkade det som en död transaktion
                    # och rullade tillbaka hela körningen: `remaining` stod
                    # still på 120 och `okf_dirty` rensades aldrig.
                    #
                    # Savepointen här isolerar postens arbete: en post som
                    # kastar rullas tillbaka UTAN att förgifta resten av
                    # varvet, och en post som committar mitt i lämnar
                    # ändå sitt arbete kvar (COMMIT:en är durable).
                    #
                    # `_okf_safe_savepoint()`: en COMMIT inuti posten
                    # (coworker.run()) tar bort savepointen — då svarar
                    # `RELEASE SAVEPOINT` "does not exist" och kastar
                    # `InvalidSavepointSpecification`. Det är inte ett fel:
                    # arbetet är redan durable. En vanlig
                    # `with cr.savepoint()` kastar och får hela posten att
                    # se ut som misslyckad.
                    with self._okf_safe_savepoint():
                        concepts = rec._okf_index_record(
                            max_chars=max_chars, session=session)
                except Exception as e:  # noqa: BLE001
                    # Posten förblir dirty och plockas upp nästa varv.
                    # exc_info: ett kraschande resultat får inte se ut som
                    # ett tomt (okf-recall-path §16).
                    _logger.warning(
                        'OKF cron: indexing failed for %s,%s: %s',
                        model_name, rec.id, e, exc_info=True)
                    # RAPPORTERA FELET (cron-task-result-ai): tyst loggning
                    # gjorde en halv trasig indexering till en grön
                    # körning. Posten förblir dirty — raden säger att
                    # försöket gjordes och varför det inte gick.
                    objects.append({
                        'model': model_name, 'id': rec.id,
                        'role': 'failed', 'detail': str(e),
                    })
                    self._okf_recover_transaction(e)
                    continue
                if not concepts:
                    # Avförd eller omogen post: kvar i kön, ingen rad.
                    continue
                total += 1
                for concept in concepts:
                    objects.append({
                        'model': model_name, 'id': rec.id,
                        'role': 'created',
                        'result': ['ai.okf.concept', concept.id],
                    })
            # Outnyttjad del av modellens andel går till nästa modell.
            spare = max(0, spare - max(0, remaining - len(dirty)))

        # Nästa varv börjar på modellen efter den sista vi hann med.
        if models:
            self.env['ir.config_parameter'].sudo().set_param(
                rotation_param, str((start + consumed) % len(models)))

        if skipped_for_time:
            _logger.info(
                'OKF cron: the time budget (%ss) ran out after %s records — '
                '%s left for the next round',
                time_budget, total, skipped_for_time)
        # `remaining` speglar KÖN, inte tidsbudgeten (design D5). Kön mättes
        # före loopen; det som blev klart dras av. En körning som tar 25 av
        # 6 751 rapporterar 6 726 varje varv tills kön rör sig — det är
        # avsiktligt, för att det ska synas att inget händer.
        #
        # `skipped_for_time` flyttas till `metrics`: det säger något om
        # varvet (tidsbudgeten tog slut), inte om hur mycket som återstår.
        return {
            'result': {
                'count': total,
                'remaining': max(0, queue_depth - total),
                'tokens': self._okf_run_tokens(
                    session, started, fields.Datetime.now()),
            },
            'metrics': {
                'queue_depth': queue_depth,
                'cap': cap,
                'skipped_for_time': skipped_for_time,
                'by_model': by_model,
            },
            'objects': objects,
        }

    @api.model
    def _okf_safe_savepoint(self):
        """En savepoint som tål att posten committar mitt i.

        `coworker.run()` (sammanfattningen) committar via sin checkpoint-
        callback. En COMMIT tar bort alla savepoints i transaktionen — så
        `with cr.savepoint()`:s `RELEASE SAVEPOINT` svarar "does not exist"
        och kastar `InvalidSavepointSpecification`. Det felet är inte ett
        fel: arbetet är redan durable (COMMIT:en committade det).

        En vanlig `with cr.savepoint()` skulle kasta och få posten att se
        ut som misslyckad — och `_okf_recover_transaction` skulle då rulla
        tillbaka hela varvet.
        """
        from contextlib import contextmanager
        import psycopg2.errors as _pg_errors

        @contextmanager
        def _cm():
            # `flush=False`: `_FlushingSavepoint._close` kör `cr.flush()`
            # FÖRE `RELEASE SAVEPOINT` (med `finally`). Kastar flush — eller
            # om savepointen är borta — så körs `RELEASE` ändå och
            # transaktionen blir DÖD (`InFailedSqlTransaction`), vilket
            # inte går att fånga. Den vanliga `Savepoint` har ingen flush:
            # bara ett `RELEASE` som kan kastas och fångas.
            sp = self.env.cr.savepoint(flush=False)
            try:
                yield sp
            except Exception:
                # Posten kastade: rulla tillbaka till savepointen om den
                # finns — annars har COMMIT:en redan tagit bort den och
                # arbetet är durable.
                try:
                    if not sp.closed:
                        sp.close(rollback=True)
                except _pg_errors.InvalidSavepointSpecification:
                    pass
                raise
            else:
                try:
                    if not sp.closed:
                        sp.close(rollback=False)
                except _pg_errors.InvalidSavepointSpecification:
                    # Savepointen är borta: posten committade mitt i.
                    # Arbetet är redan durable — inget att rulla tillbaka.
                    pass

        return _cm()

    @api.model
    def _okf_recover_transaction(self, exc):
        """Få transaktionen ur `InFailedSqlTransaction` efter en post som kastat.

        En post som kastar ett DATABASFEL (lock timeout, serialisering,
        dödläge) lämnar anslutningen i `InFailedSqlTransaction`. Varje
        efterföljande statement svarar då `current transaction is aborted` —
        inklusive sökningen efter nästa post och `set_param` för rotationen.
        `ROLLBACK TO SAVEPOINT` räcker inte: PostgreSQL har redan kastat
        hela transaktionen. Bara `cr.rollback()` tar oss ur det läget.

        Det kostar postens arbete — men posten misslyckades ändå, och
        alternativet är ett varv som står still i evighet.

        I TEST är `cr.rollback` patchad till Odoo:s `forbidden` och får inte
        anropas (TransactionCase äger transaktionen). Då gör vi ingenting:
        testet rullar ändå tillbaka.
        """
        # `cr.rollback()` rullar HELA varvet — inklusive de poster som redan
        # indexerats och committats (coworker.run() committar via sin
        # checkpoint-callback). Mätt 2026-12-17: 50 crm.lead indexerades,
        # document.page,493 kastade, `cr.rollback()` rullade tillbaka allt
        # och `remaining` stod still på 120.
        #
        # Men `cr.rollback()` är också enda vägen ur `InFailedSqlTransaction`
        # — en `ROLLBACK TO SAVEPOINT` rensar inte det läget (PostgreSQL har
        # redan kastat hela transaktionen). Så: rulla tillbaka BARA när
        # transaktionen är död. Är den levande har posten committat mitt i
        # (savepointen borta) och arbetet är redan durable.
        if self._okf_transaction_alive():
            return
        if getattr(self.env.cr.rollback, '__name__', '') == 'forbidden':
            return
        _logger.warning(
            'OKF cron: the transaction is dead after %s — rolling back',
            exc)
        try:
            self.env.cr.rollback()
            self.env.invalidate_all()
        except Exception:  # noqa: BLE001 — en död anslutning kan inte rullas
            _logger.error(
                'OKF cron: could not roll back after a failed record — '
                'the connection may be gone')

    def _okf_transaction_alive(self):
        """True när anslutningen är i en användbar transaktion.

        `get_transaction_status()` är psycopg2:s eget svar på "lämnade det
        sista statementet transaktionen i ett läge där COMMIT skulle lyckas".
        Samma kontrakt som `cron_tick.cron_task._transaction_is_alive()`.
        """
        try:
            from psycopg2.extensions import (
                TRANSACTION_STATUS_ACTIVE, TRANSACTION_STATUS_INTRANS)
            status = self.env.cr._cnx.get_transaction_status()
        except Exception:  # noqa: BLE001 — kan inte läsas: anta levande
            return True
        return status in (TRANSACTION_STATUS_ACTIVE,
                          TRANSACTION_STATUS_INTRANS)

    def _okf_run_tokens(self, session, started, ended=None):
        """Debiteringstokens som DEN HÄR körningen orsakade (D6/D7).

        Summerar `token_sys` på de `ai.coworker.session.line`-rader som
        skapades i sammanfattningssessionen sedan `started` (och före
        `ended`, när den anges). `token_sys` är debiteringsgrunden inkl.
        marginal, inte råa tokens.

        TRE UTFALL, och skillnaden är poängen:

            0     mätningen gjordes och körningen förbrukade inget
                  (ingen post behövde en LLM)
            N > 0 mätningen gjordes och körningen förbrukade N
            None  mätningen kunde INTE göras — fältet lämnas tomt, för
                  0 hade påstått en mätning som aldrig skedde

        Ingen session (coworker_default_assistent saknas) → None. Att
        rapportera 0 hade påstått en mätning som aldrig kunde göras: det
        fanns ingen session att mäta i. En oläsbar session_line-modell → None
        (samma skäl).

        KÄND ÖVERSKATTNING: dashboardens manuella indexering anropar samma
        metod och samma session utanför cron-låset. Kör de två samtidigt
        delar de `create_date`-fönster och båda räknar in bådas tokens.
        Felet är en överskattning, aldrig en underskattning, och syns som
        en topp i `result_tokens`.
        """
        if not session:
            # Ingen session = ingen källa att mäta i. 0 hade påstått en
            # mätning som aldrig skedde (design D4).
            return None
        if 'ai.coworker.session.line' not in self.env:
            _logger.warning(
                'OKF cron: ai.coworker.session.line is missing — the token '
                'measurement cannot be made; result.tokens is left empty')
            return None
        domain = [
            ('session_id', '=', session.id),
            ('create_date', '>=', started),
        ]
        if ended:
            domain.append(('create_date', '<', ended))
        try:
            # `search` triggar flush, så rader som skrivits i den här
            # transaktionen hittas (design Risks).
            lines = self.env['ai.coworker.session.line'].sudo().search(domain)
            return sum(line.token_sys or 0 for line in lines)
        except Exception:  # noqa: BLE001 — mätningen får inte fälla körningen
            _logger.exception(
                'OKF cron: the token measurement failed — result.tokens is '
                'left empty')
            return None

    # ==================================================================
    # Debug-menyn — OKF-valet per post (skalbaggen)
    # ==================================================================

    @api.model
    def action_open_okf(self, res_id=None):
        """Öppna OKF-fälten för en post (debug-menyn).

        Anropas från OKF-valet i skalbaggen. Två vägar in:

          - **Frontend** (`okf_debug_menu.js`) anropar metoden via ORM med
            `res_id` explicit. Det är den väg som används — Odoo 18 renderar
            inte server-actions i skalbaggen (mätt på social 2026-09-23:
            servern skickade åtgärden, frontend visade den aldrig).
          - **Kontext** (`active_model`/`active_id`) fungerar fortfarande,
            för en bindbar server-action eller ett manuellt anrop.

        Ingen domän nämns: åtgärden är generisk, anroparen bestämmer posten.
        """
        model = self._name
        if res_id is None:
            model = self.env.context.get('active_model') or model
            res_id = self.env.context.get('active_id')
        # FYND 2026-09-23: `res_id` kommer från JS som en array
        # (`orm.call(model, method, [[resId]])`) och kan bli en sträng.
        # Owl kräver `number | boolean` på FormController → krasch.
        try:
            res_id = int(res_id)
        except (TypeError, ValueError):
            return {'type': 'ir.actions.act_window_close'}
        if not model or res_id <= 0:
            return {'type': 'ir.actions.act_window_close'}
        # Kontexten RENSAS på active_model/active_id: den nya vyn öppnar
        # samma post, och ett kvarvarande active_id pekar på fel modell
        # när anroparen var en annan (t.ex. en server-action på en rad).
        ctx = {k: v for k, v in self.env.context.items()
               if k not in ('active_model', 'active_id', 'active_ids')}
        ctx['okf_debug_view'] = True
        return {
            'type': 'ir.actions.act_window',
            'name': 'OKF: %s,%s' % (model, res_id),
            'res_model': model,
            'res_id': res_id,
            'view_mode': 'form',
            'views': [(self.env.ref(
                'ai_agent_core.view_okf_record_form').id, 'form')],
            'target': 'new',
            'context': ctx,
        }

    def action_okf_show_concepts(self):
        """Visa postens OKF-koncept (från debug-vyn)."""
        self.ensure_one()
        source_ref = '%s,%s' % (self._name, self.id)
        concepts = self.env['ai.okf.concept'].search([
            ('source_ref', '=', source_ref),
        ], order='id desc')
        return {
            'type': 'ir.actions.act_window',
            'name': 'OKF-koncept: %s' % source_ref,
            'res_model': 'ai.okf.concept',
            'view_mode': 'list,form',
            'domain': [('id', 'in', concepts.ids)],
            'context': {'create': False},
            'target': 'current',
        }
