"""18.0.1.38.0 : le réglage « Numéro imprimé » (res_company.fyscalys_print_number) est séparé en deux
réglages indépendants, un par méthode d'impression (Odoo / Fyscalys) — demande du client (COMERCOM),
qui veut pouvoir choisir un numéro différent sur chacune des deux impressions.

Reprend l'ancienne valeur dans les deux nouveaux champs, pour ne rien changer au comportement actuel
d'une société déjà configurée : elle pourra ensuite les régler séparément si elle le souhaite.
"""


def migrate(cr, version):
    cr.execute("""
        SELECT column_name FROM information_schema.columns
         WHERE table_name = 'res_company' AND column_name = 'fyscalys_print_number'
    """)
    if not cr.fetchone():
        return
    cr.execute("ALTER TABLE res_company ADD COLUMN IF NOT EXISTS fyscalys_print_number_odoo varchar")
    cr.execute("ALTER TABLE res_company ADD COLUMN IF NOT EXISTS fyscalys_print_number_fyscalys varchar")
    cr.execute("""
        UPDATE res_company
           SET fyscalys_print_number_odoo = fyscalys_print_number,
               fyscalys_print_number_fyscalys = fyscalys_print_number
         WHERE fyscalys_print_number IS NOT NULL
    """)
