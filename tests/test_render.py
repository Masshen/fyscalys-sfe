"""Rendu : le QR (segno, puis repli reportlab, puis repli HTTP) donne bien une valeur dans tous les
cas — y compris quand aucune bibliothèque de rendu PNG système n'est disponible (incident réel du
30/11/2026 chez un client, `reportlab.graphics.utils.RenderPMError`) — et le PDF imprimé contient
les bonnes valeurs DGI (code, n° de facture, compteurs, QR)."""
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.fyscalys_sfe.models import fyscalys_client as fc

from .common import FyscalysTestCommon, fake_normalize


@tagged("post_install", "-at_install")
class TestQrRendering(FyscalysTestCommon):

    def _normalized_move(self):
        move = self._create_invoice([(1, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        return move

    def test_qr_rendered_with_segno(self):
        """Cas normal : `segno` est disponible (dépendance Python pure, aucune installation système),
        le QR s'affiche en data URI et sur la fiche, sans avertissement."""
        move = self._normalized_move()
        self.assertTrue(move.fyscalys_qr_url.startswith("data:image/png;base64,"))
        self.assertTrue(move.fyscalys_qr_image)

    def test_qr_falls_back_when_no_png_renderer_at_all(self):
        """Régression du 30/11/2026 : ni `segno` ni une bibliothèque de rendu PNG système
        (reportlab/rlPyCairo) disponibles — l'ouverture de la facture ne doit jamais planter, le QR
        imprimé (`fyscalys_qr_url`) se replie sur la route HTTP du code-barres, l'aperçu de la fiche
        (`fyscalys_qr_image`) se contente d'être vide."""
        move = self._normalized_move()
        with patch.object(type(move), "_fyscalys_qr_png", side_effect=RuntimeError("bibliothèque de rendu PNG absente")):
            move.invalidate_recordset(["fyscalys_qr_url", "fyscalys_qr_image"])
            self.assertTrue(move.fyscalys_qr_url.startswith("/report/barcode/"))
            self.assertFalse(move.fyscalys_qr_image)

    def test_segno_requires_no_system_package(self):
        """Vérifie que la dépendance réellement utilisée (`segno`) est un module Python pur : pas de
        bibliothèque compilée du système (contrairement à reportlab/rlPyCairo/pycairo)."""
        import segno
        self.assertTrue(segno.__file__.endswith(".py"), "segno devrait être un module Python pur (.py)")


@tagged("post_install", "-at_install")
class TestInvoicePrintedContent(FyscalysTestCommon):

    def test_report_html_contains_dgi_values(self):
        """Le rapport imprimé (bloc DGI) contient le code DEF/DGI, le n° de facture Fyscalys, les
        compteurs et le QR — pas seulement enregistrés sur la facture, réellement dans le PDF/HTML."""
        # Nom officiel DGI et adresse de la caisse : en base dès la vérification du jeton (voir
        # fyscalys_outlet.py), pas renseignés par le socle commun (pas de vérification réseau en test).
        self.outlet.write({"official_name": "CROWN TOWER", "address": "126 Boulevard du 30 juin\nKINSHASA"})
        move = self._create_invoice([(1, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        html = self.env["ir.actions.report"]._render_qweb_html("account.account_invoices", move.ids)[0]
        html = html.decode() if isinstance(html, bytes) else html
        self.assertIn(move.fyscalys_code, html)
        self.assertIn(move.fyscalys_invoice_number, html)
        self.assertIn(move.fyscalys_counters, html)
        self.assertIn("data:image/png;base64,", html)
        # Repérés manquants le 07/12/2026 en comparant au portail de vérification de la DGI : l'ISF
        # (constante, jamais imprimée avant), le nom officiel DGI et l'adresse/contact de la caisse
        # (déjà en base — fyscalys.outlet.official_name/address — mais jamais affichés sur la facture).
        self.assertIn("SCG-FYS-01", html)
        self.assertIn("CROWN TOWER", html)
        self.assertIn("126 Boulevard du 30 juin", html)

    def test_report_duplicate_marks_duplicata(self):
        """Une deuxième impression (fyscalys_print_count > 0, incrémenté par `_render_qweb_pdf` à
        chaque rendu PDF réel, SFE 1.8/2.1 f) porte la mention DUPLICATA."""
        move = self._create_invoice([(1, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        move.fyscalys_print_count = 1
        html = self.env["ir.actions.report"]._render_qweb_html("account.account_invoices", move.ids)[0]
        html = html.decode() if isinstance(html, bytes) else html
        self.assertIn("DUPLICATA", html)

    def test_print_count_increments_on_pdf_render(self):
        """`_render_qweb_pdf` incrémente bien le compteur à chaque rendu PDF réel d'une facture
        normalisée (SFE 1.8/2.1 f) : le premier PDF est l'original, les suivants des duplicatas."""
        move = self._create_invoice([(1, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_print_count, 0)
        self.env["ir.actions.report"]._render_qweb_pdf("account.account_invoices", res_ids=move.ids)
        self.assertEqual(move.fyscalys_print_count, 1)

    def test_unnormalized_invoice_printing_blocked_by_default(self):
        """Réglage « Interdire l'impression et l'envoi d'une facture non normalisée » (actif par défaut,
        SFE 1.5) : une facture restée « À normaliser » ne s'imprime pas (le blocage a lieu avant même
        le rendu PDF, pas au rendu HTML intermédiaire)."""
        self.env.company.fyscalys_instant_normalization = False
        move = self._create_invoice([(1, 1000)])
        move.action_post()
        self.assertEqual(move.fyscalys_state, "to_send")
        with self.assertRaises(UserError):
            self.env["ir.actions.report"]._pre_render_qweb_pdf("account.account_invoices", res_ids=move.ids)
