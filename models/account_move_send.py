"""Envoi des factures à la DGI, sans perte ni doublon.

- Avant la validation, la demande est construite à blanc : une donnée manquante bloque la validation
  au lieu de laisser une facture validée « en erreur ».
- L'envoi a lieu après l'enregistrement de la validation (post-commit), dans sa propre transaction :
  une facture enregistrée par la DGI ne peut plus disparaître d'Odoo par une annulation de transaction.
- Chaque étape est enregistrée aussitôt : « Envoi en cours » avant l'appel, puis le résultat.
- Une issue inconnue (délai dépassé, réponse coupée, réponse DGI ambiguë) met la facture « À vérifier » :
  elle est cherchée chez Fyscalys (GET /normalizations) avant tout renvoi, jamais renvoyée à l'aveugle.
- Une facture « En attente DGI » est confirmée par son uid (PUT /normalizations/{uid}/confirm).
"""
import base64
import json
import logging
from datetime import timedelta

from psycopg2 import errors as pg_errors

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.modules import module as odoo_module
from odoo.modules.registry import Registry

from . import fyscalys_client
from .account_move import TYPE_MAP

_logger = logging.getLogger(__name__)

# Une facture restée « Envoi en cours » plus longtemps (arrêt du serveur pendant l'appel) est vérifiée.
STALE_SENDING = timedelta(minutes=10)
# Délai avant de conclure qu'une facture introuvable chez Fyscalys n'y est jamais arrivée.
NOT_FOUND_DELAY = timedelta(minutes=15)
MAX_ATTEMPTS = 5


class AccountMove(models.Model):
    _inherit = "account.move"

    # ─── Validation ─────────────────────────────────────────────────────────

    def _fyscalys_to_normalize(self):
        return self.filtered(lambda m: m.move_type in TYPE_MAP and m.company_id.fyscalys_company_id
                             and m.journal_id.fyscalys_ok
                             and not m.fyscalys_code and m.fyscalys_state not in ("sending", "check", "pending", "done")
                             # Un avoir SANS type choisi, sur une facture jamais normalisée, n'a rien à corriger,
                             # annuler ni reprendre auprès de la DGI (décision du 07/12/2026, demande du DAF) :
                             # il reste hors du circuit DGI, comme une facture d'un journal exclu (fyscalys_state
                             # reste vide). Un type choisi malgré tout (ex. depuis le formulaire) reste traité
                             # normalement, et bloque comme avant si l'origine n'est finalement pas normalisée
                             # (_fyscalys_check_refund). Si l'origine finit par être normalisée après coup, cet
                             # avoir sans type n'est pas repris automatiquement : il faut le renvoyer à la main
                             # (connu, pas un comportement attendu fréquent).
                             and (m.move_type != "out_refund" or m.fyscalys_reference_type
                                  or not m.reversed_entry_id or m.reversed_entry_id.fyscalys_state == "done"))

    def _fyscalys_precheck(self, check_outlet=True):
        """Contrôles bloquants avant validation : la demande doit être complète, et la caisse aussi,
        sauf pour une société en « choix de la caisse après validation » (check_outlet=False, appelé
        uniquement depuis _post : le bouton « Normaliser (DGI) » et l'envoi exigent toujours la caisse,
        qui doit être choisie entre-temps par un administrateur « Normalisation DGI »)."""
        for move in self:
            move._fyscalys_make_articles()
            move._fyscalys_check_amounts()
            move._fyscalys_check_partner()
            if check_outlet:
                move._fyscalys_check_outlet_rights()
                move._fyscalys_token()
            payload = move._fyscalys_payload()
            # Facture en devise : la DGI doit retrouver les montants en FC de la comptabilité d'Odoo, à l'arrondi
            # près des prix unitaires à 2 décimales (au plus un demi-centime par unité et par ligne, TVA comprise).
            # amount_total_signed est en devise de la société : convertie en CDF pour la comparaison (identité
            # si la société y est déjà).
            if move.currency_id != move.company_currency_id:
                date = move._get_invoice_currency_rate_date()
                dgi_total = move._fyscalys_estimate_total(payload)
                odoo_total_cdf = move._fyscalys_company_to_cdf(abs(move.amount_total_signed), date)
                tolerance = sum(0.005 * abs(i["quantity"]) * (1 + float(i.get("taxGroupPercent") or 0)) for i in payload["items"]) + 0.01
                if abs(dgi_total - odoo_total_cdf) > tolerance:
                    cdf = move.company_id._fyscalys_cdf()
                    raise UserError(_(
                        "Les montants en FC d'Odoo (%(odoo)s) et ceux que calculera la DGI (%(dgi)s) diffèrent, "
                        "souvent après un changement de taux : modifiez une ligne pour faire recalculer les taxes, puis validez.",
                        odoo=cdf.format(odoo_total_cdf),
                        dgi=cdf.format(dgi_total)))

    def _post(self, soft=True):
        # Avoir dont l'origine est déjà connue (reversed_entry_id) mais sans nature DGI choisie :
        # RAN (annulation) par défaut, modifiable en remettant l'avoir en brouillon (décision du
        # 11/12/2026, demande d'un client : un remboursement de caisse POS pose automatiquement
        # reversed_entry_id, de lui-même, via le cœur d'Odoo — mais rien n'y choisit la nature DGI,
        # et le "required" de la vue ne s'applique pas à une facture postée par du code plutôt que
        # par le formulaire). S'applique à toute origine déjà connue, quelle que soit sa provenance
        # (POS, module de liaison comme fyscalys_sfe_comercom, ou choix manuel).
        for move in self:
            if (move.move_type == "out_refund" and not move.fyscalys_reference_type
                    and move.reversed_entry_id and move.reversed_entry_id.fyscalys_state == "done"):
                move.fyscalys_reference_type = "RAN"
        candidates = self._fyscalys_to_normalize()
        # Les contrôles de complétude DGI (client, articles, taux, caisse) ne bloquent la validation que pour
        # un utilisateur du groupe « Normalisation DGI » (décision du 07/12/2026, demande du DAF : un facturier
        # sans ce groupe ne doit voir ni bouton, ni onglet, ni blocage lié à la DGI — il facture normalement).
        # Un facturier sans le groupe peut donc valider une facture dont les données DGI sont incomplètes : elle
        # reste candidate à la normalisation, qui échouera proprement en arrière-plan (état « En erreur »,
        # invisible pour lui) jusqu'à ce qu'un utilisateur du groupe la corrige et la renvoie (bouton
        # « Normaliser (DGI) », qui relance ce même contrôle et affiche alors l'erreur précise).
        #
        # Décision du 09/12/2026 (demande du client) : une société en normalisation MANUELLE
        # (fyscalys_instant_normalization désactivé) ne vérifie plus RIEN à la validation, quel que soit
        # le groupe de l'utilisateur — la facturation native d'Odoo reste entièrement libre de la DGI tant
        # que personne n'a cliqué « Normaliser (DGI) ». Tout (groupe de taxation, caisse, client, taux…)
        # n'est alors contrôlé qu'à ce moment-là (le bouton appelle déjà _fyscalys_precheck() avant d'envoyer).
        instant = candidates.filtered(lambda m: m.company_id.fyscalys_instant_normalization)
        if instant and self.env.user.has_group("fyscalys_sfe.group_fyscalys_user"):
            # La caisse aussi, sauf pour une société en « choix de la caisse après validation »
            # (check_outlet=False) : elle sera choisie ensuite par un administrateur, avant l'envoi.
            deferred = instant.filtered(lambda m: m.company_id.fyscalys_defer_outlet_choice)
            (instant - deferred)._fyscalys_precheck()
            deferred._fyscalys_precheck(check_outlet=False)
        posted = super()._post(soft=soft)
        to_send = (posted & candidates)._fyscalys_to_normalize()
        if to_send:
            to_send.write({"fyscalys_state": "to_send", "fyscalys_error": False})
            # Normalisation instantanée (réglage de la société, actif par défaut) : envoi immédiat après
            # l'enregistrement de la validation. Désactivée : la facture reste « À normaliser », envoyée
            # seulement par un clic sur « Normaliser (DGI) » (ou par la tâche planifiée après un premier essai).
            # Sans caisse (choix différé, pas encore fait) : jamais d'envoi automatique, même si activée.
            instant = to_send.filtered(lambda m: m.company_id.fyscalys_instant_normalization and m.fyscalys_outlet_id)
            instant._fyscalys_schedule()
        return posted

    def _fyscalys_inline(self):
        """Envoi dans la transaction courante, sans validation intermédiaire (tests et simulations)."""
        return bool(self.env.context.get("fyscalys_inline") or getattr(odoo_module, "current_test", False))

    def _fyscalys_schedule(self):
        """Envoi après l'enregistrement de la transaction courante."""
        if self._fyscalys_inline():
            for move in self:
                move._fyscalys_process()
            return
        ids, dbname, uid, context = self.ids, self.env.cr.dbname, self.env.uid, dict(self.env.context)

        @self.env.cr.postcommit.add
        def send():
            self._fyscalys_run_in_new_cursor(dbname, uid, context, ids, "_fyscalys_process")

    @api.model
    def _fyscalys_run_in_new_cursor(self, dbname, uid, context, ids, method):
        with Registry(dbname).cursor() as cr:
            env = api.Environment(cr, uid, context)
            for move in env["account.move"].browse(ids).exists():
                try:
                    getattr(move, method)()
                    cr.commit()
                except Exception:  # noqa: BLE001 — une facture ne doit pas bloquer les suivantes
                    _logger.exception("Normalisation DGI : échec du traitement de la facture %s", move.id)
                    cr.rollback()

    def _fyscalys_commit(self):
        if not self._fyscalys_inline():
            self.env.cr.commit()

    def _fyscalys_lock(self):
        """Verrou de la facture le temps de l'envoi : un seul envoi à la fois (bouton, tâche planifiée)."""
        if self._fyscalys_inline():
            return True
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute("SELECT id FROM account_move WHERE id = %s FOR UPDATE NOWAIT", [self.id])
            return True
        except pg_errors.LockNotAvailable:
            return False

    # ─── Envoi ──────────────────────────────────────────────────────────────

    def _fyscalys_process(self):
        """Envoie une facture « À normaliser » ou « En erreur » et enregistre le résultat."""
        self.ensure_one()
        if not self._fyscalys_lock():
            return
        self.invalidate_recordset()
        if self.fyscalys_state not in ("to_send", "error") or self.fyscalys_code:
            return
        try:
            # Rejoue les contrôles de complétude ici, pas seulement à la validation : un facturier sans
            # le groupe DGI n'en a pas été bloqué (voir _post), donc ils n'ont peut-être encore jamais
            # été faits pour cette facture. C'est ici, au moment réel de l'envoi, que l'erreur précise
            # (champ manquant) doit être enregistrée — jamais une demande incomplète envoyée telle quelle.
            self._fyscalys_precheck()
            payload, token = self._fyscalys_payload(), self._fyscalys_token()
        except UserError as e:
            self.write({"fyscalys_state": "error", "fyscalys_error": str(e), "fyscalys_attempts": self.fyscalys_attempts + 1})
            return
        self.write({
            "fyscalys_state": "sending",
            "fyscalys_sent_at": fields.Datetime.now(),
            "fyscalys_attempts": self.fyscalys_attempts + 1,
            "fyscalys_request": json.dumps(payload, ensure_ascii=False),
            "fyscalys_error": False,
            "fyscalys_ambiguous": False,
        })
        self._fyscalys_commit()
        try:
            data = fyscalys_client.normalize(self.company_id, payload, token, self.fyscalys_outlet_id.sudo().fyscalys_id)
        except fyscalys_client.FyscalysNotSent as e:
            self.write({"fyscalys_state": "to_send", "fyscalys_error": str(e)})
            return
        except fyscalys_client.FyscalysRefused as e:
            self.write({"fyscalys_state": "error", "fyscalys_error": str(e),
                        "fyscalys_response": json.dumps(e.data, ensure_ascii=False) if e.data else False})
            return
        except fyscalys_client.FyscalysUnknown as e:
            self.write({"fyscalys_state": "check", "fyscalys_error": str(e),
                        "fyscalys_ambiguous": fyscalys_client.AMBIGUOUS_MARKER in str(e)})
            return
        self._fyscalys_apply(data)

    def _fyscalys_apply(self, data):
        """Enregistre une normalisation reçue de Fyscalys (réponse d'envoi, de recherche ou de confirmation)."""
        self.ensure_one()
        if not data.get("uid"):
            desc = (data.get("total") or {}).get("errorDesc") or data.get("errorDesc") or _("Aucun identifiant DGI retourné.")
            # Réponse sans uid : rien d'exploitable, mais la DGI a pu enregistrer la facture.
            self.write({"fyscalys_state": "check", "fyscalys_error": desc,
                        "fyscalys_response": json.dumps(data, ensure_ascii=False)})
            return
        resp = data.get("dataResponse") or {}
        total = data.get("total") or {}
        confirmed = data.get("status") == "confirmed" and resp.get("codeDEFDGI")
        vals = {
            "fyscalys_state": "done" if confirmed else "pending",
            "fyscalys_uid": data.get("uid"),
            "fyscalys_invoice_number": data.get("invoiceNumber") or self.fyscalys_invoice_number,
            "fyscalys_external_number": data.get("externalNumber") or self.fyscalys_external_number,
            "fyscalys_dgi_type": (data.get("dataRequest") or {}).get("type") or self.fyscalys_dgi_type,
            "fyscalys_response": json.dumps(data, ensure_ascii=False),
            "fyscalys_error": False if confirmed else _("Enregistrée par la DGI, confirmation attendue."),
            "fyscalys_ambiguous": False,
        }
        if confirmed:
            dgi_total = float(total.get("total") or 0.0)
            # dgi_total est toujours en CDF (réponse DGI) : comparé au total d'Odoo converti en CDF,
            # jamais directement à amount_total_signed (monnaie de la société, pas forcément le CDF).
            odoo_total_cdf = self._fyscalys_company_to_cdf(abs(self.amount_total_signed), self._get_invoice_currency_rate_date())
            vals.update({
                "fyscalys_code": resp.get("codeDEFDGI"),
                "fyscalys_counters": resp.get("counters"),
                "fyscalys_nim": resp.get("nim"),
                "fyscalys_datetime": resp.get("dateTime"),
                "fyscalys_qr": resp.get("qrCode") or resp.get("codeDEFDGI"),
                "fyscalys_dgi_total": dgi_total,
                "fyscalys_dgi_vat": float(total.get("vtotal") or 0.0),
                "fyscalys_dgi_cur_total": float(total.get("curTotal") or 0.0),
                "fyscalys_gap": round(dgi_total - odoo_total_cdf, 2) if dgi_total else 0.0,
            })
        self.write(vals)

    # ─── Vérification chez Fyscalys ─────────────────────────────────────────

    def _fyscalys_matches(self, record):
        """La normalisation trouvée chez Fyscalys est-elle celle de cette facture ? (date d'envoi, lignes, total)."""
        sent = json.loads(self.fyscalys_request or "{}")
        req = record.get("dataRequest") or {}
        if not sent or req.get("curDate") != sent.get("curDate"):
            return False
        key = lambda items: sorted((str(i.get("code")), float(i.get("quantity") or 0), float(i.get("price") or 0)) for i in items or [])
        return key(req.get("items")) == key(sent.get("items")) and (req.get("client") or {}).get("name") == (sent.get("client") or {}).get("name")

    def _fyscalys_reconcile(self):
        """Facture « À vérifier », « En attente » ou restée « Envoi en cours » : la retrouver chez Fyscalys."""
        self.ensure_one()
        if not self._fyscalys_lock():
            return
        self.invalidate_recordset()
        if self.fyscalys_state not in ("check", "pending", "sending"):
            return
        company = self.company_id
        if self.fyscalys_uid:
            found = fyscalys_client.find_normalizations(company, uid=self.fyscalys_uid)
        else:
            found = [r for r in fyscalys_client.find_normalizations(company) if self._fyscalys_matches(r)]
        record = found[:1] and found[0]
        if not record:
            age = fields.Datetime.now() - (self.fyscalys_sent_at or fields.Datetime.now())
            if self.fyscalys_ambiguous:
                self.fyscalys_error = _("Réponse DGI ambiguë et aucune trace chez Fyscalys : vérifiez sur le portail DGI "
                                        "avant de renvoyer (bouton « Renvoyer malgré tout »).")
            elif age >= NOT_FOUND_DELAY:
                # Rien chez Fyscalys après ce délai : la demande n'y est jamais arrivée, on peut la renvoyer.
                self.write({"fyscalys_state": "to_send", "fyscalys_error": _("Aucune trace chez Fyscalys : nouvel envoi.")})
            return
        if record.get("status") == "confirmed":
            self._fyscalys_apply(record)
        elif record.get("status") == "draft":
            total = record.get("total") or {}
            try:
                data = fyscalys_client.confirm_normalization(company, record.get("uid"), total.get("total"),
                                                             total.get("vtotal"), self._fyscalys_token())
            except UserError as e:
                self.write({"fyscalys_state": "pending", "fyscalys_uid": record.get("uid"), "fyscalys_error": str(e)})
                return
            self._fyscalys_apply({**record, **data})
        else:
            # Confirmation refusée par la DGI : la facture n'est pas normalisée ; une annulation est nécessaire
            # avant un nouvel envoi, d'où une décision manuelle.
            self.write({"fyscalys_state": "check", "fyscalys_uid": record.get("uid"),
                        "fyscalys_response": json.dumps(record, ensure_ascii=False),
                        "fyscalys_error": _("Fyscalys indique l'état « %s » pour cette facture : vérifiez avant de la renvoyer.",
                                            record.get("status"))})

    # ─── Boutons et tâche planifiée ─────────────────────────────────────────

    def _fyscalys_run(self, method):
        """Traitement depuis un bouton : chaque facture dans sa propre transaction, sauf en simulation."""
        if self._fyscalys_inline():
            for move in self:
                getattr(move, method)()
            return
        self.env.cr.commit()
        self._fyscalys_run_in_new_cursor(self.env.cr.dbname, self.env.uid, dict(self.env.context), self.ids, method)

    def action_fyscalys_send(self):
        moves = self.filtered(lambda m: m.state == "posted" and m.fyscalys_state in ("to_send", "error"))
        moves._fyscalys_precheck()
        moves._fyscalys_run("_fyscalys_process")

    def action_fyscalys_check(self):
        self.filtered(lambda m: m.fyscalys_state in ("check", "pending", "sending"))._fyscalys_run("_fyscalys_reconcile")

    def action_fyscalys_force_resend(self):
        """Renvoi décidé par un administrateur après vérification (réponse DGI ambiguë)."""
        if not self.env.user.has_group("fyscalys_sfe.group_fyscalys_manager"):
            raise UserError(_("Seul un administrateur « Normalisation DGI » peut renvoyer une facture à vérifier."))
        self.filtered(lambda m: m.fyscalys_state == "check").write(
            {"fyscalys_state": "to_send", "fyscalys_ambiguous": False, "fyscalys_uid": False})
        self.action_fyscalys_send()

    def action_fyscalys_template_print(self):
        """Imprime la facture normalisée avec le modèle Fyscalys retenu par la société : PDF produit par
        le service de rendu Fyscalys (le même que l'impression de l'application, éléments DGI de la
        normalisation), joint à la facture et proposé au téléchargement."""
        self.ensure_one()
        company = self.company_id
        if self.fyscalys_state != "done" or not self.fyscalys_uid:
            raise UserError(_("Seule une facture normalisée (code DEF/DGI reçu) peut être imprimée avec le modèle Fyscalys."))
        if not company.fyscalys_template_id:
            raise UserError(_("Aucun modèle Fyscalys n'est retenu : Paramètres › Fyscalys SFE › Modèles de facture › "
                              "Choisir le modèle."))
        pdf = fyscalys_client.render_template(company, company.fyscalys_template_id, self._fyscalys_template_data(),
                                              normalization_uid=self.fyscalys_uid)
        # SFE 1.8 et 2.1 f : la première impression est l'original, les suivantes des duplicatas.
        self.sudo().fyscalys_print_count += 1
        attachment = self.env["ir.attachment"].create({
            "name": f"{self.fyscalys_print_name or self.name} ({company.fyscalys_template_name or 'modèle Fyscalys'}).pdf",
            "type": "binary", "datas": base64.b64encode(pdf),
            "res_model": "account.move", "res_id": self.id, "mimetype": "application/pdf",
        })
        return {"type": "ir.actions.act_url", "url": f"/web/content/{attachment.id}?download=true", "target": "self"}

    @api.model
    def _cron_fyscalys_retry(self):
        """Toutes les 10 min : vérifier ce qui est incertain, puis envoyer ce qui peut l'être."""
        stale = fields.Datetime.now() - STALE_SENDING
        to_check = self.search(["|", ("fyscalys_state", "in", ("check", "pending")),
                                "&", ("fyscalys_state", "=", "sending"), ("fyscalys_sent_at", "<", stale)], limit=50)
        # « À normaliser » jamais tenté (0 envoi) : repris seulement si la société est en normalisation
        # instantanée. En envoi manuel, une facture jamais envoyée attend le clic sur « Normaliser (DGI) » ;
        # si un envoi a déjà eu lieu (ex. redémarrage du serveur juste après la validation), la tâche la reprend.
        to_send = self.search([
            ("state", "=", "posted"),
            "|",
              "&", ("fyscalys_state", "=", "to_send"), "|", ("fyscalys_attempts", ">", 0),
                   ("company_id.fyscalys_instant_normalization", "=", True),
              "&", ("fyscalys_state", "=", "error"), ("fyscalys_attempts", "<", MAX_ATTEMPTS),
        ], limit=50)
        to_check._fyscalys_run("_fyscalys_reconcile")
        to_send._fyscalys_run("_fyscalys_process")
