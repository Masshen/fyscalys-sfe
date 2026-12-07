from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.account_move import CREDIT_NATURES


class AccountMoveReversal(models.TransientModel):
    _inherit = "account.move.reversal"

    fyscalys_reference_type = fields.Selection(
        CREDIT_NATURES, string="Type de facture d'avoir (DGI)",
        help="Nature de l'avoir exigée par la DGI, imprimée sur l'avoir. Correction, annulation et "
             "reprise renvoient à la facture d'origine (ses articles, à son prix, dans la limite des "
             "quantités restantes) ; RRR (remise, ristourne, rabais) n'a pas de facture de référence.")
    fyscalys_required = fields.Boolean(compute="_compute_fyscalys_required")

    @api.depends("move_ids")
    def _compute_fyscalys_required(self):
        # Seulement si la facture extournée a réellement été normalisée : sinon, rien n'est connu de la
        # DGI à corriger, annuler ou reprendre — l'avoir se crée comme un avoir Odoo ordinaire (décision
        # du 07/12/2026, demande du DAF).
        for wizard in self:
            wizard.fyscalys_required = any(m.move_type == "out_invoice" and m.company_id.fyscalys_company_id
                                           and m.fyscalys_state == "done" for m in wizard.move_ids)

    def _prepare_default_reversal(self, move):
        values = super()._prepare_default_reversal(move)
        if move.move_type == "out_invoice" and self.fyscalys_reference_type:
            values["fyscalys_reference_type"] = self.fyscalys_reference_type
        return values

    def reverse_moves(self, is_modify=False):
        if self.fyscalys_required and not self.fyscalys_reference_type:
            raise UserError(_("Choisissez le type de facture d'avoir (DGI) : correction, annulation, reprise ou RRR."))
        return super().reverse_moves(is_modify=is_modify)
