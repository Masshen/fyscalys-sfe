from odoo import fields, models


class FyscalysUnblockWarningWizard(models.TransientModel):
    """Avertissement avant de désactiver le blocage des factures non normalisées (Paramètres › Fyscalys
    SFE) : explique le risque (factures sans valeur fiscale imprimables/envoyables) et laisse l'utilisateur
    décider si l'avertissement doit encore s'afficher la prochaine fois."""
    _name = "fyscalys.unblock.warning.wizard"
    _description = "Risque de la désactivation du blocage des factures non normalisées"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    dont_show_again = fields.Boolean("Ne plus afficher cet avertissement")

    def action_confirm(self):
        self.ensure_one()
        vals = {"fyscalys_block_unnormalized": False}
        if self.dont_show_again:
            vals["fyscalys_unblock_warning_ack"] = True
        self.company_id.write(vals)
        return {"type": "ir.actions.client", "tag": "soft_reload"}
