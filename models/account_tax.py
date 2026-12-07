from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class AccountTax(models.Model):
    _inherit = "account.tax"

    fyscalys_dgi_group = fields.Selection(
        selection="_selection_fyscalys_dgi_group", string="Groupe DGI",
        help="Groupe de taxation DGI envoyé pour les lignes portant cette taxe (TVA). "
             "Le taux de la taxe doit être celui du groupe. La liste vient de Fyscalys (Groupes DGI).")
    fyscalys_specific = fields.Boolean(
        "Taxe spécifique DGI",
        help="Taxe transmise à la DGI comme taxe spécifique de la ligne (montant et taux). "
             "La TVA s'applique sur le HT augmenté de cette taxe : cochez « Affecte la base des taxes suivantes » "
             "et placez-la avant la TVA. Les retenues et taxes déductibles ne sont pas transmises.")

    @api.model
    def _selection_fyscalys_dgi_group(self):
        groups = self.env["fyscalys.tax.group"].sudo().with_context(active_test=False).search([])
        return [(g.code, g.display_name) for g in groups]

    def _fyscalys_group(self):
        """Groupe DGI de la taxe (fyscalys.tax.group)."""
        self.ensure_one()
        return self.env["fyscalys.tax.group"].sudo().with_context(active_test=False).search(
            [("code", "=", self.fyscalys_dgi_group)], limit=1)

    @api.constrains("fyscalys_dgi_group", "fyscalys_specific", "amount", "amount_type", "include_base_amount")
    def _check_fyscalys_dgi(self):
        for tax in self:
            if tax.fyscalys_dgi_group and tax.fyscalys_specific:
                raise ValidationError(_("« %s » : une taxe est soit la TVA d'un groupe DGI, soit une taxe spécifique, pas les deux.", tax.name))
            if tax.fyscalys_dgi_group:
                group = tax._fyscalys_group()
                if not group.active:
                    raise ValidationError(_("« %(tax)s » : le groupe DGI %(group)s n'est plus servi par Fyscalys.",
                                            tax=tax.name, group=tax.fyscalys_dgi_group))
                if tax.amount_type != "percent" or abs(tax.amount - group.percent) > 0.0001:
                    raise ValidationError(_("« %(tax)s » : le groupe DGI %(group)s impose une taxe en pourcentage de %(rate)s %%.",
                                            tax=tax.name, group=group.code, rate=group.percent))
            if tax.fyscalys_specific and not tax.include_base_amount:
                raise ValidationError(_("« %s » : une taxe spécifique DGI entre dans la base de la TVA. Cochez « Affecte la base des taxes suivantes ».", tax.name))
