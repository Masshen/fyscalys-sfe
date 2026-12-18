from odoo import _, api, fields, models
from odoo.exceptions import UserError

from . import fyscalys_client


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    fyscalys_api_url = fields.Char(related="company_id.fyscalys_api_url", readonly=False)
    fyscalys_api_key = fields.Char(related="company_id.fyscalys_api_key", readonly=False)
    fyscalys_company_id = fields.Char(related="company_id.fyscalys_company_id")
    fyscalys_company_name = fields.Char(related="company_id.fyscalys_company_name")
    fyscalys_company_nif = fields.Char(related="company_id.fyscalys_company_nif")
    fyscalys_outlet_count = fields.Integer(compute="_compute_fyscalys_outlet_count")
    fyscalys_defer_outlet_choice = fields.Boolean(related="company_id.fyscalys_defer_outlet_choice", readonly=False)
    fyscalys_currency_ids = fields.Many2many(related="company_id.fyscalys_currency_ids")
    fyscalys_rate_mode = fields.Selection(related="company_id.fyscalys_rate_mode", readonly=False)
    fyscalys_load_dgi_rates = fields.Boolean(related="company_id.fyscalys_load_dgi_rates", readonly=False)

    def action_fyscalys_dgi_rates(self):
        self.ensure_one()
        loaded = self.company_id._fyscalys_load_dgi_rates()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"type": "success", "title": _("Taux de la DGI"),
                       "message": "\n".join(loaded) or _("Aucun nouveau taux."), "sticky": False},
        }
    fyscalys_print_number_odoo = fields.Selection(related="company_id.fyscalys_print_number_odoo", readonly=False)
    fyscalys_print_number_fyscalys = fields.Selection(related="company_id.fyscalys_print_number_fyscalys", readonly=False)
    fyscalys_invoice_prefix = fields.Char(related="company_id.fyscalys_invoice_prefix", readonly=False)
    fyscalys_number_prefix = fields.Char(related="company_id.fyscalys_number_prefix", readonly=False)
    fyscalys_number_separator = fields.Selection(related="company_id.fyscalys_number_separator", readonly=False)

    def action_fyscalys_save_invoice_prefix(self):
        self.ensure_one()
        return self.company_id.action_fyscalys_save_invoice_prefix()

    def action_fyscalys_save_number_format(self):
        self.ensure_one()
        return self.company_id.action_fyscalys_save_number_format()

    fyscalys_payment_method = fields.Selection(related="company_id.fyscalys_payment_method", readonly=False)
    fyscalys_block_unnormalized = fields.Boolean(related="company_id.fyscalys_block_unnormalized")
    fyscalys_template_name = fields.Char(related="company_id.fyscalys_template_name")
    fyscalys_instant_normalization = fields.Boolean(related="company_id.fyscalys_instant_normalization")

    def action_fyscalys_disable_block_unnormalized(self):
        """Désactive le blocage des factures non normalisées, après confirmation du risque (sauf si déjà acceptée)."""
        self.ensure_one()
        if self.company_id.fyscalys_unblock_warning_ack:
            self.company_id.fyscalys_block_unnormalized = False
            return {"type": "ir.actions.client", "tag": "soft_reload"}
        return {
            "type": "ir.actions.act_window",
            "name": _("Désactiver le blocage des factures non normalisées ?"),
            "res_model": "fyscalys.unblock.warning.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_company_id": self.company_id.id},
        }

    def action_fyscalys_enable_block_unnormalized(self):
        """Réactiver le blocage ne présente aucun risque : pas de confirmation."""
        self.ensure_one()
        self.company_id.fyscalys_block_unnormalized = True
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    def action_fyscalys_disable_instant(self):
        """Désactive la normalisation instantanée, après confirmation du risque (sauf si déjà acceptée)."""
        self.ensure_one()
        if self.company_id.fyscalys_instant_warning_ack:
            self.company_id.fyscalys_instant_normalization = False
            return {"type": "ir.actions.client", "tag": "soft_reload"}
        return {
            "type": "ir.actions.act_window",
            "name": _("Désactiver la normalisation instantanée ?"),
            "res_model": "fyscalys.instant.warning.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_company_id": self.company_id.id},
        }

    def action_fyscalys_enable_instant(self):
        """Réactiver l'envoi automatique ne présente aucun risque : pas de confirmation."""
        self.ensure_one()
        self.company_id.fyscalys_instant_normalization = True
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    @api.onchange("fyscalys_rate_mode")
    def _onchange_fyscalys_rate_mode(self):
        if self.fyscalys_company_id and self.fyscalys_rate_mode == "operator":
            return {"warning": {"title": _("Taux manuel"), "message": _(
                "Avec le taux de l'opérateur, chaque facture en devise peut porter un taux saisi à la main. La DGI demande "
                "un taux proche du taux moyen de la Banque centrale du Congo (à 1 % près, SFE 1.30) : vérifiez-le à chaque saisie.")}}

    def _compute_fyscalys_outlet_count(self):
        for settings in self:
            settings.fyscalys_outlet_count = self.env["fyscalys.outlet"].search_count([("company_id", "=", settings.company_id.id)])

    def action_fyscalys_company(self):
        """Assistant : choisir une société de la clé partenaire, ou en créer une."""
        self.ensure_one()
        return self.env["fyscalys.company.wizard"].with_company(self.company_id).action_open()

    def action_fyscalys_unlink(self):
        """Retour arrière : la société n'est plus liée à Fyscalys, plus aucune facture n'est normalisée.
        Les factures déjà normalisées ne changent pas ; les caisses restent (archivables)."""
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise UserError(_("Réservé aux administrateurs d'Odoo."))
        self.company_id.write({"fyscalys_company_id": False, "fyscalys_company_name": False, "fyscalys_company_nif": False})
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    def action_fyscalys_test(self):
        """Vérifie l'URL, la clé et la société liée (lecture de la fiche société)."""
        self.ensure_one()
        company = fyscalys_client.check(self.company_id)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success",
                "title": _("Connexion réussie"),
                "message": _("%(name)s (NIF %(nif)s)", name=company.get("name"), nif=company.get("nif")),
            },
        }

    def action_fyscalys_currencies(self):
        self.ensure_one()
        currencies = self.company_id._fyscalys_reload_currencies()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"type": "success", "title": _("Devises Fyscalys"),
                       "message": _("Devises proposées sur les factures : %s.", ", ".join(currencies.mapped("name"))),
                       "next": {"type": "ir.actions.client", "tag": "soft_reload"}},
        }

    def action_fyscalys_outlets(self):
        self.ensure_one()
        if not self.company_id.fyscalys_company_id:
            raise UserError(_("Liez d'abord une société Fyscalys."))
        return self.env["ir.actions.actions"]._for_xml_id("fyscalys_sfe.action_fyscalys_outlet")

    def action_fyscalys_templates(self):
        """Assistant : choisir, parmi les modèles de facture Fyscalys de la société, celui qu'on retient."""
        self.ensure_one()
        return self.env["fyscalys.template.wizard"].with_company(self.company_id).action_open()

    def action_fyscalys_template_editor(self):
        """Ouvre l'éditeur de modèles de l'application Fyscalys (jeton court, clé jamais exposée au navigateur)."""
        self.ensure_one()
        if not self.company_id.fyscalys_company_id:
            raise UserError(_("Liez d'abord une société Fyscalys."))
        data = fyscalys_client.issue_embed_token(self.company_id, user_name=self.env.user.name, user_email=self.env.user.email)
        url = data.get("url")
        if not url:
            raise UserError(_("Fyscalys n'a pas renvoyé d'adresse pour l'éditeur."))
        return {"type": "ir.actions.act_url", "url": url, "target": "new"}
