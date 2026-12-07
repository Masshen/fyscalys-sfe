# Groupes DGI des taxes de vente de la localisation RDC (l10n_cd), posés à l'installation
# et au chargement du plan comptable « cd » ; une taxe déjà classée n'est pas modifiée.
# Dans les noms d'Odoo, G = marchandises, S = services, PM = marchés publics, SD = livraison
# à soi-même, EX = exportation, NI = non imposable : sans rapport avec les lettres des groupes DGI.
L10N_CD_GROUPS = {
    "tva_sale_16": "B",
    "tva_sale_16_services": "B",
    "tva_sale_16_pm": "F",  # « 16% PM » : marchés publics
    "tva_sale_16_goods_sd": "B",
    "tva_sale_16_services_sd": "B",
    "tva_export_0": "E",
    "tva_exempt_0": "A",
    "tva_non_imposable_0": "A",
}


def map_l10n_cd_taxes(env, companies=None):
    for company in companies or env["res.company"].search([]):
        for xmlid, group in L10N_CD_GROUPS.items():
            tax = env["account.chart.template"].with_company(company).ref(xmlid, raise_if_not_found=False)
            if tax and not tax.fyscalys_dgi_group and not tax.fyscalys_specific:
                tax.fyscalys_dgi_group = group


def post_init_hook(env):
    env["fyscalys.tax.group"]._ensure_builtin()
    map_l10n_cd_taxes(env)
