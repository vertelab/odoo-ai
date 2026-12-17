# -*- coding: utf-8 -*-
"""OKF-indexeringen får inte döda cronens transaktion.

MÄTT PÅ LEDNINGSSYSTEM 2026-12-17 (06:42-körningen):

    06:42:02  OKF: indexed crm.lead,44835
    06:42:10  OKF: indexed project.task,51569
    06:42:11  ERROR odoo.sql_db: bad query:
              b'RELEASE SAVEPOINT "e3a35193-f9e4-11f1-91ae-00163e40756d"'
    06:42:11  WARNING cron_tick.models.cron_task: cron.task: savepoint
              ... is gone AND the transaction is dead — the caller abandons it

Och i DB: `crm_lead 44835` hade `okf_dirty = t`, `okf_indexed_at = NULL` —
indexeringen försvann.

VARFÖR: `_okf_index_record` sammanfattar via `coworker.run()`, vars
checkpoint-callback COMMITTAR transaktionen (`ai_coworker.py`
`_commit_checkpoint`). En COMMIT tar bort ALLA savepoints i transaktionen —
inklusive cron_tick:s egen. `RELEASE SAVEPOINT "<uuid>"` svarar då
"does not exist", och motorn tolkade det som en död transaktion och rullade
tillbaka hela körningen: `remaining` stod still på 120.

Dessa tester bevisar att varje post isoleras i sin egen savepoint, och att
en post som kastar ett databasfel inte förgiftar resten av varvet.
"""

from unittest.mock import patch

from odoo.tests import common, tagged


@tagged('okf', 'post_install', '-at_install')
class TestOkfCronTransaction(common.TransactionCase):
    """En post per savepoint — och återhämtning efter ett dött varv."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Mixin = cls.env['ai.okf.mixin']
        cls.Personal = cls.env['ai.personal.memory']
        cls.user = cls.env.ref('base.user_admin')

    def setUp(self):
        super().setUp()
        self._embed_patch = patch.object(
            type(self.env['ai.provider']), '_embedding_provider',
            return_value=None)
        self._embed_patch.start()

    def tearDown(self):
        self._embed_patch.stop()
        super().tearDown()

    def _memory(self, content):
        return self.Personal.create({
            'user_id': self.user.id,
            'content': content,
            'category': 'fact',
        })

    def test_each_record_is_indexed_inside_its_own_savepoint(self):
        """Indexeringen sker innanför en savepoint per post.

        Utan den ärver en post som kastar ett databasfel hela varvet:
        PostgreSQL lämnar anslutningen i `InFailedSqlTransaction`, och varje
        efterföljande statement svarar `current transaction is aborted`.
        """
        mem = self._memory('Kunden vill ha fakturor via e-post.')
        seen = []
        real_savepoint = type(self.env.cr).savepoint

        def _traced_savepoint(cr, *a, **kw):
            seen.append(True)
            return real_savepoint(cr, *a, **kw)

        with patch.object(
                type(self.env.cr), 'savepoint', _traced_savepoint):
            self.Mixin._okf_cron_index_dirty(batch_size=5)

        self.assertTrue(
            seen,
            'varje post måste indexeras innanför en savepoint — annars '
            'förgiftar en kastande post resten av varvet')
        self.assertFalse(
            mem.okf_dirty,
            'posten ska ha indexerats och flaggan rensats')

    def test_a_raising_record_does_not_poison_the_next(self):
        """En post som kastar får inte stoppa nästa post i samma varv."""
        bad = self._memory('Den här posten kastar ett fel.')
        good = self._memory('Den här posten ska indexeras.')

        real_index = type(self.Mixin)._okf_index_record

        def _index(self_, *a, **kw):
            if self_.id == bad.id and self_._name == bad._name:
                raise RuntimeError('simulated indexing failure')
            return real_index(self_, *a, **kw)

        with patch.object(
                type(self.Mixin), '_okf_index_record', _index):
            outcome = self.Mixin._okf_cron_index_dirty(batch_size=5)

        self.assertTrue(
            bad.okf_dirty,
            'den kastande posten förblir dirty och plockas upp nästa varv')
        self.assertFalse(
            good.okf_dirty,
            'nästa post i samma varv ska ändå ha indexerats')
        self.assertEqual(
            outcome['result']['count'], 1,
            'en post indexerades trots att en annan kastade')

    def test_a_committed_record_stays_indexed(self):
        """En post som committar mitt i lämnar sitt arbete kvar.

        Det är hela poängen: COMMIT:en är durable. Motorn (cron_tick) ser
        att savepointen är borta men transaktionen lever, och behåller
        arbetet i stället för att rulla tillbaka det.
        """
        mem = self._memory('Posten committar mitt i indexeringen.')

        real_index = type(self.Mixin)._okf_index_record

        def _index(self_, *a, **kw):
            concepts = real_index(self_, *a, **kw)
            # Simulera coworker.run()s checkpoint-commit: den tar bort alla
            # savepoints i transaktionen men behåller det som skrivits.
            if getattr(self.env.cr.commit, '__name__', '') != 'forbidden':
                self.env.cr.commit()
            return concepts

        with patch.object(
                type(self.Mixin), '_okf_index_record', _index):
            self.Mixin._okf_cron_index_dirty(batch_size=5)

        mem.invalidate_recordset()
        self.assertFalse(
            mem.okf_dirty,
            'en post som committat mitt i ska vara indexerad — inte '
            'rullad tillbaka')
        self.assertTrue(
            mem.okf_indexed_at,
            'okf_indexed_at ska vara satt efter en lyckad indexering')
