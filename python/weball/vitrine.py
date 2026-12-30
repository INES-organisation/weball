"""Vitrine de Weball : le récit de l'accueil (« le fil ») et les textes des pages de groupe.

Le symbole de Weball, le dodécagramme (Universalité), est une seule ligne qui relie douze points : l'accueil y accroche douze fiches,
de La Réunion à La Réunion. Un nom ne devient un lien que si sa fiche existe dans la base.
"""
from math import cos, pi, sin

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Element

REUNION = "Q17070"
_REGISTRE = ("publication", "archive", "ecole")
# (clé, nom affiché, titres possibles de la fiche, types acceptés, phrase du lien vers le point suivant)
FIL = (
    ("reunion", "La Réunion", ("La Réunion",), ("localite",), "Saint-Denis est le chef-lieu de La Réunion."),
    ("saint-denis", "Saint-Denis", ("Saint-Denis", "Saint-Denis (La Réunion)"), ("localite",), "Roland Garros naît à Saint-Denis en 1888."),
    ("garros", "Roland Garros", ("Roland Garros",), ("personnalite",), "Il traverse la Méditerranée en 1913 sur un avion Morane-Saulnier."),
    ("morane", "Morane-Saulnier", ("Morane-Saulnier",), ("autorite",), "Morane-Saulnier construit des avions dès 1911."),
    ("aviation", "Aviation", ("Aviation",), None, "L’Aéropostale transporte le courrier par avion."),
    ("aeropostale", "Aéropostale", ("Aéropostale", "Compagnie générale aéropostale"), ("autorite",), "Saint-Exupéry est pilote de l’Aéropostale."),
    ("saint-exupery", "Saint-Exupéry", ("Antoine de Saint-Exupéry", "Saint-Exupéry"), ("personnalite",), "Saint-Exupéry écrit Le Petit Prince."),
    ("petit-prince", "Le Petit Prince", ("Le Petit Prince",), _REGISTRE, "Le Petit Prince paraît d’abord à New York, en 1943."),
    ("new-york", "New York", ("New York",), ("localite",), "L’ONU a son siège à New York."),
    ("onu", "ONU", ("Organisation des Nations unies", "Organisation des Nations Unies", "ONU"), ("autorite",), "L’Unesco est une institution de l’ONU."),
    ("unesco", "Unesco", ("Unesco", "UNESCO", "Organisation des Nations unies pour l'éducation, la science et la culture"), ("autorite",),
     "L’Unesco inscrit les pitons et les cirques de La Réunion au patrimoine mondial en 2010."),
    ("piton", "Piton des Neiges", ("Piton des Neiges",), None, "Le Piton des Neiges est le point culminant de La Réunion."),
)

# Pages de groupe : ce que l'on cherche, dans les mots du visiteur
PROMESSES = {
    "classeur": "Trouver une personne, une entreprise, un lieu",
    "collection": "Trouver un outil, un édifice, une plateforme",
    "guide": "Trouver un métier, une discipline, un projet",
    "registre": "Trouver un livre, un cours, un film",
    "selection": "Trouver une enseigne, un produit, un service",
}


def questions(groupe) -> list[tuple[str, str]]:
    return [
        (f"Que contient le groupe {groupe.nom} ?", groupe.description),
        ("D’où viennent les informations ?", "De bases publiques, comme Wikidata, et de sites officiels. Les faits trouvés par l’enquête web renvoient à leur source."),
        ("Les fiches sont-elles tenues à jour ?", "Oui. Une veille repasse régulièrement sur les fiches, et les changements récents y sont indiqués."),
        ("Comment ajouter une fiche ?", "Avec un compte WebAllOne, vous proposez la fiche. Elle est relue avant d’être publiée."),
    ]


def _point(rang: int, rayon: float) -> tuple[float, float]:
    """Sommet du dodécagramme {12/5} : on avance de cinq pointes à chaque lien."""
    a = 2 * pi * (5 * rang % 12) / 12
    return round(50 + rayon * sin(a), 2), round(50 - rayon * cos(a), 2)


POINTS = [_point(i, 30.5) for i in range(12)]    # grand fil de l'ouverture, avec les noms autour
ETAPES = [_point(i, 42) for i in range(12)]      # petites figures du récit


def _bon(el: Element, cle: str) -> bool:
    """Saint-Denis a un homonyme en Seine-Saint-Denis : la fiche doit citer La Réunion."""
    if cle != "saint-denis":
        return True
    d = el.donnees or {}
    return "Réunion" in el.titre or any(isinstance(r, dict) and r.get("qid") == REUNION for r in d.get("relations") or [])


def fil(db: Session, url_fiche) -> list[dict]:
    titres = {t for _, _, noms, _, _ in FIL for t in noms}
    trouves = db.scalars(select(Element).where(Element.titre.in_(titres)).order_by(Element.id)).all()
    out = []
    for i, (cle, nom, noms, types, phrase) in enumerate(FIL):
        el = next((e for e in trouves if e.titre in noms and (types is None or e.type_slug in types) and _bon(e, cle)), None)
        out.append({"cle": cle, "nom": nom, "phrase": phrase, "pos": 5 * i % 12, "x": POINTS[i][0], "y": POINTS[i][1],
                    "url": url_fiche(el) if el else None})
    return out
