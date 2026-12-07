"""18.0.1.1.0 : la table « Taux de normalisation » (fyscalys.rate) est remplacée par les taux d'Odoo.

Chaque taux (FC pour 1 unité de devise, date d'effet) devient un taux de devise d'Odoo pour la société
(res.currency.rate.rate = 1 / taux), sauf si Odoo en a déjà un à cette date.
"""


def migrate(cr, version):
    cr.execute("SELECT to_regclass('fyscalys_rate')")
    if not cr.fetchone()[0]:
        return
    cr.execute("""
        INSERT INTO res_currency_rate (name, currency_id, company_id, rate, create_uid, write_uid, create_date, write_date)
        SELECT f.date, f.currency_id, f.company_id, 1.0 / f.rate, 1, 1, now() at time zone 'UTC', now() at time zone 'UTC'
          FROM fyscalys_rate f
         WHERE f.rate > 0
           AND NOT EXISTS (SELECT 1 FROM res_currency_rate r
                            WHERE r.name = f.date AND r.currency_id = f.currency_id AND r.company_id = f.company_id)
    """)
