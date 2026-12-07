from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import format_date


class ProductTemplate(models.Model):
    """Données DGI de l'article (onglet Normalisation DGI) : activation, type, groupe, taxes spécifiques.

    Les taxes de vente d'Odoo (taxes_id) restent la source du calcul. Le groupe DGI de
    l'article est estimé d'après elles ; s'il en diverge, la fiche l'affiche et propose
    de corriger. Les taxes spécifiques se lisent et s'écrivent dans les taxes de vente.
    """
    _inherit = "product.template"

    fyscalys_ok = fields.Boolean(
        "Normalisation DGI", default=True,
        help="Article facturé avec normalisation DGI (via Fyscalys). Une facture qui contient un article "
             "non activé n'est pas normalisée : elle passe en erreur.")
    fyscalys_dgi_type = fields.Selection(
        [("BIE", "Bien"), ("SER", "Service"), ("TAX", "Taxe")],
        string="Type DGI", default="BIE",
        help="Bien ou service : groupes de taxation ordinaires. Taxe : seulement les groupes d'articles "
             "de type taxe (L, N…), dont le prix est le montant de la taxe.")
    # Type de produit affiché quand la normalisation DGI est active : celui d'Odoo, plus « Taxe ».
    # Odoo ne connaît pas de type taxe : « Taxe » s'enregistre en Service (rien à stocker),
    # avec le type DGI Taxe. Les règles d'Odoo sur le type de produit restent intactes.
    fyscalys_product_type = fields.Selection(
        [("consu", "Biens"), ("service", "Service"), ("tax", "Taxe"), ("combo", "Combo")],
        string="Type de produit", compute="_compute_fyscalys_product_type", inverse="_inverse_fyscalys_product_type",
        help="Biens et services, comme dans Odoo. Taxe : taxe ou redevance facturée comme un article "
             "(groupes DGI L, N…), enregistrée en Service dans Odoo.")
    fyscalys_dgi_group_id = fields.Many2one(
        "fyscalys.tax.group", string="Groupe DGI",
        compute="_compute_fyscalys_dgi_group_id", store=True, readonly=False, precompute=True,
        domain="[('is_specific_tax', '=', fyscalys_dgi_type == 'TAX')]",
        help="Groupe de taxation DGI de l'article. Estimé d'après la taxe de vente (son groupe, sinon son taux), "
             "modifiable ; un écart avec la taxe de vente est signalé.")
    fyscalys_specific_tax_ids = fields.Many2many(
        "account.tax", string="Taxes spécifiques",
        compute="_compute_fyscalys_specific_tax_ids", inverse="_inverse_fyscalys_specific_tax_ids",
        domain="[('type_tax_use', '=', 'sale'), ('fyscalys_specific', '=', True)]",
        help="Taxes spécifiques transmises à la DGI (montant et taux), ajoutées aux taxes de vente ; "
             "la TVA s'applique sur le HT augmenté de ces taxes.")
    fyscalys_off_screen = fields.Boolean(
        "Hors champ (groupe A)",
        help="Opération hors champ de la TVA : le code d'article « HORS CHAMP » est transmis à la DGI (groupe A seulement).")
    # Nom et code réservés pour la DGI, facultatifs : s'ils sont renseignés, ils remplacent le libellé de la
    # ligne et le code article (référence interne) dans la demande de normalisation, sans rien changer à ce
    # qui est facturé ou affiché au client dans Odoo (ex. article « Lenovo » / code 01, envoyé comme « HP » / H01).
    fyscalys_dgi_name = fields.Char(
        "Nom de normalisation (DGI)",
        help="Nom transmis à la DGI à la place du libellé de la ligne de facture. Laissez vide pour "
             "envoyer le libellé de la ligne (ou le nom de l'article à défaut).")
    fyscalys_dgi_code = fields.Char(
        "Code de normalisation (DGI)",
        help="Code transmis à la DGI à la place de la référence interne de l'article. Laissez vide pour "
             "envoyer la référence interne (ou l'identifiant Odoo à défaut).")
    fyscalys_price_equivalence = fields.Html(
        "Équivalence", compute="_compute_fyscalys_price_equivalence", sanitize=False,
        help="Prix de vente dans les autres devises Fyscalys de la société, au cours du jour d'Odoo.")
    # Le CDF, toujours : la DGI reçoit des montants en CDF, quelle que soit la devise de la société, de
    # cet article (list_price) ou de la facture (toujours convertis, voir _fyscalys_cdf_factor sur
    # account.move — une société dont la comptabilité n'est pas en CDF a besoin d'un taux CDF enregistré).
    fyscalys_normalization_currency_id = fields.Many2one(
        "res.currency", string="Devise de normalisation", compute="_compute_fyscalys_normalization_currency_id",
        help="Le CDF (franc congolais) : la DGI reçoit toujours des montants dans cette devise, quelle que "
             "soit celle de cet article, de la facture, ou de la comptabilité de la société (convertis).")
    fyscalys_warning = fields.Html("Avertissements DGI", compute="_compute_fyscalys_warning", sanitize=False)
    fyscalys_fix = fields.Selection(
        [("apply_tax", "Appliquer la taxe du groupe"), ("classify_tax", "Classer la taxe")],
        compute="_compute_fyscalys_warning")

    # ─── Taxes de la société ────────────────────────────────────────────────

    def _fyscalys_company_taxes(self):
        """Taxes de vente de l'article pour la société courante (et ses sociétés mères)."""
        companies = self.env.company.parent_ids
        return self.taxes_id.filtered(lambda t: t.company_id in companies)

    def _fyscalys_vat_taxes(self):
        """TVA de l'article : taxes de vente en pourcentage qui ne sont pas des taxes spécifiques."""
        return self._fyscalys_company_taxes().filtered(lambda t: not t.fyscalys_specific and t.amount_type == "percent")

    @api.model
    def _fyscalys_group_for_rate(self, rate, specific=False):
        """Groupe estimé d'après un taux : le premier groupe de ce taux (B pour 16 %, C pour 5 %…)."""
        groups = self.env["fyscalys.tax.group"].sudo().search([("is_specific_tax", "=", specific)])
        return groups.filtered(lambda g: abs(g.percent - rate) < 0.0001)[:1]

    # ─── Groupe DGI, estimé d'après la taxe de vente ────────────────────────

    @api.depends("taxes_id", "taxes_id.fyscalys_dgi_group", "taxes_id.amount")
    def _compute_fyscalys_dgi_group_id(self):
        Group = self.env["fyscalys.tax.group"].sudo().with_context(active_test=False)
        for tmpl in self:
            vat = tmpl._fyscalys_vat_taxes()[:1]
            if vat.fyscalys_dgi_group:
                tmpl.fyscalys_dgi_group_id = Group.search([("code", "=", vat.fyscalys_dgi_group)], limit=1)
            elif vat:
                tmpl.fyscalys_dgi_group_id = tmpl._fyscalys_group_for_rate(vat.amount, tmpl.fyscalys_dgi_type == "TAX") \
                    or tmpl.fyscalys_dgi_group_id
            else:
                tmpl.fyscalys_dgi_group_id = tmpl.fyscalys_dgi_group_id

    @api.depends("taxes_id", "taxes_id.fyscalys_specific")
    @api.depends_context("company")
    def _compute_fyscalys_specific_tax_ids(self):
        for tmpl in self:
            tmpl.fyscalys_specific_tax_ids = tmpl._fyscalys_company_taxes().filtered("fyscalys_specific")

    def _inverse_fyscalys_specific_tax_ids(self):
        for tmpl in self:
            current = tmpl._fyscalys_company_taxes().filtered("fyscalys_specific")
            tmpl.taxes_id = (tmpl.taxes_id - current) | tmpl.fyscalys_specific_tax_ids

    @api.onchange("fyscalys_specific_tax_ids")
    def _onchange_fyscalys_specific_tax_ids(self):
        current = self._fyscalys_company_taxes().filtered("fyscalys_specific")
        self.taxes_id = (self.taxes_id - current) | self.fyscalys_specific_tax_ids

    # ─── Type de produit et type DGI, toujours accordés ─────────────────────

    @api.depends("type", "fyscalys_dgi_type")
    def _compute_fyscalys_product_type(self):
        for tmpl in self:
            tmpl.fyscalys_product_type = "tax" if tmpl.type != "combo" and tmpl.fyscalys_dgi_type == "TAX" else tmpl.type

    def _fyscalys_types_for(self, product_type):
        """(type Odoo, type DGI) correspondant au type affiché."""
        return {"consu": ("consu", "BIE"), "service": ("service", "SER"), "tax": ("service", "TAX")}.get(
            product_type, (product_type, self.fyscalys_dgi_type))

    @api.model_create_multi
    def create(self, vals_list):
        # Le type affiché se convertit avant le contrôle du groupe, qui précède l'inverse.
        for vals in vals_list:
            product_type = vals.pop("fyscalys_product_type", False)
            if product_type:
                vals["type"], dgi_type = self._fyscalys_types_for(product_type)
                if dgi_type:
                    vals["fyscalys_dgi_type"] = dgi_type
        return super().create(vals_list)

    def _inverse_fyscalys_product_type(self):
        for tmpl in self:
            odoo_type, dgi_type = tmpl._fyscalys_types_for(tmpl.fyscalys_product_type)
            vals = {}
            if odoo_type and odoo_type != tmpl.type:
                vals["type"] = odoo_type
            if dgi_type != tmpl.fyscalys_dgi_type:
                vals["fyscalys_dgi_type"] = dgi_type
            if vals:
                tmpl.write(vals)

    @api.onchange("fyscalys_product_type")
    def _onchange_fyscalys_product_type(self):
        if self.fyscalys_product_type:
            self.type, self.fyscalys_dgi_type = self._fyscalys_types_for(self.fyscalys_product_type)

    @api.onchange("fyscalys_dgi_type")
    def _onchange_fyscalys_dgi_type(self):
        if self.fyscalys_dgi_group_id and self.fyscalys_dgi_group_id.is_specific_tax != (self.fyscalys_dgi_type == "TAX"):
            self.fyscalys_dgi_group_id = False
        # Le type Odoo suit : une taxe ou un service est un Service, un bien est un Bien.
        if self.type != "combo":
            self.type = "consu" if self.fyscalys_dgi_type == "BIE" else "service"

    @api.onchange("type")
    def _onchange_type_fyscalys(self):
        if self.fyscalys_dgi_type != "TAX" and self.type in ("service", "consu"):
            self.fyscalys_dgi_type = "SER" if self.type == "service" else "BIE"
        elif self.fyscalys_dgi_type == "TAX" and self.type == "consu":
            self.fyscalys_dgi_type = "BIE"

    @api.constrains("fyscalys_dgi_type", "fyscalys_dgi_group_id")
    def _check_fyscalys_dgi_group(self):
        for tmpl in self.filtered("fyscalys_dgi_group_id"):
            group = tmpl.fyscalys_dgi_group_id
            if group.is_specific_tax and tmpl.fyscalys_dgi_type != "TAX":
                raise ValidationError(_("« %(product)s » : le groupe DGI %(group)s est réservé aux articles de type Taxe.",
                                        product=tmpl.display_name, group=group.code))
            if not group.is_specific_tax and tmpl.fyscalys_dgi_type == "TAX":
                codes = self.env["fyscalys.tax.group"].sudo().search([("is_specific_tax", "=", True)]).mapped("code")
                raise ValidationError(_("« %(product)s » : un article de type Taxe n'accepte que les groupes DGI d'articles de type taxe (%(groups)s).",
                                        product=tmpl.display_name, groups=", ".join(codes)))

    # ─── Équivalence du prix dans les devises Fyscalys ──────────────────────

    @api.depends("list_price", "currency_id")
    @api.depends_context("company")
    def _compute_fyscalys_price_equivalence(self):
        company = self.env.company
        today = fields.Date.context_today(self)
        Rate = self.env["res.currency.rate"].sudo()
        for tmpl in self:
            source = tmpl.currency_id or company.currency_id
            lines = []
            for currency in company.fyscalys_currency_ids - source:
                odoo_rate = Rate.search([("currency_id", "in", (currency | source).ids), ("name", "<=", today),
                                         "|", ("company_id", "=", False), ("company_id", "in", company.parent_ids.ids)],
                                        order="name desc", limit=1)
                if not odoo_rate:
                    lines.append(escape(_("%s : aucun taux dans Odoo (chargez les taux de la DGI ou saisissez-le).", currency.name)))
                    continue
                amount = source._convert(tmpl.list_price, currency, company, today)
                # Toujours « 1 <devise forte> = <montant> <devise faible> » (ex. 1 USD = 2 269 CDF), jamais
                # l'inverse : avec une société dont la devise n'est pas le CDF (ex. démo en USD), choisir
                # l'unité d'après « currency != company.currency_id » donnait parfois le sens inverse,
                # arrondi à 0 (« 1 CDF = $ 0,00 »).
                source_in_currency = source._convert(1.0, currency, company, today)
                if abs(source_in_currency) >= 1:
                    unit, one, one_currency = source, source_in_currency, currency
                else:
                    unit, one, one_currency = currency, currency._convert(1.0, source, company, today), source
                lines.append(escape(_("≈ %(amount)s (1 %(unit)s = %(rate)s, taux du %(date)s)",
                                      amount=currency.format(amount), unit=unit.name,
                                      rate=one_currency.format(one), date=format_date(self.env, odoo_rate.name))))
            tmpl.fyscalys_price_equivalence = Markup("<br/>").join(lines) if lines else False

    @api.depends_context("company")
    def _compute_fyscalys_normalization_currency_id(self):
        currency = self.env.company._fyscalys_cdf()
        for tmpl in self:
            tmpl.fyscalys_normalization_currency_id = currency

    # ─── Avertissements de la fiche ─────────────────────────────────────────

    @api.depends("fyscalys_ok", "fyscalys_dgi_type", "fyscalys_dgi_group_id", "taxes_id", "taxes_id.fyscalys_dgi_group",
                 "type", "default_code", "currency_id")
    @api.depends_context("company")
    def _compute_fyscalys_warning(self):
        for tmpl in self:
            messages, fix = tmpl._fyscalys_check_messages()
            tmpl.fyscalys_warning = Markup("<br/>").join(escape(m) for m in messages) if messages else False
            tmpl.fyscalys_fix = fix

    def _fyscalys_check_messages(self):
        """Écarts entre les données DGI de l'article et Odoo, et la correction proposée."""
        self.ensure_one()
        if not self.fyscalys_ok or self.type == "combo":
            return [], False
        messages, fix = [], False
        group = self.fyscalys_dgi_group_id
        vat = self._fyscalys_vat_taxes()
        grouped = vat.filtered("fyscalys_dgi_group")
        if not group:
            messages.append(_("Aucun groupe DGI : la facture ne pourra pas être normalisée."))
        elif len(grouped) > 1:
            messages.append(_("Plusieurs taxes de vente ont un groupe DGI (%s) : n'en gardez qu'une.", ", ".join(grouped.mapped("name"))))
        elif grouped and grouped.fyscalys_dgi_group != group.code:
            messages.append(_("La taxe de vente « %(tax)s » est au groupe %(tax_group)s, l'article au groupe %(group)s : "
                              "la facture partira au groupe %(tax_group)s.",
                              tax=grouped.name, tax_group=grouped.fyscalys_dgi_group, group=group.code))
            fix = "apply_tax"
        elif vat and not grouped:
            tax = vat[:1]
            if abs(tax.amount - group.percent) < 0.0001:
                messages.append(_("La taxe de vente « %(tax)s » n'a pas de groupe DGI : groupe %(group)s estimé d'après son taux.",
                                  tax=tax.name, group=group.code))
                fix = "classify_tax"
            else:
                messages.append(_("La taxe de vente « %(tax)s » (%(rate)s %%) ne correspond pas au groupe %(group)s (%(group_rate)s %%).",
                                  tax=tax.name, rate=tax.amount, group=group.code, group_rate=group.percent))
                fix = "apply_tax"
        elif not vat:
            messages.append(_("Aucune taxe de vente ne correspond au groupe %s.", group.code))
            fix = "apply_tax"
        if self.fyscalys_dgi_type == "BIE" and self.type == "service":
            messages.append(_("Type Odoo « Service », type DGI « Bien » : vérifiez le type de produit."))
        elif self.fyscalys_dgi_type in ("SER", "TAX") and self.type == "consu":
            messages.append(_("Type Odoo « Biens », type DGI « %s » : vérifiez le type de produit.",
                              dict(self._fields["fyscalys_dgi_type"].selection)[self.fyscalys_dgi_type]))
        if not self.default_code:
            messages.append(_("Pas de référence interne : la DGI recevra l'identifiant Odoo de l'article comme code."))
        # À ne pas confondre avec la devise de normalisation (toujours CDF, voir fyscalys_normalization_currency_id) :
        # ici, on signale un article dont le prix n'est même pas dans la devise de la société courante
        # (cas d'un article partagé dont la société principale est différente, ex. EUR), pas un simple
        # écart avec le CDF qui, lui, est normal et pris en charge (conversion à la normalisation).
        company_currency = self.env.company.currency_id
        if self.currency_id and self.currency_id != company_currency:
            messages.append(_(
                "Devise de l'article : %(cur)s, différente de celle de la société courante (%(company_cur)s). "
                "Le prix affiché n'est pas forcément celui qui sera réellement facturé : vérifiez la société "
                "de l'article (onglet Informations générales).",
                cur=self.currency_id.name, company_cur=company_currency.name))
        return messages, fix

    def action_fyscalys_apply_group_tax(self):
        """Remplace la TVA de l'article par la taxe de vente de son groupe DGI."""
        for tmpl in self:
            if not tmpl.fyscalys_dgi_group_id:
                raise UserError(_("Choisissez d'abord le groupe DGI."))
            vat = tmpl._fyscalys_vat_taxes()
            group = tmpl.fyscalys_dgi_group_id
            tmpl.write({"taxes_id": [fields.Command.set(((tmpl.taxes_id - vat) | tmpl._fyscalys_vat_tax(group, vat[:1])).ids)],
                        "fyscalys_dgi_group_id": group.id})

    def action_fyscalys_classify_tax(self):
        """Classe la taxe de vente (sans groupe) dans le groupe DGI de l'article : vaut pour tous ses articles."""
        for tmpl in self:
            tax = tmpl._fyscalys_vat_taxes().filtered(lambda t: not t.fyscalys_dgi_group)[:1]
            if tax and tmpl.fyscalys_dgi_group_id:
                tax.fyscalys_dgi_group = tmpl.fyscalys_dgi_group_id.code

    def _fyscalys_vat_tax(self, group, current):
        """Taxe de vente du groupe DGI dans la société ; créée si la société n'en a pas."""
        Tax = self.env["account.tax"]
        if current.fyscalys_dgi_group == group.code:
            return current
        company = self.env.company
        candidates = Tax.search([
            *Tax._check_company_domain(company), ("type_tax_use", "=", "sale"), ("fyscalys_dgi_group", "=", group.code),
        ])
        # Même mode de prix (HT ou TTC) que la taxe remplacée, sinon prix HT.
        tax = candidates.filtered(lambda t: t.price_include == bool(current.price_include))[:1] or candidates[:1]
        if not tax:
            tax = Tax.sudo().create({
                "name": f"{group.percent:g}% {group.code}",
                "description": group.description and group.description.splitlines()[0][:60],
                "amount_type": "percent",
                "amount": group.percent,
                "type_tax_use": "sale",
                "company_id": company.root_id.id,
                "fyscalys_dgi_group": group.code,
            })
        return tax
