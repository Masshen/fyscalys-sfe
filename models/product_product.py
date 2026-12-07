from odoo import models


class ProductProduct(models.Model):
    _inherit = "product.product"

    # Le formulaire des variantes (product.product_normal_form_view) hérite de celui de l'article
    # (product.product_template_form_view, modèle product.template — mécanisme standard d'Odoo) : nos
    # boutons de l'onglet Normalisation DGI s'y retrouvent donc aussi, mais appelés sur product.product.
    # Sans ces méthodes ici, la combinaison des vues est invalide (« action non valide sur product.product »),
    # ce qui bloque toute mise à jour exhaustive (-u all) — pas seulement l'ouverture du formulaire.
    def action_fyscalys_apply_group_tax(self):
        return self.product_tmpl_id.action_fyscalys_apply_group_tax()

    def action_fyscalys_classify_tax(self):
        return self.product_tmpl_id.action_fyscalys_classify_tax()
