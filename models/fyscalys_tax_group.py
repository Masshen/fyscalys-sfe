from odoo import _, api, fields, models
from odoo.exceptions import UserError

from . import fyscalys_client

# Groupes servis par l'API tant qu'ils ne sont pas rechargés (TaxGroupService::v1()).
BUILTIN = [
    ("A", "Exonéré et hors champ", 0, "EXEMPT", False),
    ("B", "Taxable 16 %", 16, "TAXABLE", False),
    ("C", "Taxable 5 %", 5, "TAXABLE", False),
    ("D", "Régimes dérogatoires", 0, "EXEMPT", False),
    ("E", "Exportation et opérations assimilées", 0, "EXEMPT", False),
    ("F", "Marché public 16 %", 16, "TAXABLE", False),
    ("G", "Marché public 5 %", 5, "TAXABLE", False),
    ("H", "Consignation d'emballage", 0, "OFF-SCREEN", False),
    ("I", "Garantie et caution", 0, "OFF-SCREEN", False),
    ("J", "Débours", 0, "OFF-SCREEN", False),
    ("K", "Opérations des non-assujettis", 0, "OFF-SCREEN", False),
    ("L", "Prélèvements sur ventes", 0, "OFF-SCREEN", True),
    ("M", "Ventes réglementées avec TVA spécifique", 0, "OFF-SCREEN", False),
    ("N", "TVA spécifique", 0, "PURE_TAX", True),
    ("O", "Taxable 1 %", 1, "TAXABLE", False),
    ("P", "Marché public 1 %", 1, "TAXABLE", False),
]


class FyscalysTaxGroup(models.Model):
    """Groupe de taxation DGI, tel que servi par l'API Fyscalys (/tax_groups).

    La liste se gère côté Fyscalys (fyscalys-admin) : Odoo la recharge, il ne la modifie pas.
    """
    _name = "fyscalys.tax.group"
    _description = "Groupe de taxation DGI"
    _order = "code"
    _rec_name = "code"

    code = fields.Char("Code", required=True, readonly=True)
    label = fields.Char("Libellé", readonly=True)
    description = fields.Text("Description", readonly=True)
    percent = fields.Float("Taux de TVA (%)", readonly=True)
    group_type = fields.Char("Nature", readonly=True)
    is_specific_tax = fields.Boolean("Article de type taxe", readonly=True,
                                     help="Le prix de l'article est le montant de la taxe : il part en type TAX.")
    active = fields.Boolean(default=True)

    _sql_constraints = [("code_uniq", "unique(code)", "Ce groupe DGI existe déjà.")]

    @api.depends("code", "label", "description")
    def _compute_display_name(self):
        for group in self:
            label = (group.description or group.label or "").splitlines()[0] if (group.description or group.label) else ""
            group.display_name = f"{group.code} – {label}" if label else group.code

    @api.model
    def _ensure_builtin(self):
        existing = set(self.browse().with_context(active_test=False).search([]).mapped("code"))
        self.create([{"code": c, "description": l, "percent": p, "group_type": t, "is_specific_tax": s}
                     for c, l, p, t, s in BUILTIN if c not in existing])

    def action_reload(self):
        """Recharge les groupes depuis l'API, avec la clé de la société courante."""
        # Bouton d'en-tête de liste : appelé sur un ensemble vide ou sur la sélection.
        groups = fyscalys_client.tax_groups(self.env.company)
        if not groups:
            raise UserError(_("L'API n'a renvoyé aucun groupe de taxation."))
        known = {g.code: g for g in self.browse().with_context(active_test=False).search([])}
        seen = set()
        for item in groups:
            code = (item.get("name") or item.get("code") or "").strip()
            if not code:
                continue
            percent = float(item.get("percent") or 0)
            # L'API sert un ratio (0.16) ; la liste intégrée, un pourcentage (16).
            if 0 < percent < 1:
                percent *= 100
            vals = {
                "label": item.get("label"),
                "description": (item.get("description") or "").strip(),
                "percent": round(percent, 4),
                "group_type": item.get("type"),
                "is_specific_tax": bool(item.get("isSpecificTax", item.get("is_specific_tax"))),
                "active": True,
            }
            if code in known:
                known[code].write(vals)
            else:
                self.create({"code": code, **vals})
            seen.add(code)
        # Un groupe retiré par Fyscalys est archivé, pas supprimé : des taxes peuvent y renvoyer.
        known_missing = [g for c, g in known.items() if c not in seen]
        for group in known_missing:
            group.active = False
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"type": "success", "title": _("Groupes DGI"),
                       "message": _("%s groupe(s) chargé(s) depuis Fyscalys.", len(seen)),
                       "next": {"type": "ir.actions.client", "tag": "soft_reload"}},
        }
