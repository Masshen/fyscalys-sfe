"""Homologation réelle : normalise de vraies factures auprès de la DGI (via Fyscalys), avec la clé
partenaire et la caisse déjà configurées en base (jamais une clé transmise par le code ou la
conversation — règle du projet). **Jamais exécuté par défaut** : chaque appel attend la DGI (jusqu'à
120 s) et consomme une vraie séquence de numérotation chez Fyscalys, ce qui exclurait ces tests de
toute mise à jour normale (`-u`/`-i`) ou CI. À lancer explicitrement :

    ./.dev/odoo.sh -u fyscalys_sfe --test-tags fyscalys_homologation --test-enable --stop-after-init

Sans société liée à Fyscalys avec une caisse dont le jeton e-MCF est valide, chaque test se
déclare « ignoré » (skip), jamais en échec : ce tier ne doit jamais faire rater une mise à jour
chez un client qui n'a pas configuré de clé de test.
"""
from odoo import fields
from odoo.tests import TransactionCase, tagged


def _homologation_setup(env):
    """Société déjà liée à Fyscalys (clé partenaire posée en base par l'utilisateur), avec au moins
    une caisse e-MCF au jeton valide : rien de tout cela n'est créé par le test, seulement recherché.
    `token_state` n'est pas stocké (dépend du jeton, décodé à la volée) : filtré en Python."""
    candidates = env["fyscalys.outlet"].sudo().search([
        ("device_mode", "=", "E_MCF"), ("company_id.fyscalys_company_id", "!=", False)])
    outlet = candidates.filtered(lambda o: o.token_state in ("valid", "expiring"))[:1]
    return outlet.company_id, outlet


@tagged("-standard", "post_install", "-at_install", "fyscalys_homologation")
class TestHomologation(TransactionCase):
    """Tests réels, à la demande (`--test-tags fyscalys_homologation`), jamais au fil d'une mise à
    jour normale : voir l'en-tête du fichier."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company, cls.outlet = _homologation_setup(cls.env)
        if not cls.company:
            return  # les méthodes de test font le skipTest elles-mêmes (setUpClass ne peut pas skip proprement partout)
        cls.env = cls.env(context=dict(cls.env.context, allowed_company_ids=cls.company.ids))
        cls.partner = cls.env["res.partner"].create({
            "name": "Client homologation Fyscalys (test automatisé)", "is_company": True,
            "fyscalys_client_type": "PM", "vat": "A1621767D", "company_id": False,
        })
        tax = cls.env["account.tax"].search([
            ("company_id", "=", cls.company.id), ("type_tax_use", "=", "sale"),
            ("fyscalys_dgi_group", "=", "B"), ("amount_type", "=", "percent"), ("amount", ">", 0)], limit=1)
        cls.product = cls.env["product.product"].create({
            "name": "Article homologation Fyscalys (test automatisé)", "list_price": 1000.0,
            "fyscalys_ok": True, "taxes_id": [(6, 0, tax.ids)], "company_id": False,
        }) if tax else None

    def _skip_unless_configured(self):
        if not self.company:
            self.skipTest("Aucune société liée à Fyscalys avec une caisse e-MCF au jeton valide : "
                          "configurez-en une (Facturation › Configuration › Caisses Fyscalys) pour "
                          "exécuter l'homologation réelle.")
        if not self.product:
            self.skipTest("Aucune taxe de vente avec un groupe DGI (B, taux > 0 %) sur cette société : "
                          "impossible de construire un article de test.")

    def _post_and_send(self, move):
        """Poste puis envoie, sans dépendre du réglage « Normalisation instantanée » de la société
        (actif ou non selon la configuration réelle de la société trouvée) : un test d'homologation
        doit toujours réellement envoyer, délibérément, pas seulement si le réglage le fait pour lui."""
        move.action_post()
        if move.fyscalys_state == "to_send":
            move._fyscalys_process()

    def test_simple_invoice_real_normalization(self):
        """Une facture simple, vraiment envoyée à la DGI : confirmée, code DEF/DGI reçu."""
        self._skip_unless_configured()
        move = self.env["account.move"].with_company(self.company).create({
            "move_type": "out_invoice", "partner_id": self.partner.id, "company_id": self.company.id,
            "invoice_date": fields.Date.today(),
            "invoice_line_ids": [(0, 0, {"product_id": self.product.id, "quantity": 1, "price_unit": 1000.0})],
        })
        self._post_and_send(move)
        self.assertEqual(move.fyscalys_state, "done", move.fyscalys_error)
        self.assertTrue(move.fyscalys_code)
        self.assertTrue(move.fyscalys_invoice_number)

    def test_credit_note_rrr_real_normalization(self):
        """Un avoir RRR réel (sans facture d'origine) : lui aussi confirmé par la DGI."""
        self._skip_unless_configured()
        move = self.env["account.move"].with_company(self.company).create({
            "move_type": "out_refund", "partner_id": self.partner.id, "company_id": self.company.id,
            "invoice_date": fields.Date.today(), "fyscalys_reference_type": "RRR",
            "invoice_line_ids": [(0, 0, {"product_id": self.product.id, "quantity": 1, "price_unit": 100.0})],
        })
        self._post_and_send(move)
        self.assertEqual(move.fyscalys_state, "done", move.fyscalys_error)
        self.assertTrue(move.fyscalys_code)
