# -*- coding: utf-8 -*-
"""Tests for graph executor and read-only validation."""

import json
from datetime import timedelta

from odoo import fields
from odoo.tests.common import TransactionCase
from odoo.exceptions import UserError


class TestGraphExecutor(TransactionCase):
    """Test graph.executor cypher() method."""

    def setUp(self):
        super().setUp()
        self.executor = self.env['graph.executor']

    def test_read_only_validation_blocks_create(self):
        """CREATE should be blocked by read-only validation."""
        with self.assertRaises(UserError):
            self.executor._validate_read_only("CREATE (n:TestNode {id: 1})")

    def test_read_only_validation_blocks_merge(self):
        """MERGE should be blocked."""
        with self.assertRaises(UserError):
            self.executor._validate_read_only("MERGE (n:OdooPartner {id: 1})")

    def test_read_only_validation_blocks_delete(self):
        """DELETE should be blocked."""
        with self.assertRaises(UserError):
            self.executor._validate_read_only("MATCH (n) DELETE n")

    def test_read_only_validation_blocks_set(self):
        """SET should be blocked."""
        with self.assertRaises(UserError):
            self.executor._validate_read_only("MATCH (n) SET n.name = 'test'")

    def test_read_only_validation_allows_match(self):
        """MATCH...RETURN should pass validation."""
        try:
            self.executor._validate_read_only(
                "MATCH (p:OdooPartner {id: 42}) RETURN p.name, p.email")
        except UserError:
            self.fail("MATCH query should pass read-only validation")

    def test_read_only_validation_allows_complex(self):
        """Complex read-only queries should pass."""
        query = """
            MATCH (p:OdooPartner)-[:HAS_CONTACT]->(person)
            WHERE person.email CONTAINS 'vertel'
            RETURN p.name, person.email
            ORDER BY p.name
            LIMIT 10
        """
        try:
            self.executor._validate_read_only(query)
        except UserError:
            self.fail("Complex MATCH query should pass validation")

    def test_graph_query_tool_handler(self):
        """graph_query-verktyget ska hantera både fungerande och saknad AGE.

        Tidigare antog testet att AGE aldrig är installerat
        (`assertIn('"error"', result)`) — vilket dolde att grafen var tom
        och skrivvägen trasig. Nu accepteras båda utfallen, så testet inte
        låser fast ett trasigt läge.
        """
        from ..core.tools import _tool_graph_query
        import asyncio
        result = asyncio.run(
            _tool_graph_query(self.env, query="MATCH (n) RETURN n LIMIT 1"))
        # Antingen ett fel (AGE saknas) eller giltigt JSON-svar.
        self.assertTrue(
            '"error"' in result or '[' in result or '{' in result,
            'graph_query ska ge ett JSON-svar eller ett fel — inte kasta')


class TestGraphWritePath(TransactionCase):
    """odoo-mind-graph-write-path: search_path, ärlig felrapportering, cron.

    Verifierat 2026-10-05: grafen var tom, last_sync=NULL på alla
    definitioner, ingen cron. Rotorsak: ag_catalog saknades i search_path.
    """

    def setUp(self):
        super().setUp()
        self.executor = self.env['graph.executor']
        self.Def = self.env['graph.node.definition']

    # Testnoderna lever i ett BEFINTLIGT label (OdooPartner), inte i egna
    # Probe*-labels.
    #
    # FYND 2026-11-11 (luke18): `CREATE (n:ProbeWp ...)` — en label som
    # inte finns i grafen — fick Apache AGE att skapa en ny tabell mitt i
    # satsen, och servern dog med signal 11. Varje sådan krasch kostade
    # 4–8 minuters recovery på en 22 GB databas. Ett test får aldrig
    # kunna döda databasen det kör mot.
    #
    # MERGE mot ett label som redan finns rör bara en tabell som bevisligen
    # fungerar. Testet mäter detsamma — att en skrivning persisteras och
    # kan läsas tillbaka — utan att röra katalogen.
    PROBE_ID = 900001

    def _age_available(self):
        """AGE är användbart bara om det går att LÄSA *och* SKRIVA.

        Läskontrollen ensam var värdelös: `RETURN 1` svarar även när
        skrivvägen är trasig, så testerna fortsatte in i en segfault i
        stället för att hoppa över.
        """
        try:
            self.executor.cypher('RETURN 1', read_only=True)
            self.executor.cypher_write(
                "MERGE (n:OdooPartner {id: %d})" % self.PROBE_ID)
            self.executor.cypher_write(
                "MATCH (n:OdooPartner {id: %d}) DETACH DELETE n"
                % self.PROBE_ID)
            return True
        except Exception:
            return False

    def test_search_path_makes_property_write_work(self):
        """Kärnan: property-matchad skrivning (SET) måste persisteras."""
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        pid = self.PROBE_ID
        self.executor.cypher_write(
            "MERGE (n:OdooPartner {id: %d})" % pid)
        self.executor.cypher_write(
            "MATCH (n:OdooPartner {id: %d}) SET n.v = 42" % pid)
        res = self.executor.cypher(
            "MATCH (n:OdooPartner {id: %d}) RETURN n.v" % pid,
            read_only=True)
        self.assertEqual(res, [42])
        self.executor.cypher_write(
            "MATCH (n:OdooPartner {id: %d}) DETACH DELETE n" % pid)

    def test_merge_creates_edge_without_duplicate(self):
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        a, b = self.PROBE_ID, self.PROBE_ID + 1
        self.executor.cypher_write("MERGE (a:OdooPartner {id: %d})" % a)
        self.executor.cypher_write("MERGE (b:OdooPartner {id: %d})" % b)
        for _ in range(2):
            self.executor.cypher_write(
                "MATCH (a:OdooPartner {id: %d}) "
                "MATCH (b:OdooPartner {id: %d}) "
                "MERGE (a)-[:BELONGS_TO]->(b)" % (a, b))
        res = self.executor.cypher(
            "MATCH (a:OdooPartner {id: %d})-[:BELONGS_TO]->(b) "
            "RETURN count(b)" % a, read_only=True)
        self.assertEqual(res, [1], 'MERGE ska inte dubbla kanten')
        self.executor.cypher_write(
            "MATCH (a:OdooPartner {id: %d}) DETACH DELETE a" % a)
        self.executor.cypher_write(
            "MATCH (b:OdooPartner {id: %d}) DETACH DELETE b" % b)

    def test_delete_removes_node(self):
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        pid = self.PROBE_ID + 3
        self.executor.cypher_write("MERGE (n:OdooPartner {id: %d})" % pid)
        self.executor.cypher_write(
            "MATCH (n:OdooPartner {id: %d}) DETACH DELETE n" % pid)
        res = self.executor.cypher(
            "MATCH (n:OdooPartner {id: %d}) RETURN count(n)" % pid,
            read_only=True)
        self.assertEqual(res, [0])

    def test_read_unchanged(self):
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        res = self.executor.cypher('RETURN 1', read_only=True)
        self.assertEqual(res, [1])

    def test_upsert_actually_creates_node(self):
        """Femte rotorsaken: MATCH...SET mot en icke-existerande nod är en
        TYST no-op (0 rader, inget fel) — så den gamla fallbacken till
        CREATE nåddes aldrig och synken rapporterade 'synced' med 0 noder.
        MERGE skapar noden på riktigt.
        """
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        defn = self.Def.search([('active', '=', True)], limit=1)
        if not defn:
            self.skipTest('Inga graf-definitioner')
        partner = self.env['res.partner'].search([], limit=1)
        if not partner:
            self.skipTest('Inga partners')
        # Städa eventuell rest.
        self.executor.cypher_write(
            "MATCH (n:OdooPartner {id: %d}) DETACH DELETE n" % partner.id)
        before = self.executor.cypher(
            "MATCH (n:OdooPartner) RETURN count(n)", read_only=True)
        # Använd _upsert_node mot en temporär definition.
        tmp = defn.copy({'graph_label': 'OdooPartner'})
        try:
            tmp._upsert_node(partner)
            after = self.executor.cypher(
                "MATCH (n:OdooPartner) RETURN count(n)", read_only=True)
            self.assertGreater(
                after[0], before[0],
                '_upsert_node måste skapa noden (inte tyst no-op)')
            # Idempotent: en andra körning ger ingen dubblett.
            tmp._upsert_node(partner)
            again = self.executor.cypher(
                "MATCH (n:OdooPartner) RETURN count(n)", read_only=True)
            self.assertEqual(again[0], after[0], 'MERGE ska vara idempotent')
        finally:
            self.executor.cypher_write(
                "MATCH (n:OdooPartner) DETACH DELETE n")
            tmp.unlink()

    def test_sync_batch_sets_last_error_on_failure(self):
        """Trasig skrivväg får inte se ut som en tom men frisk graf."""
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        defn = self.Def.search([('active', '=', True)], limit=1)
        if not defn:
            self.skipTest('Inga graf-definitioner')
        # Tvinga ett äkta Cypher-fel: ett label med mellanslag ger
        # syntax error i varje _upsert_node → varje record misslyckas.
        original_label = defn.graph_label
        defn.write({'graph_label': 'Bad Label'})
        try:
            defn._sync_batch(self.env['res.users'])
        finally:
            defn.write({'graph_label': original_label})
        self.assertTrue(
            defn.last_error,
            'last_error ska sättas när records misslyckas')
        self.assertFalse(defn.is_healthy)

    def test_health_distinguishes_empty_from_broken(self):
        """Tom men frisk graf = healthy; last_error = inte healthy."""
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        health = self.Def._graph_health()
        self.assertIn('healthy', health)
        self.assertIn('failing', health)
        # En definition med last_error räknas som felande.
        defn = self.Def.search([('active', '=', True)], limit=1)
        if defn:
            defn.write({'last_error': 'simulerat'})
            health = self.Def._graph_health()
            self.assertGreaterEqual(health['failing'], 1)
            self.assertFalse(health['healthy'])

    def test_ensure_graph_cron_idempotent(self):
        from odoo.addons.ai_agent_core.hooks import _ensure_graph_cron
        task1 = _ensure_graph_cron(self.env)
        self.assertTrue(task1, 'cron.task ska skapas/finnas')
        task2 = _ensure_graph_cron(self.env)
        self.assertEqual(task1.id, task2.id, 'ingen dubblett')
        # Jobbet är en cron.task, aldrig en ir.cron — en ir.cron som skrivs
        # vid modulladdning kan inte uppdateras medan jobbet kör.
        self.assertEqual(task1._name, 'cron.task')
        self.assertEqual(task1.technical_name, 'ai_graph_sync')
        count = self.env['cron.task'].sudo().search_count([
            ('technical_name', '=', 'ai_graph_sync')])
        self.assertEqual(count, 1)


class TestGraphPartnerEdges(TransactionCase):
    """graph-partner-edges: res.users-mål löses upp till sin partner.

    `res.users` är samma objekt som `res.partner` (_inherits via
    partner_id), men deras `id` skiljer sig. En edge mot :User skapades
    aldrig (ingen noddefinition), och `{id: user_id}` skulle matcha fel
    nod även med rätt label. Mätt i luke18 2026-10-07:
    res_users.id = res_partner.id i 0 av 7 fall.
    """

    def setUp(self):
        super().setUp()
        self.Def = self.env['graph.node.definition']
        self.executor = self.env['graph.executor']

    def _age_available(self):
        try:
            self.executor.cypher('RETURN 1', read_only=True)
            return True
        except Exception:
            return False

    def test_target_id_via_resolves_user_to_partner(self):
        """En edge med target_id_via löser res.users → partner_id."""
        if not self._age_available():
            self.skipTest('AGE ej användbar i denna miljö')
        user = self.env['res.users'].search([('login', '!=', '__system__')],
                                            limit=1)
        if not user or not user.partner_id:
            self.skipTest('Ingen användare med partner')
        src = self.env['res.partner'].search([], limit=1)
        if not src:
            self.skipTest('Ingen partner')
        defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'OdooPartner',
            'name_field': 'name',
            'edge_definitions': json.dumps([{
                'type': 'VIA_REL',
                'target_label': 'OdooPartner',
                'target_id_field': 'user_id',
                'target_id_via': 'partner_id',
            }]),
        })
        try:
            self.executor.cypher_write(
                "MERGE (n:OdooPartner {id: %d})" % src.id)
            # Målnoden måste finnas — _create_edges gör MATCH mot den.
            self.executor.cypher_write(
                "MERGE (p:OdooPartner {id: %d})" % user.partner_id.id)

            class _Fake:
                pass
            fake = _Fake()
            fake.id = src.id
            fake.user_id = user
            defn._create_edges(fake)
            res = self.executor.cypher(
                "MATCH (n:OdooPartner {id: %d})-[:BELONGS_TO]->(p:OdooPartner) "
                "RETURN p.id" % src.id, read_only=True)
            self.assertEqual(
                res, [user.partner_id.id],
                'kanten ska peka på användarens partner_id, inte user.id')
        finally:
            self.executor.cypher_write(
                "MATCH (n:OdooPartner {id: %d}) DETACH DELETE n" % src.id)
            self.executor.cypher_write(
                "MATCH (p:OdooPartner {id: %d}) DETACH DELETE p"
                % user.partner_id.id)
            defn.unlink()

    def test_target_id_via_empty_skips_without_error(self):
        """Tom upplösning = målet finns inte → ingen kant, inget fel."""
        defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'EmptyViaProbe',
            'name_field': 'name',
            'edge_definitions': json.dumps([{
                'type': 'EMPTY_REL',
                'target_label': 'OdooPartner',
                'target_id_field': 'user_id',
                'target_id_via': 'partner_id',
            }]),
        })
        try:
            class _Fake:
                pass
            fake = _Fake()
            fake.id = 999999
            fake.user_id = self.env['res.users']  # tomt recordset
            defn._create_edges(fake)  # Ska inte kasta.
        finally:
            defn.unlink()

    def test_undefined_target_label_is_reported(self):
        """En edge mot ett odefinierat label ska bli ett synligt fel."""
        defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'UndefProbe',
            'name_field': 'name',
            'edge_definitions': json.dumps([{
                'type': 'GHOST_REL',
                'target_label': 'NoSuchLabel',
                'target_id_field': 'id',
            }]),
        })
        try:
            undefined = defn._undefined_edge_labels()
            self.assertIn('NoSuchLabel', undefined,
                          'odefinierat target_label ska hittas')
        finally:
            defn.unlink()

    def test_defined_target_label_not_reported(self):
        """En edge mot ett definierat label ska inte rapporteras."""
        defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'DefProbe',
            'name_field': 'name',
            'edge_definitions': json.dumps([{
                'type': 'OK_REL',
                'target_label': 'OdooPartner',
                'target_id_field': 'id',
            }]),
        })
        try:
            self.assertEqual(defn._undefined_edge_labels(), [])
        finally:
            defn.unlink()

    def test_sync_batch_sets_last_error_on_undefined_label(self):
        """_sync_batch ska sätta last_error när ett kantmål saknas."""
        defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'OdooPartner',
            'name_field': 'name',
            'edge_definitions': json.dumps([{
                'type': 'GHOST_REL',
                'target_label': 'NoSuchLabel2',
                'target_id_field': 'id',
            }]),
        })
        try:
            defn._sync_batch(self.env['res.partner'].search([], limit=1))
            self.assertTrue(
                defn.last_error,
                'last_error ska sättas när ett kantmål saknar noddefinition')
            self.assertIn('NoSuchLabel2', defn.last_error)
        finally:
            defn.unlink()


class TestCypherValueEscaping(TransactionCase):
    """AGE:s Cypher-parser följer INTE SQL-standardens ''-escaping.

    Före fixen (2026-10-08): en partner vars namn innehöll ett citattecken
    (t.ex. `'Carl Falk'`, importerat med citattecknen i datan) kraschade
    _upsert_node → 5/3626 partners misslyckades med
    `syntax error at or near "'Carl Falk'"`. Felet var osynligt innan
    last_error fanns (rapporterades som "Synced 3626/3626").
    """

    def _cv(self, val):
        return self.env['graph.node.definition']._cypher_value(val)

    def test_plain_string(self):
        self.assertEqual(self._cv('Carl Falk'), "'Carl Falk'")

    def test_apostrophe_uses_backslash(self):
        """AGE kräver \\' — inte SQL-standardens ''."""
        self.assertEqual(self._cv("Ronaldo's Bageri"),
                         "'Ronaldo\\'s Bageri'")

    def test_quoted_name_roundtrips(self):
        """Ett namn med citattecken i datan (partner 2858)."""
        self.assertEqual(self._cv("'Carl Falk'"), "'\\'Carl Falk\\''")

    def test_backslash_is_doubled(self):
        """AGE: '\\s' är en ogiltig escape-sekvens → \\\\ krävs."""
        self.assertEqual(self._cv('back\\slash'), "'back\\\\slash'")

    def test_none_and_numbers(self):
        self.assertEqual(self._cv(None), 'NULL')
        self.assertEqual(self._cv(42), '42')
        self.assertEqual(self._cv(True), 'true')

    def test_quoted_name_persists_in_graph(self):
        """End-to-end: ett namn med citattecken ska gå att skriva och läsa."""
        Ex = self.env['graph.executor']
        try:
            Ex.cypher('RETURN 1', read_only=True)
        except Exception:
            self.skipTest('AGE ej användbar i denna miljö')
        val = "'Carl Falk'"
        cv = self._cv(val)
        Ex.cypher_write(
            "MERGE (n:OdooPartner {id: 1}) SET n.v = %s" % cv)
        res = Ex.cypher(
            "MATCH (n:OdooPartner {id: 1}) RETURN n.v", read_only=True)
        self.assertEqual(res, [val],
                         'värdet ska läsas tillbaka exakt som det skrevs')
        Ex.cypher_write("MATCH (n:OdooPartner {id: 1}) DETACH DELETE n")


class TestUnlabelledMatchGuard(TransactionCase):
    """En label-lös MATCH får ALDRIG nå PostgreSQL.

    FYND 2026-11-11 (luke18): `MATCH (n) RETURN count(n)` dödade servern
    med signal 11 (segmentation fault) — fem gånger på en timme, varje
    gång med 4–8 minuters recovery för en 22 GB databas. Apache AGE
    skannar hela grafen utan index och faller i C-lagret. Det går inte
    att fånga med try/except: servern är borta innan Python ser svaret.

    Vakten nekar frågan före `cr.execute`. Dessa tester bevisar att den
    gör det — och att den inte nekar de frågor som faktiskt fungerar.
    """

    def setUp(self):
        super().setUp()
        self.executor = self.env['graph.executor']

    def test_bare_match_is_refused(self):
        """Den exakta frågan som kraschade servern."""
        with self.assertRaises(UserError) as ctx:
            self.executor._refuse_unlabelled_match(
                "MATCH (n) RETURN count(n) AS cnt")
        self.assertIn('label', str(ctx.exception).lower())

    def test_bare_match_with_property_is_refused(self):
        """Properties ersätter inte en label — samma fullskanning."""
        with self.assertRaises(UserError):
            self.executor._refuse_unlabelled_match(
                "MATCH (n {name: 'x'}) RETURN n")

    def test_unlabelled_relationship_is_refused(self):
        """En label-lös nod i en relation är samma fara."""
        with self.assertRaises(UserError):
            self.executor._refuse_unlabelled_match(
                "MATCH (a)-[:R]->(b) RETURN a")

    def test_labelled_match_passes(self):
        """Rätt fråga — label-bunden — ska släppas igenom."""
        self.executor._refuse_unlabelled_match(
            "MATCH (n:OdooPartner) RETURN count(n) AS cnt")

    def test_labelled_relationship_passes(self):
        self.executor._refuse_unlabelled_match(
            "MATCH (a:OdooPartner)-[:KNOWS]->(b:OdooPartner) RETURN a")

    def test_labelled_with_where_passes(self):
        self.executor._refuse_unlabelled_match(
            "MATCH (n:OdooPartner) WHERE n.name = 'x' RETURN n")

    def test_write_without_match_passes(self):
        """CREATE har ingen MATCH — vakten ska inte röra den."""
        self.executor._refuse_unlabelled_match(
            "CREATE (n:OdooPartner {name: 'x'})")

    def test_labelled_with_trailing_clause_passes(self):
        """Label i en sats, annan klausul efter — får inte felflaggas."""
        self.executor._refuse_unlabelled_match(
            "MATCH (n:OdooPartner) SET n.seen = true RETURN n")

    def test_literal_containing_match_keyword_passes(self):
        """Nyckelordet MATCH inuti en strängliteral är data, inte syntax.

        FYND 2026-12-05 (ledningssystem): två MailMessage-poster hade
        "feat(3way-match)" i ämnet. Vakten läste rå fråga, träffade ordet
        i ämnesraden och tolkade parentesen i `(18.0.1.0.0 -> 18.0.1.1.0)`
        som ett nodmönster utan label. `_upsert_node` avvisade därför sin
        egen giltiga MERGE, `last_error` sattes och Zabbix larmade — fast
        ingen fråga var trasig.
        """
        self.executor._refuse_unlabelled_match(
            "MERGE (n:MailMessage {id: 20888}) "
            "SET n.name = 'You have been assigned to feat(3way-match): "
            "ren CE-modul', n.model = 'user_mail_ai.mail'")

    def test_literal_with_parentheses_passes(self):
        """Parenteser i ett värde är inte ett nodmönster."""
        self.executor._refuse_unlabelled_match(
            "MATCH (n:OdooPartner) SET n.name = 'a (b) c' RETURN n")

    def test_escaped_quote_inside_literal_passes(self):
        """AGE-escaping (`\\'`) får inte avsluta literalen i förtid.

        `_cypher_value()` escapar citattecken som `\\'` — se dess
        docstring. Läser vakten literalen fel blir resten av värdet
        "struktur" och en giltig fråga avvisas.
        """
        self.executor._refuse_unlabelled_match(
            "MATCH (n:OdooPartner) SET n.name = 'Carl Falk\\'s (x)' "
            "RETURN n")

    def test_comment_containing_match_keyword_passes(self):
        """En kommentar är inte en sats."""
        self.executor._refuse_unlabelled_match(
            "MATCH (n:OdooPartner) // MATCH (x) RETURN n\nRETURN n")

    def test_unlabelled_match_in_second_clause_is_refused(self):
        """Bortskalning av literaler får inte göra vakten blind.

        En verkligt label-lös MATCH i en andra sats ska fortfarande nekas —
        det är hela skyddet mot AGE-segfaulen.
        """
        with self.assertRaises(UserError):
            self.executor._refuse_unlabelled_match(
                "MATCH (n:OdooPartner) MATCH (m) RETURN n, m")


class TestAgeProbeCache(TransactionCase):
    """Probe-cachen (graph-sync-cost 2.1–2.3).

    `_load_age_extension()` gör en fullständig probe (SAVEPOINT + SET +
    cypher('RETURN 1') + RELEASE) för att avgöra om AGE är laddat.
    Svaret är en egenskap hos SESSIONEN, inte hos anropet — men proben
    gjordes om för varje Cypher-anrop: 36 566 gånger i en enda synk
    (cron.task.log 169437, 738 642 ms).

    Cachen är knuten till cursorn: en ny transaktion probar igen.
    """

    def setUp(self):
        super().setUp()
        self.executor = self.env['graph.executor']
        # Varje test börjar utan probe (TransactionCase delar cursor mellan tester)
        for attr in ('_age_probed', '_age_load_failed'):
            if hasattr(self.env.cr, attr):
                delattr(self.env.cr, attr)

    def _count_probes(self, actions):
        """Räkna hur många SAVEPOINT age_probe som faktiskt körs."""
        probes = []
        real_execute = self.env.cr.execute

        def spy(query, *args, **kwargs):
            # `startswith`, inte `in`: "RELEASE SAVEPOINT age_probe" och
            # "ROLLBACK TO SAVEPOINT age_probe" innehåller båda substrängen
            # — en `in`-kontroll räknade 2 per probe (mätt: 2 != 1).
            if str(query).strip().startswith('SAVEPOINT age_probe'):
                probes.append(str(query))
            return real_execute(query, *args, **kwargs)

        self.env.cr.execute = spy
        try:
            actions()
        finally:
            self.env.cr.execute = real_execute
        return len(probes)

    def test_twenty_cypher_calls_probe_once(self):
        def run():
            for _ in range(20):
                self.executor._load_age_extension()
        self.assertEqual(self._count_probes(run), 1)

    def test_new_transaction_probes_again(self):
        self.executor._load_age_extension()
        # En ny cursor = en ny session.
        del self.env.cr._age_probed
        self.assertEqual(
            self._count_probes(self.executor._load_age_extension), 1)

    def test_search_path_is_still_set_per_call(self):
        """Cachen hoppar över proben — inte över SET LOCAL."""
        self.executor._load_age_extension()
        # Efter cachens tändning ska cypher() fortfarande sätta search_path
        # (SET LOCAL är per anrop, probe är per session).
        sets = []
        real_execute = self.env.cr.execute

        def spy(query, *args, **kwargs):
            if 'SET LOCAL search_path' in str(query):
                sets.append(str(query))
            return real_execute(query, *args, **kwargs)

        self.env.cr.execute = spy
        try:
            try:
                self.executor.cypher(
                    'MATCH (n:OdooPartner) RETURN count(n) AS cnt',
                    read_only=True)
            except Exception:
                pass  # AGE kan saknas i testdatabasen
        finally:
            self.env.cr.execute = real_execute
        self.assertTrue(sets, 'SET LOCAL search_path ska köras per anrop')


class TestGraphSyncBatching(TransactionCase):
    """UNWIND-batchning och keyset-paging (graph-sync-cost 3.x, 4.x).

    FÖRE: 18 285 records = 36 566 Cypher-anrop (738 642 ms).
    EFTER: en UNWIND per batch — antalet anrop ska skala med batchar,
    inte med rader.
    """

    def setUp(self):
        super().setUp()
        self.Def = self.env['graph.node.definition']
        self.Partner = self.env['res.partner']
        self.executor = self.env['graph.executor']
        # En definition för res.partner — bara för att _sync_batch ska
        # ha en graph_label att skriva till.
        self.defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'SyncBatchProbe',
            'name_field': 'name',
            'edge_definitions': '[]',
        })

    def test_batch_upsert_is_one_cypher_call(self):
        """500 noder → ett anrop (3.1)."""
        if self.executor.is_age_available() is False:
            self.skipTest('AGE ej användbar')
        recs = self.Partner.search([], limit=50)
        if len(recs) < 10:
            self.skipTest('för få partners')
        calls = []
        from unittest.mock import patch
        with patch.object(type(self.env['graph.executor']), 'cypher_write',
                          side_effect=lambda q: calls.append(q)):
            n = self.defn._upsert_nodes(recs)
        self.assertEqual(n, len(recs))
        self.assertEqual(len(calls), 1,
                         'en UNWIND för hela batchen, inte en per rad')

    def test_sync_uses_few_calls_for_many_records(self):
        """Antalet anrop ska skala med batchar, inte rader (3.3)."""
        calls = []
        from unittest.mock import patch
        with patch.object(type(self.env['graph.executor']), 'cypher_write',
                          side_effect=lambda q: calls.append(q)):
            self.defn._sync_batch(self.Partner, batch_size=25)
        total = self.Partner.search_count([])
        # 1 anrop per batch (noderna) + eventuellt kant-anrop
        batches = (total + 24) // 25
        self.assertLessEqual(
            len(calls), batches * 3 + 5,
            'fler anrop än batcher — batching fungerar inte')

    def test_batch_is_idempotent(self):
        """Två körningar ger inga dubbletter (3.4)."""
        if not self.executor.is_age_available():
            self.skipTest('AGE ej användbar')
        recs = self.Partner.search([], limit=5)
        if not recs:
            self.skipTest('inga partners')
        try:
            self.defn._upsert_nodes(recs)
            self.defn._upsert_nodes(recs)
            res = self.executor.cypher(
                'MATCH (n:SyncBatchProbe) RETURN count(n) AS c',
                read_only=True)
            self.assertEqual(res[0], len(recs),
                             'MERGE ska ge en nod per record, inte en per anrop')
        finally:
            self.executor.cypher_write(
                'MATCH (n:SyncBatchProbe) DETACH DELETE n')

    def test_keyset_paging_does_not_skip_growing_table(self):
        """En rad som skapas under körningen hoppas inte över (4.1/4.2).

        Med keyset (`id > last_id`) får en ny rad ett högre id och tas
        antingen i den här körningen eller nästa. Med OFFSET hade den
        flyttat fönstret och kunnat hoppas över.
        """
        domains = []
        real_search = type(self.Partner).search

        def spy(model, domain, **kw):
            domains.append(domain)
            return real_search(model, domain, **kw)

        from unittest.mock import patch
        with patch.object(type(self.Partner), 'search', spy), \
             patch.object(type(self.env['graph.executor']), 'cypher_write',
                          side_effect=lambda q: None):
            self.defn._sync_batch(self.Partner, batch_size=20)
        self.assertTrue(
            any(any(isinstance(f, (list, tuple)) and f[0] == 'id'
                    and f[1] == '>' for f in d)
                for d in domains),
            'pagingen ska använda id > last_id, inte offset')


class TestGraphSyncIncremental(TransactionCase):
    """Synken läser bara poster som ändrats (graph-sync-cadence 2.1-2.4).

    FÖRE: `search_count([])` + keyset-paging över ALLA rader i varje aktiv
    definition (18 296 poster), oavsett om en enda rad ändrats — 527-738 s
    per körning, 20 gånger i dygnet.

    EFTER: `write_date > last_sync` — en synk utan ändrade poster gör noll
    Cypher-anrop och `last_sync` sätts till körningens starttid.
    """

    def setUp(self):
        super().setUp()
        self.Def = self.env['graph.node.definition']
        self.Partner = self.env['res.partner']
        self.executor = self.env['graph.executor']
        self.defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'SyncIncrementalProbe',
            'name_field': 'name',
            'edge_definitions': '[]',
        })

    def test_second_run_without_changes_makes_no_cypher_calls(self):
        """Två körningar utan ändringar: den andra gör 0 anrop (2.4)."""
        from unittest.mock import patch
        calls = []
        with patch.object(type(self.env['graph.executor']), 'cypher_write',
                          side_effect=lambda q: calls.append(q)):
            self.defn._sync_batch(self.Partner, batch_size=25)
            first = len(calls)
            calls.clear()
            second = self.defn._sync_batch(self.Partner, batch_size=25)
        self.assertGreater(first, 0, 'första körningen ska synka allt')
        self.assertEqual(second, 0, 'andra körningen ska synka 0 poster')
        self.assertEqual(len(calls), 0,
                         'inga Cypher-anrop när ingen post ändrats')

    def test_changed_record_is_synced_again(self):
        """En post vars write_date > last_sync ingår i nästa synk."""
        from unittest.mock import patch
        with patch.object(type(self.env['graph.executor']), 'cypher_write',
                          side_effect=lambda q: None):
            self.defn._sync_batch(self.Partner, batch_size=25)
        # last_sync sätts till körningens starttid — backa den en sekund
        # så en write_date i nuet hamnar efter.
        self.defn.write({'last_sync': fields.Datetime.now() - timedelta(seconds=1)})
        rec = self.Partner.create({'name': 'Graph Sync Changed Probe'})
        calls = []
        with patch.object(type(self.env['graph.executor']), 'cypher_write',
                          side_effect=lambda q: calls.append(q)):
            synced = self.defn._sync_batch(self.Partner, batch_size=25)
        self.assertEqual(synced, 1,
                         'bara den ändrade posten ska synkas')
        self.assertEqual(len(calls), 1, 'ett UNWIND-anrop för noden')

    def test_last_sync_is_run_start(self):
        """last_sync sätts till starttiden, inte sluttiden (D3)."""
        from unittest.mock import patch
        with patch.object(type(self.env['graph.executor']), 'cypher_write',
                          side_effect=lambda q: None):
            before = fields.Datetime.now()
            self.defn._sync_batch(self.Partner, batch_size=25)
        self.assertGreaterEqual(self.defn.last_sync, before)
        self.assertLessEqual(self.defn.last_sync, fields.Datetime.now())


class TestNodeCount(TransactionCase):
    """node_count speglar grafen, eller är tom (graph-sync-cost 5.x).

    FYND 2026-12-15: `cypher()` plattar ut ALLA celler till en lista av
    skalärer — `RETURN count(n) AS cnt` ger `[170]`, inte
    `[{'cnt': 170}]`. `res[0]['cnt']` kastade TypeError → except → 0,
    för ALLA definitioner. Räknaren visade 0 trots 18 285 synkade.
    """

    def setUp(self):
        super().setUp()
        self.Def = self.env['graph.node.definition']
        self.defn = self.Def.create({
            'model_id': self.env['ir.model']._get_id('res.partner'),
            'graph_label': 'NodeCountProbe',
            'name_field': 'name',
        })

    def test_scalar_count_is_read_correctly(self):
        """Skalärt svar (`[170]`) ska ge 170, inte 0."""
        from unittest.mock import patch
        with patch.object(
                type(self.env['graph.executor']), 'cypher',
                return_value=[170]):
            self.defn.invalidate_recordset()
            self.assertEqual(self.defn.node_count, 170)

    def test_dict_count_still_works(self):
        """Dict-formen (`[{'cnt': 170}]`) ska fortfarande läsas."""
        from unittest.mock import patch
        with patch.object(
                type(self.env['graph.executor']), 'cypher',
                return_value=[{'cnt': 42}]):
            self.defn.invalidate_recordset()
            self.assertEqual(self.defn.node_count, 42)

    def test_failing_query_leaves_empty_not_zero(self):
        """En trasig räknefråga ska ge TOMT, inte 0 (5.1)."""
        from unittest.mock import patch
        with patch.object(
                type(self.env['graph.executor']), 'cypher',
                side_effect=Exception('boom')):
            self.defn.invalidate_recordset()
            self.assertFalse(
                self.defn.node_count,
                'en misslyckad mätning ska vara tom, inte 0')

    def test_count_after_sync(self):
        """Räknaren speglar grafen efter en synk (5.2)."""
        if not self.env['graph.executor'].is_age_available():
            self.skipTest('AGE ej användbar')
        P = self.env['res.partner']
        recs = P.search([], limit=5)
        if not recs:
            self.skipTest('inga partners')
        try:
            self.defn._upsert_nodes(recs)
            self.defn.invalidate_recordset()
            self.assertEqual(
                self.defn.node_count, len(recs),
                'node_count ska visa antalet noder som just skrivits')
        finally:
            self.env['graph.executor'].cypher_write(
                'MATCH (n:NodeCountProbe) DETACH DELETE n')
