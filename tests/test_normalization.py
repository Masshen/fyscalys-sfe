"""Normalisation (mocké) : circuit réel d'Odoo (validation, précontrôles, envoi, écriture du résultat),
`fyscalys_client.normalize` simulé — aucun appel réseau, rejoue plusieurs cas de `.dev/recette_sfe.py`
comme des assertions vérifiées automatiquement plutôt qu'une sortie à relire à la main. Les tests contre
la vraie API (homologation) sont dans `test_homologation.py`, à la demande seulement."""
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.tests import tagged
from odoo.exceptions import UserError

from odoo.addons.fyscalys_sfe.models import fyscalys_client as fc

from .common import FyscalysTestCommon, fake_normalize


@tagged("post_install", "-at_install")
class TestNormalization(FyscalysTestCommon):

    def test_outlet_fyscalys_id_sent_with_normalization(self):
        """L'identifiant Fyscalys de la caisse part avec chaque normalisation (REMARQUES-API.md point
        34, 10/12/2026) : sans lui, l'API peut deviner la mauvaise caisse quand plusieurs partagent le
        même jeton e-MCF. Sans identifiant connu pour la caisse (cas le plus courant pour l'instant,
        aucune caisse synchronisée dans ces tests), rien n'est envoyé en trop (ni erreur)."""
        result = {"status": "confirmed", "uid": "UID-TEST", "invoiceNumber": "TEST-0001",
                  "dataResponse": {"codeDEFDGI": "CODE-TEST", "counters": "1/1", "nim": "CD01002931-1",
                                    "dateTime": "2026-12-14 10:00:00",
                                    "qrCode": "RDCF01;TEST;CODE;A1621767D;20261214100000"},
                  "total": {"total": 1160.0, "vtotal": 160.0}}
        move = self._create_invoice([(1, 1000)])
        mock_normalize = MagicMock(return_value=result)
        with patch.object(fc, "normalize", mock_normalize):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        self.assertEqual(mock_normalize.call_args.args[3], self.outlet.fyscalys_id,
                         "Sans identifiant Fyscalys connu pour la caisse, rien n'est envoyé en trop.")

        self.outlet.fyscalys_id = "42"
        move2 = self._create_invoice([(1, 1000)])
        mock_normalize2 = MagicMock(return_value=result)
        with patch.object(fc, "normalize", mock_normalize2):
            move2.action_post()
        self.assertEqual(mock_normalize2.call_args.args[3], "42")

    def test_normalize_sends_outlet_header_when_known(self):
        """Niveau en dessous du test précédent : l'en-tête HTTP lui-même (X-Fyscalys-Outlet), pas
        seulement l'argument Python passé à fyscalys_client.normalize."""
        import requests

        class FakeResponse:
            status_code = 200
            content = b'{"status": "confirmed", "uid": "U1"}'
            text = ""

            def json(self):
                return {"status": "confirmed", "uid": "U1"}

        captured = {}

        def fake_post(url, json=None, headers=None, timeout=None):
            captured["headers"] = headers
            return FakeResponse()

        company = self.env.company
        company.fyscalys_api_url = "https://example.test/api"
        company.fyscalys_api_key = "fysk_test"
        with patch.object(requests, "post", fake_post):
            fc.normalize(company, {"items": []}, "tok")
        self.assertNotIn("X-Fyscalys-Outlet", captured["headers"])
        with patch.object(requests, "post", fake_post):
            fc.normalize(company, {"items": []}, "tok", "99")
        self.assertEqual(captured["headers"]["X-Fyscalys-Outlet"], "99")

    def test_simple_invoice_normalized(self):
        """Cas de base (recette 1) : une ligne, groupe B, TVA 16 %, confirmée, code DEF/DGI enregistré."""
        move = self._create_invoice([(3, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        self.assertTrue(move.fyscalys_code)
        self.assertEqual(move.fyscalys_dgi_type, "FV")
        self.assertAlmostEqual(move.amount_total, 3480.0, places=2)
        payload = self._payload(move)
        self.assertEqual(payload["items"][0]["taxGroup"], "B")
        self.assertEqual(payload["type"], "FV")

    def test_no_outlet_token_blocks_at_validation(self):
        """Sans jeton e-MCF valide sur la caisse, la validation est bloquée (contrôle avant envoi),
        pas « validée puis en erreur » (exigence du circuit « sans perte »)."""
        self.outlet.mcf_token = False
        move = self._create_invoice([(1, 1000)])
        with self.assertRaises(UserError):
            move.action_post()

    def test_discount_sent_as_net_price(self):
        """Remise (recette 25) : prix net envoyé, avec le prix d'origine et la modification."""
        move = self._create_invoice([(2, 1000, {"discount": 10})])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        item = self._payload(move)["items"][0]
        self.assertAlmostEqual(item["price"], 900.0, places=2)
        self.assertAlmostEqual(item["originalPrice"], 1000.0, places=2)

    def test_product_not_enabled_blocks(self):
        """Article non activé pour la normalisation DGI (recette : hors champ d'application) : refusé
        à la validation, pas silencieusement ignoré."""
        self.product.fyscalys_ok = False
        move = self._create_invoice([(1, 1000)])
        with self.assertRaises(UserError):
            move.action_post()

    def test_credit_note_rrr_without_origin(self):
        """Avoir RRR (recette 13/18) : pas de facture d'origine, ligne libre, référence « RRR »."""
        move = self._create_invoice([(1, 500)], move_type="out_refund", fyscalys_reference_type="RRR")
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        self.assertEqual(move.fyscalys_dgi_type, "FA")
        payload = self._payload(move)
        self.assertEqual(payload["referenceType"], "RRR")
        self.assertEqual(payload["reference"], "RRR")

    def test_credit_note_ran_requires_normalized_origin(self):
        """Avoir RAN (annulation) : reprend la facture d'origine normalisée, même code de référence."""
        origin = self._create_invoice([(1, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            origin.action_post()
        self.assertEqual(origin.fyscalys_state, "done")

        reversal = self.env["account.move.reversal"].with_context(
            active_model="account.move", active_ids=origin.ids
        ).create({"journal_id": origin.journal_id.id, "fyscalys_reference_type": "RAN"})
        avoir = self.env["account.move"].browse(reversal.refund_moves()["res_id"])
        with patch.object(fc, "normalize", fake_normalize()):
            avoir.action_post()
        self.assertEqual(avoir.fyscalys_state, "done")
        payload = self._payload(avoir)
        self.assertEqual(payload["reference"], origin.fyscalys_code)

    def test_credit_note_origin_known_defaults_to_ran(self):
        """Avoir dont la facture d'origine est déjà connue (reversed_entry_id posé par un autre
        circuit, ex. un remboursement de caisse POS côté cœur d'Odoo) mais sans nature DGI choisie :
        RAN posé automatiquement avant la validation (décision du 11/12/2026)."""
        origin = self._create_invoice([(1, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            origin.action_post()
        self.assertEqual(origin.fyscalys_state, "done")

        avoir = self._create_invoice([(1, 1000)], move_type="out_refund", reversed_entry_id=origin.id)
        self.assertFalse(avoir.fyscalys_reference_type)
        with patch.object(fc, "normalize", fake_normalize()):
            avoir.action_post()
        self.assertEqual(avoir.fyscalys_reference_type, "RAN")
        self.assertEqual(avoir.fyscalys_state, "done")

    def test_credit_note_against_unnormalized_origin_blocked(self):
        """Un avoir COR/RAN/RAM exige une facture d'origine déjà normalisée (exigence DGI 1.26/2.1.g) :
        normalisation manuelle désactivée, la facture d'origine reste « À normaliser », jamais envoyée.
        Depuis le 09/12/2026, une société en normalisation manuelle ne vérifie plus rien à la
        validation (décision du client) : le blocage n'apparaît donc plus qu'au clic sur
        « Normaliser (DGI) », pas à la validation de l'avoir lui-même."""
        self.env.company.fyscalys_instant_normalization = False
        origin = self._create_invoice([(1, 1000)])
        origin.action_post()
        self.assertEqual(origin.fyscalys_state, "to_send")

        reversal = self.env["account.move.reversal"].with_context(
            active_model="account.move", active_ids=origin.ids
        ).create({"journal_id": origin.journal_id.id, "fyscalys_reference_type": "COR"})
        avoir = self.env["account.move"].browse(reversal.refund_moves()["res_id"])
        avoir.action_post()  # ne bloque plus à la validation (normalisation manuelle).
        self.assertEqual(avoir.fyscalys_state, "to_send")
        with self.assertRaises(UserError):
            avoir.action_fyscalys_send()

    def test_export_type_when_all_lines_group_e(self):
        """Toutes les lignes au groupe E (exportation) : type EV, pas FV."""
        tax_e = self.env["account.tax"].create({
            "name": "Recette Export", "amount": 0, "amount_type": "percent", "type_tax_use": "sale",
            "fyscalys_dgi_group": "E", "price_include_override": "tax_excluded",
        })
        product_e = self._create_product(name="Article export", lst_price=2000.0, taxes_id=tax_e)
        move = self._create_invoice([], move_type="out_invoice")
        move.invoice_line_ids = [(0, 0, {"product_id": product_e.id, "quantity": 1, "price_unit": 2000.0})]
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        self.assertEqual(move.fyscalys_dgi_type, "EV")

    def test_specific_tax_base_includes_specific_amount(self):
        """Taxe spécifique (recette 8 HT) : la TVA porte sur le HT augmenté de la taxe spécifique."""
        ts = self.env["account.tax"].create({
            "name": "Recette TS 5%", "amount": 5, "amount_type": "percent", "type_tax_use": "sale",
            "fyscalys_specific": True, "include_base_amount": True, "sequence": 0,
            "price_include_override": "tax_excluded",
        })
        product_ts = self._create_product(name="Article taxe spécifique", lst_price=1000.0,
                                          taxes_id=[(6, 0, (ts | self.tax_b).ids)])
        move = self._create_invoice([], move_type="out_invoice")
        move.invoice_line_ids = [(0, 0, {"product_id": product_ts.id, "quantity": 1, "price_unit": 1000.0})]
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        item = self._payload(move)["items"][0]
        self.assertAlmostEqual(item["taxSpecificAmount"], 50.0, places=2)
        self.assertAlmostEqual(item["taxSpecificValue"], 5.0, places=2)

    def test_specific_tax_with_ttc_blocked(self):
        """Taxe spécifique combinée à une TVA comprise (TTC) : refusée (conclusion du 18/11/2026,
        les totaux Odoo/DGI divergeraient sinon)."""
        ts = self.env["account.tax"].create({
            "name": "Recette TS TTC", "amount": 5, "amount_type": "percent", "type_tax_use": "sale",
            "fyscalys_specific": True, "include_base_amount": True, "sequence": 0,
            "price_include_override": "tax_excluded",
        })
        tax_ttc = self.env["account.tax"].create({
            "name": "Recette TVA 16% TTC", "amount": 16, "amount_type": "percent", "type_tax_use": "sale",
            "fyscalys_dgi_group": "B", "price_include_override": "tax_included", "sequence": 10,
        })
        product_ttc = self._create_product(name="Article TS+TTC", lst_price=1218.0,
                                           taxes_id=[(6, 0, (ts | tax_ttc).ids)])
        move = self._create_invoice([], move_type="out_invoice")
        move.invoice_line_ids = [(0, 0, {"product_id": product_ttc.id, "quantity": 1, "price_unit": 1218.0})]
        with self.assertRaises(UserError):
            move.action_post()


@tagged("post_install", "-at_install")
class TestNormalizationRateGuard(FyscalysTestCommon):
    """Garde-fou du 27/11/2026 : un taux de change de 1 alors qu'aucun vrai taux n'est enregistré dans
    Odoo pour cette devise est toujours bloqué, dans les deux modes de taux (incident réel du
    26-27/11/2026 : une facture était partie sans conversion, 1 $ = 1 CDF)."""

    def test_silent_rate_of_one_blocked_in_both_modes(self):
        usd = self.env.ref("base.USD")
        usd.active = True
        # Aucun taux enregistré pour USD : res.currency._get_rates retombe silencieusement sur 1.
        self.env["res.currency.rate"].search([
            ("currency_id", "=", usd.id), ("company_id", "in", (False, self.env.company.id))]).unlink()
        for mode in ("normalization", "operator"):
            move = self._create_invoice([(1, 100)], currency_id=usd.id, fyscalys_rate_mode=mode)
            with self.assertRaises(UserError, msg=f"mode {mode}"):
                move.action_post()

    def test_real_rate_of_one_accepted(self):
        usd = self.env.ref("base.USD")
        usd.active = True
        self.env["res.currency.rate"].create({
            "currency_id": usd.id, "company_id": self.env.company.id,
            "name": fields.Date.today(), "rate": 1.0,
        })
        move = self._create_invoice([(1, 100)], currency_id=usd.id, fyscalys_rate_mode="operator")
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")


@tagged("post_install", "-at_install")
class TestNormalizationNonCdfCompany(FyscalysTestCommon):
    """Société dont la comptabilité n'est pas en CDF (incident réel du 27/11/2026, besoin client
    confirmé) : conversion en deux temps, toujours vers le vrai CDF, jamais la devise de la société."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.usd = cls.env.ref("base.USD")
        cls.usd.active = True
        cls.env.company.currency_id = cls.usd

    def test_blocked_without_real_cdf_rate(self):
        move = self._create_invoice([(1, 100)])  # facture en USD = devise de la société : pas de conversion visible
        with self.assertRaises(UserError):
            move.action_post()

    def test_normalized_with_real_cdf_rate(self):
        cdf = self.env.company._fyscalys_cdf()
        self.env["res.currency.rate"].create({
            "currency_id": cdf.id, "company_id": self.env.company.id,
            "name": fields.Date.today(),
            "rate": 2500.0,  # société en USD (devise de rate=1 implicite) : 1 USD = 2 500 CDF
        })
        move = self._create_invoice([(1, 100)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        payload = self._payload(move)
        self.assertEqual(payload["curCode"], "CDF")
        self.assertAlmostEqual(payload["items"][0]["price"], 250_000.0, places=2)
