from datetime import datetime, timedelta, timezone

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from . import fyscalys_client

DEVICE_MODES = [("E_MCF", "e-MCF"), ("AGENT", "MCF-Agent"), ("PHYSICAL", "MCF physique")]
# Même seuil que les applications : un jeton qui expire dans moins de 30 jours est signalé.
EXPIRING = timedelta(days=30)


class FyscalysOutlet(models.Model):
    """Caisse (point de vente) Fyscalys : configurée dans Odoo, enregistrée dans l'API (/outlets).

    Chaque caisse porte son jeton e-MCF ; une facture est normalisée avec le jeton
    de sa caisse. Un responsable n'a qu'une caisse par société.
    """
    _name = "fyscalys.outlet"
    _description = "Caisse Fyscalys"
    _order = "company_id, name"
    _check_company_auto = True

    name = fields.Char("Nom de la caisse", required=True)
    official_name = fields.Char("Nom officiel DGI", readonly=True, copy=False,
                                help="Nom du point de vente déclaré à la DGI (shopName), lu à la vérification du jeton.")
    company_id = fields.Many2one("res.company", "Société", required=True, default=lambda self: self.env.company, index=True)
    user_id = fields.Many2one("res.users", "Responsable", check_company=True,
                              domain="[('share', '=', False)]",
                              help="Utilisateur qui facture sur cette caisse : ses factures prennent cette caisse par défaut.")
    device_mode = fields.Selection(DEVICE_MODES, "Dispositif", required=True, default="E_MCF", readonly=True)
    mcf_token = fields.Char("Jeton e-MCF", groups="fyscalys_sfe.group_fyscalys_manager", copy=False)
    nim = fields.Char("NIM", compute="_compute_token", store=True)
    token_expiry = fields.Datetime("Expiration du jeton", compute="_compute_token", store=True)
    token_state = fields.Selection(
        [("none", "Non connecté"), ("invalid", "Jeton invalide"), ("expired", "Expiré"),
         ("expiring", "Expire bientôt"), ("valid", "Connecté")],
        "État du jeton", compute="_compute_token_state")
    address = fields.Text("Adresse DGI", readonly=True, copy=False)
    fyscalys_id = fields.Char("Identifiant Fyscalys", readonly=True, copy=False, index=True)
    active = fields.Boolean(default=True)

    @api.constrains("user_id", "company_id")
    def _check_user_single_outlet(self):
        for outlet in self.filtered("user_id"):
            other = self.search([("id", "!=", outlet.id), ("user_id", "=", outlet.user_id.id),
                                 ("company_id", "=", outlet.company_id.id)], limit=1)
            if other:
                raise ValidationError(_("%(user)s est déjà responsable de la caisse « %(outlet)s ».",
                                        user=outlet.user_id.name, outlet=other.name))

    @api.depends("mcf_token")
    def _compute_token(self):
        for outlet in self:
            claims = fyscalys_client.token_claims(outlet.sudo().mcf_token) or {}
            outlet.nim = (claims.get("unique_name") or "").split("|")[-1] or False
            exp = claims.get("exp")
            outlet.token_expiry = datetime.fromtimestamp(exp, timezone.utc).replace(tzinfo=None) if isinstance(exp, (int, float)) else False

    @api.depends("nim", "token_expiry")
    def _compute_token_state(self):
        now = fields.Datetime.now()
        for outlet in self:
            if not outlet.sudo().mcf_token:
                outlet.token_state = "none"
            elif not outlet.token_expiry:
                outlet.token_state = "invalid"
            elif outlet.token_expiry <= now:
                outlet.token_state = "expired"
            elif outlet.token_expiry - now <= EXPIRING:
                outlet.token_state = "expiring"
            else:
                outlet.token_state = "valid"

    @api.ondelete(at_uninstall=False)
    def _unlink_except_registered(self):
        if self.filtered("fyscalys_id"):
            raise UserError(_("Une caisse enregistrée chez Fyscalys ne se supprime pas (l'historique des ventes y renvoie) : archivez-la."))

    # ─── Enregistrement dans l'API ──────────────────────────────────────────

    @api.model_create_multi
    def create(self, vals_list):
        outlets = super().create(vals_list)
        if not self.env.context.get("fyscalys_no_push"):
            for outlet in outlets:
                outlet._fyscalys_push(verify=bool(outlet.sudo().mcf_token))
        return outlets

    def write(self, vals):
        res = super().write(vals)
        if not self.env.context.get("fyscalys_no_push") and {"name", "mcf_token"} & set(vals):
            for outlet in self:
                outlet._fyscalys_push(verify="mcf_token" in vals and bool(outlet.sudo().mcf_token))
        return res

    def _fyscalys_verify(self):
        """Vérifie le jeton auprès de la DGI (verifyEmcfToken des applications) : module trouvé, NIF de la société."""
        self.ensure_one()
        token = (self.sudo().mcf_token or "").strip()
        if self.token_state in ("none", "invalid"):
            raise UserError(_("Caisse « %s » : le jeton e-MCF est invalide.", self.name))
        if self.token_state == "expired":
            raise UserError(_("Caisse « %s » : le jeton e-MCF n'est plus à jour. Générez un nouveau jeton.", self.name))
        data = fyscalys_client.dgi_status(self.company_id, token)
        emcf = next((e for e in data.get("emcfList") or [] if e.get("nim") == self.nim), None)
        if not emcf:
            raise UserError(_("Caisse « %s » : aucun module e-MCF trouvé pour ce jeton. Vérifiez le jeton et réessayez.", self.name))
        company_nif = self.company_id.fyscalys_company_nif or self.company_id.vat
        if company_nif and data.get("nif") and data["nif"] != company_nif:
            raise UserError(_("Le NIF %(dgi)s du jeton ne correspond pas au NIF %(nif)s de la société.", dgi=data["nif"], nif=company_nif))
        info = [{"type": "address" if k.startswith("address") else "contact", "value": emcf[k]}
                for k in ("address1", "address2", "address3", "contact1", "contact2", "contact3") if emcf.get(k)]
        self.with_context(fyscalys_no_push=True).write({
            "official_name": emcf.get("shopName") or False,
            "address": "\n".join(i["value"] for i in info) or False,
        })
        return data, info

    def _fyscalys_push(self, verify=False):
        """Crée ou met à jour la caisse dans l'API, comme saveOutlet des applications."""
        self.ensure_one()
        body = {"title": self.name}
        if verify:
            _data, info = self._fyscalys_verify()
            body.update({"name": self.official_name or self.name, "mcf": self.sudo().mcf_token.strip(),
                         "info": info, "deviceMode": "E_MCF"})
        elif not self.fyscalys_id:
            body.update({"name": self.name, "deviceMode": self.device_mode})
        data = fyscalys_client.save_outlet(self.company_id, body, self.fyscalys_id)
        if not self.fyscalys_id:
            self.with_context(fyscalys_no_push=True).fyscalys_id = data.get("id")

    def action_verify_token(self):
        self.ensure_one()
        if not self.env.user.has_group("fyscalys_sfe.group_fyscalys_manager"):
            raise UserError(_("Réservé aux administrateurs « Normalisation DGI »."))
        data, _info = self._fyscalys_verify()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success" if data.get("status") else "warning",
                "title": _("DGI : %s", self.official_name or self.name),
                "message": _("NIM %(nim)s · NIF %(nif)s · jeton valide jusqu'au %(exp)s", nim=self.nim,
                             nif=data.get("nif"), exp=fields.Datetime.to_string(self.token_expiry)),
            },
        }

    def action_reload(self):
        """Recharge les caisses de la société Fyscalys liée : création ou mise à jour dans Odoo."""
        if not self.env.user.has_group("fyscalys_sfe.group_fyscalys_manager"):
            raise UserError(_("Réservé aux administrateurs « Normalisation DGI »."))
        # Bouton d'en-tête de liste : appelé sur un ensemble vide ou sur la sélection.
        company = self.env.company
        remote = fyscalys_client.list_outlets(company)
        existing = {o.fyscalys_id: o for o in self.browse().with_context(active_test=False).search(
            [("company_id", "=", company.id), ("fyscalys_id", "!=", False)])}
        created = updated = 0
        for item in remote:
            fyscalys_id = item.get("id") or (item.get("@id") or "").rsplit("/", 1)[-1]
            vals = {
                "name": item.get("title") or item.get("name") or fyscalys_id,
                "official_name": item.get("name") or False,
                "device_mode": item.get("deviceMode") if item.get("deviceMode") in dict(DEVICE_MODES) else "E_MCF",
                "mcf_token": item.get("mcf") or False,
                "address": "\n".join(i.get("value", "") for i in item.get("info") or [] if isinstance(i, dict)) or False,
            }
            outlet = existing.get(fyscalys_id)
            if outlet:
                outlet.sudo().with_context(fyscalys_no_push=True).write(vals)
                updated += 1
            else:
                self.sudo().with_context(fyscalys_no_push=True).create({**vals, "company_id": company.id, "fyscalys_id": fyscalys_id})
                created += 1
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success",
                "title": _("Caisses rechargées"),
                "message": _("%(created)s ajoutée(s), %(updated)s mise(s) à jour.", created=created, updated=updated),
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }
