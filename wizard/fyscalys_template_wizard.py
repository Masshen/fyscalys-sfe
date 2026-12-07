from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models import fyscalys_client


class FyscalysTemplateChoice(models.TransientModel):
    """Modèle de facture de la société chez Fyscalys (lecture seule, /api/templates)."""
    _name = "fyscalys.template.choice"
    _description = "Modèle de facture Fyscalys"
    _rec_names_search = ["name"]

    wizard_id = fields.Many2one("fyscalys.template.wizard", required=True, ondelete="cascade")
    fyscalys_id = fields.Char(required=True)
    name = fields.Char("Modèle")
    template_type = fields.Char("Type")
    reference_version = fields.Integer("Version HTML de référence")

    @api.depends("name", "reference_version")
    def _compute_display_name(self):
        for choice in self:
            choice.display_name = choice.name if choice.reference_version else \
                _("%s (pas encore de HTML de référence)", choice.name)


class FyscalysTemplateWizard(models.TransientModel):
    """Choisir, parmi les modèles de facture de la société chez Fyscalys, celui qu'on retient dans
    Odoo (mémorisé sur la société ; l'application à l'impression reste à faire, voir TODO.md)."""
    _name = "fyscalys.template.wizard"
    _description = "Choisir le modèle de facture Fyscalys"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    choice_ids = fields.One2many("fyscalys.template.choice", "wizard_id")
    choice_id = fields.Many2one("fyscalys.template.choice", string="Modèle", domain="[('wizard_id', '=', id)]")

    @api.model
    def action_open(self):
        """Lit les modèles de la société chez Fyscalys et ouvre l'assistant."""
        company = self.env.company
        if not company.fyscalys_company_id:
            raise UserError(_("Liez d'abord une société Fyscalys (Paramètres › Fyscalys SFE)."))
        templates = fyscalys_client.list_templates(company)
        wizard = self.create({
            "company_id": company.id,
            "choice_ids": [fields.Command.create({
                "fyscalys_id": t.get("id") or (t.get("@id") or "").rsplit("/", 1)[-1],
                "name": t.get("name") or "",
                "template_type": t.get("model"),
                "reference_version": t.get("referenceVersion") or 0,
            }) for t in templates],
        })
        wizard.choice_id = wizard.choice_ids.filtered(lambda c: c.fyscalys_id == company.fyscalys_template_id)[:1]
        return {
            "type": "ir.actions.act_window",
            "name": _("Modèle de facture Fyscalys"),
            "res_model": self._name,
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
        }

    def action_select(self):
        self.ensure_one()
        if not self.choice_id:
            raise UserError(_("Choisissez un modèle (ou utilisez « Ne rien retenir » pour revenir au modèle Odoo seul)."))
        if not self.choice_id.reference_version:
            raise UserError(_("Ce modèle n'a pas encore de HTML de référence (enregistrez-le au moins une fois "
                              "dans l'éditeur Fyscalys)."))
        self.company_id.write({
            "fyscalys_template_id": self.choice_id.fyscalys_id,
            "fyscalys_template_name": self.choice_id.name,
        })
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    def action_clear(self):
        self.ensure_one()
        self.company_id.write({"fyscalys_template_id": False, "fyscalys_template_name": False})
        return {"type": "ir.actions.client", "tag": "soft_reload"}
