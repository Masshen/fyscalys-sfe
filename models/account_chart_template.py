from odoo import models

from ..hooks import map_l10n_cd_taxes


class AccountChartTemplate(models.AbstractModel):
    _inherit = "account.chart.template"

    def _post_load_data(self, template_code, company, template_data):
        res = super()._post_load_data(template_code, company, template_data)
        if template_code.startswith("cd"):
            map_l10n_cd_taxes(self.env, company)
        return res
