"""L'installation (ou la mise à jour) se passe correctement : pas seulement « le module s'installe »
(`-i`/`-u` sans erreur l'atteste déjà), mais des points précis qui ont déjà cassé en silence chez un
client (COMERCOM_PROD, 30/11/2026) sans qu'une `-u fyscalys_sfe` ciblée ne les révèle — seule une
`-u all` les avait montrés, et seulement en testant à la main. Ces tests tournent à chaque mise à jour
(tag par défaut) et n'attrapent pas tout ce que `-u all` attrape (voir CHECKLIST-DEPLOIEMENT.md pour le
reste), mais figent ces régressions précises."""
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestInstallation(TransactionCase):

    def test_product_product_buttons_exist_on_variant(self):
        """Régression du 30/11/2026 : le formulaire des variantes (product.product_normal_form_view,
        modèle product.product) hérite de celui de l'article (modèle product.template) et y retrouve
        donc nos boutons de l'onglet Normalisation DGI — invalides s'ils n'existent que sur
        product.template, ce qui bloquait le chargement complet du registre (-u all). Un appel direct
        en Python ne reproduit pas ce symptôme précis (réservé à la combinaison des vues, voir
        test_installation ci-dessous pour -u all) mais garantit que la méthode existe bien sur
        product.product (sinon : AttributeError, pas l'UserError métier attendue ici)."""
        tax = self.env["account.tax"].create({
            "name": "Test variante TVA", "amount": 16, "amount_type": "percent", "type_tax_use": "sale",
            "fyscalys_dgi_group": "B", "price_include_override": "tax_excluded",
        })
        template = self.env["product.template"].create({
            "name": "Article de test (bouton variante)", "taxes_id": [(6, 0, tax.ids)], "fyscalys_ok": True,
        })
        variant = template.product_variant_ids[:1]
        self.assertTrue(variant, "L'article de test devrait avoir au moins une variante.")
        # Groupe déjà cohérent avec la taxe : les deux boutons s'exécutent sans rien avoir à corriger.
        variant.action_fyscalys_apply_group_tax()
        variant.action_fyscalys_classify_tax()

    def test_security_groups_installed(self):
        """Les deux niveaux du privilège « Normalisation DGI » existent (Utilisateur, Administrateur)."""
        self.assertTrue(self.env.ref("fyscalys_sfe.group_fyscalys_user", raise_if_not_found=False))
        self.assertTrue(self.env.ref("fyscalys_sfe.group_fyscalys_manager", raise_if_not_found=False))

    def test_builtin_tax_groups_loaded(self):
        """Les groupes DGI intégrés (data/fyscalys_tax_group_data.xml) sont bien en base après
        installation, avant même tout rechargement depuis l'API."""
        codes = set(self.env["fyscalys.tax.group"].search([]).mapped("code"))
        self.assertTrue({"A", "B", "E"} <= codes, f"Groupes DGI de base manquants, trouvé : {codes}")

    def test_invoice_report_action_exists(self):
        """Le rapport d'annexe DGI (page « Éléments de sécurité DGI ») est bien enregistré."""
        self.assertTrue(self.env.ref("fyscalys_sfe.action_report_dgi_annex", raise_if_not_found=False))
