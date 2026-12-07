from odoo import api, fields, models

# Types de client DGI (mêmes libellés que les applications Fyscalys), répartis selon le type de contact d'Odoo.
PERSON_TYPES = [
    ("PP", "Personne physique"),
    ("PC", "Personne physique commerçante"),
    ("PL", "Profession libérale"),
]
COMPANY_TYPES = [
    ("PM", "Personne morale"),
    ("AO", "Ambassade ou organisation internationale"),
]
CLIENT_TYPES = PERSON_TYPES + COMPANY_TYPES
# Types de client pour lesquels la DGI exige le NIF (champ « N° TVA » d'Odoo).
NIF_REQUIRED = ("PM", "PC", "PL")


class ResPartner(models.Model):
    _inherit = "res.partner"

    # Type DGI accordé au type de contact d'Odoo : une personne est PP, PC ou PL ; une société, PM ou AO.
    fyscalys_client_type = fields.Selection(
        CLIENT_TYPES, string="Type de client DGI",
        compute="_compute_fyscalys_client_type", store=True, readonly=False, precompute=True,
        help="Exigé sur une facture normalisée. Personne : physique, commerçante ou profession libérale ; "
             "société : personne morale, ambassade ou organisation internationale. Le NIF (« N° TVA ») est "
             "obligatoire pour une personne morale, une personne physique commerçante et une profession libérale.")
    # Listes filtrées affichées sur la fiche selon « Personne » ou « Société » ; elles écrivent le type DGI.
    fyscalys_person_type = fields.Selection(
        PERSON_TYPES, string="Type de client DGI ",
        compute="_compute_fyscalys_split_types", inverse="_inverse_fyscalys_person_type")
    fyscalys_company_type = fields.Selection(
        COMPANY_TYPES, string="Type de client DGI  ",
        compute="_compute_fyscalys_split_types", inverse="_inverse_fyscalys_company_type")
    fyscalys_nif_required = fields.Boolean(compute="_compute_fyscalys_split_types")
    fyscalys_enabled = fields.Boolean(compute="_compute_fyscalys_enabled")

    @api.depends_context("company")
    def _compute_fyscalys_enabled(self):
        enabled = bool(self.env.company.fyscalys_company_id)
        for partner in self:
            partner.fyscalys_enabled = enabled

    @api.depends("is_company")
    def _compute_fyscalys_client_type(self):
        # Changer « Personne » / « Société » ramène un type qui ne correspond plus au type par défaut du groupe.
        allowed = {True: dict(COMPANY_TYPES), False: dict(PERSON_TYPES)}
        for partner in self:
            if partner.fyscalys_client_type not in allowed[bool(partner.is_company)]:
                partner.fyscalys_client_type = "PM" if partner.is_company else "PP"

    @api.model
    def _fyscalys_fix_client_types(self):
        """Mise à jour du module : un type DGI incompatible avec « Personne » / « Société » revient au type par défaut."""
        self.env.cr.execute("""
            UPDATE res_partner SET fyscalys_client_type = 'PM'
             WHERE is_company AND fyscalys_client_type IN ('PP', 'PC', 'PL');
            UPDATE res_partner SET fyscalys_client_type = 'PP'
             WHERE NOT is_company AND fyscalys_client_type IN ('PM', 'AO');
        """)
        self.invalidate_model(["fyscalys_client_type"])

    @api.depends("fyscalys_client_type", "is_company")
    def _compute_fyscalys_split_types(self):
        for partner in self:
            ctype = partner.fyscalys_client_type
            partner.fyscalys_person_type = ctype if ctype in dict(PERSON_TYPES) else False
            partner.fyscalys_company_type = ctype if ctype in dict(COMPANY_TYPES) else False
            partner.fyscalys_nif_required = ctype in NIF_REQUIRED

    def _inverse_fyscalys_person_type(self):
        for partner in self.filtered(lambda p: not p.is_company and p.fyscalys_person_type):
            partner.fyscalys_client_type = partner.fyscalys_person_type

    def _inverse_fyscalys_company_type(self):
        for partner in self.filtered(lambda p: p.is_company and p.fyscalys_company_type):
            partner.fyscalys_client_type = partner.fyscalys_company_type

    @api.onchange("fyscalys_person_type", "fyscalys_company_type")
    def _onchange_fyscalys_split_types(self):
        chosen = self.fyscalys_company_type if self.is_company else self.fyscalys_person_type
        if chosen:
            self.fyscalys_client_type = chosen
