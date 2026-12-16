# -*- coding: utf-8 -*-
"""Tester för legacy-okf-indexer-duplicates.

De sex legacy-indexerarna i `data/cron_company_memory_indexers.xml` skrev
samma poster som `ai_okf_index_dirty` men med en egen nyckelrymd
(`partner,<id>`, `dms,<id>`, `website,<id>` ...) — en dubblett per post.

Dessa tester bevisar:
  1. de sex legacy-indexerarna är `active = False`; mgmt_summary är aktiv
  2. `website_ai` autoinstallerar (manifestet)
  3. migrationen arkiverar legacy-rader som har en kanonisk motsvarighet —
     och rör inte rader utan kanonisk motsvarighet
  4. arkiveringen är reversibel (`archived = False`)
  5. en ny `ai_okf_index_dirty`-körning skapar `res.partner,<id>`, inte
     `partner,<id>`
"""

import importlib.util
import pathlib
from unittest.mock import patch

from odoo.tests import common, tagged


def _load_migration(version):
    """Ladda migrations/<version>/post-migrate.py som modul.

    Odoo:s modulladdare importerar inte migrationskatalogen (den körs av
    `migrate()` vid uppgradering), så vi laddar filen direkt med
    importlib.util — samma funktion som Odoo själv kallar.
    """
    path = pathlib.Path(__file__).resolve().parent.parent / (
        'migrations') / version / 'post-migrate.py'
    spec = importlib.util.spec_from_file_location(
        'ai_agent_core_migration_%s' % version.replace('.', '_'), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged('okf', 'legacy_indexer', 'post_install', '-at_install')
class TestLegacyOkfIndexerDuplicates(common.TransactionCase):
    """legacy-okf-indexer-duplicates: inaktiva indexerare + städning."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Concept = cls.env['ai.okf.concept']
        cls.Task = cls.env['cron.task'].sudo().with_context(active_test=False)
        cls.atype = cls.env['ai.artifact.type'].search(
            [('name', '=', 'knowledge')], limit=1)
        if not cls.atype:
            cls.atype = cls.env['ai.artifact.type'].create({
                'name': 'knowledge', 'kind': 'knowledge',
            })
        cls.company = cls.env.company

    def setUp(self):
        super().setUp()
        self._embed_patch = patch.object(
            type(self.env['ai.provider']), '_embedding_provider',
            return_value=None)
        self._embed_patch.start()

    def tearDown(self):
        self._embed_patch.stop()
        super().tearDown()

    # ── 1. De sex legacy-indexerarna är inaktiva ────────────────────────

    def test_six_legacy_indexers_are_inactive(self):
        """De sex legacy-indexerarna är active = False."""
        for technical_name in (
                'ai_company_memory_partners',
                'ai_company_memory_suppliers',
                'ai_company_memory_knowledge',
                'ai_company_memory_dms',
                'ai_company_memory_website',
                'ai_company_memory_strategy'):
            task = self.Task.search(
                [('technical_name', '=', technical_name)], limit=1)
            self.assertTrue(task, '%s ska finnas kvar' % technical_name)
            self.assertFalse(
                task.active, '%s ska vara avstängd' % technical_name)

    def test_mgmt_summary_stays_active(self):
        """mgmt_summary har ingen kanonisk motsvarighet — lämnad aktiv."""
        task = self.Task.search(
            [('technical_name', '=', 'ai_company_memory_mgmt_summary')],
            limit=1)
        self.assertTrue(task, 'mgmt_summary ska finnas')
        self.assertTrue(task.active, 'mgmt_summary ska vara aktiv')

    def test_inactive_tasks_state_a_reason(self):
        """cron.task kräver disabled_reason när active=False."""
        for technical_name in (
                'ai_company_memory_partners',
                'ai_company_memory_suppliers',
                'ai_company_memory_knowledge',
                'ai_company_memory_dms',
                'ai_company_memory_website',
                'ai_company_memory_strategy'):
            task = self.Task.search(
                [('technical_name', '=', technical_name)], limit=1)
            self.assertTrue(
                (task.disabled_reason or '').strip(),
                '%s måste säga varför den är avstängd' % technical_name)

    # ── 2. website_ai autoinstallerar ───────────────────────────────────

    def test_website_ai_manifest_auto_installs(self):
        """auto_install = True i website_ai/__manifest__.py."""
        import pathlib
        manifest = pathlib.Path(
            '/usr/share/odoo-website/website_ai/__manifest__.py')
        if not manifest.exists():
            self.skipTest('website_ai-manifestet finns inte här')
        text = manifest.read_text(encoding='utf-8')
        self.assertIn("'auto_install': True", text)

    # ── 3. Migrationen arkiverar legacy-dubbletter ──────────────────────

    def _mk(self, key, summary='En sammanfattning.', scope='company',
            owner_company_id=None, archived=False):
        """Skapa ett koncept direkt via SQL — förbi embedding-providern."""
        self.env.cr.execute("""
            INSERT INTO ai_okf_concept
                (concept_key, summary, title, source_text,
                 scope, status, archived, artifact_type_id,
                 owner_company_id, source_ref, create_date, write_date)
            VALUES (%s, %s, %s, %s, %s, 'stable', %s, %s, %s, %s,
                    now(), now())
            RETURNING id
        """, (key, summary, key, None, scope, archived,
              self.atype.id, owner_company_id or self.company.id, key))
        return self.Concept.browse(self.env.cr.fetchone()[0])

    def test_migration_archives_legacy_duplicate(self):
        """partner,<id> arkiveras när res.partner,<id> finns."""
        legacy = self._mk('partner,9001')
        canonical = self._mk('res.partner,9001')
        migration = _load_migration('18.0.2.0.125')
        migration.migrate(self.env.cr, '18.0.2.0.124')

        legacy.invalidate_recordset(['archived', 'generated'])
        canonical.invalidate_recordset(['archived'])
        self.assertTrue(legacy.archived, 'legacy-raden ska arkiveras')
        self.assertFalse(canonical.archived, 'den kanoniska raden är orörd')
        self.assertEqual(
            (legacy.generated or {}).get('duplicate_of'), 'res.partner,9001')

    def test_migration_leaves_legacy_without_canonical(self):
        """Utan kanonisk motsvarighet rörs raden inte."""
        legacy = self._mk('partner,9002')
        migration = _load_migration('18.0.2.0.125')
        migration.migrate(self.env.cr, '18.0.2.0.124')

        legacy.invalidate_recordset(['archived'])
        self.assertFalse(legacy.archived,
                         'utan kanonisk rad ska legacy-raden lämnas orörd')

    def test_migration_ignores_other_owner(self):
        """En kanonisk rad med en annan ägare är ingen motsvarighet."""
        legacy = self._mk('partner,9003')
        # Kanonisk rad med samma nyckel men en annan company-ägare.
        other_company = self.env['res.company'].create(
            {'name': 'ZZ Legacy OKF Other Co'})
        self._mk('res.partner,9003', owner_company_id=other_company.id)
        migration = _load_migration('18.0.2.0.125')
        migration.migrate(self.env.cr, '18.0.2.0.124')

        legacy.invalidate_recordset(['archived'])
        self.assertFalse(legacy.archived,
                         'en annan ägares kanoniska rad är ingen motsvarighet')

    def test_archiving_is_reversible(self):
        """archived = False återställer legacy-raden."""
        legacy = self._mk('partner,9004')
        self._mk('res.partner,9004')
        migration = _load_migration('18.0.2.0.125')
        migration.migrate(self.env.cr, '18.0.2.0.124')
        legacy.invalidate_recordset(['archived'])
        self.assertTrue(legacy.archived)

        legacy.write({'archived': False})
        legacy.invalidate_recordset(['archived'])
        self.assertFalse(legacy.archived)

    def test_migration_is_idempotent(self):
        """En andra körning arkiverar inget nytt."""
        legacy = self._mk('partner,9005')
        self._mk('res.partner,9005')
        migration = _load_migration('18.0.2.0.125')
        migration.migrate(self.env.cr, '18.0.2.0.124')
        result = migration.migrate(self.env.cr, '18.0.2.0.124')
        self.assertEqual(result['archived'], {})
        legacy.invalidate_recordset(['archived'])
        self.assertTrue(legacy.archived)

    # ── 4. En ny dirty-körning skapar kanonisk nyckel ───────────────────

    def test_dirty_index_creates_canonical_partner_key(self):
        """ai_okf_index_dirty skapar res.partner,<id> — inte partner,<id>.

        Kräver base_ai (som lägger ai.okf.mixin på res.partner). Utan den
        finns ingen dirty-flagga på res.partner och inget koncept att mäta.
        """
        has_base_ai = self.env['ir.module.module'].search([
            ('name', '=', 'base_ai'), ('state', '=', 'installed')])
        if not has_base_ai:
            self.skipTest('base_ai är inte installerad — ingen res.partner-källa')
        partner = self.env['res.partner'].create({
            'name': 'ZZ Legacy OKF Partner',
            'comment': 'Kunden vill ha fakturor via e-post.',
        })
        self.env['ai.okf.mixin']._okf_cron_index_dirty(batch_size=10)

        canonical = self.Concept.search([
            ('concept_key', '=', 'res.partner,%s' % partner.id)])
        legacy = self.Concept.search([
            ('concept_key', '=', 'partner,%s' % partner.id)])
        self.assertTrue(canonical, 'den kanoniska nyckeln ska skapas')
        self.assertFalse(legacy, 'ingen partner,<id>-rad ska skapas')


@tagged('okf', 'legacy_indexer', 'post_install', '-at_install')
class TestCompanyIdentityCron(common.TransactionCase):
    """legacy-okf-indexer-duplicates D6: company_mission/values över tid.

    Cronen läser webbplatsens innehåll och bolagets tidigare värden i
    fälten och skriver bara när webbplatsens innehåll har ändrats sedan
    förra körningen. En andra körning utan ändrat innehåll skriver inte.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Company = cls.env['res.company']
        cls.Param = cls.env['ir.config_parameter'].sudo()

    def _company_with_rag(self, text):
        company = self.Company.create({
            'name': 'ZZ Identity Cron Co',
        })
        attachment = self.env['ir.attachment'].sudo().create({
            'name': 'website_rag_identity_test.md',
            'res_model': 'res.partner',
            'res_id': company.partner_id.id,
            'mimetype': 'text/markdown',
            'raw': text.encode('utf-8'),
        })
        company.write({'website_rag_attachment_id': attachment.id})
        return company

    def test_cron_writes_fields_on_first_run(self):
        """En körning skriver company_mission/company_values."""
        company = self._company_with_rag('Vår mission är att hjälpa.')
        company.write({
            'company_mission': '',
            'company_values': '',
        })
        from unittest.mock import patch

        with patch.object(
                type(company), '_suggest_identity_from_text',
                return_value=2) as mocked:
            self.Company._cron_update_company_identity()
        # Cronen anropade den delade skrivvägen för bolaget.
        self.assertTrue(mocked.called)

    def test_cron_does_not_write_when_unchanged(self):
        """En andra körning utan ändrat innehåll skriver inte."""
        company = self._company_with_rag('Oförändrat innehåll.')
        from unittest.mock import patch

        with patch.object(
                type(company), '_suggest_identity_from_text',
                return_value=2) as mocked:
            self.Company._cron_update_company_identity()
            calls_after_first = mocked.call_count
            self.Company._cron_update_company_identity()
        self.assertEqual(
            mocked.call_count, calls_after_first,
            'oförändrat innehåll ska inte skriva fälten igen')

    def test_cron_writes_when_content_changes(self):
        """Ändrat innehåll → nästa körning skriver."""
        company = self._company_with_rag('Innehåll version 1.')
        from unittest.mock import patch

        with patch.object(
                type(company), '_suggest_identity_from_text',
                return_value=2) as mocked:
            self.Company._cron_update_company_identity()
            first = mocked.call_count
            # Ändra webbplatsens innehåll (RAG-bilagan).
            company.website_rag_attachment_id.sudo().write({
                'raw': 'Innehåll version 2.'.encode('utf-8')})
            self.Company._cron_update_company_identity()
        self.assertGreater(
            mocked.call_count, first,
            'ändrat innehåll ska skriva fälten')

    def test_company_mission_is_an_okf_dirty_field(self):
        """company_mission/company_values flaggar res.company som dirty.

        Kräver base_ai (som lägger ai.okf.mixin på res.company).
        """
        has_base_ai = self.env['ir.module.module'].search([
            ('name', '=', 'base_ai'), ('state', '=', 'installed')])
        if not has_base_ai:
            self.skipTest('base_ai är inte installerad — ingen res.company-mixin')
        fields = self.env['res.company']._okf_dirty_fields()
        self.assertIn('company_mission', fields)
        self.assertIn('company_values', fields)
