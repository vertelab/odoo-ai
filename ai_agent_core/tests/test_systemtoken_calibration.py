# -*- coding: utf-8 -*-
"""systemtoken-faktorn: cronen skriver den, avvikelsen syns, nollan vinner inte.

MÄTT I DRIFT 2026-12-28 (ledningssystem): `calibration_month` = 2026-12 på
alla 32 `ai.model` och `calibration_cost_per_1m` satt på de med pris — men
`sys_multiplier` = 1,0 på **30 av 32**. Rotorsaken: fältet är en lagrad
compute vars `@api.depends` (`cost_input_1k`, `cost_output_1k`,
`pricing_currency_id`) inte innehåller kalibreringsfälten, så när priset står
still triggar skrivningen av `calibration_*` aldrig om compute:n.

Dessa tester bevisar:
  1. cronen skriver faktorn även när priset är oförändrat (1.1)
  2. en modell utan pris får 0.0, inte ett kvarglömt värde (1.4)
  3. kalibreringsfälten triggar inte om compute:n (1.3)
  4. avvikelsen mellan lagrad faktor och underlag syns (2.1)
  5. en modell med faktor 0.0 vinner inte "billigaste modellen" (3.1, 3.2)
"""

from odoo.tests.common import tagged

from ._config_param_guard import ConfigParamGuardedCase


@tagged('post_install', '-at_install')
class TestSystemtokenCalibration(ConfigParamGuardedCase):
    """Kalibreringsfaktorns färskhet — ur priset, aldrig ur ett kvarglömt tal."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Provider = cls.env['ai.provider']
        cls.Model = cls.env['ai.model']
        cls.provider = cls.Provider.create({
            'name': 'Kalibrerings-provider',
            'provider_type': 'custom',
            'base_url': 'http://example.invalid/v1',
        })
        # Bolagsvalutan som prisvaluta gör omräkningen till en identitet, så
        # testet mäter formeln och inte växelkursen.
        cls.pricing_currency = cls.env.company.currency_id

    def setUp(self):
        super().setUp()
        # Systemtoken-priset är en konfigurationsparameter; sätt den så testet
        # inte ärver ett värde en annan testklass lämnat i cachen.
        self.env['ir.config_parameter'].sudo().set_param(
            'bifrost.systemtoken_price', '35.0')

    def _model(self, name, cost_in=0.0, cost_out=0.0, **extra):
        vals = {
            'name': name,
            'provider': self.provider.id,
            'status': 'active',
            'pricing_currency_id': self.pricing_currency.id,
            'cost_input_1k': cost_in,
            'cost_output_1k': cost_out,
        }
        vals.update(extra)
        return self.Model.create(vals)

    # ── 1.1 cronen skriver faktorn ────────────────────────────────────────

    def test_cron_writes_factor_with_unchanged_price(self):
        """En modell kvar på 1,0 ska få sin räknade faktor av cronen.

        Priset är oförändrat (0,03/0,168 per 1K = 133,5 per 1M) — det är just
        fallet där compute:n inte triggar och värdet blev stående.
        """
        model = self._model('kalibrering-cron', 0.03, 0.168)
        # Simulera det kvarglömda värdet (heuristikens/en tidigare körnings 1,0).
        model.write({
            'sys_multiplier': 1.0,
            'calibration_month': '2026-12',
            'calibration_price': 35.0,
            'calibration_cost_per_1m': 133.5,
        })
        self.assertEqual(model.sys_multiplier, 1.0)

        self.env['ai.model']._cron_recalculate_calibration()
        model.invalidate_recordset()
        # 133,5 / 35 = 3,814…
        self.assertAlmostEqual(model.sys_multiplier, 133.5 / 35.0, places=4)
        # Idempotent: en omkörning ändrar ingenting (1.2 — ingen rad med
        # "största ändring" skrivs när inget ändrats; ändringsränknings-
        # returvärdet är 0).
        self.assertEqual(
            self.env['ai.model']._cron_recalculate_calibration(), 0)

    # ── 1.4 modell utan pris ──────────────────────────────────────────────

    def test_cron_sets_zero_without_price(self):
        """Utan pris blir faktorn 0.0 — inte ett gammalt värde kvar."""
        model = self._model('kalibrering-utan-pris', 0.0, 0.0)
        model.write({'sys_multiplier': 0.5})
        self.assertEqual(model.sys_multiplier, 0.5)
        self.env['ai.model']._cron_recalculate_calibration()
        model.invalidate_recordset()
        self.assertEqual(model.sys_multiplier, 0.0)

    # ── 1.3 kalibreringsfälten triggar inte om compute:n ──────────────────

    def test_calibration_fields_do_not_recompute_factor(self):
        """Att skriva bara kalibreringsfälten rör inte faktorn.

        Compute:n hänger på priset (inte på kalibreringsfälten) — därför måste
        cronen skriva faktorn själv. Behålls så, annars kan en skrivning av
        underlaget starta en compute-loop.
        """
        model = self._model('kalibrering-beroende', 0.03, 0.168)
        model.write({'sys_multiplier': 1.0})
        model.write({'calibration_month': '2099-01'})
        self.assertEqual(model.sys_multiplier, 1.0)
        # Priset däremot är en beroende-axel: ändras det räknas faktorn om.
        model.write({'cost_input_1k': 0.06, 'cost_output_1k': 0.336})
        self.assertAlmostEqual(model.sys_multiplier,
                               (0.06 * 0.25 + 0.336 * 0.75) * 1000.0 / 35.0,
                               places=4)

    # ── 2.1 avvikelsen ────────────────────────────────────────────────────

    def test_deviation_true_when_factor_is_a_leftover(self):
        """1,0 mot underlaget 133,5/35 = 3,81 är en avvikelse."""
        model = self._model('kalibrering-avvikelse', 0.03, 0.168)
        model.write({
            'sys_multiplier': 1.0,
            'calibration_price': 35.0,
            'calibration_cost_per_1m': 133.5,
        })
        self.assertTrue(model.sys_multiplier_deviation)

    def test_deviation_false_when_factor_matches(self):
        model = self._model('kalibrering-match', 0.03, 0.168)
        model.write({
            'sys_multiplier': 133.5 / 35.0,
            'calibration_price': 35.0,
            'calibration_cost_per_1m': 133.5,
        })
        self.assertFalse(model.sys_multiplier_deviation)

    def test_deviation_false_without_price_and_zero_factor(self):
        model = self._model('kalibrering-noll', 0.0, 0.0)
        model.write({
            'sys_multiplier': 0.0,
            'calibration_price': 35.0,
            'calibration_cost_per_1m': 0.0,
        })
        self.assertFalse(model.sys_multiplier_deviation)

    def test_deviation_false_without_underlag(self):
        """Ingen kalibrering körd än — inget att jämföra mot."""
        model = self._model('kalibrering-ny', 0.03, 0.168)
        model.write({'sys_multiplier': 1.0, 'calibration_price': 0.0,
                     'calibration_cost_per_1m': 0.0})
        self.assertFalse(model.sys_multiplier_deviation)

    # ── 3.1 / 3.2 billigaste modellen ─────────────────────────────────────

    def test_cheapest_domain_excludes_zero_factor(self):
        """Domänen filtrerar bort faktor 0.0 (pris saknas) och NULL."""
        from odoo.addons.ai_agent_core.core.provider import (
            cheapest_model_domain)
        domain = cheapest_model_domain()
        self.assertIn(('sys_multiplier', '>', 0), domain)

    def test_zero_factor_model_does_not_win(self):
        """En modell utan pris (faktor 0.0) vinner inte billigaste-valet."""
        from odoo.addons.ai_agent_core.core.provider import (
            cheapest_model_domain)
        zero = self._model('kalibrering-gratis', 0.0, 0.0)
        zero.write({'sys_multiplier': 0.0})
        priced = self._model('kalibrering-prissatt', 0.00015, 0.0006)
        priced.write({'sys_multiplier': 0.0139})
        chosen = self.Model.sudo().search(
            cheapest_model_domain() + [('id', 'in', (zero | priced).ids)],
            order='sys_multiplier asc, cost_input_1k asc, id asc', limit=1)
        self.assertEqual(chosen, priced)

    def test_null_factor_model_does_not_win(self):
        """En record utan lagrad faktor (NULL) väljs inte framför en prissatt."""
        from odoo.addons.ai_agent_core.core.provider import (
            cheapest_model_domain)
        null_model = self._model('kalibrering-null', 0.0, 0.0)
        self.env.cr.execute(
            "UPDATE ai_model SET sys_multiplier = NULL WHERE id = %s",
            (null_model.id,))
        self.env.invalidate_all()
        priced = self._model('kalibrering-prissatt2', 0.00015, 0.0006)
        priced.write({'sys_multiplier': 0.0139})
        chosen = self.Model.sudo().search(
            cheapest_model_domain()
            + [('id', 'in', (null_model | priced).ids)],
            order='sys_multiplier asc, cost_input_1k asc, id asc', limit=1)
        self.assertEqual(chosen, priced)
