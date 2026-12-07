"""Impression des factures normalisées, quel que soit le modèle de facture de l'entreprise.

- Blocage (SFE 1.5) et DUPLICATA (SFE 1.8, 2.1 f) : sur tout rapport de facture client.
- Éléments DGI : le modèle standard d'Odoo les affiche (report_invoice.xml). Pour tout autre modèle (modèle
  remplacé, Studio, intégrateur…), le bloc DGI est ajouté au HTML de chaque facture, à la fin de son bloc
  « article » (présent dans toutes les mises en page d'Odoo), avant la conversion en PDF : il suit le contenu
  sans rien recouvrir. Si un modèle n'a pas ce bloc, une page « Éléments de sécurité DGI » est ajoutée au PDF.
"""
import io
import logging

from lxml import etree, html as lxml_html
from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.pdf import PdfFileReader, PdfFileWriter

_logger = logging.getLogger(__name__)

# Rapports dont le modèle (account.report_invoice_document) affiche déjà les éléments DGI.
STANDARD_WITH_BLOCK = ("account.report_invoice", "account.report_invoice_with_payments")
MISSING_KEY = "fyscalys_dgi_missing_article"


class IrActionsReport(models.Model):
    _inherit = "ir.actions.report"

    fyscalys_dgi_stamp = fields.Selection(
        [("auto", "Ajouter les éléments DGI"), ("none", "Le modèle affiche déjà les éléments DGI")],
        string="Éléments DGI", default="auto",
        help="Factures clients normalisées : le module ajoute le QR, le code DEF/DGI et les mentions DGI à ce modèle, "
             "sauf s'il les affiche déjà (par exemple avec <t t-call=\"fyscalys_sfe.dgi_block\"/>).")

    def _fyscalys_invoices(self, report_ref, res_ids):
        """Factures et avoirs clients d'une société liée à Fyscalys, pour tout rapport sur les pièces comptables."""
        if not res_ids or self._get_report(report_ref).model != "account.move":
            return self.env["account.move"]
        return self.env["account.move"].browse(res_ids).filtered(
            lambda m: m.move_type in ("out_invoice", "out_refund") and m.company_id.fyscalys_company_id
            and m.journal_id.fyscalys_ok)

    def _fyscalys_needs_stamp(self, report_ref):
        report = self._get_report(report_ref)
        return report.model == "account.move" and report.fyscalys_dgi_stamp != "none" \
            and report.report_name not in STANDARD_WITH_BLOCK

    # ─── Blocage et duplicata ───────────────────────────────────────────────

    def _pre_render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        # SFE 1.5 : une facture validée mais pas normalisée ne s'imprime pas et ne s'envoie pas (réglage de la société).
        # Seules les factures entrées dans le circuit DGI : celles validées avant l'installation du module
        # (sans état DGI) restent imprimables.
        blocked = self._fyscalys_invoices(report_ref, res_ids).filtered(
            lambda m: m.state == "posted" and m.fyscalys_state in ("to_send", "sending", "check", "pending", "error")
            and m.company_id.fyscalys_block_unnormalized)
        if blocked:
            raise UserError(_("Facture(s) non normalisée(s) auprès de la DGI : %s. Elles ne peuvent être ni imprimées ni "
                              "envoyées avant d'avoir reçu leur code DEF/DGI (exigence DGI).",
                              ", ".join(blocked.mapped("name"))))
        return super()._pre_render_qweb_pdf(report_ref, res_ids=res_ids, data=data)

    def _render_qweb_pdf(self, report_ref, res_ids=None, data=None):
        # SFE 1.8 et 2.1 f : la première facture produite est l'original, les suivantes des duplicatas.
        result = super()._render_qweb_pdf(report_ref, res_ids=res_ids, data=data)
        for move in self._fyscalys_invoices(report_ref, res_ids).filtered(lambda m: m.fyscalys_state == "done"):
            move.sudo().fyscalys_print_count += 1
        return result

    # ─── Éléments DGI ajoutés à tout modèle de facture ──────────────────────

    def _render_qweb_html(self, report_ref, docids, data=None):
        content, kind = super()._render_qweb_html(report_ref, docids, data=data)
        if kind == "html" and self._fyscalys_needs_stamp(report_ref):
            moves = self._fyscalys_invoices(report_ref, docids).filtered(lambda m: m.fyscalys_state == "done")
            if moves:
                content = self._fyscalys_inject_dgi_block(content, moves)
        return content, kind

    def _fyscalys_inject_dgi_block(self, content, moves):
        """Ajoute le bloc DGI à la fin du bloc « article » de chaque facture ; note celles qui n'en ont pas."""
        raw = content.decode() if isinstance(content, bytes) else str(content)
        try:
            root = lxml_html.document_fromstring(raw)
        except (etree.ParserError, ValueError):
            _logger.warning("Éléments DGI : HTML du rapport illisible, page DGI ajoutée au PDF.")
            self._fyscalys_missing().update(moves.ids)
            return content
        missing = self.env["account.move"]
        for move in moves:
            articles = root.xpath(
                "//*[contains(concat(' ', normalize-space(@class), ' '), ' article ')]"
                "[@data-oe-model='account.move'][@data-oe-id=$id]", id=str(move.id))
            if not articles:
                missing |= move
                continue
            block = self.env["ir.qweb"]._render("fyscalys_sfe.dgi_block", {"o": move})
            for fragment in lxml_html.fragments_fromstring(str(block)):
                if isinstance(fragment, str):
                    continue
                # Dans la dernière « page » du document si elle existe, sinon à la fin du bloc « article ».
                pages = articles[0].xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' page ')]")
                (pages[-1] if pages else articles[0]).append(fragment)
        self._fyscalys_missing().update(missing.ids)
        result = lxml_html.tostring(root, encoding="unicode", doctype="<!DOCTYPE html>")
        return result.encode() if isinstance(content, bytes) else Markup(result)

    def _fyscalys_missing(self):
        """Factures sans bloc « article » dans le rendu en cours (pour la page DGI ajoutée au PDF)."""
        return self.env.cr.cache.setdefault(MISSING_KEY, set())

    def _render_qweb_pdf_prepare_streams(self, report_ref, data, res_ids=None):
        if not res_ids or not self._fyscalys_needs_stamp(report_ref):
            return super()._render_qweb_pdf_prepare_streams(report_ref, data, res_ids=res_ids)
        self._fyscalys_missing().clear()
        streams = super()._render_qweb_pdf_prepare_streams(report_ref, data, res_ids=res_ids)
        missing = self.env["account.move"].browse(sorted(self._fyscalys_missing()))
        self._fyscalys_missing().clear()
        if not missing:
            return streams
        _logger.info("Éléments DGI : page DGI ajoutée pour %s (modèle sans bloc « article »).", missing.mapped("name"))
        for move in missing:
            target = streams.get(move.id) if move.id in streams and streams[move.id].get("stream") else streams.get(False)
            if not target or not target.get("stream"):
                continue
            target["stream"] = self._fyscalys_append_annex(target["stream"], move)
        return streams

    def _fyscalys_append_annex(self, stream, move):
        annex = self.env.ref("fyscalys_sfe.action_report_dgi_annex")
        annex_pdf = super(IrActionsReport, self)._render_qweb_pdf_prepare_streams(
            annex, {}, res_ids=move.ids)[move.id]["stream"]
        writer = PdfFileWriter()
        for source in (stream, annex_pdf):
            source.seek(0)
            reader = PdfFileReader(source, strict=False)
            for page in range(reader.getNumPages()):
                writer.addPage(reader.getPage(page))
        output = io.BytesIO()
        writer.write(output)
        return output
