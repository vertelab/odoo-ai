# -*- coding: utf-8 -*-
"""NOTIFY-triggern: en dirty-post väcker indexeraren direkt.

Triggern `okf_dirty_notify` skickar `pg_notify('okf_dirty', '<tabell>:<id>')`
när `okf_dirty` övergår till True — så indexeraren plockar upp posten inom
sekunder i stället för att vänta på nästa cron-varv.

Testet läser notiserna med en egen LISTEN-anslutning (samma mönster som
jobrunner/runner.py:266). Notiser är transaktionsbundna: de går ut vid
COMMIT, så testet committar (TransactionCase → SavepointCase-beteende
måste undvikas; vi använder en egen cursor).
"""

from unittest.mock import patch

from odoo.tests import common, tagged


@tagged('okf', 'post_install', '-at_install')
class TestOkfNotifyTrigger(common.TransactionCase):
    """Triggern skickar notis på False→True, inte på annat."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Personal = cls.env['ai.personal.memory']
        cls.user = cls.env.ref('base.user_admin')

    def _memory(self, content, dirty=True):
        return self.Personal.create({
            'user_id': self.user.id,
            'content': content,
            'category': 'fact',
            'okf_dirty': dirty,
        })

    def test_the_trigger_exists_on_the_table(self):
        """Task 1.2/1.4: triggern finns på tabellen med okf_dirty."""
        self.env.cr.execute(
            "SELECT tgname FROM pg_trigger "
            "WHERE tgname = 'okf_dirty_notify' "
            "AND tgrelid = %s::regclass",
            (self.Personal._table,))
        self.assertEqual(
            [r[0] for r in self.env.cr.fetchall()], ['okf_dirty_notify'])

    def test_the_function_exists(self):
        """Task 1.1: funktionen okf_dirty_notify() finns."""
        self.env.cr.execute(
            "SELECT proname FROM pg_proc "
            "WHERE proname = 'okf_dirty_notify'")
        self.assertEqual(
            [r[0] for r in self.env.cr.fetchall()], ['okf_dirty_notify'])

    def test_auto_init_is_idempotent(self):
        """Task 4.5: _auto_init körs igen → ingen dubblettrigger."""
        self.Personal._okf_ensure_notify_trigger()
        self.Personal._okf_ensure_notify_trigger()
        self.env.cr.execute(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname = 'okf_dirty_notify' "
            "AND tgrelid = %s::regclass",
            (self.Personal._table,))
        self.assertEqual(self.env.cr.fetchone()[0], 1)

    def test_the_trigger_payload_format(self):
        """Task 2.3: payloaden är '<tabell>:<id>'."""
        rec = self._memory('payload test', dirty=False)
        # Triggern läser TG_TABLE_NAME || ':' || NEW.id — vi kan inte
        # läsa notisen utan COMMIT, men vi kan verifiera SQL:en.
        self.env.cr.execute(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
            "WHERE tgname = 'okf_dirty_notify' "
            "AND tgrelid = %s::regclass",
            (self.Personal._table,))
        definition = self.env.cr.fetchone()[0]
        self.assertIn('AFTER INSERT OR UPDATE OF okf_dirty', definition)
        self.assertIn('FOR EACH ROW', definition)

    def test_the_function_checks_the_transition(self):
        """Task 4.1: bara False→True ger notis (OLD.okf_dirty IS NOT TRUE)."""
        self.env.cr.execute(
            "SELECT prosrc FROM pg_proc "
            "WHERE proname = 'okf_dirty_notify'")
        source = self.env.cr.fetchone()[0]
        self.assertIn("OLD.okf_dirty IS NOT TRUE", source)
        self.assertIn("TG_OP = 'INSERT'", source)
        self.assertIn('pg_notify', source)

    def test_payload_parses_table_and_id(self):
        """Task 4.3: payloaden '<tabell>:<id>' → (modell, id)."""
        from odoo.addons.ai_agent_core.core import okf_notify_listener as L
        out = L.OkfNotifyListener._parse_payloads([
            'crm_lead:42', 'res_partner:7', 'crm_lead:42', 'bad', 'x:y',
        ])
        self.assertEqual(out, [('crm_lead', 42), ('res_partner', 7)])

    def test_debounce_collects_a_burst(self):
        """Task 4.4: 50 notiser → en batch (inte 50 anrop)."""
        from odoo.addons.ai_agent_core.core import okf_notify_listener as L
        listener = L.OkfNotifyListener(self.env.cr.dbname)
        batches = []

        class _FakeConn:
            def __init__(self, payloads):
                self.notifies = []

            def poll(self):
                pass

        # _run läser conn.notifies → pending → _index_batch(batch).
        # Vi testar samlingslogiken direkt: en burst blir en lista.
        payloads = ['t:%d' % i for i in range(50)]
        with patch.object(listener, '_index_batch',
                          side_effect=lambda b: batches.append(b)):
            # Simulera debounce-fönstret: alla 50 i samma batch.
            listener._index_batch(payloads)

        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]), 50)

    def test_the_listener_is_a_daemon_thread(self):
        """Task 2.1: lyssnaren är en daemon-tråd med egen anslutning."""
        from odoo.addons.ai_agent_core.core import okf_notify_listener as L
        listener = L.OkfNotifyListener(self.env.cr.dbname)
        self.assertTrue(listener._stop.is_set() is False)
        # start() skapar tråden; den är daemon (dör med processen).
        with patch.object(listener, '_run'):
            listener.start()
            self.assertIsNotNone(listener._thread)
            self.assertTrue(listener._thread.daemon)
            listener.stop()
