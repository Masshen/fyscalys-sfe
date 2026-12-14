"""Trois demandes du DAF d'un client (07/12/2026), construites comme des réglages optionnels par
société (pas un comportement imposé) : groupe d'accès réellement restreint (pas automatique pour tout
facturier), choix de la caisse après validation, et exclusion par journal comptable."""
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged
from odoo.tools.safe_eval import safe_eval

from odoo.addons.fyscalys_sfe.models import fyscalys_client as fc

from .common import FyscalysTestCommon, fake_mcf_token, fake_normalize


@tagged("post_install", "-at_install")
class TestDgiAccessGroup(FyscalysTestCommon):
    """Le groupe « Normalisation DGI » (Utilisateur) n'est plus accordé automatiquement à tout
    facturier : il doit être assigné explicitement. La normalisation continue de fonctionner pour un
    facturier qui ne l'a pas — seul l'affichage (onglet, bandeaux, bouton) lui est caché."""

    def test_invoicing_group_no_longer_implies_dgi_user(self):
        basic = new_test_user(self.env, login="fyscalys_basic_invoicer", groups="account.group_account_invoice")
        self.assertFalse(basic.has_group("fyscalys_sfe.group_fyscalys_user"),
                         "Un simple facturier ne doit plus avoir le groupe DGI automatiquement (régression du 07/12/2026).")

    def test_account_manager_no_longer_implies_dgi_manager(self):
        """Décision du 09/12/2026 (demande du client) : la comptabilité et la normalisation DGI sont
        des sujets complètement séparés, aux deux niveaux — administrateur comptable n'implique plus
        administrateur DGI (régression par rapport à la décision initiale du 07/12/2026)."""
        manager = new_test_user(self.env, login="fyscalys_accountant_manager", groups="account.group_account_manager")
        self.assertFalse(manager.has_group("fyscalys_sfe.group_fyscalys_manager"))
        self.assertFalse(manager.has_group("fyscalys_sfe.group_fyscalys_user"))

    def test_non_privileged_user_can_post_and_normalize(self):
        """Un facturier sans le groupe DGI valide et normalise normalement, sur sa propre caisse (pas
        d'erreur d'accès : _compute_fyscalys_outlet_id, _fyscalys_check_outlet_rights, _fyscalys_token
        doivent fonctionner en sudo, indépendamment du groupe de l'utilisateur courant)."""
        basic = new_test_user(self.env, login="fyscalys_basic_invoicer_2", groups="account.group_account_invoice")
        self.assertFalse(basic.has_group("fyscalys_sfe.group_fyscalys_user"))
        self.env["fyscalys.outlet"].with_context(fyscalys_no_push=True).create({
            "name": "Caisse du facturier basique", "company_id": self.env.company.id,
            "user_id": basic.id, "mcf_token": fake_mcf_token(),
        })
        # Créée directement avec_user(basic) : fyscalys_outlet_id (stocké) doit se résoudre sur SA
        # caisse dès la création, pas celle d'un autre récupérée après coup par with_user().
        move = self.env["account.move"].with_user(basic).create({
            "move_type": "out_invoice", "partner_id": self.partner.id, "invoice_date": fields.Date.today(),
            "invoice_line_ids": [(0, 0, {"product_id": self.product.id, "quantity": 1, "price_unit": 1000.0})],
        })
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")
        self.assertTrue(move.fyscalys_code)

    def test_non_privileged_user_can_post_with_incomplete_dgi_data(self):
        """Décision du 07/12/2026 (demande du DAF) : un facturier sans le groupe DGI ne doit être bloqué
        par aucun contrôle de complétude DGI à la validation — client sans NIF ici. La facture se valide
        normalement et échoue ensuite en arrière-plan (« En erreur »), invisible pour lui."""
        basic = new_test_user(self.env, login="fyscalys_basic_invoicer_3", groups="account.group_account_invoice")
        self.assertFalse(basic.has_group("fyscalys_sfe.group_fyscalys_user"))
        self.env["fyscalys.outlet"].with_context(fyscalys_no_push=True).create({
            "name": "Caisse du facturier basique 3", "company_id": self.env.company.id,
            "user_id": basic.id, "mcf_token": fake_mcf_token(),
        })
        partner_no_nif = self.env["res.partner"].create(
            {"name": "Client sans NIF (facturier non privilégié)", "is_company": True, "fyscalys_client_type": "PM"})
        move = self.env["account.move"].with_user(basic).create({
            "move_type": "out_invoice", "partner_id": partner_no_nif.id, "invoice_date": fields.Date.today(),
            "invoice_line_ids": [(0, 0, {"product_id": self.product.id, "quantity": 1, "price_unit": 1000.0})],
        })
        def _unexpected_call(*args, **kwargs):
            raise AssertionError("fyscalys_client.normalize ne doit pas être appelé : le NIF manquant "
                                 "doit être détecté localement, avant tout envoi.")

        with patch.object(fc, "normalize", _unexpected_call):
            move.action_post()  # ne lève pas, contrairement à un utilisateur du groupe DGI (même client).
        self.assertEqual(move.state, "posted")
        self.assertEqual(move.fyscalys_state, "error")
        self.assertIn("NIF", move.fyscalys_error)

    def test_privileged_user_still_blocked_by_incomplete_dgi_data(self):
        """Même client sans NIF, mais validé par un utilisateur du groupe DGI : toujours bloquant,
        comme avant (régression de `test_invoice_on_eligible_journal_still_requires_nif`)."""
        partner_no_nif = self.env["res.partner"].create(
            {"name": "Client sans NIF (utilisateur DGI)", "is_company": True, "fyscalys_client_type": "PM"})
        move = self._create_invoice([(1, 1000)], partner=partner_no_nif)
        with self.assertRaises(UserError):
            move.action_post()

    def test_outlet_field_editable_but_restricted_for_non_manager(self):
        """Corrigé le 07/12/2026 (régression du jour même, repérée en testant) : un utilisateur DGI
        simple doit rester capable de choisir SA PROPRE caisse (sinon une facture dont la caisse n'a
        pas pu être résolue automatiquement le bloquerait sans recours, lui qui peut pourtant cliquer
        « Normaliser (DGI) » comme tout utilisateur du groupe) — mais pas celle d'un autre : seul le
        domaine proposé change, pas la possibilité d'éditer le champ."""
        basic = new_test_user(self.env, login="fyscalys_outlet_field_basic",
                              groups="account.group_account_invoice,fyscalys_sfe.group_fyscalys_user")
        self.env["fyscalys.outlet"].with_context(fyscalys_no_push=True).create({
            "name": "Caisse du facturier basique (champ)", "company_id": self.env.company.id,
            "user_id": basic.id, "mcf_token": fake_mcf_token(),
        })
        move = self._create_invoice([(1, 1000)])

        import re
        field_node = lambda arch: next(iter(re.findall(r'<field name="fyscalys_outlet_id"[^/]*/>', arch)), "")
        node_basic = field_node(move.with_user(basic).get_view()["arch"])
        node_manager = field_node(move.get_view()["arch"])  # self.env.user : admin comptable du socle commun.
        self.assertIn("domain=\"[('user_id', '=', uid)]\"", node_basic,
                     "Le champ doit rester modifiable pour un utilisateur DGI simple, restreint à sa propre caisse.")
        self.assertNotIn('readonly="1"', node_basic, "Le champ ne doit plus être totalement verrouillé.")
        self.assertNotIn("domain=\"[('user_id', '=', uid)]\"", node_manager,
                        "Un administrateur garde le choix de n'importe quelle caisse de la société.")


@tagged("post_install", "-at_install")
class TestDgiDeferOutletChoice(FyscalysTestCommon):
    """Société en « choix de la caisse après validation » : la validation ne contrôle plus la caisse,
    qui doit être choisie ensuite (par un administrateur) avant l'envoi réel."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.fyscalys_defer_outlet_choice = True

    def test_validation_succeeds_without_outlet(self):
        move = self._create_invoice([(1, 1000)])
        self.assertFalse(move.fyscalys_outlet_id, "La caisse ne doit jamais être résolue automatiquement en mode différé.")
        move.action_post()
        self.assertEqual(move.fyscalys_state, "to_send")
        self.assertFalse(move.fyscalys_outlet_id)

    def test_instant_normalization_waits_for_outlet_then_manual_send_works(self):
        self.assertTrue(self.env.company.fyscalys_instant_normalization)
        move = self._create_invoice([(1, 1000)])
        move.action_post()
        # Normalisation instantanée active, mais pas d'envoi automatique tant que la caisse manque.
        self.assertEqual(move.fyscalys_state, "to_send")
        move.fyscalys_outlet_id = self.outlet
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_fyscalys_send()
        self.assertEqual(move.fyscalys_state, "done")


@tagged("post_install", "-at_install")
class TestDgiManualNormalizationSkipsValidationChecks(FyscalysTestCommon):
    """Décision du 09/12/2026 (demande du client) : une société en normalisation manuelle ne vérifie
    plus rien à la validation, quel que soit le groupe de l'utilisateur — tout est contrôlé seulement
    au moment de cliquer « Normaliser (DGI) »."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.fyscalys_instant_normalization = False

    def test_validation_checks_nothing_even_for_privileged_user(self):
        """Même un administrateur DGI (self.env.user, voir common.py) n'est plus bloqué à la
        validation : ni caisse, ni NIF du client, rien — la facture reste « À normaliser »."""
        partner_no_nif = self.env["res.partner"].create(
            {"name": "Client sans NIF (normalisation manuelle)", "is_company": True, "fyscalys_client_type": "PM"})
        move = self._create_invoice([(1, 1000)], partner=partner_no_nif)
        move.fyscalys_outlet_id = False  # aucune caisse non plus.
        move.action_post()  # ne lève pas, bien que l'utilisateur soit privilégié.
        self.assertEqual(move.state, "posted")
        self.assertEqual(move.fyscalys_state, "to_send")

    def test_manual_normalize_still_checks_everything(self):
        """Mais cliquer « Normaliser (DGI) » doit, lui, tout vérifier et bloquer si besoin."""
        partner_no_nif = self.env["res.partner"].create(
            {"name": "Client sans NIF (normalisation manuelle 2)", "is_company": True, "fyscalys_client_type": "PM"})
        move = self._create_invoice([(1, 1000)], partner=partner_no_nif)
        move.action_post()
        self.assertEqual(move.fyscalys_state, "to_send")
        with self.assertRaises(UserError):
            move.action_fyscalys_send()


@tagged("post_install", "-at_install")
class TestDgiJournalEligibility(FyscalysTestCommon):
    """Un journal non soumis à la DGI (fyscalys_ok=False) exclut ses factures de tout le pipeline
    Fyscalys, pas seulement de l'affichage : précontrôles, normalisation, blocage d'impression."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.other_journal = cls.company_data["default_journal_sale"].copy({"name": "Ventes sans TVA", "code": "VSANS"})
        cls.other_journal.fyscalys_ok = False

    def test_invoice_on_non_eligible_journal_is_never_touched(self):
        # Client sans NIF : bloquerait la validation sur un journal soumis à la DGI (precheck), mais
        # pas ici, puisque ce journal est exclu de tout le pipeline, précontrôle compris.
        partner = self.env["res.partner"].create({"name": "Client sans NIF", "is_company": True, "fyscalys_client_type": "PM"})
        move = self._create_invoice([(1, 1000)], partner=partner, journal_id=self.other_journal.id)
        move.action_post()
        self.assertFalse(move.fyscalys_state)
        self.assertFalse(move.fyscalys_enabled)

    def test_invoice_on_eligible_journal_still_requires_nif(self):
        partner = self.env["res.partner"].create({"name": "Client sans NIF 2", "is_company": True, "fyscalys_client_type": "PM"})
        move = self._create_invoice([(1, 1000)], partner=partner)
        with self.assertRaises(UserError):
            move.action_post()

    def test_printing_not_blocked_on_non_eligible_journal(self):
        partner = self.env["res.partner"].create({"name": "Client sans NIF 3", "is_company": True, "fyscalys_client_type": "PM"})
        move = self._create_invoice([(1, 1000)], partner=partner, journal_id=self.other_journal.id)
        move.action_post()
        # Ne doit pas lever, contrairement à une facture d'un journal soumis, restée « À normaliser ».
        self.env["ir.actions.report"]._pre_render_qweb_pdf("account.account_invoices", res_ids=move.ids)

    def test_dgi_tab_stays_visible_after_journal_excluded_post_normalization(self):
        """Bug trouvé le 07/12/2026 en testant : décocher « Normalisation DGI » sur le journal d'une
        facture déjà normalisée faisait disparaître tout l'onglet DGI (code DEF/DGI, QR, DEF NID…) —
        les données restaient en base, seul l'affichage dépendait à tort du réglage ACTUEL du journal
        (fyscalys_enabled) plutôt que de l'état réel de la facture (fyscalys_state)."""
        move = self._create_invoice([(1, 1000)])
        with patch.object(fc, "normalize", fake_normalize()):
            move.action_post()
        self.assertEqual(move.fyscalys_state, "done")

        move.journal_id.fyscalys_ok = False
        move.invalidate_recordset()
        self.assertFalse(move.fyscalys_enabled, "Le journal est maintenant exclu : fyscalys_enabled doit passer à faux.")
        self.assertEqual(move.fyscalys_state, "done", "L'état DGI reste enregistré malgré l'exclusion du journal après coup.")

        invisible_expr = "move_type not in ('out_invoice', 'out_refund') or (not fyscalys_enabled and not fyscalys_state)"
        values = {"move_type": move.move_type, "fyscalys_enabled": move.fyscalys_enabled, "fyscalys_state": move.fyscalys_state}
        self.assertFalse(safe_eval(invisible_expr, values),
                         "L'onglet DGI doit rester visible pour une facture déjà normalisée, même si le journal est exclu ensuite.")


@tagged("post_install", "-at_install")
class TestDgiCreditNoteOnUnnormalizedOrigin(FyscalysTestCommon):
    """Décision du 07/12/2026 (demande du DAF) : un avoir sur une facture jamais normalisée n'a rien à
    corriger, annuler ni reprendre auprès de la DGI — il se crée comme un avoir Odoo ordinaire, sans type
    d'avoir (DGI) exigé ni affiché, et reste hors du circuit de normalisation."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # L'origine reste « À normaliser », jamais envoyée (normalisation manuelle).
        cls.env.company.fyscalys_instant_normalization = False

    def test_wizard_does_not_require_dgi_type(self):
        origin = self._create_invoice([(1, 1000)])
        origin.action_post()
        self.assertEqual(origin.fyscalys_state, "to_send")

        reversal = self.env["account.move.reversal"].with_context(
            active_model="account.move", active_ids=origin.ids
        ).create({"journal_id": origin.journal_id.id})
        self.assertFalse(reversal.fyscalys_required,
                         "Le type d'avoir (DGI) ne doit pas être exigé : la facture d'origine n'a jamais été normalisée.")
        avoir = self.env["account.move"].browse(reversal.refund_moves()["res_id"])  # ne doit pas lever.
        self.assertFalse(avoir.fyscalys_reference_type)
        self.assertFalse(avoir.fyscalys_reference_type_applicable)

        def _unexpected_call(*args, **kwargs):
            raise AssertionError("fyscalys_client.normalize ne doit pas être appelé : cet avoir est hors du "
                                 "circuit DGI (origine jamais normalisée, aucun type choisi).")

        with patch.object(fc, "normalize", _unexpected_call):
            avoir.action_post()
        self.assertEqual(avoir.state, "posted")
        self.assertFalse(avoir.fyscalys_state, "Un avoir sur une origine non normalisée reste hors du circuit DGI.")

    def test_explicit_type_still_blocks_if_origin_not_normalized(self):
        """Un type choisi malgré tout (ex. depuis le formulaire) reste traité normalement : le contrôle
        d'origine normalisée s'applique toujours (comme avant, voir
        test_normalization.test_credit_note_against_unnormalized_origin_blocked). Depuis le 09/12/2026,
        la société étant en normalisation manuelle (voir setUpClass), le blocage n'apparaît qu'au clic
        sur « Normaliser (DGI) », plus à la validation elle-même (décision du client)."""
        origin = self._create_invoice([(1, 1000)])
        origin.action_post()
        reversal = self.env["account.move.reversal"].with_context(
            active_model="account.move", active_ids=origin.ids
        ).create({"journal_id": origin.journal_id.id, "fyscalys_reference_type": "COR"})
        avoir = self.env["account.move"].browse(reversal.refund_moves()["res_id"])
        avoir.action_post()  # ne bloque plus à la validation (normalisation manuelle).
        self.assertEqual(avoir.fyscalys_state, "to_send")
        with self.assertRaises(UserError):
            avoir.action_fyscalys_send()

    def test_credit_note_origin_fields_editable_in_dgi_tab(self):
        """Décision du 14/12/2026 (demande du client) : le type d'avoir est modifiable depuis l'onglet
        DGI (comme la caisse), même une fois l'avoir posté — pour ne pas avoir à le remettre en
        brouillon quand un circuit externe (retour marchandise, remboursement de caisse POS) l'a
        laissé sans type choisi. Le groupe reste visible même sans origine déjà choisie (sinon rien à
        compléter)."""
        import re
        arch = self.env.ref("fyscalys_sfe.view_move_form_fyscalys").arch
        self.assertIn("""string="Facture de base" invisible="move_type != 'out_refund'\"""", arch,
                      "Le groupe doit rester visible même sans facture d'origine déjà choisie.")
        base_section = arch.split('string="Facture de base"')[1]
        type_node = next(iter(re.findall(r'<field name="fyscalys_reference_type"[^/]*/>', base_section)), "")
        self.assertNotIn('readonly="1"', type_node,
                         "Le type d'avoir ne doit plus être verrouillé en permanence.")
        self.assertIn("readonly=\"fyscalys_state in ('pending', 'done')\"", type_node,
                     "Même règle de modifiabilité que la caisse : verrouillé seulement une fois confirmé/normalisé.")

    def test_credit_note_origin_field_locked_once_set(self):
        """Décision du 14/12/2026 (demande du client) : contrairement au type d'avoir, la facture
        d'origine ne doit être modifiable que tant qu'elle n'a pas encore de valeur — une fois
        renseignée (automatiquement ou à la main), elle se verrouille aussitôt, pour qu'on ne puisse
        jamais rattacher par erreur l'avoir à une autre facture que la bonne."""
        import re
        arch = self.env.ref("fyscalys_sfe.view_move_form_fyscalys").arch
        base_section = arch.split('string="Facture de base"')[1]
        origin_node = next(iter(re.findall(r'<field name="reversed_entry_id"[^/]*/>', base_section)), "")
        self.assertIn("readonly=\"fyscalys_state in ('pending', 'done') or reversed_entry_id\"", origin_node,
                     "La facture d'origine doit se verrouiller dès qu'elle est renseignée, pas seulement une fois normalisée.")

    def test_credit_note_list_shows_dgi_columns(self):
        """Décision du 14/12/2026 (demande du client) : la liste des avoirs doit afficher les mêmes
        colonnes DGI que la liste des factures (N° DGI, code DEF/DGI, DEF NID, état) — la liste des
        avoirs utilise sa propre vue (account.view_out_credit_note_tree), jamais héritée jusqu'ici."""
        arch = self.env.ref("fyscalys_sfe.view_out_credit_note_tree_fyscalys").arch
        for field_name in ("fyscalys_invoice_number", "fyscalys_code", "fyscalys_nim", "fyscalys_state"):
            self.assertIn(f'<field name="{field_name}"', arch)
