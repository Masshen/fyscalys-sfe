# Fyscalys SFE — Facture normalisée DGI (RDC) pour Odoo

Module Odoo qui normalise les factures, avoirs et acomptes d'une société auprès de la
**DGI** (RDC, e-MCF) en passant par l'**API Fyscalys** — code DEF/DGI, QR code et
mentions obligatoires, directement sur vos factures Odoo, sans boîtier.

## Branches

| Branche | Odoo | Statut |
|---|---|---|
| `18.0` (par défaut) | Odoo 18 | En production chez un client |
| `19.0` | Odoo 19 | Développement actif |

Chaque branche est **directement installable** : la racine du dépôt est la racine du
module (`__manifest__.py` à la racine), il suffit de cloner dans votre dossier
d'extensions, sans rien déplacer.

## Installation

```bash
git clone --branch 18.0 https://github.com/Masshen/fyscalys-sfe.git fyscalys_sfe
```

(remplacez `18.0` par `19.0` selon votre version d'Odoo), puis déposez le dossier
`fyscalys_sfe` dans un chemin de votre `addons_path`, redémarrez Odoo, et installez
le module `fyscalys_sfe` depuis Apps (mode développeur, filtre « Apps » retiré :
ce module complète Facturation, il n'apparaît pas comme une application à part).

Deux modules de liaison, installés automatiquement si Ventes / `currency_rate_live`
sont présents, publiés séparément :
- [fyscalys-sfe-sale](https://github.com/Masshen/fyscalys-sfe-sale) — acomptes (Ventes)
- [fyscalys-sfe-currency](https://github.com/Masshen/fyscalys-sfe-currency) — taux de change automatiques (Enterprise)

## Mise à jour

```bash
git pull
```

puis recopiez le dossier et mettez à jour **tous** les modules installés
(`-u all`, pas seulement `fyscalys_sfe`) pour que les éventuelles nouvelles colonnes
soient bien créées en base.

## Documentation

4 guides PDF, téléchargeables sans compte GitHub : **[voir la page documentation](docs/README.md)**
(cours complet, guide de référence, installation, QR code).

## Prérequis

- Un abonnement Fyscalys SFE actif et une clé partenaire délivrée par Fyscalys.
- Le jeton e-MCF de chaque point de vente.
- Une société en CDF (franc congolais), ou un taux de change CDF enregistré dans Odoo
  pour une comptabilité tenue dans une autre devise (la DGI reçoit toujours des
  montants en CDF).
- Pour le QR imprimé : `pip install segno` dans le venv du serveur (module Python pur,
  aucune bibliothèque ni compilateur système requis).

## Licence

[OPL-1](https://www.odoo.com/documentation/user/18.0/legal/licenses.html) (Odoo
Proprietary License v1.0) — voir [`LICENSE`](LICENSE). Code visible publiquement pour
faciliter le téléchargement, mais son usage reste soumis à un abonnement Fyscalys SFE
actif et à une clé partenaire délivrée par Fyscalys.
