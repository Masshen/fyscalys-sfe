from odoo import api, fields, models


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    # Groupe DGI de la ligne, affiché sur la facture : celui de sa TVA, ou à défaut celui de
    # l'article quand le taux est le même. Une ligne sans article (simple libellé) suit sa taxe.
    fyscalys_dgi_group_id = fields.Many2one(
        "fyscalys.tax.group", string="Groupe DGI", compute="_compute_fyscalys_dgi_group_id",
        help="Groupe DGI envoyé pour cette ligne : celui de sa taxe de vente (TVA). "
             "Changez la taxe pour changer de groupe.")

    def _get_computed_taxes(self):
        # Ligne sans article (simple libellé) d'une facture client à normaliser : à défaut des taxes
        # du compte de produits (règle d'Odoo), la taxe de vente par défaut de la société, pour que
        # la ligne ait un groupe DGI.
        taxes = super()._get_computed_taxes()
        move = self.move_id
        if not taxes and not self.product_id and move.is_sale_document() and move.company_id.fyscalys_company_id:
            taxes = move.company_id.account_sale_tax_id
        return taxes

    def _fyscalys_vat(self):
        """TVA de la ligne : taxes en pourcentage qui ne sont pas des taxes spécifiques."""
        return self.tax_ids.filtered(lambda t: not t.fyscalys_specific and t.amount_type == "percent")

    @api.depends("tax_ids", "tax_ids.fyscalys_dgi_group", "product_id")
    def _compute_fyscalys_dgi_group_id(self):
        Group = self.env["fyscalys.tax.group"].sudo().with_context(active_test=False)
        for line in self:
            vat = line._fyscalys_vat()
            group = Group
            if len(vat) == 1:
                group = vat._fyscalys_group() if vat.fyscalys_dgi_group else Group
                product_group = line.product_id.fyscalys_dgi_group_id
                if not group and product_group and abs(product_group.percent - vat.amount) < 0.0001:
                    group = product_group
            line.fyscalys_dgi_group_id = group
