# -*- coding: utf-8 -*-
"""
Graph Node Definition — declarative model-to-AGE-graph mapping.

Bridge modules register graph.node.definition records via XML data files.
Each definition maps an Odoo model to an AGE label, defining which fields
become node properties and which relations become edges.

Usage (XML in bridge module):
    <record id="graph_node_knowledge_article" model="graph.node.definition">
        <field name="model_id" ref="knowledge.model_knowledge_article"/>
        <field name="graph_label">KnowledgeArticle</field>
        <field name="name_field">name</field>
        <field name="node_properties">{"title": "name", "url": "website_url"}</field>
        <field name="edge_definitions">[{
            "type": "BELONGS_TO_COMPANY",
            "target_label": "Company",
            "target_id_field": "company_id"
        }]</field>
    </record>
"""

import json
import logging
import re
from datetime import datetime

from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

GRAPH_LABEL_CACHE = {}  # model_name → graph_label


def _cypher_structure(query):
    """Returnera Cypher-frågan med kommentarer och strängliteraler borttagna.

    Mönstervakter får bara läsa frågans STRUKTUR. Ett värde som skrivs in i
    en literal (`SET n.name = 'feat(3way-match): ...'`) är data, inte syntax,
    och får aldrig tolkas som ett nodmönster eller ett nyckelord.

    Escaped quote (`\'`) ingår i literalen — `_cypher_value()` escapar
    citattecken på det sättet (AGE:s parser följer inte SQL-standardens
    `''`).
    """
    clean = re.sub(r'//[^\n]*', '', query)
    clean = re.sub(r'/\*.*?\*/', '', clean, flags=re.S)
    clean = re.sub(r"'(?:\\.|[^'\\])*'", "''", clean)
    clean = re.sub(r'"(?:\\.|[^"\\])*"', '""', clean)
    return clean


class NullableInteger(fields.Integer):
    """En Integer som lagrar NULL i stället för 0 när värdet är oatt.

    Samma mönster som `cron_tick.models.cron_task_log.NullableInteger` —
    men den bor i en annan modul och `ai_agent_core` är domän-ren (ingen
    import över modulgränsen).

    Varför: Odoos `Integer.convert_to_column` är `int(value or 0)`, så
    `None` skrivs som 0. För `node_count` är det en lögn: 0 påstår en
    mätning som inte gjorts. En misslyckad räknefråga ska lämna kolumnen
    NULL, så att `node_count > 0` bara hittar definitioner som faktiskt
    mätts och `node_count = 0` betyder "mätt, noll noder".
    """

    def convert_to_column(self, value, record, values=None, validate=True):
        if value is None or value is False:
            return None
        return int(value)

    def convert_to_column_update(self, value, record):
        if value is None or value is False:
            return None
        return super().convert_to_column_update(value, record)

    def convert_to_cache(self, value, record, validate=True):
        if isinstance(value, dict):
            return value.get('id', None)
        if value is None or value is False:
            return None
        return int(value)


class GraphNodeDefinition(models.Model):
    """Defines how an Odoo model maps to an AGE graph node."""
    _name = 'graph.node.definition'
    _description = 'Graph Node Definition'
    _order = 'model_id desc'

    model_id = fields.Many2one(
        'ir.model', string='Odoo Model', required=True,
        ondelete='cascade',
        help='The Odoo model this definition maps to the AGE graph.')
    graph_label = fields.Char(
        'AGE Label', required=True,
        help='AGE node label, e.g. "KnowledgeArticle", "StrategyPlan".')
    name_field = fields.Char(
        'Name Field',
        help='Odoo field used as the node name (e.g. "name", "title").')
    node_properties = fields.Text(
        'Node Properties (JSON)',
        default='{}',
        help='Mapping: graph_property_name → odoo_field_name. '
             'Example: {"title": "name", "url": "website_url"}')
    edge_definitions = fields.Text(
        'Edge Definitions (JSON)',
        default='[]',
        help='List of edge definitions. Each edge: '
             '{"type": "BELONGS_TO", "target_label": "Company", '
             '"target_id_field": "company_id"}')
    active = fields.Boolean(
        'Active', default=True,
        help='Disable to stop syncing this model to the graph.')
    module_id = fields.Many2one(
        'ir.module.module', string='Module',
        help='The bridge module that registered this definition.')
    last_sync = fields.Datetime('Last Sync', readonly=True)
    node_count = NullableInteger('Graph Nodes',
                                  compute='_compute_node_count')
    last_error = fields.Text('Last Error', readonly=True)
    is_healthy = fields.Boolean(
        'Healthy', compute='_compute_is_healthy',
        help='False when the last sync reported an error — separates a broken write path from a healthy but empty graph.')

    _sql_constraints = [
        ('unique_model_graph_label',
         'unique(model_id, graph_label)',
         'Each model can only have one definition per graph label!'),
    ]

    @api.depends('graph_label')
    def _compute_node_count(self):
        """Antal noder i AGE-grafen för denna label.

        FYND 2026-12-15: `cypher()` plattar ut ALLA celler till en lista av
        skalärer — en fråga med `RETURN count(n) AS cnt` ger `[170]`, inte
        `[{'cnt': 170}]` (den deklarerar EN resultatkolumn, `AS result
        (r agtype)`). `res[0]['cnt']` kastade däför TypeError → `except`
        → `0` — för ALLA definitioner, alltid. Räknaren visade 0 trots
        18 285 synkade poster (cron.task.log 169437).

        Samma begränsning är redan dokumenterad i `_graph_enrich`
        (ai_coworker.py:4007): en Cypher-fråga som returnerar två kolumner
        får "return row and column definition list do not match".

        Läsningen tål båda formerna: skalär (från `count`) och dict (om
        frågan någon gång får flera kolumner).
        """
        for rec in self:
            res = None
            try:
                res = self.env['graph.executor'].cypher(
                    f"MATCH (n:{rec.graph_label}) RETURN count(n) AS cnt",
                    read_only=True,
                )
            except Exception:
                # Kunde inte mäta — lämna TOMMT, inte 0. Samma regel som
                # eval_accuracy_trend och last_result_tokens: en nolla
                # påstår en mätning som aldrig gjordes.
                rec.node_count = False
                continue
            if not res:
                rec.node_count = 0
                continue
            first = res[0]
            if isinstance(first, dict):
                rec.node_count = first.get('cnt', 0)
            else:
                try:
                    rec.node_count = int(first)
                except (TypeError, ValueError):
                    rec.node_count = False

    @api.depends('last_error')
    def _compute_is_healthy(self):
        """Frisk = ingen senaste felrapport. En tom men frisk graf är frisk."""
        for rec in self:
            rec.is_healthy = not rec.last_error

    @api.model
    def _graph_health(self):
        """Sammanfattning för övervakning (Zabbix).

        Returnerar antal aktiva definitioner, hur många som felar, och om
        grafen alls är nåbar. En tom men frisk graf rapporteras som frisk —
        bara en faktisk felrapport räknas som ohälsa.
        """
        defs = self.search([('active', '=', True)])
        failing = defs.filtered(lambda d: d.last_error)
        try:
            self.env['graph.executor'].cypher(
                'RETURN 1', read_only=True)
            reachable = True
        except Exception:
            reachable = False
        return {
            'definitions': len(defs),
            'failing': len(failing),
            'reachable': reachable,
            'healthy': reachable and not failing,
        }

    def _get_properties_map(self):
        """Return node_properties as a dict."""
        self.ensure_one()
        if self.node_properties:
            try:
                return json.loads(self.node_properties)
            except (json.JSONDecodeError, TypeError):
                _logger.warning(
                    "Invalid node_properties JSON for %s", self.graph_label)
        return {}

    def _get_edge_defs(self):
        """Return edge_definitions as a list of dicts."""
        self.ensure_one()
        if self.edge_definitions:
            try:
                return json.loads(self.edge_definitions)
            except (json.JSONDecodeError, TypeError):
                _logger.warning(
                    "Invalid edge_definitions JSON for %s", self.graph_label)
        return []

    def _node_props(self, record):
        """Properties för en nod ur en Odoo-record (dict).

        Extraherad ur `_upsert_node` (graph-sync-cost 3.1) så en batch kan
        bygga alla sina rader utan att duplicera mappningen.
        """
        props = {'id': record.id}
        name_val = getattr(record, self.name_field, None)
        if name_val:
            props['name'] = str(name_val)
        props['model'] = record._name
        prop_map = self._get_properties_map()
        for graph_field, odoo_field in prop_map.items():
            val = getattr(record, odoo_field, None)
            if val is not None:
                if isinstance(val, models.BaseModel):
                    val = val.id
                elif isinstance(val, datetime):
                    val = val.isoformat()
                props[graph_field] = (
                    str(val) if not isinstance(val, (int, float, bool))
                    else val)
        return props

    def _upsert_nodes(self, records):
        """Upsert en BATCH noder i ett Cypher-anrop (graph-sync-cost 3.1).

        FÖRE: en MERGE per record — 18 285 noder = 18 285 anrop, 20 ms
        styck (cron.task.log 169437: 738 642 ms).

        EFTER: `UNWIND [...] AS r MERGE (n:Label {id: r.id}) SET ...` —
        ett anrop för hela batchen.

        `UNWIND` med kartliteraler verifierat i AGE 2026-12-15:
            UNWIND [{id: 1, name: 'a'}] AS r MERGE (n:X {id: r.id})
            SET n.name = r.name RETURN count(n) AS c   -> 2

        Faller hela batchen (en rad med konstiga värden kan göra Cypher-
        strängen ogiltig) görs `_upsert_node` per rad som fallback — då
        rapporteras felet för den raden och de andra räddas.
        """
        self.ensure_one()
        records = list(records)
        if not records:
            return 0
        rows = []
        for rec in records:
            rows.append(self._node_props(rec))
        maps = []
        for row in rows:
            pairs = ", ".join(
                f"{k}: {self._cypher_value(v)}" for k, v in row.items())
            maps.append('{' + pairs + '}')
        # Explicita SET per nyckel, inte `SET n = r`: `SET n = r` ERSÄTTER
        # hela properties-mappen och tar bort det som inte finns i r. Samma
        # uppsättning nycklar varje gång gör det ekvivalent i dag — men
        # explicit lista bevarar det gamla beteendet exakt om en mappning
        # tas bort ur node_properties.
        keys = list(rows[0].keys())
        set_clauses = ", ".join(f"n.{k} = r.{k}" for k in keys)
        cypher = f"""
            UNWIND [{', '.join(maps)}] AS r
            MERGE (n:{self.graph_label} {{id: r.id}})
            SET {set_clauses}
            SET n.updated_at = timestamp()
        """
        # Kastar vid fel: `_sync_batch` fångar och faller tillbaka på
        # per-rad-skrivning med isolerad felräkning. Att fallbacka HÄR
        # hade tappat felantalet — `_sync_batch` hade räknat hela batchen
        # som synkad trots att hälften misslyckades.
        self.env['graph.executor'].cypher_write(cypher)
        return len(rows)

    def _upsert_node(self, record):
        """Upsert a single Odoo record as an AGE node.

        Args:
            record: An Odoo recordset (single record).
        """
        self.ensure_one()
        props = {'id': record.id}
        name_val = getattr(record, self.name_field, None)
        if name_val:
            props['name'] = str(name_val)
        props['model'] = record._name

        # Add mapped properties
        prop_map = self._get_properties_map()
        for graph_field, odoo_field in prop_map.items():
            val = getattr(record, odoo_field, None)
            if val is not None:
                if isinstance(val, models.BaseModel):
                    val = val.id
                elif isinstance(val, datetime):
                    val = val.isoformat()
                props[graph_field] = str(val) if not isinstance(val, (int, float, bool)) else val

        # Build Cypher INSERT query (avoid MERGE which requires @> operator)
        # Try CREATE first — if node exists, it fails and we UPDATE instead
        set_clauses = ", ".join(
            f"n.{k} = {self._cypher_value(v)}"
            for k, v in props.items()
        )
        # MERGE är rätt primitiv för upsert: skapa om noden saknas, annars
        # matcha. Den krävde tidigare @>-operatorn som inte resolvades
        # (search_path saknade ag_catalog) — det är nu åtgärdat i
        # graph.executor.cypher().
        #
        # FÖRE: "MATCH ... SET, annars CREATE". Den logiken var tyst trasig:
        # MATCH mot en icke-existerande nod matchar 0 rader och SET lyckas
        # utan fel — så `return` kördes och CREATE nåddes aldrig. Synken
        # rapporterade "63/63 synced" med 0 noder i grafen.
        merge_props = ", ".join(
            f"{k}: {self._cypher_value(v)}" for k, v in props.items()
        )
        set_clauses = ", ".join(
            f"n.{k} = {self._cypher_value(v)}"
            for k, v in props.items()
        )
        cypher = f"""
            MERGE (n:{self.graph_label} {{id: {record.id}}})
            SET {set_clauses}
            SET n.updated_at = timestamp()
        """
        try:
            self.env['graph.executor'].cypher_write(cypher)
        except Exception as e:
            _logger.error("Failed to upsert node %s #%d: %s",
                          self.graph_label, record.id, e)
            self.last_error = str(e)
            raise

    def _create_edges(self, record):
        """Create edges from an Odoo record based on edge_definitions.

        `target_id_via` (valfritt): ett fältnamn som löses upp på målvärdet
        innan nod-id:t beräknas. Används när `target_id_field` pekar på en
        modell vars id-rum skiljer sig från nodens — t.ex. `res.users`,
        som är samma objekt som `res.partner` (`_inherits`), men har ett
        annat `id`. Utan upplösningen matchar `{id: user_id}` fel nod
        (mätt: `res_users.id = res_partner.id` i 0 av 7 fall i luke18).

        Upplösningen är explicit per edge — ingen automatisk härledning av
        delegationskedjor.
        """
        self.ensure_one()
        edge_defs = self._get_edge_defs()
        for edge in edge_defs:
            target_field = edge.get('target_id_field')
            if not target_field:
                continue
            target_id = getattr(record, target_field, None)
            if not target_id:
                continue
            if isinstance(target_id, models.BaseModel):
                via = edge.get('target_id_via')
                if via:
                    target_id = getattr(target_id, via, None)
                    if not target_id:
                        continue
                if not target_id.id:
                    continue
                target_id = target_id.id

            edge_type = edge.get('type', 'RELATES_TO')
            target_label = edge.get('target_label', 'Node')

            cypher = f"""
                MATCH (source:{self.graph_label} {{id: {record.id}}})
                MATCH (target:{target_label} {{id: {target_id}}})
                MERGE (source)-[:{edge_type}]->(target)
            """
            try:
                self.env['graph.executor'].cypher_write(cypher)
            except Exception as e:
                _logger.warning(
                    "Failed to create edge %s %s→%s #%d: %s",
                    edge_type, self.graph_label, target_label, target_id, e)

    def _resolve_edge_target(self, record, edge):
        """Mål-id för en edge, eller None. (Utan dra hit sidoeffekter.)"""
        target_field = edge.get('target_id_field')
        if not target_field:
            return None
        target_id = getattr(record, target_field, None)
        if not target_id:
            return None
        if isinstance(target_id, models.BaseModel):
            via = edge.get('target_id_via')
            if via:
                target_id = getattr(target_id, via, None)
                if not target_id:
                    return None
            if not target_id.id:
                return None
            target_id = target_id.id
        return target_id

    def _create_edges_batch(self, records):
        """Skapa kanter för en BATCH i ett anrop per (typ, label) (3.2).

        FÖRE: en MATCH/MERGE per record och edge — 18 281 anrop (12 932
        mail + 5 349 partner, en edge var).

        EFTER: en `UNWIND [...] AS r MATCH (s:Label {id: r.src})
        MATCH (t:Target {id: r.dst}) MERGE (s)-[:TYPE]->(t)` för ALLA
        kanter av samma (typ, label).

        Kanten kan inte skapas för en rad vars mål saknas. Den raden
        hoppas över (samma som `if not target_id: continue` i singelfallet)
        — och `_undefined_edge_labels` rapporterar fortfarande ett saknat
        label.

        Returns:
            int: antalet kanter som försöktes (antalet (src, dst)-par).
        """
        self.ensure_one()
        edge_defs = self._get_edge_defs()
        if not edge_defs:
            return 0
        records = list(records)
        # Gruppera på (edge_type, target_label) — samma Cypher-form kan
        # bara bära en typ och ett label.
        groups = {}
        for edge in edge_defs:
            edge_type = edge.get('type', 'RELATES_TO')
            target_label = edge.get('target_label', 'Node')
            pairs = []
            for rec in records:
                dst = self._resolve_edge_target(rec, edge)
                if dst is None:
                    continue
                pairs.append({'src': rec.id, 'dst': dst})
            if pairs:
                groups.setdefault((edge_type, target_label), []).extend(pairs)
        made = 0
        for (edge_type, target_label), pairs in groups.items():
            # Deduplicera (src, dst): en batch kan innehålla samma par två
            # gånger (t.ex. två mail från samma avsändare) — MERGE skapar
            # bara en kant, men UNWIND-raden körs då i onödan.
            seen = set()
            uniq = []
            for p in pairs:
                key = (p['src'], p['dst'])
                if key not in seen:
                    seen.add(key)
                    uniq.append(p)
            maps = ', '.join(
                '{src: %d, dst: %d}' % (p['src'], p['dst']) for p in uniq)
            cypher = f"""
                UNWIND [{maps}] AS r
                MATCH (source:{self.graph_label} {{id: r.src}})
                MATCH (target:{target_label} {{id: r.dst}})
                MERGE (source)-[:{edge_type}]->(target)
            """
            # Kastar vid fel: `_sync_batch` fångar och faller tillbaka på
            # per-rad. Se _upsert_nodes om varför fallbacken inte bor här.
            self.env['graph.executor'].cypher_write(cypher)
            made += len(uniq)
        return made

    @api.model
    def _undefined_edge_labels(self):
        """Returnera de `target_label` i denna definitions edges som saknar
        en registrerad `graph.node.definition`.

        En kant mot ett odefinierat label skapas aldrig (`MATCH` mot en
        icke-existerande nod matchar 0 rader) — det är samma tysta nolla
        som `_upsert_node` hade. Här görs den synlig i stället.
        """
        self.ensure_one()
        labels = {
            e.get('target_label')
            for e in self._get_edge_defs()
            if e.get('target_label')
        }
        # Nodens eget label räknas inte som mål.
        labels.discard(self.graph_label)
        if not labels:
            return []
        defined = set(self.search([
            ('graph_label', 'in', list(labels)),
        ]).mapped('graph_label'))
        return sorted(labels - defined)

    def _sync_batch(self, model, batch_size=500):
        """Synka alla records av en modell till grafen.

        ── Batching (graph-sync-cost 3.3) ────────────────────────────────
        FÖRE: en MERGE + en MATCH/MERGE per record — 18 285 records =
        36 566 Cypher-anrop, 20 ms styck, 738 642 ms (cron.task.log 169437).

        EFTER: en `UNWIND` per batch för noderna och en per (typ, label)
        för kanterna. 18 285 records ≈ 40 batchar ≈ 80 anrop.

        En batch som faller (en trasig rad kan göra Cypher-strängen
        ogiltig) faller tillbaka på per-rad-skrivning — där räknas felet
        för den enskilda raden och resten räddas.

        ── Keyset-paging (4.1) ────────────────────────────────────────────
        FÖRE: `search_count([])` före loopen och `search(limit, offset)`.

        Det är fel mot en tabell som växer medan man läser (en inkorg tar
        emot mail — `user_mail_ai.mail` är 12 932 av posterna): offset 500
        pekar på en ANNAN rad än i förra batchen. En rad kan hoppas över
        eller läsas två gånger.

        EFTER: `id > last_id ORDER BY id LIMIT batch`. Ett index-hopp per
        batch i stället för att läsa N rader per sida. En rad som skapas
        under körningen har ett högre id och tas antingen i den här
        körningen eller i nästa — aldrig överhoppad.

        ── Bara ändrade poster (graph-sync-cadence D2/D3) ─────────────────
        FÖRE: `search_count([])` + keyset-paging över ALLA rader i varje
        aktiv definition (18 296 poster), oavsett om en enda rad ändrats.
        Varje körning läste allt igen — 527–738 s, 20 gånger i dygnet.

        EFTER: domänen `write_date > last_sync` — en synk läser bara poster
        som ändrats sedan förra körningen. `last_sync` sätts till körningens
        STARTTID, inte sluttid: en rad som ändras under körningen har
        write_date > start och tas i nästa körning i stället för att hoppas
        över. Utan `last_sync` (första körningen) läses allt — som förut.

        ── Ärlig felrapportering ──────────────────────────────────────────
        Misslyckade records räknas och sätts i `last_error`. En trasig
        skrivväg får inte se ut som en tom men frisk graf.
        """
        self.ensure_one()
        sync_started = fields.Datetime.now()
        domain = [('write_date', '>', self.last_sync)] if self.last_sync else []
        total = model.search_count(domain)
        synced = 0
        failed = 0
        first_error = None
        last_id = 0
        while True:
            batch = model.search(
                domain + [('id', '>', last_id)],
                order='id asc', limit=batch_size)
            if not batch:
                break
            last_id = batch[-1].id

            # Noderna: ett UNWIND-anrop för hela batchen.
            try:
                self._upsert_nodes(batch)
                nodes_failed = []
            except Exception as e:
                # Fallback: en rad kan ha gjort Cypher-strängen ogiltig
                # (t.ex. ett värde som bryter literal-formatet). Försök
                # per rad så resten av batchen räddas och felet hamnar på
                # rätt rad.
                _logger.warning(
                    "Batch node upsert failed for %s (%d records): %s — "
                    "falling back to one call per record",
                    self.graph_label, len(batch), e)
                nodes_failed = []
                for rec in batch:
                    try:
                        self._upsert_node(rec)
                    except Exception as e2:
                        nodes_failed.append(rec)
                        failed += 1
                        if first_error is None:
                            first_error = str(e2)
                        _logger.warning(
                            "Graph sync failed for %s #%d: %s",
                            self.graph_label, rec.id, e2)

            # Kanterna: ett UNWIND-anrop per (typ, label).
            # En rad som misslyckades med noden får inga kanter — kanten
            # skulle matcha en nod som inte finns.
            try:
                self._create_edges_batch(
                    batch.filtered(lambda r: r not in nodes_failed))
            except Exception as e:
                _logger.warning(
                    "Batch edge upsert failed for %s (%d records): %s — "
                    "falling back to one call per record",
                    self.graph_label, len(batch), e)
                for rec in batch:
                    if rec in nodes_failed:
                        continue
                    try:
                        self._create_edges(rec)
                    except Exception as e2:
                        _logger.warning(
                            "Failed to create edge for %s #%d: %s",
                            self.graph_label, rec.id, e2)

            synced += len(batch) - len(nodes_failed)

        # Kants-mål: en edge mot ett odefinierat label skapas aldrig.
        # Gör det till ett synligt fel i stället för en tyst nolla.
        undefined = self._undefined_edge_labels()
        if undefined:
            msg = ('%s: edge target without a node definition: %s'
                   % (self.graph_label, ', '.join(undefined)))
            _logger.warning(msg)
            failed += 1
            if first_error is None:
                first_error = msg

        self.write({
            'last_sync': sync_started,
            'last_error': (
                '%d/%d misslyckades: %s' % (failed, total, first_error)
                if failed else False),
        })
        if failed:
            _logger.warning(
                "Synced %d/%d records for %s (%d failed)",
                synced, total, self.graph_label, failed)
        else:
            _logger.info("Synced %d/%d records for %s",
                         synced, total, self.graph_label)
        return synced

    @api.model
    def _cypher_value(self, val):
        """Format a Python value for use in Cypher SET clause.

        AGE:s Cypher-parser följer INTE SQL-standardens ''-escaping inuti
        Cypher-kroppen — `'Carl Falk''s'` ger `syntax error at or near
        "'Carl Falk'"`. Backslash-escape (`\'`) fungerar och läses tillbaka
        korrekt. Verifierat mot odoo_mind 2026-10-08.

        Före fixen: en partner vars namn innehöll ett citattecken (t.ex.
        `'Carl Falk'`, importerat med citattecknen i datan) kraschade
        _upsert_node → 5/3626 partners misslyckades. Felet var osynligt
        innan last_error fanns (rapporterades som "Synced 3626/3626").
        """
        if val is None:
            return "NULL"
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, (int, float)):
            return str(val)
        # String: escape backslash först, sedan citattecken (AGE-stil).
        escaped = str(val).replace("\\", "\\\\").replace("'", "\\'")
        return f"'{escaped}'"

    def action_sync_now(self):
        """Button action: sync this definition immediately."""
        self.ensure_one()
        model = self.env.get(self.model_id.model)
        if model is None:
            raise UserError(_("Model %s not found") % self.model_id.model)
        synced = self._sync_batch(model)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Graph Sync Complete'),
                'message': _('%s: %d nodes synced') % (self.graph_label, synced),
                'type': 'success',
                'sticky': False,
            },
        }

    def _sync_all(self):
        """Sync all active definitions. Returns the contract shape.

        One object row per definition (cron-task-result-ai D3), not per
        record: a definition syncs thousands of records, and a row per
        record would be thousands of rows per run. `res_id=0` means "the
        row describes a model, not one object" — the count travels in
        `detail`.

        A definition that raises is reported as `role='failed'` with the
        error text (D4). The run stays `ok` — the failure is isolated per
        definition, and the remaining definitions must still be synced.
        What was wrong before was the SILENCE, not the isolation.
        """
        objects = []
        synced_total = 0
        failed = 0
        for defn in self.search([('active', '=', True)]):
            model_name = defn.model_id.model
            try:
                model = self.env.get(model_name)
                if model is None:
                    raise UserError(_(
                        "Model %s not found") % model_name)
                synced = defn._sync_batch(model)
                synced_total += synced
                objects.append({
                    'model': model_name, 'id': 0, 'role': 'updated',
                    'detail': '%d synced' % synced,
                })
            except Exception as e:
                # ROLLBACK BEFORE TOUCHING THE ORM AGAIN.
                #
                # The failing statement (a cypher() call) leaves the
                # transaction aborted. Reading `defn.graph_label` or
                # writing `last_error` on an aborted transaction raises
                # InFailedSqlTransaction — so the error handler itself
                # crashed, and the log line meant to explain the failure
                # became a second, unrelated traceback.
                #
                # Verified on dms 2026-11-10:
                #   ai_graph_node.py:304  -> cypher failed
                #   ai_graph_node.py:385  -> logging the failure crashed
                #   cron_task.py:699      -> recording it crashed too
                # Three tracebacks for one root cause, none naming it.
                # Ingen cr.rollback() — se kommentaren i _sync_batch.
                # Transaktionen är redan återställd av sparpunkten runt
                # anropet; en rollback här river anroparens transaktion.
                _logger.error("Sync failed for %s: %s", defn.graph_label, e)
                # `last_error` sätts fortfarande — UI:t och `_graph_health()`
                # läser den. Raden är körningshistoriken, fältet är
                # definitionens nuläge: två konsumenter, samma källa.
                defn.write({'last_error': str(e)})
                failed += 1
                objects.append({
                    'model': model_name, 'id': 0, 'role': 'failed',
                    'detail': str(e),
                })
        return {
            'result': {'count': synced_total, 'failed': failed},
            'objects': objects,
        }


class GraphExecutor(models.Model):
    """Abstract model providing cypher() execution against AGE graph."""
    _name = 'graph.executor'
    _description = 'Graph Executor'
    _abstract = True

    # ── GIN-index på grafens properties (graph-sync-cadence D0) ──────────
    #
    # Mätt 2026-12-16: `EXPLAIN MATCH (n:OdooPartner {id: 123}) RETURN n`
    # gav `Seq Scan on "OdooPartner" — Filter: (properties @>
    # '{"id": 123}'::agtype)`. `enable_seqscan = off` ändrade inte planen —
    # det fanns inget index att välja. `pg_indexes` för `odoo_mind` hade
    # bara `_ag_label_vertex_pkey` / `_ag_label_edge_pkey` (på id).
    #
    # Varje MATCH läste alltså hela tabellen (46 ms MailMessage, 99 ms
    # OdooPartner) — 43 miljarder lästa rader på 18 000 noder. Sex batchar
    # föll på `statement_timeout` och föll tillbaka på ett anrop per rad.
    #
    # AGE 1.6 har `gin_agtype_ops` med operatorn `@>` (verifierat i
    # pg_amop) — och `MATCH (n {id: X})` är exakt `properties @> '{"id": X}'`.
    # En GIN-index på `properties` gör svepet till en indexsökning.
    #
    # Indexet skapas här (idempotent, per label) i stället för i en
    # migration: `_auto_init` körs vid varje modulinladdning, följer med när
    # en ny definition aktiveras, och kan inte glömmas.
    _GRAPH_SCHEMA = 'odoo_mind'

    @api.model
    def _auto_init(self):
        res = super()._auto_init()
        self._ensure_graph_indexes()
        return res

    @api.model
    def _ensure_graph_indexes(self):
        """Skapa GIN-index på grafens `properties` (idempotent).

        En per aktiv `graph.node.definition` (label) som saknar ett, plus
        `start_id`/`end_id` på kanttabellerna (kantsökning är också en
        tabelläsning utan index).

        Varje DDL ligger i en SAVEPOINT: en tabell som inte finns än (en
        definition skapad men aldrig synkad) eller en roll utan rättighet
        får inte förgifta transaktionen och stoppa hela modulinladdningen.
        """
        cr = self.env.cr
        schema = self._GRAPH_SCHEMA

        def _q(name):
            return '"%s"' % name.replace('"', '""')

        def _run(sql, label):
            cr.execute('SAVEPOINT graph_index')
            try:
                cr.execute(sql)
                cr.execute('RELEASE SAVEPOINT graph_index')
                return True
            except Exception as e:
                cr.execute('ROLLBACK TO SAVEPOINT graph_index')
                # DEBUG, inte WARNING: en definition kan finnas innan
                # tabellen gör det (skapad men aldrig synkad). Det är
                # normalt och ska inte se ut som ett fel i varje laddning.
                _logger.debug(
                    'graph index skipped for %s: %s', label, e)
                return False

        # 1. Nodtabeller: properties @> '{"id": X}' — en per label.
        try:
            cr.execute(
                "SELECT DISTINCT graph_label FROM graph_node_definition")
            labels = [r[0] for r in cr.fetchall() if r[0]]
        except Exception:
            labels = []
        for label in labels:
            idx = 'graph_%s_properties_gin' % re.sub(
                r'[^a-z0-9_]', '_', label.lower())
            _run(
                'CREATE INDEX IF NOT EXISTS %s ON %s.%s '
                'USING gin (properties ag_catalog.gin_agtype_ops)'
                % (_q(idx), _q(schema), _q(label)), label)

        # 2. Kanttabeller: start_id / end_id.
        for table in ('SENT_BY', 'BELONGS_TO'):
            for col in ('start_id', 'end_id'):
                idx = 'graph_%s_%s_idx' % (table.lower(), col)
                _run(
                    'CREATE INDEX IF NOT EXISTS %s ON %s.%s (%s)'
                    % (_q(idx), _q(schema), _q(table), _q(col)),
                    '%s.%s' % (table, col))

    @api.model
    def _load_age_extension(self):
        """Ladda AGE-biblioteket i den här sessionen (``LOAD 'age'``).

        Fällan (2026-11-09): ``ag_catalog.cypher()`` svarar
        ``unhandled cypher(cstring) function call`` om AGE:s bibliotek inte
        är laddat i sessionen — även när extensionen finns, grafen finns och
        ``search_path`` innehåller ``ag_catalog``. Verifierat manuellt:

            SET search_path = ag_catalog, public;
            SELECT * FROM ag_catalog.cypher('odoo_mind', $$ RETURN 1 $$);
            -- ERROR:  unhandled cypher(cstring) function call

            LOAD 'age';                       -- ← den här raden krävs
            SET search_path = ag_catalog, public;
            SELECT * FROM ag_catalog.cypher('odoo_mind', $$ RETURN 1 $$);
            -- 1

        ``LOAD`` är sessionslokalt och billigt när biblioteket inte redan är
        preloadat — men **onödigt och skadligt** när det är det.

        MÄTT 2026-11-12 på ``ledningssystem``: ``age`` ligger i
        ``shared_preload_libraries``. Då FUNGERAR ``cypher()`` utan ``LOAD``
        — det gamla felet ``unhandled cypher(cstring)`` kom aldrig:

            SET search_path = ag_catalog, public;
            SELECT * FROM ag_catalog.cypher('odoo_mind', $$ RETURN 1 $$)
              AS (result agtype);
            -- 1

        Men app-rollen (``ledningssystem``, icke-superuser) får
        ``access to library "age" is not allowed``. Varje ``cypher()``-anrop
        tog då den dyra vägen genom savepoint + nekat LOAD + ROLLBACK TO —
        och eftersom ``cypher()`` anropas tusentals gånger under en
        OKF-indexering hölls transaktionen öppen i minuter. Det var den som
        höll radlåset som gav ``canceling statement due to lock timeout`` i
        ``alert_count_backfill`` och de andra (mätt 2026-11-12).

        Därför: **läs av om ett LOAD behövs innan vi försöker.** Är
        biblioteket preloadat hoppar vi över — det är både snabbare och
        undviker det nekade LOAD som förgiftade transaktionen.
        """
        # KORT VÄG: är `age` preloadat behövs inget LOAD alls.
        #
        # Mätt 2026-11-12: på `ledningssystem` ligger age i
        # shared_preload_libraries, och `cypher()` fungerar rakt av. Att ändå
        # försöka LOAD kostade en savepoint + ett nekat anrop + en rollback
        # PER cypher()-anrop, tusentals gånger under en indexering.
        #
        # `SET LOCAL` används inte här — det här är bara en läsning.
        #
        # FÄLLAN (fixad 2026-12-03): probe:n läste `pg_settings`, men den
        # vyn FILTRERAS PER ROLL. Utan `pg_read_all_settings` syns raden
        # inte alls — frågan returnerar noll rader, inte ett fel:
        #
        #     SET ROLE account18;
        #     SELECT count(*) FROM pg_settings
        #      WHERE name = 'shared_preload_libraries';
        #     -> 0
        #
        # `fetchone()` gav då None, koden trodde att `age` inte var
        # preloadat och föll igenom till `LOAD 'age'`, som nekas för en
        # icke-superuser. Kommentaren här påstod att den vägen var "den
        # gamla, fungerande" — den fungerar bara för superuser eller när
        # `age.so` ligger i `$libdir/plugins/`.
        #
        # Mätt på account18: 163 000 fel på två dygn, ~80 000 per dygn, från
        # `Cron: Tick (5 min)` som försökte skapa graf-kanter och nekades
        # varje gång.
        #
        # `current_setting()` hade varit det naturliga svaret, men den
        # kräver SAMMA rollrättighet:
        #
        #     SET ROLE account18;
        #     SELECT current_setting('shared_preload_libraries');
        #     -> ERROR: permission denied to examine
        #        "shared_preload_libraries"
        #
        # Så den enda fråga som går att ställa utan särskilda rättigheter
        # är den som faktiskt spelar roll: FUNGERAR cypher()? Testa den i
        # en savepoint. Går den igenom är biblioteket laddat och vi behöver
        # inget LOAD; går den inte igenom får LOAD-vägen försöka.
        #
        # Verifierat på account18 utan pg_read_all_settings:
        #
        #     SET ROLE account18;
        #     SET search_path = ag_catalog, public;
        #     SELECT * FROM ag_catalog.cypher('odoo_mind', $$ RETURN 1 $$)
        #       AS (r agtype);
        #     -> 1                                  (inga särskilda rättigheter)
        #
        # ── Cachen (graph-sync-cost 2.1–2.2) ────────────────────────────
        # Svaret är en egenskap hos SESSIONEN (är AGE laddat?), inte hos
        # anropet. Att proba en gång per Cypher-anrop gav 36 566 probar i en
        # enda synk (738 642 ms för 18 285 poster, cron.task.log 169437).
        #
        # Mätt 2026-12-15: proben kostar 0,3 ms/anrop — 11 s av 738. Inte
        # den stora posten (den är 36 566 anrop i stället för ~80), men
        # gratis att spara.
        #
        # Nyckeln är CURSORN: en ny cursor = ny transaktion = ny session =
        # proba igen. En modulnivå-flagga hade varit fel — två samtidiga
        # sessioner kan ha olika roll (superuser vs app-roll), och den ena
        # kan tillåtas LOAD där den andra nekas.
        #
        # `False` = "probat, AGE är inte laddat" — då hoppar vi proben och
        # går direkt till LOAD-vägen. LOAD kan lyckas för en superuser även
        # om proben nekades, och det är bara den som får försöka en gång per
        # transaktion. Att hoppa över LOAD också vore att påstå att AGE
        # aldrig kan bli tillgängligt.
        probe_cache = getattr(self.env.cr, '_age_probed', None)
        if probe_cache is True:
            return True

        if probe_cache is None:
            try:
                self.env.cr.execute("SAVEPOINT age_probe")
                try:
                    self.env.cr.execute(
                        "SET LOCAL search_path = ag_catalog, public")
                    self.env.cr.execute(
                        "SELECT * FROM ag_catalog.cypher('odoo_mind', "
                        "$$ RETURN 1 $$) AS (r agtype)")
                    self.env.cr.execute("RELEASE SAVEPOINT age_probe")
                    self.env.cr._age_probed = True
                    return True
                except Exception:  # noqa: BLE001
                    self.env.cr.execute("ROLLBACK TO SAVEPOINT age_probe")
                    self.env.cr.execute("RELEASE SAVEPOINT age_probe")
                    # Även ett NEKAT probe är ett svar: AGE är inte
                    # tillgängligt i den här sessionen. Därför `None` →
                    # `False` — proben görs INTE om nästa anrop. LOAD-vägen
                    # nedan får dock fortfarande försöka.
                    self.env.cr._age_probed = False
            except Exception:  # noqa: BLE001 — probe får aldrig fälla anropet
                # Savepointen själv gick inte att sätta — transaktionen kan
                # redan vara förgiftad. Låt LOAD-vägen nedan hantera det.
                pass

        # EGEN SPARPUNKT. Anroparen har redan en (`graph_executor`), men
        # den här metoden får inte lämna en förgiftad transaktion efter
        # sig: PostgreSQL tillåter inga kommandon alls efter ett nekat
        # LOAD, inte ens ROLLBACK TO. Utan sparpunkten här dog hela
        # installationen på en graf som bara skulle ha degraderat
        # (mätt 2026-11-10).
        #
        # GRINDEN: `_age_load_failed` betyder att LOAD redan nekats i den
        # här sessionen — då är ett nytt försök bara en savepoint + ett
        # garanterat nekat anrop. Samma svar en gång per transaktion räcker.
        if getattr(self.env.cr, '_age_load_failed', False):
            return False
        try:
            self.env.cr.execute("SAVEPOINT age_load")
            try:
                self.env.cr.execute("LOAD 'age'")
                self.env.cr.execute("RELEASE SAVEPOINT age_load")
                # LOAD lyckades (superuser-rollen) — AGE är laddat nu.
                # Utan den här raden stannade `_age_probed` på False från
                # den misslyckade proben, och nästa anrop hoppade över
                # både probe och LOAD och trodde att AGE saknades.
                self.env.cr._age_probed = True
            except Exception:
                self.env.cr.execute("ROLLBACK TO SAVEPOINT age_load")
                self.env.cr.execute("RELEASE SAVEPOINT age_load")
                self.env.cr._age_load_failed = True
        except Exception:
            # ROLLBACK IS MANDATORY, not defensive.
            #
            # A failed statement inside a transaction leaves PostgreSQL in
            # "current transaction is aborted": every later statement returns
            # that same error until someone rolls back. Without this line the
            # own caller — ``cypher()`` right below — fails with a message
            # about an aborted transaction instead of about AGE, and so does
            # every unrelated query in the same unit of work.
            #
            # Verified on dms 2026-11-10. AGE 1.6 refuses LOAD for a
            # non-superuser role ("access to library 'age' is not allowed"),
            # so this path is the NORMAL one there, not an edge case:
            #
            #   LOAD 'age'                     -> ERROR (swallowed)
            #   SET LOCAL search_path = ...    -> ERROR: transaction is aborted
            #   ... every later statement      -> same
            #   env.cr.commit()                -> "Failed to load registry"
            #
            # The whole database installation died on a missing rollback.
            #
            # The savepoint is what makes the rollback possible without
            # discarding the caller's work: with it, only this statement is
            # undone.
            # FIXED 2026-11-10: this used to be a plain rollback(), which
            # rolls back the WHOLE transaction — including the savepoint
            # `cypher()` had already created. The next statement then said
            #   UserError: Graph query failed: savepoint "graph_executor"
            #   does not exist
            # so every cypher() call failed for a second, unrelated reason.
            #
            # cypher() calls this method INSIDE `SAVEPOINT graph_executor`,
            # so that is the level to roll back to. ROLLBACK TO SAVEPOINT
            # undoes only the failed LOAD and leaves the savepoint usable.
            # With no savepoint (a direct call) the plain rollback is the
            # only option — hence the check.
            try:
                self.env.cr.execute("ROLLBACK TO SAVEPOINT graph_executor")
            except Exception:
                # Fallbacken får INTE vara en naken rollback() (fix
                # 2026-11-11): i ett test äger TransactionCase
                # transaktionen, och en rollback fäller hela sviten med
                # "forbidden to call rollback() in a test". Utan sparpunkt
                # finns inget att rulla tillbaka till — då är det ärliga
                # svaret att låta felet stå kvar och rapporteras, inte att
                # riva anroparens transaktion.
                _logger.debug(
                    'LOAD age failed outside a savepoint; leaving the '
                    'transaction as is')

    @api.model
    def cypher(self, query, read_only=True, timeout=10):
        """Execute a Cypher query against the odoo_mind AGE graph.

        Args:
            query: Cypher query string (e.g. "MATCH (n) RETURN n LIMIT 10").
            read_only: If True, block CREATE/MERGE/DELETE/SET statements.
            timeout: Query timeout in seconds.

        Returns:
            List of dicts with query results.

        Raises:
            UserError: If query contains write operations when read_only=True.
        """
        if read_only:
            self._validate_read_only(query)

        self._refuse_unlabelled_match(query)

        # Escape single quotes for Cypher
        # Use dollar-quoting with a unique tag to avoid collisions
        import uuid
        tag = 'c_' + uuid.uuid4().hex[:8]
        sql = (
            "SELECT * FROM ag_catalog.cypher('odoo_mind', $"
            + tag + "$ " + query + " $" + tag + "$) "
            + "AS result (r ag_catalog.agtype)"
        )
        try:
            # Use savepoint to avoid aborting the entire transaction on error
            self.env.cr.execute("SAVEPOINT graph_executor")
            # `LOAD 'age'` MÅSTE ligga innanför savepointet.
            #
            # FYND 2026-11-10: den låg utanför, och `_load_age_extension()`
            # sväljer felet med `except Exception: pass`. Det räddar Python
            # — men inte TRANSAKTIONEN. När PostgreSQL nekar LOAD ("access
            # to library "age" is not allowed", t.ex. på en roll utan
            # superuser) är transaktionen redan förgiftad, och varje
            # efterföljande kommando svarar "current transaction is
            # aborted". Följden var att SAVEPOINT-anropet i sig föll, att
            # ROLLBACK TO aldrig nåddes, och att HELA installationen dog på
            # en graf som bara skulle ha degraderat.
            #
            # Innanför savepointet kostar ett nekat LOAD bara en rollback
            # till sparpunkten — precis den degradering som var avsedd.
            self._load_age_extension()
            # AGE:s operatorer (@>, som MERGE/SET/DELETE och
            # property-matchning använder) är OQUALIFICERADE inuti
            # Cypher-kroppen. Utan ag_catalog i search_path resolvas de
            # inte → "operator does not exist: ag_catalog.agtype @>
            # ag_catalog.agtype". SET LOCAL är transaktionslokalt och
            # läcker inte i anslutningspoolen.
            self.env.cr.execute(
                "SET LOCAL search_path = ag_catalog, public")
            self.env.cr.execute(f"SET LOCAL statement_timeout = {timeout * 1000}")
            try:
                self.env.cr.execute(sql)
                rows = self.env.cr.fetchall()
                self.env.cr.execute("RELEASE SAVEPOINT graph_executor")
            except Exception:
                self.env.cr.execute("ROLLBACK TO SAVEPOINT graph_executor")
                self.env.cr.execute("RELEASE SAVEPOINT graph_executor")
                raise
            # Parse agtype results
            import json as json_mod
            results = []
            for row in rows:
                for cell in row:
                    try:
                        val = json_mod.loads(str(cell))
                        results.append(val)
                    except (json_mod.JSONDecodeError, TypeError):
                        results.append(str(cell))
            return results
        except Exception as e:
            _logger.error("Cypher query failed: %s\nQuery: %s", e, query[:200])
            raise UserError(_("Graph query failed: %s") % str(e))

    def _refuse_unlabelled_match(self, query):
        """Neka `MATCH (n)` utan label — den kraschar PostgreSQL.

        FYND 2026-11-11 (luke18):

            SELECT * FROM ag_catalog.cypher('odoo_mind',
                $$ MATCH (n) RETURN count(n) AS cnt $$)

        dödade servern med **signal 11 (segmentation fault)**. Fem gånger
        på en timme, varje gång med samma fråga i DETAIL-raden. Varje
        krasch tog 4–8 minuters recovery för 22 GB databas.

        En label-lös MATCH tvingar AGE att skanna hela grafen utan index.
        Med 4338 noder i `odoo_mind` faller den i C-lagret — inte som ett
        SQL-fel, utan som en processdöd. Det går inte att fånga med
        try/except; servern är borta innan Python ser svaret.

        Därför nekas frågan HÄR, före `cr.execute`. Ett felmeddelande i
        Odoo är oändligt mycket billigare än en kraschad databas.

        Rätt fråga är label-bunden:
            MATCH (n:OdooPartner) RETURN count(n)
        """
        import re as _re
        # MATCH följt av en nod utan kolon-typ: (n) eller (n {prop: 1})
        #
        # FÄLLAN (fixad 2026-12-05): vakten läste RÅ fråga, inklusive
        # strängliteraler. Ett mail med "match" i ämnet gjorde att
        # `_upsert_node` avvisade sin egen giltiga MERGE:
        #
        #     MERGE (n:MailMessage {id: 20888})
        #     SET n.name = 'You have been assigned to feat(3way-match): ...'
        #
        # `\bMATCH\b` (skiftlägesokänsligt) träffade ordet i ämnesraden,
        # och parentesen i `(18.0.1.0.0 -> 18.0.1.1.0)` lästes som ett
        # nodmönster utan label. Resultat: 2 av 12 648 MailMessage-poster
        # "misslyckades" vid varje synk, `last_error` sattes på
        # definitionen och Zabbix larmade — trots att ingen fråga någonsin
        # var trasig. Samma ämne som innehöll `MATCH` gav dessutom en
        # falsk träff mitt i ett fältnamn.
        #
        # Därför läses bara STRUKTUREN: literaler och kommentarer skalas
        # bort först. Skyddet mot verkligt label-lösa frågor är oförändrat
        # — de finns kvar i strukturen.
        #
        # FÄLLAN (fixad 2026-12-03): stopplistan saknade MERGE. En fråga som
        #
        #     MATCH (source:OdooPartner {id: 1})
        #     MATCH (target:Company {id: 1})
        #     MERGE (source)-[:BELONGS_TO]->(target)
        #
        # lät regexen fortsätta förbi MERGE in i `(source)-[...]->(target)`,
        # där noderna med flit är label-lösa (de refererar redan bundna
        # variabler). Varje kant-skapande avvisades därför som "noder utan
        # label" — grafen fick noder men inga relationer, och varningen
        # loggades varje synk.
        #
        # MERGE, REMOVE, WITH, UNWIND och CALL avslutar alla ett MATCH-block
        # på samma sätt som RETURN och WHERE. Stopplistan måste räkna upp
        # dem, annars läses deras nodmönster som en del av MATCH.
        _CLAUSE_END = (
            r'\bRETURN\b|\bWHERE\b|\bSET\b|\bDELETE\b|\bCREATE\b|'
            r'\bMERGE\b|\bREMOVE\b|\bWITH\b|\bUNWIND\b|\bCALL\b|'
            r'\bOPTIONAL\b|$'
        )
        for m in _re.finditer(
                r'\bMATCH\b(.*?)(?=' + _CLAUSE_END + ')',
                _cypher_structure(query), _re.I | _re.S):
            body = m.group(1)
            for node in _re.finditer(r'\(\s*(\w+)?\s*([^)]*)\)', body):
                var, rest = node.group(1) or '', node.group(2)
                if ':' in rest.split('{')[0]:
                    continue  # har label — ok
                if not var and not rest.strip():
                    continue  # () — anonym, men inte vårt mönster
                raise UserError(_(
                    "Cypher-frågan matchar noder utan label, vilket "
                    "kraschar databasen (Apache AGE segfault). "
                    "Ange en label, t.ex. MATCH (n:OdooPartner)."))

    @api.model
    def cypher_write(self, query):
        """Execute a Cypher write query (CREATE/MERGE/DELETE/SET).

        Only callable from trusted code (cron, hooks, bridge modules).
        Not exposed to AI agents.
        """
        return self.cypher(query, read_only=False)

    @api.model
    def _validate_read_only(self, query):
        """Validate that a Cypher query is read-only.

        Blocks: CREATE, MERGE, DELETE, SET, REMOVE, LOAD, INSERT, UPDATE
        Allows: MATCH, RETURN, WHERE, OPTIONAL MATCH, WITH, ORDER BY,
                LIMIT, SKIP, UNWIND, CALL (for function calls)
        """
        import re
        # Strip comments and string literals before checking
        clean = re.sub(r'//.*', '', query)
        clean = re.sub(r"'[^']*'", '', clean)
        clean = re.sub(r'"[^"]*"', '', clean)

        write_keywords = [
            r'\bCREATE\b', r'\bMERGE\b', r'\bDELETE\b',
            r'\bSET\b', r'\bREMOVE\b', r'\bLOAD\b',
            r'\bINSERT\b', r'\bUPDATE\b',
        ]
        for kw in write_keywords:
            if re.search(kw, clean, re.IGNORECASE):
                raise UserError(_(
                    "Write operations are not allowed in graph queries. "
                    "Found: %s") % kw.strip('\\b'))

    @api.model
    def is_age_available(self):
        """Check if AGE extension is installed and the graph is usable.

        OBS: vi testar INTE med `SELECT 1 FROM ag_catalog.ag_graph`.
        ag_catalog ägs av postgres-superusern, så en vanlig Odoo-roll
        (app-rollen) får `permission denied` på den tabellen — även när
        AGE är installerat och grafen fungerar. Det gjorde att den här
        metoden returnerade False på ett fullt fungerande system, och
        graph_query svarade "AGE may not be installed".

        I stället kör vi en minimal cypher() mot grafen — exakt den väg
        anroparen sedan använder. Fungerar den är grafen användbar.
        """
        try:
            self.env.cr.execute("""
                SELECT 1 FROM pg_extension WHERE extname = 'age'
            """)
            if not self.env.cr.fetchone():
                return False
            # SAVEPOINT: ett fel här får inte förgifta transaktionen
            # (samma mönster som cypher() nedan).
            self.env.cr.execute("SAVEPOINT age_available")
            try:
                self._load_age_extension()
                self.env.cr.execute("""
                    SELECT * FROM ag_catalog.cypher('odoo_mind', $$ RETURN 1 $$)
                    AS (x ag_catalog.agtype)
                """)
                ok = self.env.cr.fetchone() is not None
                self.env.cr.execute("RELEASE SAVEPOINT age_available")
                return ok
            except Exception:
                self.env.cr.execute("ROLLBACK TO SAVEPOINT age_available")
                return False
        except Exception:
            return False
