from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models import fyscalys_client

# Codes enregistrés par l'API (Company.taxRegime), mêmes libellés que les applications Fyscalys.
TAX_REGIMES = [
    ("DC", "Droit commun"),
    ("CM", "Code minier"),
    ("ET", "Exonération totale"),
    ("EP", "Exonération partielle"),
    ("OTHER", "Autres (convention particulière, sans activités, cessation d'activité)"),
]


class FyscalysCompanyChoice(models.TransientModel):
    _name = "fyscalys.company.choice"
    _description = "Société Fyscalys ouverte à la clé partenaire"
    _rec_names_search = ["name", "nif"]

    wizard_id = fields.Many2one("fyscalys.company.wizard", required=True, ondelete="cascade")
    fyscalys_id = fields.Char(required=True)
    name = fields.Char("Société")
    nif = fields.Char("NIF")
    origin = fields.Selection([("created", "Créée par la clé"), ("granted", "Ouverte par Fyscalys")], string="Origine")

    @api.depends("name", "nif")
    def _compute_display_name(self):
        for choice in self:
            choice.display_name = f"{choice.name} (NIF {choice.nif})" if choice.nif else choice.name


class FyscalysCompanyWizard(models.TransientModel):
    _name = "fyscalys.company.wizard"
    _description = "Choisir ou créer la société Fyscalys"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    mode = fields.Selection([("link", "Choisir une société existante"), ("create", "Créer la société chez Fyscalys")],
                            required=True, default="link")
    choice_ids = fields.One2many("fyscalys.company.choice", "wizard_id")
    choice_id = fields.Many2one("fyscalys.company.choice", string="Société", domain="[('wizard_id', '=', id)]")
    can_create = fields.Boolean(readonly=True)
    quota_info = fields.Char("Quota de création", readonly=True)

    # Création : société et son administrateur (POST /partner/companies).
    company_name = fields.Char("Raison sociale")
    nif = fields.Char("NIF")
    rccm = fields.Char("RCCM")
    nat = fields.Char("Identification nationale")
    address = fields.Char("Adresse")
    tax_regime = fields.Selection(TAX_REGIMES, string="Régime fiscal", default="DC")
    first_name = fields.Char("Prénom")
    last_name = fields.Char("Nom")
    email = fields.Char("E-mail")
    phone = fields.Char("Téléphone")
    password = fields.Char("Mot de passe", help="Laissez vide : un lien pour le choisir est envoyé par e-mail à l'administrateur.")

    @api.model
    def action_open(self):
        """Lit les sociétés de la clé et ouvre l'assistant, prérempli depuis la société Odoo."""
        company = self.env.company
        companies = fyscalys_client.list_companies(company)
        partner = fyscalys_client.partner_companies(company)
        origins = {c.get("id"): c.get("origin") for c in (partner or {}).get("items", [])}
        quota = (partner or {}).get("quota")

        user = self.env.user
        first, _sep, last = (user.name or "").partition(" ")
        address = ", ".join(filter(None, [company.street, company.street2, company.city]))
        wizard = self.create({
            "company_id": company.id,
            "choice_ids": [fields.Command.create({
                "fyscalys_id": c.get("id") or (c.get("@id") or "").rsplit("/", 1)[-1],
                "name": c.get("name"),
                "nif": c.get("nif"),
                "origin": origins.get(c.get("id")),
            }) for c in companies],
            "can_create": bool(quota and quota.get("remaining", 0) > 0),
            "quota_info": _("%(used)s société(s) créée(s) sur %(max)s", used=quota["used"], max=quota["max"]) if quota else False,
            "company_name": company.name,
            "nif": company.vat,
            "rccm": company.company_registry,
            "address": address,
            "first_name": first,
            "last_name": last,
            "email": user.email,
            "phone": user.phone,
        })
        # Société de même NIF proposée d'office ; sinon la société déjà liée.
        match = wizard.choice_ids.filtered(lambda c: company.vat and c.nif == company.vat)[:1] \
            or wizard.choice_ids.filtered(lambda c: c.fyscalys_id == company.fyscalys_company_id)[:1]
        wizard.choice_id = match
        if not wizard.choice_ids and wizard.can_create:
            wizard.mode = "create"
        return {
            "type": "ir.actions.act_window",
            "name": _("Société Fyscalys"),
            "res_model": self._name,
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
        }

    def _link(self, fyscalys_id, name, nif):
        company = self.company_id
        if company.fyscalys_company_id and company.fyscalys_company_id != fyscalys_id \
                and self.env["fyscalys.outlet"].with_context(active_test=False).search_count([("company_id", "=", company.id)]):
            raise UserError(_("Des caisses sont rattachées à la société Fyscalys actuelle : archivez-les avant de changer de société."))
        company.write({"fyscalys_company_id": fyscalys_id, "fyscalys_company_name": name, "fyscalys_company_nif": nif})
        company._fyscalys_sync_identity()
        company._fyscalys_ensure_precision()
        # Groupes DGI et devises suivent Fyscalys ; un échec ici ne bloque pas la liaison.
        for reload in (lambda: self.env["fyscalys.tax.group"].with_company(company).action_reload(),
                       company._fyscalys_reload_currencies):
            try:
                with self.env.cr.savepoint():
                    reload()
            except UserError:
                pass

    def action_link(self):
        self.ensure_one()
        if not self.choice_id:
            raise UserError(_("Choisissez une société."))
        if self.company_id.vat and self.choice_id.nif and self.company_id.vat != self.choice_id.nif:
            raise UserError(_("Le NIF de cette société (%(fys)s) ne correspond pas à celui de la société Odoo (%(odoo)s).",
                              fys=self.choice_id.nif, odoo=self.company_id.vat))
        self._link(self.choice_id.fyscalys_id, self.choice_id.name, self.choice_id.nif)
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    def action_create(self):
        self.ensure_one()
        required = {"company_name": _("raison sociale"), "nif": _("NIF"), "tax_regime": _("régime fiscal"),
                    "first_name": _("prénom"), "last_name": _("nom"), "email": _("e-mail")}
        missing = [label for name, label in required.items() if not self[name]]
        if missing:
            raise UserError(_("À renseigner : %s.", ", ".join(missing)))
        nif = self.nif.strip()
        if any(c.nif == nif for c in self.choice_ids):
            raise UserError(_("Une société de NIF %s est déjà ouverte à votre clé : choisissez-la au lieu de la créer.", nif))
        values = {
            "companyName": self.company_name, "nif": nif, "rccm": self.rccm, "nat": self.nat,
            "address": self.address, "taxRegime": self.tax_regime,
            "firstName": self.first_name, "lastName": self.last_name,
            "email": self.email, "phone": self.phone, "password": self.password or None,
        }
        try:
            data = fyscalys_client.create_company(self.company_id, {k: v for k, v in values.items() if v})
        except UserError as e:
            if "NIF" in str(e) and "déjà" in str(e):
                raise UserError(_("%s\n\nCette société est déjà inscrite chez Fyscalys : demandez à Fyscalys de l'ouvrir à votre clé partenaire.", e)) from e
            raise
        self._link(data.get("id"), data.get("name"), data.get("nif"))
        admin = data.get("admin") or {}
        if admin.get("existingAccount"):
            message = _("Société créée. %s avait déjà un compte Fyscalys : il en devient l'administrateur.", admin.get("email"))
        elif admin.get("passwordResetEmailSent"):
            message = _("Société créée. Un lien pour choisir son mot de passe a été envoyé à %s.", admin.get("email"))
        else:
            message = _("Société créée, administrateur : %s.", admin.get("email"))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"type": "success", "title": _("Fyscalys"), "message": message, "sticky": True,
                       "next": {"type": "ir.actions.client", "tag": "soft_reload"}},
        }
