"""Socle commun des tests Fyscalys SFE : société liée (devise CDF, pour éviter les conversions dans les
cas qui ne les testent pas spécifiquement), caisse avec un jeton e-MCF valide, client et article prêts
pour la normalisation. Reprend les scénarios de `.dev/recette_sfe.py`, mais comme des tests Odoo normaux
(`-u fyscalys_sfe --test-enable`), sans appel réel à l'API (`fyscalys_client.normalize` simulé)."""
import base64
import json
import time

from odoo import fields
from odoo.addons.account.tests.common import AccountTestInvoicingCommon


def fake_mcf_token(nim="CD01002931-1", days=365):
    """Jeton e-MCF (JWT) minimal, non signé : `fyscalys_client.token_claims` ne vérifie pas la signature,
    seulement le NIM (`unique_name`) et l'expiration (`exp`)."""
    def b64(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    header = b64({"alg": "none", "typ": "JWT"})
    payload = b64({"unique_name": f"test|{nim}", "exp": int(time.time()) + days * 86400})
    return f"{header}.{payload}."


def fake_normalize(counter=None):
    """Simule `fyscalys_client.normalize` : toujours confirmée, avec des valeurs DGI plausibles et
    traçables (reprend la demande reçue), sans rien envoyer de réel."""
    counter = counter if counter is not None else iter(range(1, 10_000))

    def _normalize(company, data_request, mcf_token, outlet_fyscalys_id=None):
        n = next(counter)
        return {
            "status": "confirmed", "uid": f"UID-TEST-{n}", "invoiceNumber": f"TEST-{n:04d}",
            "dataRequest": data_request,
            "dataResponse": {
                "codeDEFDGI": f"TEST-FACT-CODE-{n:04d}", "counters": f"{n}/{n}",
                "nim": "CD01002931-1", "dateTime": "2026-12-02 10:00:00", "qrCode": f"RDCF01;TEST;CODE-{n};A1621767D;20261202100000",
            },
            "total": {
                "total": sum(it["price"] * it["quantity"] * (1 + float(it.get("taxGroupPercent") or 0)) for it in data_request["items"]),
                "vtotal": sum(it["price"] * it["quantity"] * float(it.get("taxGroupPercent") or 0) for it in data_request["items"]),
                "curTotal": 0.0,
            },
        }
    return _normalize


class FyscalysTestCommon(AccountTestInvoicingCommon):
    """Société « liée » à Fyscalys, en CDF, avec une caisse connectée et un article prêt à facturer."""

    @classmethod
    def setup_independent_company(cls, **kwargs):
        # Un module client installé localement pour reproduire un incident réel (comercom_addons,
        # voir CLAUDE.md §2, incident du 30/11/2026) restreint la création de comptes comptables à un
        # groupe particulier, sans rapport avec Fyscalys — mais bloquerait la société « indépendante »
        # que le socle de test d'Odoo (AccountTestInvoicingCommon) crée pour isoler ses fixtures, avant
        # même que nos tests ne commencent. N'a d'effet que si ce module est installé (jamais le cas
        # hors de ce poste de développement) ; jamais persisté (TransactionCase ne valide rien en base).
        group = cls.env.ref("comercom_addons.group_superuser_manager", raise_if_not_found=False)
        if group:
            group.sudo().users = [(4, cls.env.uid)]
        return super().setup_independent_company(**kwargs)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # L'utilisateur de test du socle d'Odoo (« accountman ») a Comptabilité : Administrateur, qui
        # n'implique plus Normalisation DGI : Administrateur depuis le 09/12/2026 (décision du client :
        # comptabilité et DGI sont des sujets complètement séparés) — à assigner ici explicitement, comme
        # pour un vrai utilisateur, plutôt que de compter sur une implication retirée exprès.
        group_field = "group_ids" if "group_ids" in cls.env.user._fields else "groups_id"
        cls.env.user.sudo().write({group_field: [(4, cls.env.ref("fyscalys_sfe.group_fyscalys_manager").id)]})
        company = cls.company_data["company"]
        cdf = cls.env.ref("base.CDF", raise_if_not_found=False) \
            or cls.env["res.currency"].with_context(active_test=False).search([("name", "=", "CDF")], limit=1)
        cdf.active = True
        # Devise CDF : les tests portent sur la normalisation elle-même, pas sur la conversion de devise
        # (couverte à part dans test_normalization.FyscalysCurrencyTests, avec une société en USD).
        company.currency_id = cdf
        company.fyscalys_company_id = "TEST-COMPANY-ID"
        company.fyscalys_company_nif = "A1621767D"

        cls.tax_b = cls.env["account.tax"].create({
            "name": "Recette TVA 16%", "amount": 16, "amount_type": "percent", "type_tax_use": "sale",
            "fyscalys_dgi_group": "B", "price_include_override": "tax_excluded", "company_id": company.id,
        })
        cls.product = cls._create_product(name="Article de test Fyscalys", lst_price=1000.0, taxes_id=cls.tax_b)
        cls.partner = cls.env["res.partner"].create({
            "name": "Client de test Fyscalys", "is_company": True,
            "fyscalys_client_type": "PM", "vat": "A0000001T",
        })
        # fyscalys_no_push : la caisse ne doit pas être réellement enregistrée/vérifiée auprès de
        # l'API à sa création (aucune clé partenaire configurée dans ces tests, par construction).
        cls.outlet = cls.env["fyscalys.outlet"].with_context(fyscalys_no_push=True).create({
            "name": "Caisse de test", "company_id": company.id,
            "user_id": cls.env.user.id, "mcf_token": fake_mcf_token(),
        })

    def _payload(self, move):
        return json.loads(move.fyscalys_request)

    def _create_invoice(self, lines, move_type="out_invoice", partner=None, **extra):
        """`lines` : liste de (quantité, prix unitaire) ou (quantité, prix unitaire, dict d'options de ligne)."""
        line_vals = []
        for qty, price, *rest in lines:
            vals = {"product_id": self.product.id, "quantity": qty, "price_unit": price}
            vals.update(rest[0] if rest else {})
            line_vals.append((0, 0, vals))
        return self.env["account.move"].create({
            "move_type": move_type, "partner_id": (partner or self.partner).id,
            "invoice_date": fields.Date.today(), "invoice_line_ids": line_vals,
            **extra,
        })
