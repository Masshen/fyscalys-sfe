import base64
import io
import json
import logging
from urllib.parse import quote

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_date, html2plaintext

from . import fyscalys_client
from .res_partner import NIF_REQUIRED

_logger = logging.getLogger(__name__)

try:
    import segno
except ImportError:
    segno = None

# Natures de facture d'avoir DGI (mêmes libellés que les applications Fyscalys). COR, RAN et RAM
# renvoient à une facture d'origine normalisée ; RRR n'a pas de facture de référence.
CREDIT_NATURES = [
    ("COR", "Correction"),
    ("RAN", "Annulation"),
    ("RAM", "Avoir suite reprise"),
    ("RRR", "RRR (remise, ristourne, rabais)"),
]

# Code d'article « hors champ » exigé par la DGI (cas de recette SFE 29).
OFF_SCREEN_CODE = "HORS CHAMP"

# Moyens de paiement DGI (PaymentMethodProvider de l'API Fyscalys).
DGI_PAYMENTS = [
    ("CREDIT", "Crédit (paiement différé)"),
    ("ESPECES", "Espèces"),
    ("VIREMENT", "Virement"),
    ("MOBILEMONEY", "Mobile money"),
    ("CARTEBANCAIRE", "Carte bancaire"),
    ("CHEQUES", "Chèques"),
    ("AUTRE", "Autres"),
]


# Type de facture Odoo → type DGI (facture de vente, facture d'avoir).
TYPE_MAP = {"out_invoice": "FV", "out_refund": "FA"}
# Types de document DGI, imprimés sur la facture (mention exigée, par ex. pour l'exportation).
DGI_TYPES = [
    ("FV", "Facture de vente"),
    ("FT", "Facture d'acompte"),
    ("FA", "Facture d'avoir"),
    ("EV", "Facture de vente à l'exportation"),
    ("ET", "Facture d'acompte à l'exportation"),
    ("EA", "Facture d'avoir à l'exportation"),
]


class AccountMove(models.Model):
    _inherit = "account.move"

    # to_send : à envoyer (rien n'est parti) ; sending : envoi en cours ; check : issue inconnue, à
    # rechercher chez Fyscalys avant tout renvoi ; pending : enregistrée, confirmation DGI attendue ;
    # done : normalisée ; error : refusée (rien n'a été enregistré), à corriger.
    fyscalys_state = fields.Selection(
        [("to_send", "À normaliser"), ("sending", "Envoi en cours"), ("check", "À vérifier"),
         ("pending", "En attente DGI"), ("done", "Normalisée"), ("error", "En erreur")],
        string="État DGI", copy=False, tracking=True, index=True)
    fyscalys_sent_at = fields.Datetime("Dernier envoi", copy=False, readonly=True)
    fyscalys_print_count = fields.Integer(
        "Impressions", copy=False, readonly=True,
        help="Nombre de documents PDF produits pour la facture normalisée : la première impression ou le premier envoi "
             "est l'original, les suivants portent la mention DUPLICATA (SFE 1.8, 2.1 f).")
    fyscalys_attempts = fields.Integer("Envois", copy=False, readonly=True)
    fyscalys_request = fields.Text("Demande envoyée", copy=False, readonly=True)
    fyscalys_ambiguous = fields.Boolean(
        "Réponse DGI ambiguë", copy=False, readonly=True,
        help="La DGI a pu enregistrer la facture sans le confirmer : elle n'est pas renvoyée automatiquement.")
    fyscalys_payment_method = fields.Selection(
        DGI_PAYMENTS, string="Moyen de paiement DGI", copy=False,
        compute="_compute_fyscalys_payment_method", store=True, readonly=False, precompute=True,
        help="Moyen de paiement déclaré à la DGI. Crédit : la facture sera payée plus tard. "
             "Par défaut, celui des réglages (Paramètres › Fyscalys SFE).")
    # Totaux enregistrés par la DGI (réponse), pour les comparer à ceux d'Odoo.
    fyscalys_dgi_total = fields.Float("Total DGI (FC)", copy=False, readonly=True, digits=(16, 2))
    fyscalys_dgi_vat = fields.Float("TVA DGI (FC)", copy=False, readonly=True, digits=(16, 2))
    fyscalys_dgi_cur_total = fields.Float("Équivalent USD (DGI)", copy=False, readonly=True, digits=(16, 2))
    fyscalys_gap = fields.Float("Écart Odoo / DGI (FC)", copy=False, readonly=True, digits=(16, 2),
                                help="Total DGI moins total d'Odoo, tous deux en CDF, après normalisation.")
    fyscalys_gap_estimate = fields.Float("Écart prévu (FC)", compute="_compute_fyscalys_gap_estimate", digits=(16, 2))
    fyscalys_code = fields.Char("Code DEF/DGI", copy=False, readonly=True)
    fyscalys_counters = fields.Char("Compteurs", copy=False, readonly=True)
    fyscalys_nim = fields.Char("DEF NID", copy=False, readonly=True, help="Identifiant du module e-MCF (NIM) renvoyé par la DGI.")
    fyscalys_datetime = fields.Char("Date DGI", copy=False, readonly=True)
    fyscalys_qr = fields.Char("QR DGI", copy=False, readonly=True)
    fyscalys_uid = fields.Char("UID DGI", copy=False, readonly=True)
    fyscalys_invoice_number = fields.Char(
        "N° de facture DGI", copy=False, readonly=True, index=True,
        help="Numéro attribué par Fyscalys (séquence de la société, sans trou) et enregistré à la DGI.")
    fyscalys_external_number = fields.Char(
        "N° envoyé à la DGI (logiciel)", copy=False, readonly=True,
        help="Rempli seulement si Fyscalys a réglé la société pour envoyer à la DGI le numéro du logiciel "
             "(celui d'Odoo, déjà envoyé dans chaque demande) plutôt que sa propre séquence : ce réglage se "
             "fait auprès de Fyscalys, Odoo ne peut pas le changer lui-même. Dans ce cas, ce numéro est bien "
             "celui que la DGI a réellement enregistré, à la place de « N° de facture DGI » ci-dessus.")
    fyscalys_qr_url = fields.Char(compute="_compute_fyscalys_qr_url")
    fyscalys_qr_image = fields.Image(
        "Image du QR DGI", compute="_compute_fyscalys_qr_image", compute_sudo=True,
        help="QR code de la facture normalisée (même valeur que celui imprimé).")
    fyscalys_print_name = fields.Char("Numéro imprimé", compute="_compute_fyscalys_print_name",
                                      help="Numéro affiché sur le document (réglage « Numéro imprimé »).")
    fyscalys_print_ref = fields.Char(compute="_compute_fyscalys_print_name")
    fyscalys_dgi_type = fields.Selection(DGI_TYPES, "Type de document DGI", copy=False, readonly=True,
                                         help="Type envoyé à la DGI (vente, acompte, avoir ; à l'exportation ou non).")
    # Liens facture ↔ avoirs, avec leurs références DGI distinctes.
    fyscalys_origin_number = fields.Char(related="reversed_entry_id.fyscalys_invoice_number", string="N° DGI de la facture de base")
    fyscalys_origin_code = fields.Char(related="reversed_entry_id.fyscalys_code", string="Code DEF/DGI de la facture de base")
    fyscalys_refund_ids = fields.One2many("account.move", "reversed_entry_id", string="Avoirs",
                                          domain=[("move_type", "=", "out_refund")])
    fyscalys_response = fields.Text("Réponse Fyscalys", copy=False, readonly=True)
    fyscalys_error = fields.Text("Dernière erreur", copy=False, readonly=True)
    fyscalys_outlet_id = fields.Many2one(
        "fyscalys.outlet", string="Caisse Fyscalys", copy=False, check_company=True,
        compute="_compute_fyscalys_outlet_id", store=True, readonly=False,
        help="Caisse dont le jeton e-MCF sert à normaliser la facture. Par défaut, celle de l'utilisateur connecté "
             "(sinon celle du vendeur de la facture).")
    fyscalys_currency_ids = fields.Many2many("res.currency", compute="_compute_fyscalys_currency_ids")
    fyscalys_rate_mode = fields.Selection(
        [("normalization", "Taux d'Odoo"), ("operator", "Taux de l'opérateur")],
        string="Taux de la facture", compute="_compute_fyscalys_rate_mode", store=True, readonly=False, precompute=True,
        help="Taux d'Odoo : taux de la table des taux d'Odoo à la date de la facture, verrouillé. "
             "Taux de l'opérateur : saisi à la main sur la facture. "
             "La comptabilité et la DGI utilisent le même taux.")
    fyscalys_rate_info = fields.Char("Taux appliqué", compute="_compute_fyscalys_rate_info")
    fyscalys_rate_missing = fields.Boolean(compute="_compute_fyscalys_rate_info")
    fyscalys_enabled = fields.Boolean(compute="_compute_fyscalys_enabled")
    fyscalys_reference_type = fields.Selection(
        CREDIT_NATURES, string="Type de facture d'avoir", copy=False,
        help="Nature de l'avoir exigée par la DGI et imprimée sur l'avoir. Correction, annulation et reprise : "
             "articles de la facture d'origine, à son prix, dans la limite des quantités restantes, même devise "
             "et même taux. RRR (remise, ristourne, rabais) : pas de facture de référence, lignes libres.")
    fyscalys_reference_type_applicable = fields.Boolean(compute="_compute_fyscalys_reference_type_applicable")
    # Modèle de facture Fyscalys retenu par la société (Paramètres › Fyscalys SFE › Modèles de facture).
    fyscalys_template_ready = fields.Boolean(compute="_compute_fyscalys_template_ready")

    @api.depends("company_id.fyscalys_template_id")
    def _compute_fyscalys_template_ready(self):
        for move in self:
            move.fyscalys_template_ready = bool(move.company_id.fyscalys_template_id)

    @api.depends("company_id", "move_type")
    def _compute_fyscalys_payment_method(self):
        for move in self:
            if move.move_type != "out_invoice":
                move.fyscalys_payment_method = False
            elif not move.fyscalys_payment_method:
                move.fyscalys_payment_method = move.company_id.fyscalys_payment_method or "CREDIT"

    @api.depends("company_id", "move_type", "journal_id.fyscalys_ok")
    def _compute_fyscalys_enabled(self):
        for move in self:
            move.fyscalys_enabled = move.move_type in TYPE_MAP and bool(move.company_id.fyscalys_company_id) \
                and move.journal_id.fyscalys_ok

    @api.depends("move_type", "fyscalys_enabled", "reversed_entry_id", "reversed_entry_id.fyscalys_state")
    def _compute_fyscalys_reference_type_applicable(self):
        """Le type d'avoir (DGI) n'a de sens que si la facture extournée a réellement été normalisée (ou
        qu'il n'y en a pas, cas RRR libre) : décision du 07/12/2026, demande du DAF. Un avoir sur une
        facture jamais envoyée à la DGI n'a rien à corriger, annuler ni reprendre auprès d'elle — il se
        crée comme un avoir Odoo ordinaire, sans classification ni mention DGI exigées."""
        for move in self:
            move.fyscalys_reference_type_applicable = move.move_type == "out_refund" and move.fyscalys_enabled \
                and (not move.reversed_entry_id or move.reversed_entry_id.fyscalys_state == "done")

    # Caisse de l'utilisateur connecté (celui qui facture réellement), sinon celle du vendeur
    # (invoice_user_id suit par défaut le vendeur du client, pas forcément l'utilisateur connecté),
    # sinon la seule caisse de la société. Elle ne change plus une fois la facture envoyée à la DGI.
    # Société en « choix de la caisse après validation » : jamais résolue automatiquement, laissée à un
    # administrateur « Normalisation DGI » (onglet DGI), qui seul y a accès.
    @api.depends("company_id", "invoice_user_id", "move_type")
    def _compute_fyscalys_outlet_id(self):
        # sudo : la résolution automatique de la caisse est une nécessité interne de la normalisation,
        # pas une consultation volontaire des caisses — elle doit fonctionner même pour un facturier qui
        # n'a pas le groupe « Normalisation DGI » (voir sécurité du 07/12/2026, group_fyscalys_user n'est
        # plus accordé à tout facturier), sans quoi valider une facture lèverait une erreur d'accès.
        Outlet = self.env["fyscalys.outlet"].sudo()
        for move in self:
            if move.move_type not in TYPE_MAP or move.fyscalys_state in ("pending", "done") \
                    or move.company_id.fyscalys_defer_outlet_choice:
                move.fyscalys_outlet_id = move.fyscalys_outlet_id
                continue
            outlets = Outlet.search([("company_id", "=", move.company_id.id)])
            move.fyscalys_outlet_id = outlets.filtered(lambda o: o.user_id == self.env.user)[:1] \
                or outlets.filtered(lambda o: o.user_id == move.invoice_user_id)[:1] \
                or (outlets if len(outlets) == 1 else Outlet)

    @api.depends("name", "fyscalys_invoice_number", "company_id.fyscalys_print_number_odoo")
    def _compute_fyscalys_print_name(self):
        for move in self:
            if move.fyscalys_invoice_number and move.company_id.fyscalys_print_number_odoo != "odoo":
                move.fyscalys_print_name = move.fyscalys_invoice_number
                move.fyscalys_print_ref = _("Réf. Odoo : %s", move.name)
            else:
                move.fyscalys_print_name = move.name
                move.fyscalys_print_ref = move.fyscalys_invoice_number and _("N° DGI : %s", move.fyscalys_invoice_number)

    def _fyscalys_qr_png(self, value):
        """PNG du QR : d'abord `segno` (pur Python, aucune bibliothèque ni compilateur système
        requis — contrairement à reportlab/pycairo, source de l'incident du 30/11/2026 chez un
        client dont le venv n'avait ni compilateur C ni bibliothèque de rendu PNG). `segno` n'est
        qu'un repli ajouté le 02/12/2026 : s'il manque aussi (module non installé), on retente
        via Odoo (`ir.actions.report.barcode`, qui dépend lui de reportlab)."""
        if segno is not None:
            buf = io.BytesIO()
            segno.make(value, error="m").save(buf, kind="png", scale=8, border=2)
            return buf.getvalue()
        return self.env["ir.actions.report"].barcode("QR", value, width=180, height=180)

    # QR intégré au document (image en data URI) : le PDF ne dépend d'aucun appel réseau pour l'afficher.
    @api.depends("fyscalys_qr", "fyscalys_code")
    def _compute_fyscalys_qr_url(self):
        for move in self:
            value = move.fyscalys_qr or move.fyscalys_code
            if not value:
                move.fyscalys_qr_url = False
                continue
            try:
                png = move._fyscalys_qr_png(value)
                move.fyscalys_qr_url = "data:image/png;base64," + base64.b64encode(png).decode()
            except Exception:
                # Toute panne du rendu du QR (ValueError/AttributeError d'Odoo, ou une bibliothèque de
                # rendu PNG manquante sur le serveur, ex. reportlab sans rlPyCairo ni _rl_renderPM :
                # incident réel chez un client) ne doit jamais empêcher l'ouverture de la facture —
                # seulement priver cet aperçu, avec un repli sur la route HTTP du code-barres.
                _logger.warning("QR DGI : rendu impossible pour %s, repli sur /report/barcode/.", move.display_name, exc_info=True)
                move.fyscalys_qr_url = f"/report/barcode/?barcode_type=QR&value={quote(value, safe='')}&width=180&height=180"

    # QR affiché sur la fiche de la facture (champ Image, lecture directe sans appel réseau).
    @api.depends("fyscalys_qr", "fyscalys_code")
    def _compute_fyscalys_qr_image(self):
        for move in self:
            value = move.fyscalys_qr or move.fyscalys_code
            if not value:
                move.fyscalys_qr_image = False
                continue
            try:
                png = move._fyscalys_qr_png(value)
                move.fyscalys_qr_image = base64.b64encode(png).decode()
            except Exception:
                # Même garde-fou que _compute_fyscalys_qr_url : jamais bloquer l'ouverture de la facture
                # pour un aperçu accessoire (le QR imprimé, lui, utilise fyscalys_qr_url et son repli).
                _logger.warning("QR DGI : rendu impossible pour %s (aperçu sur la fiche).", move.display_name, exc_info=True)
                move.fyscalys_qr_image = False

    # ─── Taux : normalisation (table des taux) ou opérateur (taux d'Odoo, modifiable) ───

    @api.depends("company_id", "move_type")
    def _compute_fyscalys_rate_mode(self):
        for move in self:
            if move.move_type not in TYPE_MAP:
                move.fyscalys_rate_mode = False
            elif not move.fyscalys_rate_mode:
                move.fyscalys_rate_mode = move.company_id.fyscalys_rate_mode or "normalization"

    def _fyscalys_uses_normalization_rate(self):
        self.ensure_one()
        return self.move_type in TYPE_MAP and self.fyscalys_rate_mode == "normalization" \
            and self.currency_id and self.currency_id != self.company_currency_id

    def _fyscalys_refund_origin(self):
        """Facture d'origine d'un avoir COR, RAN ou RAM (vide pour un avoir RRR)."""
        self.ensure_one()
        if self.move_type == "out_refund" and self.fyscalys_reference_type != "RRR":
            return self.reversed_entry_id
        return self.browse()

    def _get_expected_currency_rate_at(self, date):
        # Avoir sur une facture : même taux que la facture d'origine (exigence DGI).
        origin = self._fyscalys_refund_origin() if self.move_type == "out_refund" else self.browse()
        if origin and origin.currency_id == self.currency_id and origin.invoice_currency_rate:
            return origin.invoice_currency_rate
        return super()._get_expected_currency_rate_at(date)

    @api.depends("fyscalys_rate_mode", "reversed_entry_id", "fyscalys_reference_type")
    def _compute_expected_currency_rate(self):
        return super()._compute_expected_currency_rate()

    @api.depends("fyscalys_rate_mode", "reversed_entry_id", "fyscalys_reference_type")
    def _compute_invoice_currency_rate(self):
        return super()._compute_invoice_currency_rate()

    @api.depends("fyscalys_rate_mode", "currency_id", "invoice_currency_rate", "invoice_date", "company_id")
    def _compute_fyscalys_rate_info(self):
        for move in self:
            move.fyscalys_rate_info, move.fyscalys_rate_missing = False, False
            if move.move_type not in TYPE_MAP or not move.currency_id or move.currency_id == move.company_currency_id:
                continue
            date = move._get_invoice_currency_rate_date()
            if move._fyscalys_uses_normalization_rate() and not move.company_id._fyscalys_rate(move.currency_id, date):
                move.fyscalys_rate_missing = True
                move.fyscalys_rate_info = _("Aucun taux d'Odoo pour %(cur)s au %(date)s : chargez les taux de la DGI "
                                            "(Paramètres › Fyscalys SFE) ou saisissez-le (Comptabilité › Configuration › Devises).",
                                            cur=move.currency_id.name, date=format_date(self.env, date))
            elif move.invoice_currency_rate:
                move.fyscalys_rate_info = _("1 %(cur)s = %(rate)s", cur=move.currency_id.name,
                                            rate=move.company_currency_id.format(1.0 / move.invoice_currency_rate))

    def _fyscalys_check_rate(self):
        """En mode normalisation, le taux de la facture doit être celui de la table ;
        un avoir sur facture garde le taux de la facture d'origine."""
        self.ensure_one()
        origin = self._fyscalys_refund_origin()
        if origin:
            if origin.currency_id != self.currency_id:
                raise UserError(_("L'avoir doit être dans la devise de la facture d'origine (%s).", origin.currency_id.name))
            if self.currency_id != self.company_currency_id and abs(self.invoice_currency_rate - origin.invoice_currency_rate) > 1e-12:
                raise UserError(_("L'avoir doit garder le taux de la facture d'origine : actualisez le taux de l'avoir."))
            return
        # Garde-fou dans tous les modes, même « Taux de l'opérateur » : sans aucun taux enregistré
        # dans Odoo pour cette devise, Odoo retombe silencieusement sur un taux de 1
        # (res.currency._get_rates, jamais une erreur) — jamais un taux plausible entre la monnaie
        # de la société et une devise étrangère. Un vrai taux de 1 (enregistré dans Odoo) reste accepté.
        if self.currency_id != self.company_currency_id and abs(self.invoice_currency_rate - 1.0) < 1e-6 \
                and not self.company_id._fyscalys_rate(self.currency_id, self._get_invoice_currency_rate_date()):
            raise UserError(_(
                "Le taux de 1 %(cur)s = 1 %(company_cur)s semble erroné : aucun taux n'est enregistré dans Odoo "
                "pour %(cur)s, qui est tombé sur ce taux par défaut. Chargez les taux de la DGI ou saisissez le bon "
                "taux (Comptabilité › Configuration › Devises, ou directement sur la facture).",
                cur=self.currency_id.name, company_cur=self.company_currency_id.name))
        if not self._fyscalys_uses_normalization_rate():
            return
        date = self._get_invoice_currency_rate_date()
        rate = self.company_id._fyscalys_rate(self.currency_id, date)
        if not rate:
            raise UserError(_("Aucun taux d'Odoo pour %(cur)s au %(date)s : chargez les taux de la DGI ou saisissez-le (Comptabilité › Configuration › Devises).",
                              cur=self.currency_id.name, date=format_date(self.env, date)))
        if abs(self.invoice_currency_rate * rate - 1) > 1e-6:
            raise UserError(_("Le taux de la facture n'est plus le taux d'Odoo du jour (1 %(cur)s = %(rate)s) : "
                              "actualisez-le ou passez en « Taux de l'opérateur ».",
                              cur=self.currency_id.name, rate=self.company_currency_id.format(rate)))

    # Devises proposées sur une facture ou un avoir client : celles de Fyscalys, si la liste est chargée.
    @api.depends("company_id", "move_type")
    def _compute_fyscalys_currency_ids(self):
        active = self.env["res.currency"].search([])
        for move in self:
            allowed = move.company_id.fyscalys_currency_ids if move.move_type in TYPE_MAP else False
            move.fyscalys_currency_ids = allowed or active

    # Une facture normalisée (ou en cours) ne revient plus en brouillon : on fait un avoir.
    def button_draft(self):
        if any(m.fyscalys_state in ("done", "pending", "sending", "check") for m in self):
            raise UserError(_("Facture envoyée à la DGI : elle ne peut plus être modifiée. Faites un avoir."))
        return super().button_draft()

    def _fyscalys_payload(self):
        """Demande de normalisation, au format des applications Fyscalys (normalizeSale, buildItems).

        Montants en CDF. Les taxes viennent du calcul d'Odoo : la TVA donne le groupe DGI,
        une taxe spécifique (fyscalys_specific) son montant et son taux.
        """
        self.ensure_one()
        company, company_currency = self.company_id, self.company_currency_id
        date = self.invoice_date or fields.Date.context_today(self)

        # Conversion en deux temps, toujours vers le CDF (la DGI l'exige, quelle que soit la devise de la
        # comptabilité) : 1) devise de la facture -> devise de la société, toujours le taux comptable
        # d'Odoo (normalisation ou opérateur), pour que les montants envoyés correspondent exactement à ce
        # qu'Odoo a enregistré ; 2) devise de la société -> CDF, identité si elle y est déjà (cas normal).
        self._fyscalys_check_rate()
        self._fyscalys_check_cdf_rate()
        rate = self.invoice_currency_rate if self.currency_id != company_currency else 1.0
        cdf_factor = self._fyscalys_cdf_factor(date)

        def to_cdf(amount):
            amount_company = amount / rate if rate else amount
            return round(amount_company * cdf_factor, 2)

        allowed = company.fyscalys_currency_ids
        if allowed and self.currency_id not in allowed:
            raise UserError(_("Devise %(cur)s non proposée par Fyscalys (devises : %(list)s).",
                              cur=self.currency_id.name, list=", ".join(allowed.mapped("name"))))
        lines = self._fyscalys_product_lines()
        if not lines:
            raise UserError(_("La facture n'a aucune ligne d'article."))
        price_mode = "ttc" if any(t.price_include for t in lines.tax_ids) else "ht"
        items = self._fyscalys_items(lines, to_cdf)
        groups = {item["taxGroup"] for item in items}
        # amount_total_signed est en devise de la société (champ Monetary currency_field=company_currency_id) :
        # seule l'étape 2 (société -> CDF) reste à appliquer, l'étape 1 est déjà faite par Odoo lui-même.
        total_cdf = self._fyscalys_company_to_cdf(abs(self.amount_total_signed), date)

        partner = self.commercial_partner_id
        notes = self._fyscalys_comments()
        payload = {
            "client": {
                "name": partner.name or "",
                "type": partner.fyscalys_client_type or "PP",
                "nif": partner.vat or "",
                "contact": partner.email or partner.phone or "",
                "address": (partner.contact_address or "").replace("\n", ", ").strip(", "),
            },
            **{f"cmt{letter}": note for letter, note in zip("abcdefgh", notes)},
            "curCode": "CDF",
            "curDate": fields.Datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "curRate": str(self._fyscalys_cur_rate(date)),
            "isf": fyscalys_client.ISF,
            "items": items,
            "mode": price_mode,
            "operator": {"id": str(self.env.user.id), "name": self.env.user.name},
            # Un avoir ne déclare pas de paiement (comme les applications) ; une facture, son moyen de paiement.
            "payment": [] if self.move_type == "out_refund" else [
                {"amount": round(total_cdf, 2), "name": self.fyscalys_payment_method or "CREDIT", "curCode": "CDF", "curRate": 1}],
            "rn": self.name,
            "type": self._fyscalys_type(groups),
            "nif": company.fyscalys_company_nif or company.vat or "",
        }
        if self.move_type == "out_refund":
            self._fyscalys_check_refund()
            payload["referenceType"] = self.fyscalys_reference_type
            payload["reference"] = "RRR" if self.fyscalys_reference_type == "RRR" else self.reversed_entry_id.fyscalys_code
        return payload

    def _fyscalys_check_partner(self):
        """Client conforme à la facture normalisée : nom, type de client DGI, NIF pour une entreprise."""
        self.ensure_one()
        partner = self.commercial_partner_id
        missing = []
        if not (partner.name or "").strip():
            missing.append(_("le nom"))
        if not partner.fyscalys_client_type:
            missing.append(_("le type de client DGI"))
        elif partner.fyscalys_client_type in NIF_REQUIRED and not (partner.vat or "").strip():
            missing.append(_("le NIF (obligatoire pour ce type de client)"))
        if missing:
            raise UserError(_("Client « %(partner)s » : renseignez %(missing)s (fiche du client).",
                              partner=partner.display_name, missing=", ".join(missing)))

    def _fyscalys_check_outlet_rights(self):
        """Seul un administrateur « Normalisation DGI » facture sur la caisse d'un autre responsable."""
        self.ensure_one()
        # sudo : lire la caisse ne doit pas exiger le groupe DGI (voir _compute_fyscalys_outlet_id).
        outlet = self.fyscalys_outlet_id.sudo()
        if outlet.user_id and outlet.user_id != self.env.user and not self.env.user.has_group("fyscalys_sfe.group_fyscalys_manager"):
            raise UserError(_("La caisse « %(outlet)s » est celle de %(user)s : seul un administrateur « Normalisation DGI » "
                              "peut facturer sur la caisse d'un autre.", outlet=outlet.name, user=outlet.user_id.name))

    # Écart prévu entre les totaux en FC d'Odoo et ceux que calculera la DGI (factures en devise).
    @api.depends("state", "currency_id", "invoice_currency_rate", "invoice_line_ids.balance",
                 "invoice_line_ids.quantity", "invoice_line_ids.price_unit", "invoice_line_ids.tax_ids")
    def _compute_fyscalys_gap_estimate(self):
        for move in self:
            move.fyscalys_gap_estimate = 0.0
            if move.state != "draft" or not move.fyscalys_enabled or move.currency_id == move.company_currency_id:
                continue
            try:
                payload = move._fyscalys_payload()
            except (UserError, ZeroDivisionError):
                continue
            move.fyscalys_gap_estimate = round(self._fyscalys_estimate_total(payload) - abs(move.amount_total_signed), 2)

    @api.model
    def _fyscalys_estimate_total(self, payload):
        """Total TTC tel que la DGI le calcule à partir de la demande (HT par groupe, TVA par groupe arrondie)."""
        rates, base, vat_n = {}, {}, 0.0
        for it in payload["items"]:
            group, rate = it["taxGroup"], float(it.get("taxGroupPercent") or 0)
            amount = float(it["price"]) * float(it["quantity"])
            if it.get("type") == "TAX" and group == "N":
                vat_n += amount
                continue
            ht = amount / (1 + rate) if payload.get("mode") == "ttc" else amount
            base[group] = base.get(group, 0.0) + ht + float(it.get("taxSpecificAmount") or 0)
            rates[group] = rate
        ht_total = sum(round(v, 2) for v in base.values())
        vat_total = sum(round(base[g] * rates[g], 2) for g in base) + vat_n
        return round(ht_total + vat_total, 2)

    def _fyscalys_comments(self):
        """8 lignes de commentaire au plus (SFE 1.24) : les lignes « note » de la facture, puis ses conditions."""
        lines = []
        for line in self.invoice_line_ids.filtered(lambda l: l.display_type == "line_note"):
            lines += [t.strip() for t in (line.name or "").splitlines() if t.strip()]
        lines += [n.strip() for n in html2plaintext(self.narration or "").splitlines() if n.strip()]
        return lines[:8]

    def _fyscalys_check_amounts(self):
        """Pas de facture ni d'article de montant nul ou négatif (SFE 1.21 et 1.22)."""
        self.ensure_one()
        if self.amount_total <= 0:
            raise UserError(_("Facture normalisée : le montant total doit être positif (exigence DGI)."))
        for line in self._fyscalys_product_lines():
            if line.quantity <= 0 or line.price_subtotal <= 0:
                raise UserError(_("Ligne « %s » : quantité et montant doivent être positifs sur une facture normalisée "
                                  "(exigence DGI ; une remise se fait sur la ligne, un retour par un avoir).", line.name))

    def _fyscalys_cdf_factor(self, date):
        """Combien de CDF pour 1 unité de la devise de la société : 1 si elle est déjà en CDF (cas normal,
        la grande majorité des sociétés RDC), sinon une conversion Odoo ordinaire vers le CDF — un client
        peut tenir sa comptabilité Odoo dans une autre devise (ex. USD) tout en déclarant à la DGI en CDF,
        comme elle l'exige toujours. Nécessite un vrai taux CDF enregistré (voir _fyscalys_check_cdf_rate),
        jamais un repli silencieux."""
        self.ensure_one()
        company = self.company_id
        cdf = company._fyscalys_cdf()
        if company.currency_id == cdf:
            return 1.0
        return company.currency_id._get_conversion_rate(company.currency_id, cdf, company, date)

    def _fyscalys_company_to_cdf(self, amount_company, date):
        """Même conversion que to_cdf() (étape 2 seulement), pour un montant déjà en devise de la société
        (amount_total_signed, line.balance…) : identité si elle est déjà en CDF."""
        self.ensure_one()
        return round(amount_company * self._fyscalys_cdf_factor(date), 2)

    def _fyscalys_check_cdf_rate(self):
        """Si la société n'est pas en CDF, un vrai taux CDF doit être enregistré pour elle. Incident réel :
        sans ce contrôle, pour une société en USD avec une facture aussi en USD, la conversion vers CDF
        était silencieusement sautée (devise facture == devise société), et les montants USD partaient tels
        quels, étiquetés CDF, avec un cours de change forcé à 1 (confirmé sur le portail DGI)."""
        self.ensure_one()
        company = self.company_id
        cdf = company._fyscalys_cdf()
        if company.currency_id == cdf:
            return
        date = self._get_invoice_currency_rate_date()
        if not company._fyscalys_rate(cdf, date):
            raise UserError(_(
                "Aucun taux CDF n'est enregistré dans Odoo pour la société « %(company)s » (devise : %(cur)s). "
                "La DGI attend toujours des montants en CDF, quelle que soit la devise de la comptabilité : "
                "saisissez ou chargez un taux pour le franc congolais (Comptabilité › Configuration › Devises).",
                company=company.name, cur=company.currency_id.name))

    def _fyscalys_make_articles(self):
        """Ligne à simple libellé : enregistrée comme article (code, type, groupe), car la DGI exige un article
        identifié sur chaque ligne (SFE 1.6, 1.16). Les montants de la ligne ne changent pas."""
        self.ensure_one()
        if self.state != "draft":
            return
        lines = self.invoice_line_ids.filtered(lambda l: l.display_type == "product" and not l.product_id)
        for line in lines:
            if not (line.name or "").strip():
                raise UserError(_("Une ligne sans article doit au moins avoir un libellé."))
            price = line.price_unit if self.currency_id == self.company_currency_id \
                else line.price_unit / (self.invoice_currency_rate or 1.0)
            product = self.env["product.product"].sudo().create({
                "name": line.name.strip().splitlines()[0][:120],
                "default_code": self.env["ir.sequence"].sudo().next_by_code("fyscalys.article") or False,
                "type": "consu",
                "fyscalys_dgi_type": "BIE",
                "list_price": price,
                "taxes_id": [fields.Command.set(line.tax_ids.ids)],
                "company_id": False,
            })
            line.write({"product_id": product.id, "name": line.name, "price_unit": line.price_unit,
                        "discount": line.discount, "tax_ids": [fields.Command.set(line.tax_ids.ids)],
                        "quantity": line.quantity, "product_uom_id": line.product_uom_id.id})

    def _fyscalys_sent_value(self, key):
        """Valeur de la demande envoyée à la DGI (impression : cours de l'équivalent USD…)."""
        self.ensure_one()
        try:
            return json.loads(self.fyscalys_request or "{}").get(key)
        except ValueError:
            return None

    def _fyscalys_product_lines(self):
        """Lignes envoyées à la DGI (le module Ventes en retire les déductions d'acompte)."""
        return self.invoice_line_ids.filtered(lambda l: l.display_type == "product")

    def _fyscalys_items(self, lines, to_cdf):
        return [self._fyscalys_item(line, to_cdf) for line in lines]

    def _fyscalys_check_refund(self):
        """Règles DGI des avoirs (exigences 1.26 et 2.1.g), comme dans les applications Fyscalys."""
        self.ensure_one()
        if not self.fyscalys_reference_type:
            raise UserError(_("Choisissez le type de facture d'avoir : correction, annulation, reprise ou RRR."))
        if self.fyscalys_reference_type == "RRR":
            return
        origin = self.reversed_entry_id
        if not origin:
            raise UserError(_("Avoir %s : choisissez la facture d'origine.", dict(CREDIT_NATURES)[self.fyscalys_reference_type]))
        if origin.fyscalys_state != "done" or not origin.fyscalys_code:
            raise UserError(_("La facture d'origine %s n'est pas normalisée (code DEF/DGI).", origin.name))
        if origin.commercial_partner_id != self.commercial_partner_id:
            raise UserError(_("L'avoir doit être au nom du client de la facture d'origine (%s).", origin.commercial_partner_id.name))
        # Quantités déjà remboursées par les autres avoirs normalisés (ou en cours) de cette facture.
        others = self.search([("reversed_entry_id", "=", origin.id), ("id", "!=", self.id),
                              ("move_type", "=", "out_refund"), ("fyscalys_state", "in", ("done", "pending"))])
        key = lambda l: l.product_id.id or (l.name or "").strip()
        origin_lines = origin.invoice_line_ids.filtered(lambda l: l.display_type == "product")
        refunded = {}
        for line in others.invoice_line_ids.filtered(lambda l: l.display_type == "product"):
            refunded[key(line)] = refunded.get(key(line), 0.0) + line.quantity
        asked = {}
        for line in self.invoice_line_ids.filtered(lambda l: l.display_type == "product"):
            source = origin_lines.filtered(lambda l: key(l) == key(line))
            if not source:
                raise UserError(_("Ligne « %(line)s » : l'article n'est pas sur la facture d'origine %(origin)s.",
                                  line=line.name, origin=origin.name))
            net = lambda l: l.price_unit * (1 - (l.discount or 0.0) / 100.0)
            if all(abs(net(line) - net(s)) > 0.01 for s in source):
                raise UserError(_("Ligne « %(line)s » : l'avoir reprend le prix de la facture d'origine (%(price)s).",
                                  line=line.name, price=self.currency_id.format(net(source[0]))))
            asked[key(line)] = asked.get(key(line), 0.0) + line.quantity
        for k, qty in asked.items():
            source = origin_lines.filtered(lambda l: key(l) == k)
            remaining = sum(source.mapped("quantity")) - refunded.get(k, 0.0)
            if qty > remaining + 1e-6:
                raise UserError(_("« %(line)s » : %(qty)s demandé(s), il reste %(remaining)s à rembourser sur %(origin)s.",
                                  line=source[0].name, qty=qty, remaining=max(remaining, 0), origin=origin.name))

    def _fyscalys_item(self, line, to_cdf):
        """Ligne DGI (buildItems) : prix net de remise, remise, groupe, taxe spécifique."""
        taxes = line.tax_ids
        product = line.product_id
        if product and not product.fyscalys_ok:
            raise UserError(_("L'article « %s » n'est pas activé pour la normalisation DGI (case « Normalisation DGI » de sa fiche).", product.display_name))
        vat = line._fyscalys_vat()
        if len(vat) != 1:
            raise UserError(_("Ligne « %s » : il faut une, et une seule, taxe de vente (TVA) avec un groupe DGI.", line.name))
        # Groupe de la taxe ; à défaut, celui de l'article s'il a le même taux.
        dgi_group = line.fyscalys_dgi_group_id
        if not dgi_group:
            raise UserError(_("Ligne « %(line)s » : la taxe « %(tax)s » n'a pas de groupe DGI (Comptabilité › Configuration › Taxes).",
                              line=line.name, tax=vat.name))
        group = dgi_group.code
        if not dgi_group.active:
            raise UserError(_("Ligne « %(line)s » : le groupe DGI %(group)s n'est plus servi par Fyscalys.", line=line.name, group=group))
        unit = line.price_unit
        net = unit * (1 - (line.discount or 0.0) / 100.0)
        dgi_type = "TAX" if dgi_group.is_specific_tax else (product.fyscalys_dgi_type or "BIE")
        # Nom et code réservés pour la DGI (fiche article) : remplacent le libellé de la ligne et la
        # référence interne dans la demande, sans rien changer à ce qui est facturé au client.
        code = product.fyscalys_dgi_code or product.default_code or str(product.id or line.id)
        if group == "A" and product.fyscalys_off_screen:
            code = OFF_SCREEN_CODE
        price = to_cdf(net)
        # Facture en devise : le prix en FC vient du montant de la ligne dans la comptabilité d'Odoo (HT, ou
        # TTC en mode TTC), arrondi à 2 décimales (exigences SFE 5.1 et 5.2). Avec une quantité différente
        # de 1, la DGI peut alors trouver quelques centimes de plus ou de moins qu'Odoo (contrôle avant validation).
        if self.currency_id != self.company_currency_id and line.quantity:
            # line.balance (et line.price_total) sont en devise de la société : étape 2 seulement
            # (société -> CDF, identité si elle y est déjà) reste à appliquer.
            line_company = abs(line.balance) if not vat.price_include else abs(line.price_total) / self.invoice_currency_rate
            line_cdf = self._fyscalys_company_to_cdf(line_company, self._get_invoice_currency_rate_date())
            price = round(line_cdf / abs(line.quantity), 2)
        item = {
            "name": (product.fyscalys_dgi_name or line.name or product.display_name or "")[:120],
            "code": code,
            "id": str(product.id or line.id),
            "type": dgi_type,
            "price": price,
            "quantity": line.quantity,
            "taxGroup": group,
            "taxGroupPercent": vat.amount / 100.0,
        }
        if line.discount:
            item["originalPrice"] = to_cdf(unit)
            item["priceModification"] = round(item["originalPrice"] - item["price"], 2)

        specific = taxes.filtered("fyscalys_specific")
        if specific and vat.price_include:
            # En TTC, Odoo calcule la TVA comprise sur le HT seul ; la DGI l'applique sur le HT augmenté
            # de la taxe spécifique (cas de recette 8) : les totaux différeraient.
            raise UserError(_("Ligne « %(line)s » : une taxe spécifique ne se combine pas avec une TVA comprise dans le prix "
                              "(TTC) ; la DGI ne trouverait pas le même total qu'Odoo. Utilisez la TVA hors taxe (HT) "
                              "du groupe %(group)s pour cet article.", line=line.name, group=group))
        if specific:
            res = taxes.compute_all(net, currency=self.currency_id, quantity=line.quantity, product=product,
                                    partner=self.partner_id, is_refund=self.move_type == "out_refund")
            details = {t["id"]: t for t in res["taxes"]}
            amount = sum(details[t.id]["amount"] for t in specific if t.id in details)
            # La TVA s'applique sur le HT augmenté de la taxe spécifique, comme le calcule la DGI.
            vat_base = details.get(vat.id, {}).get("base", 0.0)
            if amount and abs(vat_base - (res["total_excluded"] + amount)) > 0.01:
                raise UserError(_("Ligne « %s » : la taxe spécifique doit précéder la TVA et affecter sa base (ordre des taxes).", line.name))
            item["taxSpecificAmount"] = to_cdf(abs(amount))
            item["taxSpecificValue"] = sum(t.amount for t in specific if t.amount_type == "percent")
        return item

    def _fyscalys_type(self, groups):
        """FV, FT, FA ou, si toutes les lignes sont à l'exportation (groupe E), EV, ET, EA."""
        prefix = "E" if groups == {"E"} else "F"
        if self.move_type == "out_refund":
            return prefix + "A"
        return prefix + ("T" if self._fyscalys_is_down_payment() else "V")

    def _fyscalys_is_down_payment(self):
        """Facture d'acompte (FT, ET) : celle qu'Odoo reconnaît comme acompte (module Ventes)."""
        return self.move_type == "out_invoice" and self._is_downpayment()

    def _fyscalys_isf_code(self):
        """Code ISF du logiciel, déclaré à la DGI (constante, voir fyscalys_client.ISF) — pour
        l'impression (exigence DGI, déjà présent sur le portail de vérification de la DGI)."""
        return fyscalys_client.ISF

    def _fyscalys_cur_rate(self, date):
        """Cours envoyé à la DGI : le taux de la facture vers le CDF ; en CDF, le cours du dollar vers
        le CDF (taux de normalisation ou d'Odoo selon le mode), pour l'équivalent en USD (cas de recette
        SFE 26). Toujours vers le vrai CDF, pas la devise de la société (voir _fyscalys_cdf_factor)."""
        company = self.company_id
        cdf = company._fyscalys_cdf()
        cdf_factor = self._fyscalys_cdf_factor(date)  # devise de la société -> CDF, identité si déjà CDF
        if self.currency_id != cdf:
            # Devise facture -> devise société (taux comptable d'Odoo), puis -> CDF.
            rate = (1.0 / self.invoice_currency_rate) * cdf_factor
        else:
            usd = self.env.ref("base.USD", raise_if_not_found=False)
            if not usd or not usd.active:
                return 1
            # USD -> devise société, puis -> CDF.
            rate = (company._fyscalys_rate(usd, date) or 1) * cdf_factor
        rate = round(rate, 6)
        return int(rate) if rate == int(rate) else rate

    def _fyscalys_token(self):
        """Jeton e-MCF de la caisse de la facture."""
        # sudo : lire la caisse ne doit pas exiger le groupe DGI (voir _compute_fyscalys_outlet_id).
        outlet = self.fyscalys_outlet_id.sudo()
        if not outlet:
            raise UserError(_("Aucune caisse Fyscalys sur la facture : choisissez-la (onglet DGI) ou désignez le vendeur comme responsable d'une caisse."))
        if outlet.device_mode != "E_MCF":
            raise UserError(_("La caisse « %s » utilise un MCF physique ou un MCF-Agent : sa normalisation depuis Odoo n'est pas encore disponible.", outlet.name))
        if outlet.token_state in ("none", "invalid"):
            raise UserError(_("Aucun jeton e-MCF valide pour la caisse « %s » (Facturation › Configuration › Caisses Fyscalys).", outlet.name))
        if outlet.token_state == "expired":
            raise UserError(_("Le jeton e-MCF de la caisse « %s » a expiré : renseignez un nouveau jeton.", outlet.name))
        return outlet.mcf_token.strip()

    # ─── Impression avec le modèle Fyscalys (contrat InvoiceDataTemplate de l'application) ──────

    def _fyscalys_template_data(self):
        """Données de la facture (InvoiceDataTemplate, FyscalysMobile/docs/CONTRAT-MODELES-FACTURE.md)
        pour le service de rendu Fyscalys : montants dans la devise de la facture, exactement ceux déjà
        affichés par Odoo (jamais recalculés en CDF) ; seuls totalCDF/usdRate/exchangeRate portent la
        conversion, pour l'équivalent exigé par la DGI (cas 26). Les éléments de sécurité DGI ne sont pas
        envoyés : Fyscalys les reprend de la normalisation (uid)."""
        self.ensure_one()
        company, partner = self.company_id, self.commercial_partner_id
        lines_data, specific_total, has_discount = [], 0.0, False
        for line in self._fyscalys_product_lines():
            product = line.product_id
            vat = line._fyscalys_vat()
            group = line.fyscalys_dgi_group_id
            dgi_type = "TAX" if group and group.is_specific_tax else (product.fyscalys_dgi_type or "BIE")
            net_unit = line.price_unit * (1 - (line.discount or 0.0) / 100.0)
            has_discount = has_discount or bool(line.discount)
            specific_taxes = []
            specific = line.tax_ids.filtered("fyscalys_specific")
            if specific:
                res = line.tax_ids.compute_all(net_unit, currency=self.currency_id, quantity=line.quantity,
                                               product=product, partner=partner, is_refund=self.move_type == "out_refund")
                details = {t["id"]: t for t in res["taxes"]}
                for tax in specific:
                    amount = abs(details.get(tax.id, {}).get("amount") or 0.0)
                    specific_taxes.append({"name": tax.name, "rate": tax.amount, "amount": amount, "deductible": False})
                    specific_total += amount
            lines_data.append({
                "designation": product.fyscalys_dgi_name or line.name or product.display_name or "",
                "code": product.fyscalys_dgi_code or product.default_code or str(product.id or line.id),
                "type": dgi_type,
                "taxGroup": group.code if group else "",
                "taxGroupLabel": group.label if group else "",
                "barcode": product.barcode or "",
                "qty": line.quantity,
                "unitPrice": line.price_unit,
                "netUnitPrice": net_unit,
                "hasDiscount": bool(line.discount),
                "tvaRate": vat.amount if vat else 0.0,
                "totalHT": line.price_subtotal,
                "specificTaxes": specific_taxes,
            })

        tax_groups = {}
        for data in lines_data:
            if not data["taxGroup"]:
                continue
            g = tax_groups.setdefault(data["taxGroup"], {
                "taxGroup": data["taxGroup"], "vatPercent": data["tvaRate"] / 100.0, "totalHT": 0.0, "totalVAT": 0.0})
            g["totalHT"] += data["totalHT"]
            g["totalVAT"] += round(data["totalHT"] * data["tvaRate"] / 100.0, 2)

        date = self._get_invoice_currency_rate_date()
        cdf = company._fyscalys_cdf()
        is_cdf = self.currency_id == cdf
        usd = self.env.ref("base.USD", raise_if_not_found=False)
        total_cdf = self.fyscalys_dgi_total or (
            self._fyscalys_company_to_cdf(abs(self.amount_total_signed), date) if is_cdf or self.currency_id == self.company_currency_id else 0.0)

        outlet = self.fyscalys_outlet_id.sudo()
        origin = self.reversed_entry_id
        if self.move_type != "out_refund":
            reference = ""
        elif self.fyscalys_reference_type == "RRR":
            reference = "RRR"
        else:
            reference = origin.fyscalys_code or ""

        if self.fyscalys_invoice_number and company.fyscalys_print_number_fyscalys != "odoo":
            printed_number = self.fyscalys_invoice_number
        else:
            printed_number = self.name

        return {
            "type": self.fyscalys_dgi_type or TYPE_MAP.get(self.move_type, "FV"),
            "number": printed_number,
            "date": format_date(self.env, self.invoice_date) if self.invoice_date else "",
            "dueDate": format_date(self.env, self.invoice_date_due) if self.invoice_date_due else "",
            # Le modèle imprime DUPLICATA dès la deuxième impression (SFE 1.8, 2.1 f).
            "isDownloaded": bool(self.fyscalys_print_count),
            "priceMode": "TTC" if any(t.price_include for t in self._fyscalys_product_lines().tax_ids) else "HT",
            "currency": self.currency_id.name,
            "isCredit": self.move_type == "out_refund",
            "status": "FINALIZED",
            "reference": reference,
            "referenceType": self.fyscalys_reference_type or "",
            "totalInWords": self.currency_id.amount_to_text(self.amount_total),
            "notes": "\n".join(self._fyscalys_comments()),
            "exchangeRate": self._fyscalys_cur_rate(date) if not is_cdf else 0,
            "usdRate": (company._fyscalys_rate(usd, date) or 0) if usd and is_cdf else 0,
            "exchangeDate": format_date(self.env, date),
            "company": {
                "name": company.name, "contact": "", "nif": company.vat or company.fyscalys_company_nif or "",
                "regime": company.fyscalys_tax_regime or "",
                "address": ", ".join(filter(None, [company.street, company.street2, company.city])),
                "phone": company.phone or "", "email": company.email or "",
            },
            "outlet": {"name": outlet.name or "", "contact": outlet.user_id.name or "", "address": "",
                       "operator": self.invoice_user_id.name or self.env.user.name},
            # Libellé du type (« Personne morale »), comme l'application, pas le code DGI (« PM »).
            "client": {"name": partner.name or "",
                       "type": dict(partner._fields["fyscalys_client_type"].selection).get(partner.fyscalys_client_type, "") or "",
                       "nif": partner.vat or "", "email": partner.email or "", "phone": partner.phone or "",
                       "address": (partner.contact_address or "").replace("\n", ", ").strip(", ")},
            "lines": lines_data,
            "taxSummaries": list(tax_groups.values()),
            "hasSpecificTax": specific_total > 0,
            "hasDiscount": has_discount,
            "payments": [] if self.move_type == "out_refund" else [
                {"method": dict(DGI_PAYMENTS).get(self.fyscalys_payment_method, self.fyscalys_payment_method or ""),
                 "amount": self.amount_total}],
            "subtotalHT": self.amount_untaxed,
            "totalTVA": self.amount_tax - specific_total,
            "totalSpecificDeductible": 0.0,
            "totalSpecificNonDeductible": specific_total,
            "totalTTC": self.amount_total,
            "netToPay": self.amount_total,
            "totalCDF": total_cdf,
        }

