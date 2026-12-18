"""Bouton « Imprimer avec Fyscalys » : la facture normalisée est rendue par le service de rendu
Fyscalys (POST /partner/templates/{id}/render) avec le modèle retenu par la société ; les
éléments DGI viennent de la normalisation (uid), le PDF est joint à la facture."""
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.fyscalys_sfe.models import fyscalys_client as fc

from .common import FyscalysTestCommon, fake_normalize

PDF = b"%PDF-1.7\n% facture de test\n%%EOF\n"


@tagged("post_install", "-at_install")
class TestTemplatePrint(FyscalysTestCommon):

    def setUp(self):
        super().setUp()
        self.env.company.write({"fyscalys_template_id": "tpl-123", "fyscalys_template_name": "Fyscalys Classique"})

    def _normalized_invoice(self):
        move = self._create_invoice([(2, 500)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        return move

    def test_prints_with_template_and_normalization(self):
        move = self._normalized_invoice()
        self.assertTrue(move.fyscalys_template_ready)
        with patch.object(fc, "render_template", return_value=PDF) as render:
            action = move.action_fyscalys_template_print()
        company, template_id, data = render.call_args.args
        self.assertEqual(template_id, "tpl-123")
        self.assertEqual(render.call_args.kwargs["normalization_uid"], move.fyscalys_uid)
        # Contrat InvoiceDataTemplate : la facture telle qu'affichée par Odoo, sans éléments DGI
        # (Fyscalys les reprend de la normalisation). Numéro DGI par défaut (fyscalys_print_number_fyscalys).
        self.assertEqual(data["number"], move.fyscalys_invoice_number)
        self.assertEqual(len(data["lines"]), 1)
        self.assertEqual(data["totalTTC"], move.amount_total)
        self.assertNotIn("security", data)
        self.assertFalse(data["isDownloaded"])
        # PDF joint à la facture et proposé au téléchargement ; impression comptée (duplicata ensuite).
        attachment = self.env["ir.attachment"].search([("res_model", "=", "account.move"), ("res_id", "=", move.id),
                                                       ("mimetype", "=", "application/pdf")], limit=1, order="id desc")
        self.assertEqual(attachment.raw.content, PDF)
        self.assertIn(f"/web/content/{attachment.id}", action["url"])
        self.assertEqual(move.fyscalys_print_count, 1)

    def test_second_print_is_duplicate(self):
        move = self._normalized_invoice()
        move.fyscalys_print_count = 1
        with patch.object(fc, "render_template", return_value=PDF) as render:
            move.action_fyscalys_template_print()
        self.assertTrue(render.call_args.args[2]["isDownloaded"])

    def test_print_number_setting_independent_per_method(self):
        """Les deux réglages (impression Odoo / impression Fyscalys) sont indépendants : changer l'un
        ne change pas l'autre (demande du client, 18/12/2026)."""
        move = self._normalized_invoice()
        self.env.company.fyscalys_print_number_fyscalys = "odoo"
        # Impression Odoo (fyscalys_print_name) reste sur le numéro DGI, réglage inchangé.
        self.assertEqual(move.fyscalys_print_name, move.fyscalys_invoice_number)
        # Impression Fyscalys bascule sur le numéro Odoo, seul son propre réglage a changé.
        data = move._fyscalys_template_data()
        self.assertEqual(data["number"], move.name)

    def test_client_type_label_not_code(self):
        move = self._normalized_invoice()
        move.commercial_partner_id.fyscalys_client_type = "PM"
        data = move._fyscalys_template_data()
        self.assertEqual(data["client"]["type"], dict(move.commercial_partner_id._fields["fyscalys_client_type"].selection)["PM"])

    def test_requires_normalized_invoice(self):
        self.env.company.fyscalys_instant_normalization = False
        move = self._create_invoice([(1, 1000)])
        move.action_post()
        with patch.object(fc, "render_template") as render, self.assertRaises(UserError):
            move.action_fyscalys_template_print()
        render.assert_not_called()

    def test_requires_chosen_template(self):
        move = self._normalized_invoice()
        self.env.company.write({"fyscalys_template_id": False, "fyscalys_template_name": False})
        self.assertFalse(move.fyscalys_template_ready)
        with patch.object(fc, "render_template") as render, self.assertRaises(UserError):
            move.action_fyscalys_template_print()
        render.assert_not_called()
