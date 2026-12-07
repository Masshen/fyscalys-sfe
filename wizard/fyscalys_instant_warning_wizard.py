from odoo import _, fields, models


class FyscalysInstantWarningWizard(models.TransientModel):
    """Avertissement avant de désactiver la normalisation instantanée (Paramètres › Fyscalys SFE) :
    explique le risque (factures qui restent « À normaliser » sans un clic humain) et laisse
    l'utilisateur décider si l'avertissement doit encore s'afficher la prochaine fois."""
    _name = "fyscalys.instant.warning.wizard"
    _description = "Risque de la normalisation manuelle"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    dont_show_again = fields.Boolean("Ne plus afficher cet avertissement")

    def action_confirm(self):
        self.ensure_one()
        vals = {"fyscalys_instant_normalization": False}
        if self.dont_show_again:
            vals["fyscalys_instant_warning_ack"] = True
        self.company_id.write(vals)
        return {"type": "ir.actions.client", "tag": "soft_reload"}
