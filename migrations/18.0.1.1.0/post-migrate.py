"""18.0.1.1.0 : après la reprise des taux (pre-migrate), la table de l'ancien modèle fyscalys.rate est supprimée."""


def migrate(cr, version):
    cr.execute("DROP TABLE IF EXISTS fyscalys_rate CASCADE")
