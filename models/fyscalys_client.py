"""Appels à l'API Fyscalys, avec la clé partenaire de la société (en-tête X-Api-Key)."""
import base64
import json
import logging

import requests

from odoo import _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# La DGI peut être lente : même marge que les applications Fyscalys.
TIMEOUT = 120
# Code ISF du logiciel de facturation, déclaré à la DGI : il ne se modifie pas.
ISF = "SCG-FYS-01"


class FyscalysNotSent(UserError):
    """La requête n'est jamais arrivée à Fyscalys (connexion impossible) : on peut la renvoyer."""


class FyscalysRefused(UserError):
    """Fyscalys a répondu par un refus net : rien n'a été enregistré, on peut corriger et renvoyer."""

    def __init__(self, message, status=None, data=None):
        super().__init__(message)
        self.status, self.data = status, data or {}


class FyscalysUnknown(UserError):
    """Issue inconnue (délai dépassé, réponse coupée, réponse DGI ambiguë) : la facture a pu être
    enregistrée. Ne jamais la renvoyer sans l'avoir cherchée chez Fyscalys."""


# Réponse DGI ambiguë (DgiClient de l'API) : la DGI a pu enregistrer la facture.
AMBIGUOUS_MARKER = "Réponse DGI incomplète"


def _key(company):
    url, key = company.fyscalys_api_url, company.sudo().fyscalys_api_key
    if not (url and key):
        raise UserError(_("Renseignez l'URL de l'API et la clé partenaire : Paramètres › Facturation › Fyscalys SFE."))
    return url.rstrip("/"), key


def _base(company):
    url, key = _key(company)
    if not company.fyscalys_company_id:
        raise UserError(_("Aucune société Fyscalys n'est liée : Paramètres › Facturation › Fyscalys SFE › Choisir ou créer la société."))
    return url, key


def _error(res, data):
    msg = data.get("detail") or data.get("message") or data.get("hydra:description") or data.get("description") or res.text[:300]
    violations = data.get("violations")
    if isinstance(violations, list) and violations:
        msg = "\n".join(f"{v.get('propertyPath', '')} : {v.get('message', '')}" for v in violations)
    if res.status_code == 401:
        msg = _("clé partenaire inconnue ou révoquée")
    elif res.status_code == 403 and not msg:
        msg = _("droit manquant sur la clé partenaire")
    return UserError(_("Fyscalys a refusé la demande (%s) : %s", res.status_code, msg))


def _json(res):
    try:
        return res.json() if res.content else {}
    except ValueError:
        return {}


def _call(method, url, key, path, timeout=30, mcf_token=None, **kwargs):
    headers = {"X-Api-Key": key, "Accept": "application/ld+json"}
    if "json" in kwargs:
        headers["Content-Type"] = "application/merge-patch+json" if method == "PATCH" else "application/ld+json"
    if mcf_token:
        headers["X-Mcf-Token"] = mcf_token
    try:
        res = requests.request(method, f"{url}{path}", timeout=timeout, headers=headers, **kwargs)
    except requests.RequestException as e:
        raise UserError(_("Fyscalys injoignable : %s", e)) from e
    data = _json(res)
    if res.status_code >= 400:
        _logger.warning("Fyscalys %s %s refusé (%s) : %s", method, path, res.status_code, res.text[:1000])
        raise _error(res, data)
    return data


def _members(data):
    """Éléments d'une collection API Platform (JSON-LD, avec ou sans préfixe hydra)."""
    if isinstance(data, list):
        return data
    return data.get("member") or data.get("hydra:member") or []


def _next(data):
    if not isinstance(data, dict):
        return None
    view = data.get("view") or data.get("hydra:view") or {}
    return view.get("next") or view.get("hydra:next")


def _collection(url, key, path, params=None):
    items, page = [], 1
    while True:
        data = _call("GET", url, key, path, params={**(params or {}), "page": page})
        items += _members(data)
        if not _next(data) or page >= 50:
            return items
        page += 1


# ─── Société ────────────────────────────────────────────────────────────────

def check(company):
    """GET /companies/{id} : la clé a-t-elle accès à cette société ?"""
    url, key = _base(company)
    return _call("GET", url, key, f"/companies/{company.fyscalys_company_id}")


def list_companies(company):
    """Sociétés ouvertes à la clé (droit references:read)."""
    url, key = _key(company)
    return _collection(url, key, "/companies")


def partner_companies(company):
    """Sociétés et quota de création (droit companies:create), ou None sans ce droit."""
    url, key = _key(company)
    try:
        return _call("GET", url, key, "/partner/companies")
    except UserError:
        return None


def create_company(company, values):
    """POST /partner/companies : société et son administrateur, dans le quota de la clé."""
    url, key = _key(company)
    return _call("POST", url, key, "/partner/companies", timeout=60, json=values)


def save_invoice_prefix(company, prefix):
    """POST /partner/companies/{id}/invoice-prefix : préfixe de la séquence de factures du logiciel
    (ex. « INV »), informatif pour Fyscalys. Chaîne vide ou None : efface le préfixe enregistré."""
    url, key = _base(company)
    return _call("POST", url, key, f"/partner/companies/{company.fyscalys_company_id}/invoice-prefix",
                  json={"prefix": prefix or ""})


def save_number_format(company, prefix, separator):
    """POST /partner/companies/{id}/number-format : préfixe et séparateur du numéro envoyé à la DGI
    (rn, ex. INV-2026-00027). Chaîne vide ou None : remet la valeur par défaut chez Fyscalys."""
    url, key = _base(company)
    return _call("POST", url, key, f"/partner/companies/{company.fyscalys_company_id}/number-format",
                  json={"prefix": prefix or "", "separator": separator or ""})


def currencies(company):
    """Devises de la société chez Fyscalys (droit references:read)."""
    url, key = _base(company)
    items = _collection(url, key, "/currencies")
    own = [c for c in items if (c.get("company") or {}).get("id") in (None, company.fyscalys_company_id)]
    return own or items


def tax_groups(company):
    """Groupes de taxation DGI (droit references:read)."""
    url, key = _key(company)
    return _collection(url, key, "/tax_groups")


# ─── Caisses ────────────────────────────────────────────────────────────────

def list_outlets(company):
    url, key = _base(company)
    return _collection(url, key, "/outlets", params={"company": company.fyscalys_company_id})


def save_outlet(company, values, outlet_id=None):
    """Crée (POST) ou modifie (PATCH) une caisse ; droit outlets:write."""
    url, key = _base(company)
    if outlet_id:
        return _call("PATCH", url, key, f"/outlets/{outlet_id}", json=values)
    return _call("POST", url, key, "/outlets", json={**values, "company": f"/api/companies/{company.fyscalys_company_id}"})


def dgi_status(company, token):
    """GET /info/status avec le jeton e-MCF d'une caisse (diagnostic DGI)."""
    url, key = _key(company)
    return _call("GET", url, key, "/info/status", timeout=60, mcf_token=token.strip())


def token_claims(token):
    """Contenu du jeton e-MCF (JWT), sans vérification de signature : NIM et expiration."""
    try:
        payload = (token or "").strip().split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, TypeError):
        return None


# ─── Normalisation ──────────────────────────────────────────────────────────

def normalize(company, data_request, mcf_token, outlet_fyscalys_id=None):
    """POST /normalizations : même appel que les applications Fyscalys.

    outlet_fyscalys_id (en-tête X-Fyscalys-Outlet) : identifiant Fyscalys de la caisse, pour lever
    l'ambiguïté quand plusieurs caisses partagent le même jeton e-MCF — l'API retombe alors, sans
    cet en-tête, sur une caisse devinée par le seul jeton, pas forcément la bonne (REMARQUES-API.md
    point 34, API `develop` commit 721d7b0, 10/12/2026 : desktop et partenaires ne l'envoyaient pas
    encore). Omis si la caisse n'a pas (encore) d'identifiant Fyscalys connu.

    Lève FyscalysNotSent, FyscalysRefused ou FyscalysUnknown selon ce que l'on sait de l'envoi.
    """
    url, key = _base(company)
    headers = {"X-Api-Key": key, "X-Mcf-Token": mcf_token, "Accept": "application/ld+json",
               "Content-Type": "application/ld+json"}
    if outlet_fyscalys_id:
        headers["X-Fyscalys-Outlet"] = str(outlet_fyscalys_id)
    body = {"dataRequest": data_request, "company": f"/api/companies/{company.fyscalys_company_id}", "confirm": True}
    try:
        res = requests.post(f"{url}/normalizations", json=body, headers=headers, timeout=(10, TIMEOUT))
    except (requests.exceptions.ConnectTimeout, requests.exceptions.SSLError) as e:
        raise FyscalysNotSent(_("Fyscalys injoignable : %s", e)) from e
    except requests.exceptions.ConnectionError as e:
        # Échec à l'établissement de la connexion : rien n'est parti. Coupure en cours d'échange : inconnu.
        text = f"{e!r} {e}"
        if any(m in text for m in ("NewConnectionError", "Failed to establish a new connection",
                                   "Name or service not known", "Connection refused")):
            raise FyscalysNotSent(_("Fyscalys injoignable : %s", e)) from e
        raise FyscalysUnknown(_("Connexion coupée pendant l'envoi : %s", e)) from e
    except requests.RequestException as e:
        raise FyscalysUnknown(_("Pas de réponse de Fyscalys (%s) : la facture a pu être enregistrée.", e)) from e
    data = _json(res)
    if res.status_code >= 400:
        _logger.warning("Normalisation refusée par Fyscalys (%s) : %s", res.status_code, res.text[:1000])
        error = _error(res, data)
        if res.status_code >= 500 or AMBIGUOUS_MARKER in str(error):
            raise FyscalysUnknown(str(error))
        raise FyscalysRefused(str(error), res.status_code, data)
    return data


def find_normalizations(company, uid=None, pages=3):
    """Normalisations de la société chez Fyscalys, les plus récentes d'abord (ou celle d'un uid)."""
    url, key = _base(company)
    params = {"company": company.fyscalys_company_id, "order[createdAt]": "desc"}
    if uid:
        params["uid"] = uid
    items = []
    for page in range(1, pages + 1):
        data = _call("GET", url, key, "/normalizations", params={**params, "page": page})
        items += _members(data)
        if uid or not _next(data):
            break
    return items


def confirm_normalization(company, uid, total, vtotal, mcf_token):
    """PUT /normalizations/{uid}/confirm : confirme une normalisation restée en attente."""
    url, key = _base(company)
    return _call("PUT", url, key, f"/normalizations/{uid}/confirm", timeout=TIMEOUT, mcf_token=mcf_token,
                 json={"total": total, "vtotal": vtotal})


# ─── Modèles de facture ─────────────────────────────────────────────────────

def list_templates(company):
    """Modèles de facture de la société (droit references:read… en fait templates:read)."""
    url, key = _base(company)
    return _collection(url, key, "/templates", params={"company": company.fyscalys_company_id})


def issue_embed_token(company, user_name=None, user_email=None):
    """POST /partner/embed-tokens (droit templates:edit) : jeton court et URL de l'éditeur de modèles
    de l'application. La clé partenaire ne quitte jamais Odoo ; seuls le jeton et l'URL en sortent."""
    url, key = _key(company)
    body = {"company": f"/api/companies/{company.fyscalys_company_id}", "purpose": "template-editor"}
    user = {k: v for k, v in {"name": user_name, "email": user_email}.items() if v}
    if user:
        body["user"] = user
    return _call("POST", url, key, "/partner/embed-tokens", json=body)


def render_template(company, template_id, invoice, normalization_uid=None):
    """POST /partner/templates/{id}/render (droit templates:read) : la facture rendue en PDF par le
    service de rendu Fyscalys, exactement comme l'impression de l'application Fyscalys. Avec
    l'uid de la normalisation, les éléments DGI imprimés sont ceux enregistrés par Fyscalys."""
    url, key = _base(company)
    body = {"invoice": invoice, "format": "pdf"}
    if normalization_uid:
        body["normalization"] = normalization_uid
    try:
        res = requests.post(f"{url}/partner/templates/{template_id}/render", json=body, timeout=90,
                            headers={"X-Api-Key": key, "Accept": "application/pdf, application/json"})
    except requests.RequestException as e:
        raise UserError(_("Fyscalys injoignable : %s", e)) from e
    if res.status_code >= 400 or not res.content.startswith(b"%PDF-"):
        _logger.warning("Fyscalys rendu du modèle %s refusé (%s) : %s", template_id, res.status_code, res.text[:1000])
        if res.status_code in (502, 503):
            raise UserError(_("Le service d'impression Fyscalys est momentanément indisponible : réessayez "
                              "dans quelques minutes, ou imprimez avec le modèle Odoo."))
        raise _error(res, _json(res))
    return res.content

