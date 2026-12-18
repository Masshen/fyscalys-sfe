import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from . import fyscalys_client

_logger = logging.getLogger(__name__)

# Séparateurs du numéro DGI (Company::NUMBER_SEPARATORS côté API). Clés symboliques plutôt que les
# caractères eux-mêmes : Odoo génère un external ID par valeur de sélection à partir d'une forme
# « nettoyée » de la valeur, et « . » et « _ » y produisent le même identifiant (collision à l'install).
NUMBER_SEPARATORS = [("dash", "-"), ("slash", "/"), ("dot", "."), ("underscore", "_")]
NUMBER_SEPARATOR_CHARS = dict(NUMBER_SEPARATORS)
NUMBER_SEPARATOR_KEYS = {char: key for key, char in NUMBER_SEPARATORS}


class ResCompany(models.Model):
    _inherit = "res.company"

    # Pas de valeur par défaut : une société nouvellement liée ne doit jamais pointer silencieusement
    # vers un environnement de test (ou de production) sans que ce soit un choix explicite. L'URL de
    # test (https://dev.api.fyscalys.org/api) ne doit être saisie qu'en connaissance de cause, en dev.
    fyscalys_api_url = fields.Char("URL de l'API Fyscalys")
    fyscalys_api_key = fields.Char("Clé partenaire Fyscalys", groups="base.group_system")
    # Société Fyscalys liée, choisie ou créée par l'assistant (fyscalys.company.wizard).
    fyscalys_company_id = fields.Char("Identifiant société Fyscalys", readonly=True, copy=False)
    fyscalys_company_name = fields.Char("Société Fyscalys", readonly=True, copy=False)
    fyscalys_company_nif = fields.Char("NIF chez Fyscalys", readonly=True, copy=False)
    # Le champ générique res.company.company_registry (RCCM, etc.) a disparu en Odoo 20 (remplacé par
    # company_details, un bloc HTML libre) : on garde donc notre propre champ structuré pour le RCCM.
    fyscalys_rccm = fields.Char("RCCM")
    fyscalys_outlet_ids = fields.One2many("fyscalys.outlet", "company_id", string="Caisses Fyscalys")
    # Modèle de facture Fyscalys choisi (assistant fyscalys.template.wizard), parmi ceux de la société
    # chez Fyscalys.
    fyscalys_template_id = fields.Char("Identifiant du modèle de facture Fyscalys", readonly=True, copy=False)
    fyscalys_template_name = fields.Char("Modèle de facture Fyscalys", readonly=True, copy=False)
    # Devises proposées par Fyscalys pour cette société : seules ces devises sont proposées
    # sur les factures et avoirs clients (vide : pas de restriction).
    fyscalys_currency_ids = fields.Many2many(
        "res.currency", "fyscalys_company_currency_rel", "company_id", "currency_id",
        string="Devises Fyscalys", readonly=True)

    fyscalys_rate_mode = fields.Selection(
        [("normalization", "Taux d'Odoo"), ("operator", "Taux de l'opérateur")],
        string="Taux des factures", default="normalization",
        help="Taux d'Odoo : celui de la table des taux d'Odoo à la date de la facture (Comptabilité › Configuration › "
             "Devises), verrouillé sur la facture. Taux de l'opérateur : saisi à la main sur chaque facture.")
    fyscalys_load_dgi_rates = fields.Boolean(
        "Charger chaque jour les taux de la DGI", default=True,
        help="Les taux publiés par la DGI sont enregistrés chaque jour dans les taux d'Odoo de la société.")

    fyscalys_block_unnormalized = fields.Boolean(
        "Interdire l'impression et l'envoi d'une facture non normalisée", default=True,
        help="Exigence DGI (SFE 1.5) : une facture ne doit pas exister sans ses éléments de sécurité. "
             "Désactiver ce contrôle permet de remettre au client une facture sans code DEF/DGI, contrairement aux règles de la DGI.")
    fyscalys_instant_normalization = fields.Boolean(
        "Normalisation instantanée", default=True,
        help="Activé (par défaut) : la facture est envoyée à la DGI dès sa validation. Désactivé : la "
             "validation effectue toujours ses contrôles (client, articles, caisse, taux), mais la facture "
             "reste « À normaliser » sans être envoyée ; il faut cliquer sur le bouton « Normaliser (DGI) » "
             "pour l'envoyer. La tâche planifiée ne la reprend pas tant qu'elle n'a pas été envoyée au moins une fois.")
    fyscalys_defer_outlet_choice = fields.Boolean(
        "Choisir la caisse après validation", default=False,
        help="Désactivé (par défaut) : la caisse (et son jeton) doit être connue et valide dès la validation, "
             "comme les autres contrôles. Activé : la validation ne contrôle plus la caisse (les autres "
             "contrôles restent inchangés) ; la facture reste « À normaliser » jusqu'à ce qu'un administrateur "
             "« Normalisation DGI » choisisse la caisse (onglet DGI) et clique sur « Normaliser (DGI) » — la "
             "normalisation instantanée n'envoie donc plus automatiquement tant que la caisse n'est pas choisie.")
    # Choix fait dans la case « Ne plus afficher cet avertissement » de l'assistant de désactivation
    # (fyscalys_instant_warning_wizard) : passe directement en manuel la prochaine fois, sans repasser par lui.
    fyscalys_instant_warning_ack = fields.Boolean(copy=False)
    # Même mécanisme, pour l'assistant de désactivation du blocage des factures non normalisées
    # (fyscalys_unblock_warning_wizard, décision du 11/12/2026).
    fyscalys_unblock_warning_ack = fields.Boolean(copy=False)
    fyscalys_payment_method = fields.Selection(
        [("CREDIT", "Crédit (paiement différé)"), ("ESPECES", "Espèces"), ("VIREMENT", "Virement"),
         ("MOBILEMONEY", "Mobile money"), ("CARTEBANCAIRE", "Carte bancaire"), ("CHEQUES", "Chèques"), ("AUTRE", "Autres")],
        string="Moyen de paiement DGI par défaut", default="CREDIT",
        help="Proposé sur les nouvelles factures, modifiable avant validation. Crédit : facture payée plus tard.")
    fyscalys_tax_regime = fields.Char("Régime fiscal (Fyscalys)", readonly=True, copy=False)
    fyscalys_invoice_prefix = fields.Char(
        "Préfixe de numérotation (logiciel)",
        help="Préfixe de la séquence de factures d'Odoo (ex. « INV » dans INV/2026/00001). Purement indicatif pour "
             "Fyscalys, qui peut mieux reconnaître ainsi la série de ce logiciel ; n'a aucun effet sur vos factures "
             "ni sur la numérotation Fyscalys ou la DGI. À enregistrer chez Fyscalys avec le bouton ci-dessous.")
    # Ceux-ci, à l'inverse, pilotent réellement le numéro envoyé à la DGI (rn), ex. INV-2026-00027 :
    # SequenceManager::generateReference() côté API. Chargés depuis Fyscalys à la liaison (si non déjà
    # saisis), à enregistrer avec le bouton dédié — ne pas confondre avec fyscalys_invoice_prefix ci-dessus.
    fyscalys_number_prefix = fields.Char(
        "Préfixe du numéro DGI", size=10,
        help="Préfixe du numéro de facture envoyé à la DGI (rn), ex. « INV » dans INV-2026-00027 : 1 à 10 lettres "
             "majuscules ou chiffres. Les codes FV, FT, FA, EV, ET, EA, ES et PAY sont réservés à d'autres "
             "numérotations et refusés par Fyscalys.")
    fyscalys_number_separator = fields.Selection(
        [("dash", "- (tiret)"), ("slash", "/ (barre oblique)"), ("dot", ". (point)"), ("underscore", "_ (souligné)")],
        string="Séparateur du numéro DGI",
        help="Séparateur entre le préfixe, l'année et le numéro du document envoyé à la DGI (rn), ex. "
             "« INV-2026-00027 ».")
    fyscalys_print_number_odoo = fields.Selection(
        [("dgi", "Numéro de normalisation (DGI)"), ("odoo", "Numéro Odoo")],
        string="Numéro imprimé (impression Odoo)", default="dgi",
        help="Numéro affiché comme numéro de la facture sur l'impression Odoo classique : celui sous lequel la "
             "DGI a enregistré la facture (attribué par Fyscalys), ou celui d'Odoo. L'autre numéro est imprimé "
             "en référence. La pièce comptable d'Odoo garde toujours son propre numéro.")
    fyscalys_print_number_fyscalys = fields.Selection(
        [("dgi", "Numéro de normalisation (DGI)"), ("odoo", "Numéro Odoo")],
        string="Numéro imprimé (impression Fyscalys)", default="dgi",
        help="Numéro affiché comme numéro de la facture sur le PDF rendu par le service Fyscalys (bouton "
             "« Imprimer avec Fyscalys »), indépendamment du réglage de l'impression Odoo : ce gabarit n'affiche "
             "qu'un seul numéro, jamais les deux ensemble.")

    def _fyscalys_rate(self, currency, date):
        """Taux d'Odoo (monnaie de la société pour 1 unité de devise) à cette date, ou 0 s'il n'en a aucun."""
        self.ensure_one()
        has_rate = self.env["res.currency.rate"].sudo().search_count([
            ("currency_id", "=", currency.id), ("name", "<=", date),
            "|", ("company_id", "=", False), ("company_id", "in", self.parent_ids.ids)], limit=1)
        return currency._get_conversion_rate(currency, self.currency_id, self, date) if has_rate else 0.0

    def _fyscalys_cdf(self):
        """La devise CDF (franc congolais), cible de toute normalisation DGI — indépendante de la devise
        de la société : un client peut tenir sa comptabilité Odoo dans une autre devise (ex. USD) tout en
        déclarant à la DGI en CDF, comme elle l'exige toujours (voir _fyscalys_cdf_factor sur account.move)."""
        self.ensure_one()
        return self.env.ref("base.CDF", raise_if_not_found=False) \
            or self.env["res.currency"].with_context(active_test=False).search([("name", "=", "CDF")], limit=1)

    def _fyscalys_dgi_rates(self):
        """Taux publiés par la DGI (GET /info/currency_rates, avec le jeton d'une caisse) : {code: (FC pour 1, date)}."""
        self.ensure_one()
        outlet = self.env["fyscalys.outlet"].sudo().search([("company_id", "=", self.id), ("device_mode", "=", "E_MCF")]) \
            .filtered(lambda o: o.token_state in ("valid", "expiring"))[:1]
        if not outlet:
            raise UserError(_("Aucune caisse avec un jeton e-MCF valide : il en faut une pour lire les taux de la DGI."))
        url, key = fyscalys_client._base(self)
        data = fyscalys_client._call("GET", url, key, "/info/currency_rates", mcf_token=outlet.mcf_token.strip(), timeout=60)
        rates = {}
        for item in fyscalys_client._members(data):
            code, rate = (item.get("type") or "").upper(), float(item.get("rate") or 0)
            if code and rate > 0:
                rates[code] = (rate, fields.Date.to_date((item.get("date") or "")[:10]) or fields.Date.context_today(self))
        return rates

    def _fyscalys_load_dgi_rates(self):
        """Enregistre les taux de la DGI dans les taux d'Odoo de la société (Comptabilité › Devises)."""
        Rate = self.env["res.currency.rate"].sudo()
        loaded = []
        for company in self:
            for code, (rate, date) in company._fyscalys_dgi_rates().items():
                currency = self.env["res.currency"].with_context(active_test=False).search([("name", "=", code)], limit=1)
                if not currency or currency == company.currency_id:
                    continue
                vals = {"rate": 1.0 / rate}
                existing = Rate.search([("currency_id", "=", currency.id), ("name", "=", date), ("company_id", "=", company.id)], limit=1)
                if existing:
                    existing.write(vals)
                else:
                    Rate.create({**vals, "currency_id": currency.id, "name": date, "company_id": company.id})
                loaded.append(f"1 {code} = {rate:g} {company.currency_id.name} ({date})")
        return loaded

    @api.model
    def _cron_fyscalys_dgi_rates(self):
        """Chargement quotidien des taux de la DGI pour les sociétés liées à Fyscalys."""
        for company in self.search([("fyscalys_company_id", "!=", False), ("fyscalys_load_dgi_rates", "=", True)]):
            try:
                company._fyscalys_load_dgi_rates()
            except UserError as e:
                _logger.warning("Taux DGI non chargés pour %s : %s", company.name, e)

    @api.model
    def _fyscalys_ensure_precision(self):
        """Exigence SFE 5.1 : quantités à 3 décimales dès qu'une société normalise ses factures."""
        if not self.sudo().search_count([("fyscalys_company_id", "!=", False)]):
            return
        precision = self.env.ref("uom.decimal_product_uom", raise_if_not_found=False) \
            or self.env["decimal.precision"].sudo().search([("name", "=", "Product Unit")], limit=1)
        if precision and precision.digits < 3:
            precision.sudo().digits = 3

    def _fyscalys_sync_identity(self):
        """Identité fiscale reprise de Fyscalys (mentions obligatoires de la facture) : NIF, RCCM.
        Elle complète la société Odoo sans écraser ce qui y est déjà saisi."""
        self.ensure_one()
        try:
            data = fyscalys_client.check(self)
        except UserError:
            data = {}
        vals = {}
        nif = (data.get("nif") or self.fyscalys_company_nif or "").strip()
        if nif and not self.vat:
            vals["vat"] = nif
        if data.get("rccm") and not self.fyscalys_rccm:
            vals["fyscalys_rccm"] = data["rccm"]
        if data.get("taxRegime"):
            vals["fyscalys_tax_regime"] = data["taxRegime"]
        if data.get("numberPrefix") and not self.fyscalys_number_prefix:
            vals["fyscalys_number_prefix"] = data["numberPrefix"]
        if data.get("numberSeparator") and not self.fyscalys_number_separator:
            key = NUMBER_SEPARATOR_KEYS.get(data["numberSeparator"])
            if key:
                vals["fyscalys_number_separator"] = key
        if vals:
            self.write(vals)

    def action_fyscalys_save_invoice_prefix(self):
        """Envoie le préfixe de numérotation à Fyscalys (POST /partner/companies/{id}/invoice-prefix)."""
        self.ensure_one()
        if not self.fyscalys_company_id:
            raise UserError(_("Liez d'abord une société Fyscalys."))
        fyscalys_client.save_invoice_prefix(self, self.fyscalys_invoice_prefix)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"type": "success", "title": _("Fyscalys"),
                       "message": _("Préfixe enregistré : %s.", self.fyscalys_invoice_prefix) if self.fyscalys_invoice_prefix
                       else _("Préfixe effacé.")},
        }

    def action_fyscalys_save_number_format(self):
        """Envoie le préfixe et le séparateur du numéro DGI à Fyscalys
        (POST /partner/companies/{id}/number-format) : pilote réellement le numéro envoyé à la DGI (rn)."""
        self.ensure_one()
        if not self.fyscalys_company_id:
            raise UserError(_("Liez d'abord une société Fyscalys."))
        separator = NUMBER_SEPARATOR_CHARS.get(self.fyscalys_number_separator)
        fyscalys_client.save_number_format(self, self.fyscalys_number_prefix, separator)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"type": "success", "title": _("Fyscalys"),
                       "message": _("Numéro DGI : %(prefix)s%(sep)sAAAA%(sep)sNNNNN.",
                                    prefix=self.fyscalys_number_prefix or "INV", sep=separator or "-")
                       if (self.fyscalys_number_prefix or self.fyscalys_number_separator)
                       else _("Préfixe et séparateur par défaut rétablis (INV-AAAA-NNNNN).")},
        }

    def _fyscalys_reload_currencies(self):
        """Recharge les devises de la société chez Fyscalys ; active dans Odoo celles qui ne le sont pas."""
        self.ensure_one()
        codes = {(c.get("code") or "").strip().upper() for c in fyscalys_client.currencies(self)} - {""}
        if not codes:
            raise UserError(_("Fyscalys ne propose aucune devise pour cette société."))
        Currency = self.env["res.currency"].sudo().with_context(active_test=False)
        currencies = Currency.search([("name", "in", list(codes))])
        missing = codes - set(currencies.mapped("name"))
        if missing:
            raise UserError(_("Devises Fyscalys inconnues d'Odoo : %s.", ", ".join(sorted(missing))))
        currencies.filtered(lambda c: not c.active).active = True
        self.fyscalys_currency_ids = currencies
        return currencies
