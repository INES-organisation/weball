"""Score de complétude d'une fiche (28/12/2026) : ce qu'elle a, ce qui lui manque. Calculé, jamais enregistré."""
from __future__ import annotations


def _territoire(t: dict, publiees: set[str]) -> list[tuple[str, bool]]:
    lieux, nombres, culture = t.get("lieux") or {}, t.get("nombres") or {}, t.get("culture") or {}
    present = lambda *cles: any(nombres.get(k) or lieux.get(k) for k in cles)  # noqa: E731
    c = [("Habitants", bool(t.get("population"))), ("Portrait chiffré", bool(t.get("chiffres"))),
         ("Quartiers", present("quartier")), ("Commerces", present("boutique", "alimentation")),
         ("Santé", present("pharmacie", "hopital")), ("Enseignement", present("ecole")),
         ("Tourisme", present("hotel", "restaurant", "activite")), ("Nature", present("plage", "cascade", "sommet", "parc")),
         ("Monuments", bool(culture.get("monuments"))), ("Personnalités", bool(culture.get("personnalites")))]
    if t.get("niveau") == "commune":
        return [*c, ("Maire", bool(t.get("maire")))]
    communes = [x for x in t.get("communes") or [] if isinstance(x, dict)]
    faites = sum(x.get("qid") in publiees for x in communes)
    return [*c, ("Communes et maires", bool(communes) and all(x.get("maire") for x in communes)),
            ("Entreprises", bool(t.get("entreprises"))),
            (f"Fiches des communes ({faites}/{len(communes)})", bool(communes) and faites == len(communes))]


def criteres(el, publiees: set[str] = frozenset()) -> list[tuple[str, bool]]:
    """[(critère, rempli)]. `publiees` : éléments Wikidata qui ont déjà leur fiche."""
    d = el.donnees or {}
    c = [("Photo ou logo", bool(el.image)), ("Description", len(el.description or "") >= 80),
         ("Présentation détaillée", bool(d.get("biographie")) or len(el.description or "") >= 600),
         ("Catégorie", bool(el.classements)), ("Identité Wikidata", bool(d.get("wikidata_id"))),
         ("Au moins 2 sources", len(d.get("sources") or []) + len(d.get("sources_enquete") or []) >= 2),
         ("Liens vers d'autres fiches", any(isinstance(r, dict) and r.get("qid") in publiees for r in d.get("relations") or []))]
    if el.type_slug == "personnalite":
        c += [("Naissance", bool(d.get("date_naissance"))), ("Nationalité", bool(d.get("nationalite")))]
    elif el.type_slug == "autorite":
        c += [("Date de création", bool(d.get("date_creation_org"))), ("Dirigeant", bool(d.get("dirigeant"))),
              ("Site officiel", bool(d.get("site_web")))]
    elif el.type_slug == "localite":
        c += [("Position sur la carte", d.get("latitude") is not None)]
        if isinstance(d.get("territoire"), dict):
            c += _territoire(d["territoire"], publiees)
    return c


def score(el, publiees: set[str] = frozenset()) -> tuple[int, list[str]]:
    """(pourcentage, ce qui manque)."""
    c = criteres(el, publiees)
    return round(100 * sum(ok for _, ok in c) / len(c)), [nom for nom, ok in c if not ok]


def tableau(elements) -> dict:
    """Pour /admin : moyenne, territoires suivis, et les fiches les moins complètes."""
    elements = list(elements)
    publiees = {q for el in elements if (q := (el.donnees or {}).get("wikidata_id"))}
    lignes = sorted(((*score(el, publiees), el) for el in elements), key=lambda x: (x[0], x[2].titre))
    return {"moyenne": round(sum(x[0] for x in lignes) / len(lignes)) if lignes else 0, "faibles": lignes[:12],
            "territoires": [x for x in reversed(lignes) if isinstance((x[2].donnees or {}).get("territoire"), dict)][:30]}
