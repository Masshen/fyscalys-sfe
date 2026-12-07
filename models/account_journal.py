from odoo import fields, models


class AccountJournal(models.Model):
    _inherit = "account.journal"

    fyscalys_ok = fields.Boolean(
        "Normalisation DGI", default=True,
        help="Les factures et avoirs clients enregistrés dans ce journal sont soumis à la normalisation DGI "
             "(bouton « Normaliser (DGI) », onglet DGI, QR et code DEF/DGI à l'impression). Décochez "
             "uniquement si ce journal ne sert jamais à de vraies ventes à des clients : la DGI exige la "
             "normalisation même pour les ventes exonérées de TVA (groupes DGI A, hors champ, ou E, "
             "export) — ce ne sont pas des cas à exclure ici, l'article ou la taxe s'en chargent déjà.")
