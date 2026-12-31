"""Droits des sources : ce que Weball a le droit de garder, et les crédits des photos.

- Résultats de recherche web (Brave et autres moteurs) : leurs conditions interdisent de les conserver. Weball ne
  garde que la presse de GDELT, les liens de bases de référence et la chaîne YouTube officielle.
- YouTube : données gardées 30 jours au plus. INES les rafraîchit chaque semaine ; sinon elles sont effacées ici.
- Wikimedia Commons : auteur et licence de chaque photo, lus dans l'API de Commons et affichés sous la photo.
"""
from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from urllib.parse import quote, unquote, urlparse, urlsplit

import httpx
from sqlalchemy import select, update

from .db import CreditPhoto, Element

log = logging.getLogger("weball.droits")

YOUTUBE_JOURS = 28  # la limite est de 30 : deux jours de marge
CREDITS_JOURS = 180  # une licence change rarement ; un crédit introuvable est redemandé au même rythme
COMMONS = "https://commons.wikimedia.org/w/api.php"
UA = {"User-Agent": "Weball/1.0 (+https://weball.weballone.com)"}


def _maintenant() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# --- Résultats de moteurs de recherche -------------------------------------------------------------
# Forme exacte des entrées écrites par l'ancien import à partir d'un moteur de recherche (la presse GDELT porte
# en plus « langue », un lien de base de référence « base », une vidéo de moteur « duree »).
_MOTEUR = {"actualites": {"titre", "url", "date", "plateforme"},
           "videos": {"titre", "url", "date", "image", "plateforme", "duree"},
           "liens_web": {"titre", "url"}}


# Bases de référence (REFERENCES d'INES, app/services/entites.py) : avant le 31/12/2026, l'import les enregistrait sous
# la même forme qu'un résultat de moteur. Reconnues au nom et au début de l'adresse. « Blog » est trop vague : il
# reviendra à la prochaine republication par INES.
_BASES = (
    ("Crunchbase", "https://www.crunchbase.com/"), ("IMDb", "https://www.imdb.com/name/"), ("GitHub", "https://github.com/"),
    ("MusicBrainz", "https://musicbrainz.org/artist/"), ("Spotify", "https://open.spotify.com/artist/"),
    ("Discogs", "https://www.discogs.com/artist/"), ("SEC EDGAR", "https://www.sec.gov/cgi-bin/browse-edgar"),
    ("LEI", "https://search.gleif.org/"), ("OpenCorporates", "https://opencorporates.com/companies/"),
    ("SIREN (annuaire des entreprises)", "https://annuaire-entreprises.data.gouv.fr/entreprise/"), ("VIAF", "https://viaf.org/viaf/"),
    ("BnF", "https://catalogue.bnf.fr/ark:/"), ("ISNI", "https://isni.org/isni/"), ("GND", "https://d-nb.info/gnd/"),
    ("Bibliothèque du Congrès", "https://id.loc.gov/authorities/"), ("Google Knowledge Graph", "https://www.google.com/search?kgmid="),
    ("Quora", "https://www.quora.com/topic/"), ("YouTube", "https://www.youtube.com/channel/"), ("Reddit", "https://www.reddit.com/r/"),
    ("Mastodon", "https://"), ("Décrit à", "http"), ("Données externes", "http"), ("OpenAlex", "https://openalex.org/"),
    ("ORCID", "https://orcid.org/"), ("Google Scholar", "https://scholar.google.com/citations"), ("X (Twitter)", "https://x.com/"))


def _est_base(x) -> bool:
    return any(x.get("titre") == nom and str(x.get("url")).startswith(debut) for nom, debut in _BASES)


def wikinews(x) -> bool:
    """Article de Wikinews : contenu sous licence libre, gardé même s'il a été trouvé par un moteur."""
    hote = (urlsplit(str(x.get("url") or "")).hostname or "") if isinstance(x, dict) else ""
    return hote == "wikinews.org" or hote.endswith(".wikinews.org")


def sans_moteurs(donnees: dict) -> dict:
    """Copie des données sans les résultats de moteurs de recherche enregistrés par l'ancien import."""
    d = dict(donnees or {})
    if isinstance(d.get("liens_web"), list):  # les bases reconnues prennent la forme actuelle, et restent
        d["liens_web"] = [{**x, "base": True} if isinstance(x, dict) and set(x) == _MOTEUR["liens_web"] and _est_base(x) else x
                          for x in d["liens_web"]]
    for cle, forme in _MOTEUR.items():
        if isinstance(d.get(cle), list):
            d[cle] = [x for x in d[cle] if not (isinstance(x, dict) and set(x) == forme) or cle == "actualites" and wikinews(x)]
            if not d[cle]:
                d.pop(cle)
    return d


# --- YouTube ---------------------------------------------------------------------------------------
def sans_youtube_perime(donnees: dict, lu_par_defaut: datetime | None = None) -> dict:
    """Copie des données sans celles de l'API YouTube quand elles ont plus de YOUTUBE_JOURS."""
    d = dict(donnees or {})
    lu = d.get("youtube_le") or (lu_par_defaut.isoformat() if lu_par_defaut else "")
    if lu[:19] >= (_maintenant() - timedelta(days=YOUTUBE_JOURS)).isoformat()[:19]:
        return d
    officielle = {"titre", "url", "date", "image", "plateforme"}  # forme écrite par l'import pour la chaîne officielle
    if isinstance(d.get("videos"), list):
        d["videos"] = [v for v in d["videos"] if not (isinstance(v, dict) and set(v) == officielle
                                                      and "youtube.com" in str(v.get("url")))]
        if not d["videos"]:
            d.pop("videos")
    for cle in ("chaine_youtube", "youtube_le"):
        d.pop(cle, None)
    return d


def sans_historique_youtube(d: dict) -> dict:
    """Le nombre d'abonnés ne reste pas dans l'historique de la fiche."""
    h = d.get("historique_veille")
    if isinstance(h, list) and any(isinstance(c, dict) and c.get("cle") == "chaine_youtube" for c in h):
        d = {**d, "historique_veille": [c for c in h if c.get("cle") != "chaine_youtube"] or None}
    return d


def nettoyer(db, moteurs: bool = False, essai: bool = False) -> int:
    """Efface les données YouTube périmées (et, avec `moteurs`, les anciens résultats de recherche). Renvoie le
    nombre de fiches touchées. La date de mise à jour des fiches ne bouge pas : leur contenu n'a pas été revu."""
    n = 0
    for ident, avant, modifie in db.execute(select(Element.id, Element.donnees, Element.modifie_le)).all():
        apres = sans_historique_youtube(sans_youtube_perime(sans_moteurs(avant) if moteurs else avant, modifie))
        if apres != (avant or {}):
            n += 1
            if not essai:
                db.execute(update(Element).where(Element.id == ident, Element.modifie_le == modifie).values(donnees=apres, modifie_le=Element.modifie_le))
    if not essai:
        db.commit()
    return n


# --- Crédits des photos de Wikimedia Commons -------------------------------------------------------
_FICHIER = re.compile(r"^/(?:wiki/Special:(?:FilePath|Redirect/file)/|wikipedia/commons/(?:thumb/)?[0-9a-f]/[0-9a-f]{2}/)([^/]+)")


def fichier_commons(url) -> str | None:
    """« …/Special:FilePath/Victor_Hugo.jpg?width=600 » → « Victor Hugo.jpg »."""
    if not isinstance(url, str) or not url.startswith("http"):
        return None
    p = urlparse(url)
    if p.hostname not in ("commons.wikimedia.org", "upload.wikimedia.org"):
        return None
    m = _FICHIER.match(p.path)
    nom = unquote(m.group(1)).replace("_", " ").strip() if m else ""
    return nom[:1].upper() + nom[1:] if nom else None


def _texte(html) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", str(html or ""))).split())


def lire_credits(fichiers: list[str], client: httpx.Client) -> dict[str, dict]:
    """Auteur et licence de 50 fichiers au plus, en une requête à l'API de Commons."""
    r = client.post(COMMONS, headers=UA, timeout=20, data={
        "action": "query", "titles": "|".join(f"File:{f}" for f in fichiers), "prop": "imageinfo", "iiprop": "extmetadata",
        "iiextmetadatafilter": "Artist|Attribution|LicenseShortName|LicenseUrl", "iiextmetadatalanguage": "fr",
        "redirects": 1, "format": "json", "formatversion": 2})
    r.raise_for_status()
    q = r.json()["query"]  # KeyError : réponse d'erreur, on réessaiera au prochain passage
    noms = {x["from"]: x["to"] for cle in ("normalized", "redirects") for x in q.get(cle) or []}
    pages = {p["title"]: (p.get("imageinfo") or [{}])[0].get("extmetadata") or {} for p in q.get("pages") or []}
    sortie = {}
    for f in fichiers:
        titre = f"File:{f}"
        for _ in range(3):  # nom normalisé, puis redirection
            titre = noms.get(titre, titre)
        m = {k: v.get("value") for k, v in pages.get(titre, {}).items() if isinstance(v, dict)}
        url = str(m.get("LicenseUrl") or "")
        url = f"https:{url}" if url.startswith("//") else url
        sortie[f] = {"auteur": _texte(m.get("Attribution") or m.get("Artist"))[:300] or None,
                     "licence": _texte(m.get("LicenseShortName"))[:120] or None,
                     "licence_url": url[:300] if url.startswith("http") else None}
    return sortie


def images_de(el) -> list[str]:
    galerie = (el.donnees or {}).get("galerie_photos")
    return [u for u in [el.image, *(galerie if isinstance(galerie, list) else [])] if isinstance(u, str) and u]


def completer_credits(db, maximum: int = 1000, client: httpx.Client | None = None) -> int:
    """Lit les crédits manquants (ou anciens) des photos de toutes les fiches. Renvoie le nombre de fichiers lus."""
    limite = _maintenant() - timedelta(days=CREDITS_JOURS)
    connus = set(db.scalars(select(CreditPhoto.fichier).where(CreditPhoto.lu_le > limite)))
    fichiers = {f for el in db.scalars(select(Element)) for u in images_de(el) if (f := fichier_commons(u)) and len(f) <= 255}
    a_lire = sorted(f for f in fichiers - connus if "|" not in f)[:maximum]
    with client or httpx.Client() as c:
        for i in range(0, len(a_lire), 50):
            for f, credit in lire_credits(a_lire[i:i + 50], c).items():
                db.merge(CreditPhoto(fichier=f, lu_le=_maintenant(), **credit))
            db.commit()
    return len(a_lire)


def credits_de(db, el) -> dict[str, dict]:
    """{adresse de l'image: crédit à afficher}. Une photo sans crédit connu renvoie à sa page de description ;
    une image prise ailleurs sur le web cite son site."""
    images = images_de(el)
    fichiers = {u: f for u in images if (f := fichier_commons(u))}
    lus = {c.fichier: c for c in db.scalars(select(CreditPhoto).where(CreditPhoto.fichier.in_(set(fichiers.values()))))} if fichiers else {}
    sortie = {}
    for u in images:
        if f := fichiers.get(u):
            c = lus.get(f)
            sortie[u] = {"auteur": c.auteur if c else None, "licence": c.licence if c else None,
                         "licence_url": c.licence_url if c else None, "source": "Wikimedia Commons",
                         "page": "https://commons.wikimedia.org/wiki/File:" + quote(f.replace(" ", "_"))}
        elif u.startswith("http"):
            hote = (urlparse(u).hostname or "").removeprefix("www.")
            sortie[u] = {"auteur": None, "licence": None, "licence_url": None, "source": hote, "page": u}
    return sortie


def entretien() -> None:
    """À chaque tour de veille : données YouTube périmées effacées, crédits manquants lus, demandes périmées effacées."""
    from . import main as m, revendications
    for tache in (nettoyer, completer_credits, revendications.effacer_anciennes):
        try:  # une panne de Commons n'empêche pas le reste
            with m.SessionLocal() as db:
                tache(db)
        except Exception:
            log.exception("entretien : %s en échec", tache.__name__)
