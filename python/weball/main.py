"""Application Weball : l'annuaire de l'écosystème WAO (FastAPI + Jinja2 rendu côté serveur)."""
from dataclasses import replace
from hashlib import sha1
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
import hmac
import json
import os
import re

import httpx
from starlette.background import BackgroundTask
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, quote

from slugify import slugify
from sqlalchemy import String, delete, func, insert, or_, select
from sqlalchemy.orm import Session, selectinload

from . import arbre, completude, courriels, direct, droits, ines, membres, revendications, veille, vitrine
from .arbre import Categorie
from .catalogue import OUTILS, TYPES_RENOMMES
from .fiches import date_fr, image_url, libelle, liens_reseaux, position, vue_fiche
from .db import Base, Element, Etablissement, Proposition, Revendication, element_categorie, element_type, make_session_factory

ICI = Path(__file__).parent
# Noms, descriptions et couleurs lus dans l'arborescence INES au démarrage (catalogue local sinon).
def _nom_lisible(nom: str) -> str:
    """INES écrit les groupes en capitales (« CLASSEUR ») : on les affiche en minuscules accentuées."""
    return nom.capitalize() if nom.isupper() else nom


GROUPES = tuple(replace(g, nom=_nom_lisible(g.nom)) for g in ines.charger_groupes())
GROUPES_PAR_SLUG = {g.slug: g for g in GROUPES}
TYPES_PAR_SLUG = {t.slug: (g, t) for g in GROUPES for t in g.types}
# Catégories (niveaux 3 à 5) de la matrice ACTIVE, lues dans INES au démarrage (repli local sinon).
ARBRE = arbre.charger_arbre()


def groupe_et_type(groupe_slug: str, type_slug: str):
    found = TYPES_PAR_SLUG.get(type_slug)
    return found if found and found[0].slug == groupe_slug else None


PAR_PAGE = 24
SITE_URL = os.environ.get("WEBALL_SITE_URL", "https://weball.weballone.com").rstrip("/")

app = FastAPI(title="Weball", docs_url=None, redoc_url=None)


@app.on_event("startup")
async def _demarrer_veille() -> None:
    """Veille des fiches (réenrichissement périodique par INES) : seulement là où INES est joignable."""
    if veille.ACTIVE and API_TOKEN:
        import asyncio
        app.state.veille = asyncio.create_task(veille.boucle())


async def _relire_arbre() -> None:
    """L'arbre des catégories suit INES tout seul : relu toutes les 15 minutes, sans redémarrage."""
    import asyncio
    while True:
        await asyncio.sleep(900)
        await asyncio.to_thread(arbre.rafraichir, ARBRE)


@app.on_event("startup")
async def _demarrer_arbre() -> None:
    if ines.INES_API_URL:
        import asyncio
        app.state.arbre = asyncio.create_task(_relire_arbre())


@app.get("/static/decagramme.svg", include_in_schema=False)
def _ancien_symbole():
    """Ancienne étoile à 10 pointes (devenue le symbole de Webox) : les liens existants montrent la bonne."""
    return RedirectResponse("/static/dodecagramme.svg", status_code=301)


app.mount("/static", StaticFiles(directory=ICI / "static"), name="static")
# Photos et logos hérités du site PHP (chemins /photos/x.jpg et /logos/x.png en base).
PUBLIC = ICI.parents[1] / "public"
for dossier in ("photos", "logos"):
    if (PUBLIC / dossier).is_dir():
        app.mount(f"/{dossier}", StaticFiles(directory=PUBLIC / dossier), name=dossier)
templates = Jinja2Templates(directory=ICI / "templates")
templates.env.globals.update(GROUPES=GROUPES, OUTILS=OUTILS)
# Les fichiers statiques sont mis en cache 30 jours : l'empreinte du contenu dans l'URL force
# le navigateur à reprendre la nouvelle feuille de style après chaque mise en ligne.
_EMPREINTES = {f.name: sha1(f.read_bytes()).hexdigest()[:10] for f in (ICI / "static").iterdir() if f.is_file()}
templates.env.globals["statique"] = lambda nom: f"/static/{nom}?v={_EMPREINTES.get(nom, '0')}"
templates.env.tests["logo"] = lambda u: bool(u) and (u.lower().split("?")[0].endswith(".svg") or "logo" in u.lower())

engine, SessionLocal = make_session_factory()
Base.metadata.create_all(engine)  # crée seulement les tables manquantes (liens catégories et types)


def get_db():
    with SessionLocal() as s:
        yield s


def _comptes(db: Session) -> dict[str, int]:
    """Fiches par type, types secondaires compris."""
    comptes = dict(db.execute(select(Element.type_slug, func.count()).group_by(Element.type_slug)).all())
    for t, n in db.execute(select(element_type.c.type_slug, func.count()).group_by(element_type.c.type_slug)):
        comptes[t] = comptes.get(t, 0) + n
    return comptes


def dans_type(type_slug: str):
    """Fiches du type, en type principal ou secondaire (une fiche peut avoir plusieurs types)."""
    return or_(Element.type_slug == type_slug,
               Element.id.in_(select(element_type.c.element_id).where(element_type.c.type_slug == type_slug)))


def comptes_categories(db: Session, type_slug: str) -> dict[str, int]:
    """Fiches par catégorie de l'arbre, sous-catégories comprises."""
    liens: dict[str, set] = {}
    for el_id, cat in db.execute(select(element_categorie.c.element_id, element_categorie.c.categorie_slug)
                                 .where(element_categorie.c.type_slug == type_slug)):
        liens.setdefault(cat, set()).add(el_id)
    comptes = {}

    def compter(c):
        ids = set(liens.get(c.slug, ()))
        for e in c.enfants:
            ids |= compter(e)
        comptes[c.slug] = len(ids)
        return ids
    for c in ARBRE.get(type_slug, ()):
        compter(c)
    return comptes


def url_fiche(el: Element) -> str:
    groupe, _ = TYPES_PAR_SLUG[el.type_slug]
    return f"/{groupe.slug}/{el.type_slug}/{el.slug}"


def canonique(request: Request) -> str:
    """URL canonique : domaine public, sans paramètres sauf les filtres et la page."""
    garder = {k: v for k, v in request.query_params.items() if k in ("genre", "categorie", "page") and v}
    if garder.get("page") == "1":
        garder.pop("page")
    qs = "&".join(f"{k}={v}" for k, v in sorted(garder.items()))
    return f"{SITE_URL}{request.url.path}" + (f"?{qs}" if qs else "")


templates.env.globals.update(url_fiche=url_fiche, canonique=canonique, SITE_URL=SITE_URL)
templates.env.globals["libelle"] = libelle
def _est_image(x) -> bool:
    """Adresse d'image, y compris « …/Special:FilePath/Photo.jpg?width=800 » de Wikimedia Commons."""
    if not (isinstance(x, str) and x.startswith("http")):
        return False
    chemin = x.split("?", 1)[0].split("#", 1)[0].lower()
    return chemin.rsplit(".", 1)[-1] in ("jpg", "jpeg", "png", "webp", "gif", "svg", "tif", "tiff")


templates.env.tests["images"] = lambda v: all(_est_image(x) for x in v)
templates.env.filters["date_fr"] = date_fr
templates.env.filters["img"] = image_url
templates.env.filters["grande"] = lambda u: re.sub(r"([?&]width=)\d+", r"\g<1>1280", u) if isinstance(u, str) else u
templates.env.filters["domaine"] = lambda u: u.split("//", 1)[-1].split("/", 1)[0].removeprefix("www.")
templates.env.add_extension("jinja2.ext.do")
templates.env.filters["tojson_ld"] = lambda d: json.dumps(d, ensure_ascii=False).replace("</", "<\\/")


@app.get("/")
def accueil(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "accueil.html", {
        "fil": vitrine.fil(db, url_fiche), "etapes": vitrine.ETAPES})


@app.get("/recherche")
def recherche(request: Request, q: str = "", db: Session = Depends(get_db)):
    resultats = []
    q = q.strip()[:100]
    if q:
        motif = f"%{q}%"
        resultats = db.scalars(select(Element).where(
            Element.type_slug.in_(TYPES_PAR_SLUG),
            or_(Element.titre.ilike(motif), Element.sous_titre.ilike(motif), Element.description.ilike(motif)),
        ).order_by(Element.titre).limit(60)).all()
    return templates.TemplateResponse(request, "recherche.html", {"q": q, "resultats": resultats})


# --- Membres : connexion WAO, propositions de fiches, modération -----------------------------
# Un membre connecté avec son compte WAO (INES) propose une fiche ou une correction ; un
# modérateur (WEBALL_MODERATEURS) l'accepte, ce qui publie la fiche, ou la refuse.
HTTPS = SITE_URL.startswith("https")
MAX_EN_ATTENTE = 10  # propositions en attente par membre


def session_de(request: Request) -> dict:
    if "weball_session" not in request.scope:
        request.scope["weball_session"] = membres.lire_session(request.cookies.get(membres.COOKIE))
    return request.scope["weball_session"]


def membre_de(request: Request) -> dict | None:
    return session_de(request).get("membre")


def _page(request, gabarit, contexte, status=200):
    session = session_de(request)
    contexte = {"membre": membre_de(request), "csrf": membres.jeton_csrf(session),
                "moderateur": membres.est_moderateur(membre_de(request)), **contexte}
    r = templates.TemplateResponse(request, gabarit, contexte, status_code=status)
    membres.ecrire_session(r, session, HTTPS)
    return r


def _redirige(request, url):
    r = RedirectResponse(url, status_code=303)
    membres.ecrire_session(r, session_de(request), HTTPS)
    return r


async def _formulaire(request: Request) -> dict[str, str]:
    corps = (await request.body()).decode("utf-8", "replace")
    return {k: v[0].strip() for k, v in parse_qs(corps, keep_blank_values=True).items()}


def _url_ok(u: str) -> bool:
    return not u or (re.fullmatch(r"https?://[^\s<>\"']+", u) is not None and len(u) <= 500)


templates.env.globals["membre_de"] = membre_de


@app.get("/connexion")
def connexion(request: Request, suite: str = "/espace", creer: int = 0):
    if not membres.sso_actif():
        return _page(request, "membres.html", {"vue": "indisponible"}, 503)
    if membre_de(request):
        return _redirige(request, suite if suite.startswith("/") and not suite.startswith("//") else "/espace")
    url = membres.url_autorisation(session_de(request), f"{SITE_URL}/auth/ines/callback", suite, creer=bool(creer))
    return _redirige(request, url)


@app.get("/inscription")
def inscription(request: Request):
    return _redirige(request, "/connexion?creer=1&suite=/espace")


INES_URL = os.environ.get("WEBALL_INES_PUBLIC_URL", "https://ines.weballone.com").rstrip("/")
templates.env.globals.update(INES_URL=INES_URL, est_moderateur=lambda r: membres.est_moderateur(membre_de(r)),
                             csrf_de=lambda r: session_de(r).get("csrf", ""))


def _moderateur_csrf(request: Request, jeton: str) -> None:
    """Actions des modérateurs sur une fiche : modérateur connecté et jeton anti-CSRF de sa session."""
    if not membres.est_moderateur(membre_de(request)):
        raise HTTPException(403)
    if not membres.csrf_valide(session_de(request), jeton):
        raise HTTPException(400, "Jeton de sécurité invalide : recharge la page")


@app.get("/espace")
def espace(request: Request, db: Session = Depends(get_db)):
    """Tableau de bord du membre : ses propositions et les raccourcis pour contribuer."""
    membre = membre_de(request)
    if not membre:
        return _redirige(request, "/connexion?suite=/espace")
    props = db.scalars(select(Proposition).where(Proposition.auteur_sub == membre["sub"])
                       .order_by(Proposition.cree_le.desc())).all()
    demandes = db.scalars(select(Revendication).where(
        Revendication.membre_sub == membre["sub"], Revendication.statut.in_(("a_prouver", "en_attente", "refusee")))
        .order_by(Revendication.cree_le.desc()).limit(8)).all()
    gerees = db.scalars(select(Etablissement).where(Etablissement.membre_sub == membre["sub"])).all()
    stats = {s: sum(p.statut == s for p in props) for s in ("en_attente", "acceptee", "refusee")}
    return _page(request, "espace.html", {"props": props[:8], "stats": stats, "total": len(props),
                                          "elements": _elements_de(db, [*props[:8], *demandes, *gerees]),
                                          "demandes": demandes, "gerees": gerees})


@app.get("/admin")
def admin(request: Request, db: Session = Depends(get_db)):
    """Tableau de bord admin : contenu, propositions, fiches à classer, liens vers INES."""
    if not membres.est_moderateur(membre_de(request)):
        if not membre_de(request):
            return _redirige(request, "/connexion?suite=/admin")
        raise HTTPException(403)
    comptes = _comptes(db)
    par_groupe = [(g, sum(comptes.get(t.slug, 0) for t in g.types)) for g in GROUPES]
    total = db.scalar(select(func.count()).select_from(Element).where(Element.type_slug.in_(TYPES_PAR_SLUG)))
    ranges = select(element_categorie.c.element_id)
    sans_cat_q = select(Element).where(Element.type_slug.in_([t for t in TYPES_PAR_SLUG if ARBRE.get(t)]),
                                       Element.id.not_in(ranges))
    sans_cat = db.scalar(select(func.count()).select_from(sans_cat_q.subquery()))
    a_classer = db.scalars(sans_cat_q.order_by(Element.modifie_le.desc()).limit(12)).all()
    props = db.scalars(select(Proposition).order_by(Proposition.cree_le.desc()).limit(8)).all()
    pstats = dict(db.execute(select(Proposition.statut, func.count()).group_by(Proposition.statut)).all())
    contributeurs = db.scalar(select(func.count(func.distinct(Proposition.auteur_sub))))
    fiches = db.scalars(select(Element).where(Element.type_slug.in_(TYPES_PAR_SLUG))).all()
    statut = request.query_params.get("statut")
    statut = statut if statut in STATUTS_LIAISON else "a_valider"
    return _page(request, "admin.html", {
        "par_groupe": par_groupe, "total": total, "sans_cat": sans_cat, "a_classer": a_classer,
        "props": props, "pstats": pstats, "contributeurs": contributeurs, "comptes": comptes,
        "elements": _elements_de(db, props), "arbre_source": "INES" if arbre.SOURCE == "ines" else "copie locale",
        "veille": veille.tableau(fiches), "completude": completude.tableau(fiches),
        "liaisons": _liaisons_ines(statut), "statut": statut, "STATUTS": STATUTS_LIAISON,
        "message": request.query_params.get("message")})


# --- Boucle de liaison, pilotée ici et tenue par INES -----------------------------------------
# Rien n'est recopié dans Weball : chaque affichage lit INES, chaque action y est écrite (/admin/items d'INES
# montre donc toujours la même chose).
STATUTS_LIAISON = {"a_valider": "À valider", "a_creer": "À créer", "en_attente": "En attente", "a_trier": "À trier",
                   "cree": "Créées", "ecarte": "Écartées", "erreur": "En erreur"}


def _adresse_liaisons(chemin: str = "") -> dict:
    base = os.environ.get("WEBALL_INES_API_URL", "http://ines-backend:8000").rstrip("/")
    return {"url": f"{base}/api/weball/liaisons{chemin}", "headers": {"Authorization": f"Bearer {API_TOKEN}"}}


def _liaisons_ines(statut: str) -> dict | None:
    """Réglages, comptes et lignes de la boucle. None si INES ne répond pas : le reste du tableau s'affiche."""
    if not API_TOKEN:
        return None
    try:
        r = httpx.get(**_adresse_liaisons(), params={"statut": statut, "limite": 30}, timeout=8)
        return r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


@app.post("/admin/liaisons")
async def piloter_liaisons(request: Request):
    """Démarrer, arrêter, régler, relever, créer ou écarter : l'action est faite dans INES."""
    from urllib.parse import urlencode
    form = await _formulaire(request)
    _moderateur_csrf(request, str(form.get("csrf") or ""))
    action, qid = str(form.get("action") or ""), str(form.get("qid") or "").strip()
    statut = form.get("statut") if form.get("statut") in STATUTS_LIAISON else "a_valider"
    if action in ("demarrer", "arreter"):
        appel, corps = ("PATCH", ""), {"active": action == "demarrer"}
    elif action == "regler":
        n, priorite = str(form.get("par_jour") or ""), str(form.get("priorite") or "").strip()
        if not n.isdigit() or not 1 <= int(n) <= 200 or not re.fullmatch(r"(Q\d+)?", priorite):
            raise HTTPException(422, "Plafond entre 1 et 200, priorité de la forme Q17070")
        appel, corps = ("PATCH", ""), {"par_jour": int(n), "priorite": priorite}
    elif action == "relever":
        appel, corps = ("POST", "/relever"), None
    elif action in ("creer", "ecarter") and re.fullmatch(r"Q\d+", qid):
        appel, corps = ("POST", f"/{qid}"), {"action": action}
    elif action == "arbre":
        import asyncio
        ok = await asyncio.to_thread(arbre.rafraichir, ARBRE)
        return RedirectResponse("/admin?" + urlencode({"message": "Arbre relu dans INES" if ok else "INES ne répond pas : arbre inchangé"}), status_code=303)
    else:
        raise HTTPException(422, "Action inconnue")
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            r = await client.request(appel[0], **_adresse_liaisons(appel[1]), json=corps)
        detail = r.json().get("detail") if r.status_code != 200 else None
        message = "C'est enregistré dans INES" if r.status_code == 200 else \
            detail if isinstance(detail, str) else "INES a refusé l'action"
    except (httpx.HTTPError, ValueError):
        message = "INES ne répond pas pour le moment"
    return RedirectResponse("/admin?" + urlencode({"statut": statut, "message": message}) + "#liaisons", status_code=303)


# --- Publication directe depuis INES (Items validés) ------------------------------------------
# Décision d'Anthony (15/12/2026) : un Item validé dans INES est publié directement, sans repasser
# par la modération Weball. INES appelle cette adresse avec le jeton partagé WEBALL_API_TOKEN.
API_TOKEN = os.environ.get("WEBALL_API_TOKEN", "")


FAITS_PAR_TYPE = ("date_publication", "auteur", "genre", "langue_originale", "nombre_pages", "realisateur", "duree",
                  "nom_scientifique", "statut_conservation", "superficie", "chef_executif", "pays_origine",
                  "inventeur", "decerne_par", "sport", "debut", "fin", "lieu", "serie", "taille", "nombre_magasins",
                  # bases spécialisées (INES, étape 2) : métiers (ESCO) et espèces (GBIF)
                  "competences", "formation_requise", "code_isco", "classe_taxonomique", "famille_taxonomique")
# Faits de l'enquête web (INES) → clés de la fiche Weball, pour relier chaque fait à ses sources
CLES_WEBALL = {"date_creation": "date_creation_org", "siege": "ville"}


# Faits lus directement dans Wikidata par INES : leur absence dans une charge complète est un vrai retrait.
# Les autres champs (presse, vidéos, population, chiffres d'affaires…) viennent de sources qui peuvent tomber en panne.
FAITS_RETIRABLES = ("date_naissance", "date_deces", "lieu_naissance", "lieu_deces", "nationalite", "statut",
                    "date_creation_org", "secteur", "ville", "pays", "nom_officiel", "surnom",
                    "date_publication", "auteur", "genre", "langue_originale", "realisateur", "pays_origine",
                    "inventeur", "decerne_par", "sport", "debut", "fin", "lieu", "serie")


def retirer_les_absents(donnees: dict, champs: dict, f: dict) -> list[str]:
    """Retire d'une fiche créée par INES ce qu'INES n'affirme plus, sans la vider quand une source est en panne.
    Seuls les faits qu'INES a envoyés à l'import précédent (`faits_ines`) sont concernés : ceux d'une ancienne enquête
    restent. Il faut une charge complète (même élément Wikidata, faits présents) ; si plus de la moitié des faits
    disparaissent d'un coup, on suppose une panne et on garde tout."""
    retires = []
    suivis = donnees.get("faits_ines") or []
    if f.get("qid") and f["qid"] == donnees.get("wikidata_id") and f.get("faits"):
        presents = [k for k in FAITS_RETIRABLES if k in suivis and not vide_champ(donnees.get(k))]
        absents = [k for k in presents if k not in champs]
        if 2 * len(absents) <= len(presents):
            retires += absents
            suivis = []
    # Un fait gardé à cause d'une panne reste suivi ; un fait issu de l'enquête web ne l'est pas
    enquete = champs.get("faits_sources") or {}
    donnees["faits_ines"] = [k for k in FAITS_RETIRABLES if k in suivis or (k in champs and k not in enquete)] or None
    # Presse : INES envoie explicitement null quand il l'écarte (homonyme) ; une clé absente peut être une panne
    if "presse_internationale" in f and f["presse_internationale"] is None and "actualites" not in champs and donnees.get("actualites"):
        retires.append("actualites")
    for k in retires:
        donnees.pop(k)
    return retires


def titre_de_fiche(titre: str | None, type_slug: str | None) -> str:
    """Libellé Wikidata → titre de fiche : majuscule initiale (« médecin » → « Médecin ») et, pour un métier,
    la forme courte (« avocat ou avocate » → « Avocat »)."""
    t = " ".join((titre or "").split())
    if type_slug == "carriere" and " ou " in t:
        t = t.split(" ou ")[0]
    return t[:1].upper() + t[1:] if not t[1:2].isupper() else t  # « iPhone », « eBay » gardent leur forme


def _champs_ines(type_slug: str, f: dict) -> dict:
    """Données normalisées d'INES (app/services/entites.py) → champs `donnees` de la fiche Weball."""
    faits = f.get("faits") or {}
    d = {"wikidata_id": f.get("qid"), "site_web": f.get("site_web"), "wikipedia_url": f.get("wikipedia_url"),
         "reseaux_sociaux": f.get("reseaux") or None, "sources": f.get("sources") or None,
         "relations": f.get("relations") or None, "territoire": f.get("territoire") or None}
    coord = f.get("coordonnees") or {}
    if type_slug != "personnalite" and coord.get("lat") is not None and coord.get("lon") is not None:
        d["latitude"], d["longitude"] = coord["lat"], coord["lon"]
    if type_slug == "personnalite":
        d.update({k: faits.get(k) for k in ("date_naissance", "date_deces", "lieu_naissance", "lieu_deces", "nationalite")})
        d["statut"] = "Décédé(e)" if faits.get("date_deces") else None
    else:
        dirigeants = [r["nom"] for r in f.get("relations") or [] if r.get("propriete") in ("P169", "P488")]
        fondateurs = [r["nom"] for r in f.get("relations") or [] if r.get("propriete") == "P112"]
        d.update({"date_creation_org": faits.get("date_creation"), "effectifs": faits.get("effectifs"),
                  "secteur": faits.get("secteur"), "ville": faits.get("siege"), "pays": faits.get("pays"),
                  "dirigeant": dirigeants[0] if dirigeants else faits.get("dirigeant"),
                  "fondateurs": ", ".join(fondateurs) if fondateurs else faits.get("fondateurs")})
    # Montants les plus récents (fortune, chiffre d'affaires…) et quelques faits de plus
    for k in ("fortune", "chiffre_affaires", "resultat_net", "capitalisation", "actif_total", "population",
              "nom_officiel", "surnom",
              # OSINT des organisations et des sites (INES, étape 3)
              "lei", "maison_mere", "derniere_annonce_legale", "editeur", "note_moyenne", "technologies",
              "hebergeur", "date_enregistrement_domaine"):
        d[k] = faits.get(k)
    # Faits propres aux autres types : œuvre, espèce, lieu, prix, sport… (« En bref » de la fiche)
    if type_slug not in ("personnalite", "autorite"):
        for k in FAITS_PAR_TYPE:
            d[k] = faits.get(k)
    # Presse internationale (GDELT). Les résultats de moteurs de recherche qu'INES envoie aussi (`actualites`, `videos`,
    # `web`) ne sont pas gardés : leurs conditions l'interdisent (droits.py). Exception : Wikinews, sous licence libre,
    # sauf quand INES a écarté la presse de la fiche (null = homonyme).
    ecartee = "presse_internationale" in f and f["presse_internationale"] is None
    libres = [] if ecartee else [a for k in ("actualites", "actualites_enquete") for a in f.get(k) or [] if droits.wikinews(a)]
    vus = set()
    d["actualites"] = [{"titre": a.get("titre"), "url": a.get("url"), "date": a.get("date"), "plateforme": a.get("source"),
                        "langue": a.get("langue")} for a in [*libres, *(f.get("presse_internationale") or [])]
                       if a.get("url") and not (a.get("titre") in vus or vus.add(a.get("titre")))][:20] or None
    # Bases de référence reliées par Wikidata
    d["liens_web"] = [{"titre": r.get("nom"), "url": r.get("url"), "base": True} for r in f.get("references") or []] or None
    # Chaîne YouTube officielle : ses dernières vidéos, gardées 30 jours au plus (droits.py)
    yt = f.get("youtube") or {}
    d["videos"] = [{"titre": v["titre"], "url": v["url"], "date": v.get("date"), "image": v.get("image"),
                    "plateforme": yt.get("titre")} for v in yt.get("dernieres") or []][:12] or None
    if yt.get("abonnes"):
        d["chaine_youtube"] = f"{int(yt['abonnes']):,} abonnés".replace(",", " ")
    if yt:
        d["youtube_le"] = datetime.now(UTC).replace(tzinfo=None).isoformat(timespec="seconds")
    # Enquête web d'INES : chaque fait relié à ses sources numérotées (« Sources de la fiche »)
    d["sources_enquete"] = f.get("sources_enquete") or None
    d["faits_sources"] = {CLES_WEBALL.get(k, k): v for k, v in (f.get("faits_sources") or {}).items()} or None
    # Désaccords entre Wikidata et le web (modérateurs seulement) : Wikidata reste affiché
    d["contradictions"] = [{**c, "cle": CLES_WEBALL.get(c.get("cle"), c.get("cle"))} for c in f.get("contradictions") or []
                           if isinstance(c, dict)] or None
    # Présentation détaillée (Perplexity, relue dans INES) et ses sources
    bio = f.get("biographie") or {}
    d["biographie"] = bio.get("texte") or None
    d["biographie_sources"] = bio.get("sources") or None
    # Registre officiel des entreprises (France)
    rne = f.get("entreprise_fr") or {}
    if rne:
        fin = rne.get("finances") or {}
        d["registre_officiel"] = {k: v for k, v in {
            "siren": rne.get("siren"), "denomination": rne.get("denomination"), "date_creation": rne.get("date_creation"),
            "categorie": rne.get("categorie"), "commune": rne.get("commune_siege"),
            "chiffre_affaires": _euros(fin.get("ca"), fin.get("annee")),
            "resultat_net": _euros(fin.get("resultat_net"), fin.get("annee")), "fiche": rne.get("fiche")}.items() if v}
        d["comite_direction"] = [{"nom": x["nom"], "poste": x.get("qualite")} for x in rne.get("dirigeants") or []] or None
    # Galerie (Wikimedia Commons) : portraits, logos, photos
    d["galerie_photos"] = [i for i in f.get("images") or [] if isinstance(i, str)][:16] or None  # filtrée à l'import
    # Pages clés du site officiel, publications scientifiques
    site = f.get("site_officiel") or {}
    d["site_officiel_pages"] = site.get("pages") or None
    pub = f.get("publications") or {}
    d["publications_scientifiques"] = [{"titre": p.get("titre"), "annee": p.get("annee"), "url": p.get("url"),
                                        "revue": p.get("revue"), "citations": p.get("citations")}
                                       for p in pub.get("publications") or []] or None
    if pub.get("citations"):
        d["citations_scientifiques"] = f"{pub['citations']:,}".replace(",", " ") + (f" (indice h {pub['h_index']})" if pub.get("h_index") else "")
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def _euros(n, annee) -> str | None:
    if not n:
        return None
    for seuil, mot in ((1e9, "milliards"), (1e6, "millions")):
        if abs(n) >= seuil:
            return f"{n / seuil:.1f}".replace(".0", "").replace(".", ",") + f" {mot} €" + (f" ({annee})" if annee else "")
    return f"{n:,.0f} €".replace(",", " ") + (f" ({annee})" if annee else "")


def chemins_du_type(type_slug: str) -> list[dict]:
    """Toutes les catégories du type, chacune avec son chemin (« Politique et gouvernance › Politique › Président ») :
    la liste où INES choisit la place la plus précise d'une fiche."""
    def parcourir(cats, avant=()):
        for c in cats:
            noms = (*avant, c.nom)
            yield {"slug": c.slug, "nom": " › ".join(noms)}
            yield from parcourir(c.enfants, noms)
    return list(parcourir(ARBRE.get(type_slug, ())))


def charge_enrichissement(db: Session, el: Element) -> dict:
    """Ce que Weball envoie à INES pour enrichir une fiche (bouton « Enrichir la fiche », tools/)."""
    c = categorie_principale(el)
    return {"titre": el.titre, "type_slug": el.type_slug, "description": el.description, "weball_id": el.id,
            "wikidata_id": (el.donnees or {}).get("wikidata_id"), "site_web": (el.donnees or {}).get("site_web"),
            "sous_titre": el.sous_titre, "categorie": c.slug if c else None,
            "categories": chemins_du_type(el.type_slug)}


# Anciens badges (genre › spécialité) → catégories de l'arbre : niveaux 4 et 5 depuis le 19/12/2026
GENRES_RENOMMES = {"artiste": "arts-visuels", "createur-contenu": "createur-reseaux"}


def slug_arbre_du_terme(kind: str, slug: str) -> str:
    slug = (slug or "").replace("_", "-")
    return GENRES_RENOMMES.get(slug, slug) if kind == "genre" else slug


def categorie_des_termes(choix, cats) -> str | None:
    """Badges choisis par INES ([{kind, slug}], ancienne forme) → la catégorie la plus précise de l'arbre."""
    if not isinstance(choix, list):
        return None
    for kind in ("categorie", "genre"):
        for c in choix:
            if isinstance(c, dict) and c.get("kind") == kind and slug_arbre_du_terme(kind, c.get("slug")) in cats:
                return slug_arbre_du_terme(kind, c.get("slug"))
    return None


def ranger(db: Session, el: Element, type_slug: str, categorie: str) -> None:
    """Range la fiche dans `categorie` : une seule place par type, la plus précise. Une catégorie parente
    est remplacée par sa sous-catégorie ; une fiche déjà rangée plus précisément dessous ne bouge pas."""
    arbre_type = ARBRE.get(type_slug, ())
    actuelles = [c for (c,) in db.execute(select(element_categorie.c.categorie_slug).where(
        element_categorie.c.element_id == el.id, element_categorie.c.type_slug == type_slug))]
    if any(categorie in [x.slug for x in (arbre.chemin(arbre_type, c) or [])] for c in actuelles):
        return
    db.execute(delete(element_categorie).where(element_categorie.c.element_id == el.id,
                                               element_categorie.c.type_slug == type_slug))
    db.execute(insert(element_categorie).values(element_id=el.id, type_slug=type_slug, categorie_slug=categorie))


def categorie_principale(el: Element):
    """Catégorie la plus précise de la fiche dans son type principal (nœud de l'arbre), ou None."""
    meilleure = None
    for lien in el.classements:
        if lien.type_slug == el.type_slug:
            ch = arbre.chemin(ARBRE.get(el.type_slug, ()), lien.categorie_slug)
            if ch and (meilleure is None or len(ch) > len(meilleure)):
                meilleure = ch
    return meilleure[-1] if meilleure else None


templates.env.globals["categorie_principale"] = categorie_principale


@app.post("/fiche/{element_id}/galerie")
async def moderer_galerie(element_id: int, request: Request, db: Session = Depends(get_db)):
    """Modérateurs : retirer une photo de la galerie (pour de bon) ou la choisir comme photo principale."""
    form = await _formulaire(request)
    _moderateur_csrf(request, str(form.get("csrf") or ""))
    el = db.get(Element, element_id)
    if not el or el.type_slug not in TYPES_PAR_SLUG:
        raise HTTPException(404)
    url, action = str(form.get("url") or ""), form.get("action")
    d = dict(el.donnees or {})
    galerie = list(d.get("galerie_photos") or [])
    if url not in galerie or action not in ("retirer", "principale"):
        raise HTTPException(422, "Photo inconnue")
    if action == "retirer":
        galerie.remove(url)
        d["galerie_photos"] = galerie or None
        d["photos_retirees"] = sorted({*(d.get("photos_retirees") or []), url})
    else:
        el.image = url
        d["image_choisie"] = True
    el.donnees = d
    db.commit()
    etat = "retiree" if action == "retirer" else "principale"
    return RedirectResponse(f"{url_fiche(el)}?galerie={etat}#galerie", status_code=303)


async def demander_enrichissement(db: Session, el: Element) -> str | None:
    """Demande à INES d'enrichir la fiche (il la republie ici). None si c'est fait, sinon la raison de l'échec."""
    base = os.environ.get("WEBALL_INES_API_URL", "http://ines-backend:8000").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=400) as client:
            r = await client.post(f"{base}/api/weball/enrichir", headers={"Authorization": f"Bearer {API_TOKEN}"},
                                  json=charge_enrichissement(db, el))
    except httpx.HTTPError:
        return "INES ne répond pas pour le moment"
    if r.status_code == 200:
        return None
    detail = r.json().get("detail") if r.headers.get("content-type", "").startswith("application/json") else None
    return str(detail or "INES n'a pas pu enrichir la fiche")


@app.post("/fiche/{element_id}/enrichir")
async def enrichir_fiche(element_id: int, request: Request, db: Session = Depends(get_db)):
    """Bouton « Enrichir la fiche » (modérateurs) : INES identifie la fiche dans Wikidata, rassemble tout ce
    qu'il trouve (Wikidata, registre, site officiel, Perplexity…) et la republie ici."""
    _moderateur_csrf(request, (await _formulaire(request)).get("csrf", ""))
    el = db.get(Element, element_id)
    if not el or el.type_slug not in TYPES_PAR_SLUG:
        raise HTTPException(404)
    retour = url_fiche(el)
    avant = dict(el.donnees or {})
    etat = await demander_enrichissement(db, el)
    if etat is None:  # comme la veille : ce qui a changé est noté dans l'historique de la fiche
        db.expire_all()
        el = db.get(Element, element_id)
        d = dict(el.donnees or {})
        veille.noter(d, avant, veille.maintenant())
        el.donnees = d
        db.commit()
    etat = etat or "1"
    from urllib.parse import quote
    return RedirectResponse(f"{retour}?enrichie={quote(str(etat))}", status_code=303)


@app.post("/api/fiches/import")
async def import_ines(request: Request, db: Session = Depends(get_db)):
    """Crée la fiche, ou complète celle qui existe déjà (même élément Wikidata, ou même nom et type).
    Une fiche venue d'ailleurs garde ses textes et ses champs remplis ; une fiche créée par INES suit INES, retraits compris."""
    jeton = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not API_TOKEN or not jeton or not hmac.compare_digest(jeton, API_TOKEN):
        raise HTTPException(401)
    f = await request.json()
    type_slug, titre = f.get("type_slug"), titre_de_fiche(f.get("title"), f.get("type_slug"))
    if type_slug not in TYPES_PAR_SLUG or not titre:
        raise HTTPException(422, "Type Weball ou nom manquant")
    categorie = f.get("categorie") or None
    cats = {c for c, _ in next((cs for g, ts in _choix_types() for t, cs in ts if t.slug == type_slug), [])}
    if categorie and categorie not in cats:
        raise HTTPException(422, "Catégorie inconnue pour ce type")
    qid = f.get("qid")
    el = None
    if isinstance(f.get("weball_element_id"), int):  # fiche visée par le bouton « Enrichir la fiche »
        el = db.get(Element, f["weball_element_id"])
        el = el if el and el.type_slug == type_slug else None
    if qid and el is None:
        for e in db.scalars(select(Element).where(func.cast(Element.donnees, String).contains(f'"{qid}"'))):
            if (e.donnees or {}).get("wikidata_id") == qid:
                el = e
                break
    el = el or db.scalar(select(Element).where(Element.type_slug == type_slug, Element.slug == slugify(titre)[:180]))
    cree = el is None
    if cree:
        base = slugify(titre)[:180] or "fiche"
        slug, n = base, 2
        while db.scalar(select(Element.id).where(Element.type_slug == type_slug, Element.slug == slug)):
            slug, n = f"{base}-{n}", n + 1
        el = Element(type_slug=type_slug, slug=slug, titre=titre, donnees={}, source_table="ines")
        db.add(el)
    # Une fiche créée par INES suit INES (republier la met à jour) ; une fiche venue d'ailleurs
    # (ancienne base, membres) garde ses textes et ses champs remplis.
    suit_ines = cree or el.source_table == "ines"
    sous_titre = (f.get("faits") or {}).get("occupation") if type_slug == "personnalite" else None
    sous_titre = sous_titre or f.get("description") or None
    el.sous_titre = sous_titre if suit_ines else (el.sous_titre or sous_titre)
    # Texte trop court (moins de 200 caractères, ex. Barack Obama) : le résumé Wikipédia le remplace
    court = len((el.description or "").strip()) < 200
    el.description = (f.get("resume") or el.description) if (suit_ines or court) \
        else (el.description or f.get("resume") or None)
    image = f.get("image") or f.get("logo")
    if image and (suit_ines or not el.image) and not (el.donnees or {}).get("image_choisie"):
        el.image = image  # une photo principale choisie par un modérateur n'est jamais remplacée
    donnees = droits.sans_moteurs(el.donnees)
    champs = _champs_ines(type_slug, f)
    if suit_ines:
        retirer_les_absents(donnees, champs, f)
    for k, v in champs.items():
        if suit_ines or k in ("wikidata_id", "sources", "relations", "actualites", "videos", "liens_web",
                              "chaine_youtube", "youtube_le", "registre_officiel", "galerie_photos", "biographie",
                              "biographie_sources", "fortune", "chiffre_affaires", "capitalisation",
                              "sources_enquete", "faits_sources", "contradictions", "territoire") \
                or vide_champ(donnees.get(k)):
            donnees[k] = v
    if "faits_sources" in f and not f.get("contradictions"):  # nouvelle enquête sans désaccord
        donnees.pop("contradictions", None)
    if donnees.get("galerie_photos"):  # photos retirées par un modérateur : elles ne reviennent pas
        retirees = set(donnees.get("photos_retirees") or [])
        donnees["galerie_photos"] = [u for u in donnees["galerie_photos"] if u not in retirees] or None
    el.donnees = donnees
    categorie = categorie or categorie_des_termes(f.get("termes_choisis"), cats)
    db.flush()
    if categorie:
        ranger(db, el, el.type_slug, categorie)
    # Types secondaires proposés par INES (BNP Paribas : Autorité, et aussi Banque) : ajoutés, jamais retirés
    deja = set(db.scalars(select(element_type.c.type_slug).where(element_type.c.element_id == el.id)))
    for t in f.get("types") or []:
        if t in TYPES_PAR_SLUG and t != el.type_slug and t not in deja:
            db.execute(insert(element_type).values(element_id=el.id, type_slug=t))
            deja.add(t)
    db.commit()
    return {"cree": cree, "id": el.id, "url": SITE_URL + url_fiche(el)}


def vide_champ(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


@app.get("/api/fiches.json")
def api_fiches(db: Session = Depends(get_db)):
    """Liste publique des fiches (données publiques seulement), lue par INES (/arborescence/fiches)."""
    noms = {(t.slug, c): nom.strip("\u2003") for _, ts in _choix_types() for t, cs in ts for c, nom in cs}
    cats: dict[int, list] = {}
    for el_id, t, c in db.execute(select(element_categorie)):
        cats.setdefault(el_id, []).append({"type": t, "slug": c, "nom": noms.get((t, c), c)})
    fiches = []
    for el in db.scalars(select(Element).where(Element.type_slug.in_(TYPES_PAR_SLUG)).order_by(Element.titre)):
        g, t = TYPES_PAR_SLUG[el.type_slug]
        fiches.append({"id": el.id, "titre": el.titre, "sous_titre": el.sous_titre, "url": SITE_URL + url_fiche(el),
                       "image": _image_absolue(el.image), "groupe": {"slug": g.slug, "nom": g.nom},
                       "type": {"slug": t.slug, "nom": t.nom}, "fiche_ines": g.fiche_ines,
                       "categories": cats.get(el.id, []), "modifie_le": el.modifie_le.isoformat(),
                       "wikidata_id": (el.donnees or {}).get("wikidata_id")})
    return {"total": len(fiches), "fiches": fiches}


@app.get("/auth/ines/callback")
def retour_ines(request: Request):
    session = session_de(request)
    try:
        membre, suite = membres.identite(session, request.query_params)
    except membres.SSOError as e:
        return _page(request, "membres.html", {"vue": "erreur", "erreur": str(e)}, 400)
    session["membre"] = membre
    session.pop("csrf", None)  # nouveau jeton après connexion
    return _redirige(request, suite)


@app.get("/deconnexion")
def deconnexion(request: Request):
    request.scope["weball_session"] = {}
    return _redirige(request, "/")


def _choix_types():
    """[(groupe, [(type, [(slug catégorie, nom avec retrait)])])] pour les listes du formulaire."""
    def aplatir(cats, prof=0):
        for c in cats:
            yield c.slug, " " * prof + c.nom
            yield from aplatir(c.enfants, prof + 1)
    return [(g, [(t, list(aplatir(ARBRE.get(t.slug, ())))) for t in g.types]) for g in GROUPES]


@app.get("/proposer")
def proposer(request: Request, type: str = "", fiche: str = "", db: Session = Depends(get_db)):
    if not membre_de(request):
        return _redirige(request, "/connexion?suite=" + quote(str(request.url.path) + ("?" + request.url.query if request.url.query else ""), safe=""))
    el = db.get(Element, int(fiche)) if fiche.isdigit() else None
    valeurs = {"type": el.type_slug if el else type, "fiche": str(el.id) if el else ""}
    if el:
        valeurs.update(titre=el.titre, sous_titre=el.sous_titre or "", description=el.description or "",
                       image=el.image if (el.image or "").startswith("http") else "",
                       site_web=(el.donnees or {}).get("site_web", ""), wikipedia_url=(el.donnees or {}).get("wikipedia_url", ""))
    return _page(request, "proposer.html", {"choix": _choix_types(), "v": valeurs, "el": el, "erreurs": []})


@app.post("/proposer")
async def proposer_envoi(request: Request, db: Session = Depends(get_db)):
    membre, session = membre_de(request), session_de(request)
    if not membre:
        return _redirige(request, "/connexion?suite=/proposer")
    v = await _formulaire(request)
    if not membres.csrf_valide(session, v.get("csrf", "")):
        raise HTTPException(400, "Formulaire expiré, merci de recharger la page.")
    el = db.get(Element, int(v["fiche"])) if v.get("fiche", "").isdigit() else None
    type_slug = el.type_slug if el else v.get("type", "")
    erreurs = []
    if type_slug not in TYPES_PAR_SLUG:
        erreurs.append("Choisissez le type de la fiche.")
    cats = {c for c, _ in next((cs for g, ts in _choix_types() for t, cs in ts if t.slug == type_slug), [])}
    if v.get("categorie") and v["categorie"] not in cats:
        erreurs.append("Cette catégorie n'existe pas pour ce type.")
    if not 2 <= len(v.get("titre", "")) <= 300:
        erreurs.append("Le nom doit faire entre 2 et 300 caractères.")
    if not 30 <= len(v.get("description", "")) <= 8000:
        erreurs.append("La présentation doit faire entre 30 et 8 000 caractères.")
    if len(v.get("sous_titre", "")) > 300:
        erreurs.append("Le sous-titre doit faire au plus 300 caractères.")
    for champ, nom in (("image", "de l'image"), ("site_web", "du site"), ("wikipedia_url", "Wikipédia")):
        if not _url_ok(v.get(champ, "")):
            erreurs.append(f"L'adresse {nom} doit commencer par http:// ou https://.")
    en_attente = db.scalar(select(func.count()).select_from(Proposition).where(
        Proposition.auteur_sub == membre["sub"], Proposition.statut == "en_attente"))
    if en_attente >= MAX_EN_ATTENTE:
        erreurs.append(f"Vous avez déjà {MAX_EN_ATTENTE} propositions en attente : merci d'attendre leur validation.")
    if erreurs:
        return _page(request, "proposer.html", {"choix": _choix_types(), "v": v, "el": el, "erreurs": erreurs}, 422)
    p = Proposition(type_slug=type_slug, categorie_slug=v.get("categorie") or None, element_id=el.id if el else None,
                    titre=v["titre"], sous_titre=v.get("sous_titre") or None, description=v["description"],
                    image=v.get("image") or None, site_web=v.get("site_web") or None,
                    wikipedia_url=v.get("wikipedia_url") or None, auteur_sub=membre["sub"],
                    auteur_email=membre["email"], auteur_nom=membre.get("nom"))
    db.add(p)
    db.commit()
    r = _redirige(request, "/mes-propositions?merci=1")
    if courriels.actif():  # après la réponse : la page n'attend pas l'envoi
        r.background = BackgroundTask(courriels.envoyer_tout, courriels.proposition_recue(p, SITE_URL))
    return r


@app.get("/mes-propositions")
def mes_propositions(request: Request, merci: int = 0, db: Session = Depends(get_db)):
    membre = membre_de(request)
    if not membre:
        return _redirige(request, "/connexion?suite=/mes-propositions")
    props = db.scalars(select(Proposition).where(Proposition.auteur_sub == membre["sub"])
                       .order_by(Proposition.cree_le.desc())).all()
    return _page(request, "membres.html", {"vue": "mes", "props": props, "merci": merci,
                                           "elements": _elements_de(db, props)})


def _elements_de(db, props) -> dict:
    ids = {p.element_id for p in props if p.element_id}
    return {e.id: e for e in db.scalars(select(Element).where(Element.id.in_(ids)))} if ids else {}


@app.get("/moderation")
def moderation(request: Request, statut: str = "en_attente", db: Session = Depends(get_db)):
    if not membres.est_moderateur(membre_de(request)):
        if not membre_de(request):
            return _redirige(request, "/connexion?suite=/moderation")
        raise HTTPException(403)
    statut = statut if statut in ("en_attente", "acceptee", "refusee") else "en_attente"
    props = db.scalars(select(Proposition).where(Proposition.statut == statut)
                       .order_by(Proposition.cree_le.desc()).limit(200)).all()
    demandes = db.scalars(select(Revendication).where(Revendication.statut == statut)
                          .order_by(Revendication.cree_le.desc()).limit(200)).all()
    gerees = db.scalars(select(Etablissement).order_by(Etablissement.verifie_le.desc())).all()
    noms_cat = {(t.slug, c): nom.strip("\u2003") for _, ts in _choix_types() for t, cs in ts for c, nom in cs}
    return _page(request, "moderation.html", {"props": props, "statut": statut, "types": TYPES_PAR_SLUG,
                                              "noms_cat": noms_cat, "elements": _elements_de(db, [*props, *demandes, *gerees]),
                                              "demandes": demandes, "gerees": gerees,
                                              "deja": {e.element_id: e for e in gerees}})


def publier(db: Session, p: Proposition) -> Element:
    """Applique une proposition acceptée : crée la fiche, ou corrige la fiche existante."""
    el = db.get(Element, p.element_id) if p.element_id else None
    if el is None:
        base = slugify(p.titre)[:180] or "fiche"
        slug, n = base, 2
        while db.scalar(select(Element.id).where(Element.type_slug == p.type_slug, Element.slug == slug)):
            slug, n = f"{base}-{n}", n + 1
        el = Element(type_slug=p.type_slug, slug=slug, titre=p.titre, donnees={}, source_table="proposition",
                     source_id=p.id)
        db.add(el)
    else:
        el.titre = p.titre
    el.sous_titre, el.description = p.sous_titre or el.sous_titre, p.description
    if p.image:
        el.image = p.image
    donnees = dict(el.donnees or {})
    donnees.update({k: getattr(p, k) for k in ("site_web", "wikipedia_url") if getattr(p, k)})
    el.donnees = donnees
    db.flush()
    if p.categorie_slug and not db.execute(select(element_categorie).where(
            element_categorie.c.element_id == el.id, element_categorie.c.type_slug == el.type_slug,
            element_categorie.c.categorie_slug == p.categorie_slug)).first():
        db.execute(insert(element_categorie).values(element_id=el.id, type_slug=el.type_slug,
                                                    categorie_slug=p.categorie_slug))
    p.element_id = el.id
    return el


@app.post("/moderation/{prop_id}")
async def moderer(request: Request, prop_id: int, db: Session = Depends(get_db)):
    if not membres.est_moderateur(membre_de(request)):
        raise HTTPException(403)
    v = await _formulaire(request)
    if not membres.csrf_valide(session_de(request), v.get("csrf", "")):
        raise HTTPException(400, "Formulaire expiré, merci de recharger la page.")
    p = db.get(Proposition, prop_id)
    if not p or p.statut != "en_attente" or v.get("action") not in ("accepter", "refuser"):
        raise HTTPException(404)
    el = publier(db, p) if v["action"] == "accepter" else None
    p.statut = "acceptee" if v["action"] == "accepter" else "refusee"
    p.note_moderation = v.get("note") or None
    p.traite_le = datetime.now(UTC).replace(tzinfo=None)
    db.commit()
    r = _redirige(request, "/moderation")
    if courriels.actif():
        r.background = BackgroundTask(courriels.envoyer_tout,
                                      courriels.proposition_traitee(p, SITE_URL, url_fiche(el) if el else None))
    return r


# --- Revendication d'une fiche par son établissement (gratuite) --------------------------------
def _fiche_revendicable(db: Session, element_id: int) -> Element:
    el = db.get(Element, element_id)
    if not el or el.type_slug not in revendications.TYPES or el.type_slug not in TYPES_PAR_SLUG:
        raise HTTPException(404)
    return el


def _preuve_courriel(el: Element) -> str | None:
    """Domaine auquel un code peut être envoyé ; None s'il n'y a pas de site officiel, ou pas d'envoi d'e-mails."""
    return revendications.domaine_du_site((el.donnees or {}).get("site_web")) if courriels.actif() else None


def _ma_revendication(request: Request, db: Session, ident: int) -> Revendication:
    r, membre = db.get(Revendication, ident), membre_de(request)
    if not r or not membre or r.membre_sub != membre["sub"]:
        raise HTTPException(404)
    return r


def _csrf(request: Request, v: dict) -> None:
    if not membres.csrf_valide(session_de(request), v.get("csrf", "")):
        raise HTTPException(400, "Formulaire expiré, merci de recharger la page.")


def _envoi_recue(db: Session, r: Revendication, el: Element) -> BackgroundTask | None:
    if not courriels.actif():
        return None
    actuel = db.get(Etablissement, el.id)
    return BackgroundTask(courriels.envoyer_tout, courriels.revendication_recue(
        r, el.titre, SITE_URL, actuel.membre_email if actuel else None))


@app.get("/revendiquer/{element_id}")
def revendiquer(request: Request, element_id: int, db: Session = Depends(get_db)):
    el, membre = _fiche_revendicable(db, element_id), membre_de(request)
    if not membre:
        return _redirige(request, f"/connexion?suite=/revendiquer/{el.id}")
    etab = db.get(Etablissement, el.id)
    if etab and etab.membre_sub == membre["sub"]:
        return _redirige(request, f"/etablissement/{el.id}")
    ouverte = db.scalar(select(Revendication.id).where(Revendication.element_id == el.id, Revendication.membre_sub == membre["sub"],
                                                       Revendication.statut.in_(revendications.OUVERTES)))
    if ouverte:
        return _redirige(request, f"/revendication/{ouverte}")
    return _page(request, "revendiquer.html", {"el": el, "v": {}, "erreurs": [], "deja": bool(etab), "domaine": _preuve_courriel(el)})


@app.post("/revendiquer/{element_id}")
async def revendiquer_envoi(request: Request, element_id: int, db: Session = Depends(get_db)):
    el, membre = _fiche_revendicable(db, element_id), membre_de(request)
    if not membre:
        return _redirige(request, f"/connexion?suite=/revendiquer/{el.id}")
    v, fichier = await revendications.formulaire_avec_fichier(request)
    _csrf(request, v)
    etab, domaine, erreurs = db.get(Etablissement, el.id), _preuve_courriel(el), []
    if etab and etab.membre_sub == membre["sub"]:
        return _redirige(request, f"/etablissement/{el.id}")
    miennes = select(func.count()).select_from(Revendication).where(Revendication.membre_sub == membre["sub"])
    if db.scalar(miennes.where(Revendication.element_id == el.id, Revendication.statut.in_(revendications.OUVERTES))):
        return _redirige(request, f"/revendiquer/{el.id}")
    if db.scalar(miennes.where(Revendication.cree_le > revendications.maintenant() - timedelta(days=1))) >= revendications.MAX_PAR_JOUR:
        erreurs.append(f"Vous avez déjà fait {revendications.MAX_PAR_JOUR} demandes en 24 heures. Merci de réessayer demain.")
    siret = re.sub(r"\s", "", v.get("siret", ""))
    if not revendications.siret_valide(siret):
        erreurs.append("Le SIRET doit comporter 14 chiffres. Vérifiez votre saisie.")
    if not 2 <= len(v.get("fonction", "")) <= 120:
        erreurs.append("Indiquez votre fonction dans l'établissement.")
    if len(v.get("message", "")) > 1000:
        erreurs.append("Le message doit faire au plus 1 000 caractères.")
    if v.get("habilite") != "oui":
        erreurs.append("Confirmez que vous êtes habilité à représenter l'établissement.")
    preuve, format_fichier = v.get("preuve"), revendications.type_du_fichier(fichier)
    if preuve == "courriel" and domaine:
        if not revendications.courriel_du_domaine(v.get("courriel_pro", ""), domaine):
            erreurs.append(f"L'adresse e-mail doit se terminer par @{domaine}. Sinon, joignez un justificatif.")
    elif preuve == "justificatif":
        if not fichier:
            erreurs.append("Joignez un justificatif.")
        elif len(fichier) > revendications.FICHIER_MAX or not format_fichier:
            erreurs.append("Le justificatif doit être un fichier PDF, JPG ou PNG de 5 Mo au plus.")
    else:
        erreurs.append("Choisissez une preuve.")
    if erreurs:
        return _page(request, "revendiquer.html", {"el": el, "v": v, "erreurs": erreurs, "deja": bool(etab), "domaine": domaine}, 422)
    par_courriel = preuve == "courriel"
    r = Revendication(element_id=el.id, membre_sub=membre["sub"], membre_email=membre["email"], membre_nom=membre.get("nom"),
                      siret=siret, fonction=v["fonction"], message=v.get("message") or None, preuve=preuve,
                      registre=await revendications.lire_registre(siret), statut="a_prouver" if par_courriel else "en_attente",
                      courriel_pro=v["courriel_pro"].lower() if par_courriel else None,
                      justificatif=None if par_courriel else fichier, justificatif_type=None if par_courriel else format_fichier[0])
    db.add(r)
    db.flush()
    code = revendications.nouveau_code(r) if par_courriel else None
    db.commit()
    rep = _redirige(request, f"/revendication/{r.id}")
    rep.background = BackgroundTask(courriels.envoyer_tout, courriels.revendication_code(r, el.titre, code, SITE_URL)) \
        if par_courriel else _envoi_recue(db, r, el)
    return rep


@app.get("/revendication/{ident}")
def revendication(request: Request, ident: int, etat: str = "", db: Session = Depends(get_db)):
    if not membre_de(request):
        return _redirige(request, f"/connexion?suite=/revendication/{ident}")
    r = _ma_revendication(request, db, ident)
    return _page(request, "revendication.html", {"r": r, "el": db.get(Element, r.element_id), "etat": etat,
                                                 "envois_restants": revendications.CODE_ENVOIS - (r.code_envois or 0)})


@app.post("/revendication/{ident}")
async def revendication_action(request: Request, ident: int, db: Session = Depends(get_db)):
    """Saisir le code reçu, en demander un autre, ou annuler la demande."""
    r, v = _ma_revendication(request, db, ident), await _formulaire(request)
    _csrf(request, v)
    r = db.scalar(select(Revendication).where(Revendication.id == ident).with_for_update(),
                  execution_options={"populate_existing": True})  # essais comptés un par un
    el, action, etat, envoi = db.get(Element, r.element_id), v.get("action"), "", None
    if action == "annuler" and r.statut in revendications.OUVERTES:
        r.statut, r.justificatif, r.code_empreinte = "annulee", None, None
        db.commit()
        return _redirige(request, "/espace")
    if r.statut != "a_prouver":
        return _redirige(request, f"/revendication/{r.id}")
    if action == "renvoyer":
        if r.code_envois < revendications.CODE_ENVOIS:
            code, etat = revendications.nouveau_code(r), "renvoye"
            envoi = BackgroundTask(courriels.envoyer_tout, courriels.revendication_code(r, el.titre, code, SITE_URL))
    elif action == "verifier":
        if revendications.code_juste(r, v.get("code", "")):
            r.statut, r.courriel_verifie_le, r.code_empreinte = "en_attente", revendications.maintenant(), None
        else:
            etat = "faux"
    db.commit()
    rep = _redirige(request, f"/revendication/{r.id}" + (f"?etat={etat}" if etat else ""))
    rep.background = envoi or (_envoi_recue(db, r, el) if r.statut == "en_attente" else None)
    return rep


CHAMPS_ETABLISSEMENT = {"adresse": 300, "telephone": 40, "email": 200, "site_web": 500}


def _mon_etablissement(request: Request, db: Session, element_id: int) -> Etablissement:
    e, membre = db.get(Etablissement, element_id), membre_de(request)
    if not e or not membre or e.membre_sub != membre["sub"]:
        raise HTTPException(404)
    return e


@app.get("/etablissement/{element_id}")
def etablissement(request: Request, element_id: int, enregistre: int = 0, db: Session = Depends(get_db)):
    if not membre_de(request):
        return _redirige(request, f"/connexion?suite=/etablissement/{element_id}")
    e = _mon_etablissement(request, db, element_id)
    return _page(request, "etablissement.html", {"e": e, "el": db.get(Element, element_id), "v": e.infos or {}, "erreurs": [],
                                                 "enregistre": enregistre, "JOURS": revendications.JOURS})


@app.post("/etablissement/{element_id}")
async def etablissement_envoi(request: Request, element_id: int, db: Session = Depends(get_db)):
    """Le gestionnaire vérifié publie ses coordonnées et ses horaires, ou renonce à gérer la fiche."""
    e, v = _mon_etablissement(request, db, element_id), await _formulaire(request)
    _csrf(request, v)
    if v.get("action") == "quitter":  # ses informations disparaissent avec lui
        db.delete(e)
        db.commit()
        return _redirige(request, "/espace")
    infos = {k: v.get(k, "") for k in CHAMPS_ETABLISSEMENT}
    infos["horaires"] = {j: v.get(j, "") for j in revendications.JOURS if v.get(j)}
    erreurs = []
    if any(len(infos[k]) > n for k, n in CHAMPS_ETABLISSEMENT.items()) or any(len(h) > 80 for h in infos["horaires"].values()):
        erreurs.append("Un des champs est trop long.")
    if infos["telephone"] and not re.fullmatch(r"\+?[0-9 ().-]{6,40}", infos["telephone"]):
        erreurs.append("Le numéro de téléphone ne doit contenir que des chiffres, des espaces et le signe +.")
    if infos["email"] and not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", infos["email"]):
        erreurs.append("L'adresse e-mail n'est pas valable.")
    if not _url_ok(infos["site_web"]):
        erreurs.append("L'adresse du site doit commencer par http:// ou https://.")
    if erreurs:
        return _page(request, "etablissement.html", {"e": e, "el": db.get(Element, element_id), "v": infos, "erreurs": erreurs,
                                                     "enregistre": 0, "JOURS": revendications.JOURS}, 422)
    e.infos, e.infos_le = {k: x for k, x in infos.items() if x}, revendications.maintenant()
    db.commit()
    return _redirige(request, f"/etablissement/{element_id}?enregistre=1")


@app.get("/moderation/justificatif/{ident}")
def justificatif(request: Request, ident: int, db: Session = Depends(get_db)):
    """Pièce jointe d'une demande en cours : modérateurs seulement, toujours téléchargée, jamais ouverte dans la page."""
    if not membres.est_moderateur(membre_de(request)):
        raise HTTPException(403)
    r = db.get(Revendication, ident)
    if not r or not r.justificatif:
        raise HTTPException(404)
    ext = next(e for _, mime, e in revendications.SIGNATURES if mime == r.justificatif_type)
    return Response(r.justificatif, media_type=r.justificatif_type, headers={
        "Content-Disposition": f'attachment; filename="justificatif-{r.id}.{ext}"', "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store"})


@app.post("/moderation/revendication/{ident}")
async def moderer_revendication(request: Request, ident: int, db: Session = Depends(get_db)):
    v = await _formulaire(request)
    _moderateur_csrf(request, v.get("csrf", ""))
    r = db.scalar(select(Revendication).where(Revendication.id == ident).with_for_update(),
                  execution_options={"populate_existing": True})
    action, note = v.get("action"), v.get("note", "")[:1000]
    if not r or r.statut != "en_attente" or action not in ("accepter", "refuser"):
        raise HTTPException(404)
    if action == "refuser" and not note:
        raise HTTPException(422, "Indiquez le motif du refus : il est envoyé au demandeur.")
    el, envois = db.get(Element, r.element_id), []
    if action == "accepter":
        ancien = db.get(Etablissement, el.id)
        if ancien:  # changement de gestionnaire : les informations de l'ancien ne sont pas reprises
            envois += courriels.gestion_retiree(ancien, el.titre, SITE_URL, "un autre responsable de l’établissement a été vérifié.")
            db.delete(ancien)
            db.flush()
        db.add(Etablissement(element_id=el.id, membre_sub=r.membre_sub, membre_email=r.membre_email, membre_nom=r.membre_nom,
                             siret=r.siret, fonction=r.fonction, infos={}))
    r.statut = "acceptee" if action == "accepter" else "refusee"
    r.note_moderation, r.traite_le, r.justificatif = note or None, revendications.maintenant(), None
    db.commit()
    rep = _redirige(request, "/moderation")
    if courriels.actif():
        rep.background = BackgroundTask(courriels.envoyer_tout, envois + courriels.revendication_traitee(r, el.titre, SITE_URL))
    return rep


@app.post("/moderation/etablissement/{element_id}")
async def retirer_gestion(request: Request, element_id: int, db: Session = Depends(get_db)):
    v = await _formulaire(request)
    _moderateur_csrf(request, v.get("csrf", ""))
    e, motif = db.get(Etablissement, element_id), v.get("note", "")[:1000]
    if not e:
        raise HTTPException(404)
    if not motif:
        raise HTTPException(422, "Indiquez le motif : il est envoyé au gestionnaire.")
    envois = courriels.gestion_retiree(e, db.get(Element, element_id).titre, SITE_URL, motif)
    db.delete(e)
    db.commit()
    rep = _redirige(request, "/moderation")
    if courriels.actif():
        rep.background = BackgroundTask(courriels.envoyer_tout, envois)
    return rep


# --- « Actualités et vidéos du moment » (direct.py) : rien n'est enregistré --------------------------
def _page_direct(request: Request, db: Session, el: Element, membre: dict, status: int = 200, **contexte):
    r = _page(request, "direct.html", {"el": el, "adresse": url_fiche(el), "a_accepte": direct.a_accepte(db, membre["sub"]),
                                       "resultats": None, "erreur": direct.refus(db, membre["sub"]), **contexte}, status)
    r.headers["Cache-Control"] = "no-store"
    return r


def _fiche_directe(db: Session, element_id: int) -> Element:
    el = db.get(Element, element_id)
    if not el or el.type_slug not in TYPES_PAR_SLUG:
        raise HTTPException(404)
    return el


@app.get("/fiche/{element_id}/en-direct")
def en_direct(request: Request, element_id: int, db: Session = Depends(get_db)):
    el, membre = _fiche_directe(db, element_id), membre_de(request)
    if not membre:
        return _redirige(request, f"/connexion?suite=/fiche/{el.id}/en-direct")
    return _page_direct(request, db, el, membre)


@app.post("/fiche/{element_id}/en-direct")
async def en_direct_chercher(request: Request, element_id: int, db: Session = Depends(get_db)):
    el, membre = _fiche_directe(db, element_id), membre_de(request)
    if not membre:
        return _redirige(request, f"/connexion?suite=/fiche/{el.id}/en-direct")
    v = await _formulaire(request)
    _csrf(request, v)
    if not direct.a_accepte(db, membre["sub"]):
        if v.get("conditions") != "oui":
            return _page_direct(request, db, el, membre)
        direct.accepter(db, membre["sub"])
    if direct.refus(db, membre["sub"]):
        return _page_direct(request, db, el, membre, 429)
    base = os.environ.get("WEBALL_INES_API_URL", "http://ines-backend:8000").rstrip("/")
    resultats = await direct.chercher({"url": f"{base}/api/weball/en-direct", "headers": {"Authorization": f"Bearer {API_TOKEN}"}}, el.titre)
    if resultats is None:
        return _page_direct(request, db, el, membre, 503, erreur="La recherche ne répond pas pour le moment. Merci de réessayer plus tard.")
    direct.compter(db, membre["sub"])
    return _page_direct(request, db, el, membre, resultats=resultats, erreur=None)


@app.get("/conditions-utilisation")
def conditions_utilisation(request: Request):
    return templates.TemplateResponse(request, "conditions.html", {"version": direct.VERSION_CONDITIONS})


@app.get("/mentions-legales")
def mentions_legales(request: Request):
    return templates.TemplateResponse(request, "mentions_legales.html", {})


@app.get("/confidentialite")
def confidentialite(request: Request):
    return templates.TemplateResponse(request, "confidentialite.html", {})


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return f"User-agent: *\nDisallow: /recherche\nDisallow: /proposer\nDisallow: /mes-propositions\nDisallow: /moderation\nDisallow: /connexion\nDisallow: /revendiquer\nDisallow: /revendication\nDisallow: /etablissement\nDisallow: /fiche/\nSitemap: {SITE_URL}/sitemap.xml\n"


@app.get("/sitemap.xml")
def sitemap(db: Session = Depends(get_db)):
    urls = [f"{SITE_URL}/", f"{SITE_URL}/mentions-legales", f"{SITE_URL}/confidentialite", f"{SITE_URL}/conditions-utilisation"]
    for g in GROUPES:
        urls.append(f"{SITE_URL}/{g.slug}")
        urls += [f"{SITE_URL}/{g.slug}/{t.slug}" for t in g.types]
    for g in GROUPES:
        for t in g.types:
            comptes = comptes_categories(db, t.slug)
            urls += [f"{SITE_URL}/{g.slug}/{t.slug}/categorie/{c}" for c, n in comptes.items() if n]
    lignes = db.execute(select(Element.type_slug, Element.slug, Element.modifie_le)
                        .where(Element.type_slug.in_(TYPES_PAR_SLUG))).all()
    corps = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    corps += "".join(f"<url><loc>{SITE_URL}/{TYPES_PAR_SLUG[t][0].slug}/{t}/{sl}</loc>"
                     f"<lastmod>{m:%Y-%m-%d}</lastmod></url>" for t, sl, m in lignes)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{corps}</urlset>'
    return Response(xml, media_type="application/xml")


# --- Anciennes URL du site PHP (redirections permanentes) ---------------------------------

@app.get("/{type_slug}_detail")
def ancienne_fiche(type_slug: str, id: int = 0, db: Session = Depends(get_db)):
    if type_slug not in TYPES_PAR_SLUG:
        raise HTTPException(404)
    el = db.scalar(select(Element).where(Element.type_slug == type_slug, Element.source_id == id))
    if not el:
        raise HTTPException(404)
    return RedirectResponse(url_fiche(el), status_code=301)


@app.get("/{slug}")
def groupe_ou_ancien_type(request: Request, slug: str, db: Session = Depends(get_db)):
    if slug in TYPES_PAR_SLUG:  # ancienne URL /personnalite
        return RedirectResponse(f"/{TYPES_PAR_SLUG[slug][0].slug}/{slug}", status_code=301)
    groupe = GROUPES_PAR_SLUG.get(slug)
    if not groupe:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "groupe.html", {
        "groupe": groupe, "comptes": _comptes(db), "promesse": vitrine.PROMESSES[groupe.slug],
        "questions": vitrine.questions(groupe), "exemples": {t.slug: db.scalars(
            select(Element).where(Element.type_slug == t.slug).order_by(Element.cree_le.desc(), Element.id.desc()).limit(3)
        ).all() for t in groupe.types}})


@app.get("/{groupe_slug}/{type_slug}")
def liste(request: Request, groupe_slug: str, type_slug: str, genre: str = "", categorie: str = "",
          page: int = 1, tri: str = "nom", q: str = "", db: Session = Depends(get_db)):
    return _liste(request, groupe_slug, type_slug, genre, categorie, page, tri, q, db)


@app.get("/{groupe_slug}/{type_slug}/categorie/{rubrique}")
def liste_categorie(request: Request, groupe_slug: str, type_slug: str, rubrique: str, genre: str = "",
                    categorie: str = "", page: int = 1, tri: str = "nom", q: str = "", db: Session = Depends(get_db)):
    return _liste(request, groupe_slug, type_slug, genre, categorie, page, tri, q, db, rubrique=rubrique)


def sections_affiner(categories, chemin, par_categorie) -> list[dict]:
    """Barre « Affiner » : le niveau suivant de l'arbre (catégories du type, ou sous-catégories de la catégorie
    ouverte), chacun avec ses propres sous-catégories. Seules les branches qui ont des fiches apparaissent."""
    noeuds = chemin[-1].enfants if chemin else categories
    return [{"categorie": c, "enfants": [e for e in c.enfants if par_categorie.get(e.slug)]}
            for c in noeuds if par_categorie.get(c.slug)]


def _type_renomme(request: Request, type_slug: str):
    """Ancienne adresse d'un type renommé (/selection/boutique/…) → la nouvelle, en 301."""
    nouveau = TYPES_RENOMMES.get(type_slug)
    if not nouveau:
        return None
    morceaux = request.url.path.split("/")
    morceaux[2] = nouveau
    return RedirectResponse("/".join(morceaux) + (f"?{request.url.query}" if request.url.query else ""), status_code=301)


def _liste(request, groupe_slug, type_slug, genre, categorie, page, tri, q, db, rubrique=""):
    if (redirection := _type_renomme(request, type_slug)):
        return redirection
    found = groupe_et_type(groupe_slug, type_slug)
    if not found:
        raise HTTPException(404)
    groupe, type_el = found
    categories = ARBRE.get(type_slug, ())
    chemin = None
    if rubrique:
        chemin = arbre.chemin(categories, rubrique)
        if not chemin:
            raise HTTPException(404)
    if genre or categorie:  # anciens filtres par badge : la catégorie de l'arbre qui les remplace
        cible = slug_arbre_du_terme("categorie" if categorie else "genre", categorie or genre)
        if not arbre.chemin(categories, cible):
            raise HTTPException(404)
        return RedirectResponse(f"/{groupe.slug}/{type_el.slug}/categorie/{cible}", status_code=301)
    requete = select(Element).where(dans_type(type_slug))
    if chemin:
        requete = requete.where(Element.id.in_(
            select(element_categorie.c.element_id).where(element_categorie.c.type_slug == type_slug,
                                                         element_categorie.c.categorie_slug.in_(arbre.descendants(chemin[-1])))))
    actif = None
    q = q.strip()[:100]
    if q:
        motif = f"%{q}%"
        requete = requete.where(or_(Element.titre.ilike(motif), Element.sous_titre.ilike(motif),
                                    Element.description.ilike(motif)))
    total = db.scalar(select(func.count()).select_from(requete.subquery()))
    page = max(1, page)
    tri = tri if tri in TRIS else "nom"
    elements = db.scalars(requete.order_by(*TRIS[tri])
                          .offset((page - 1) * PAR_PAGE).limit(PAR_PAGE)).all()
    par_categorie = comptes_categories(db, type_slug)
    return templates.TemplateResponse(request, "liste.html", {
        "groupe": groupe, "type": type_el, "actif": actif, "elements": elements,
        "total": total, "page": page, "pages": max(1, -(-total // PAR_PAGE)), "tri": tri, "q": q,
        "total_type": _comptes(db).get(type_slug, 0),
        "jsonld": jsonld_liste(request, groupe, type_el, actif, elements, total, chemin),
        "categories": categories, "chemin": chemin, "par_categorie": par_categorie,
        "sections": sections_affiner(categories, chemin, par_categorie),
        "points": points_des_fiches(db, requete) if type_slug == "localite" else [],
    })


def jsonld_liste(request: Request, groupe, type_el, actif, elements, total, rubriques=None) -> list[dict]:
    """Page de collection : liste des fiches affichées et fil d'Ariane."""
    url = canonique(request)
    nom = f"{actif.nom} : {type_el.nom_pluriel}" if actif else type_el.nom_pluriel
    base = f"/{groupe.slug}/{type_el.slug}"
    chemin = [("Weball", "/"), (groupe.nom, f"/{groupe.slug}"), (type_el.nom_pluriel, base)]
    if rubriques:
        nom = f"{rubriques[-1].nom} : {type_el.nom_pluriel}"
        chemin += [(c.nom, f"{base}/categorie/{c.slug}") for c in rubriques]
    page = {"@context": "https://schema.org", "@type": "CollectionPage", "@id": url, "url": url, "name": nom,
            "description": type_el.description, "inLanguage": "fr",
            "mainEntity": {"@type": "ItemList", "numberOfItems": total, "itemListElement": [
                {"@type": "ListItem", "position": i, "url": f"{SITE_URL}{url_fiche(el)}", "name": el.titre}
                for i, el in enumerate(elements, start=1)]}}
    ariane = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": n, "item": f"{SITE_URL}{c}"} for i, (n, c) in enumerate(chemin, start=1)]}
    return [page, ariane]


TRIS = {"nom": (Element.titre,), "recent": (Element.cree_le.desc(), Element.id.desc())}


@app.get("/{groupe_slug}/{type_slug}/{slug}")
def fiche(request: Request, groupe_slug: str, type_slug: str, slug: str, db: Session = Depends(get_db)):
    if (redirection := _type_renomme(request, type_slug)):
        return redirection
    found = groupe_et_type(groupe_slug, type_slug)
    if not found:
        raise HTTPException(404)
    el = db.scalar(select(Element).where(Element.type_slug == type_slug, Element.slug == slug))
    if not el:
        # Fiche rangée aussi dans ce type : une seule URL, celle de son type principal.
        el = db.scalar(select(Element).where(Element.slug == slug, dans_type(type_slug)))
        if el and el.type_slug in TYPES_PAR_SLUG:
            return RedirectResponse(url_fiche(el), status_code=301)
        raise HTTPException(404)
    groupe, type_el = found
    return templates.TemplateResponse(request, "fiche.html", {
        "groupe": groupe, "type": type_el, "el": el, "vue": vue_fiche(type_slug, el.donnees, el.sous_titre, el.titre),
        "voisins": voisins(db, el), "jsonld": jsonld_fiche(el, groupe, type_el), "seo": seo_fiche(el, type_el),
        "rangements": rangements(db, el), "liens": liens_croises(db, el), "territoire": vue_territoire(db, el),
        "liens_faits": liens_des_faits(db, el), "credits": droits.credits_de(db, el),
        "etab": db.get(Etablissement, el.id), "revendicable": type_slug in revendications.TYPES, "JOURS": revendications.JOURS})


# Relation vue depuis l'autre fiche (propriété Wikidata → libellé inverse)
INVERSES = {"P50": "Auteur de", "P800": "Œuvre de", "P123": "Édite", "P127": "Possède", "P1830": "Appartient à",
            "P355": "Maison mère de", "P749": "Filiale", "P485": "Conserve les archives de", "P112": "A fondé",
            "P169": "Dirige", "P488": "Préside", "P1037": "Dirige", "P108": "Emploie", "P463": "Membres",
            "P69": "Anciens élèves", "P39": "Dirigeants et responsables", "P102": "Membres", "P26": "Conjoint de",
            "P40": "Parent de", "P166": "Décernée à", "P131": "Lieu de",
            # Couche de liaison (28/12/2026)
            "P19": "Lieu de naissance de", "P20": "Lieu de décès de", "P159": "Siège de", "P17": "Dans ce pays",
            "P61": "A inventé ou découvert", "P57": "A réalisé", "P170": "A créé", "P276": "S'y trouve",
            "P1027": "Décerne", "P6": "Dirige", "P36": "Chef-lieu de", "P150": "Fait partie de"}


def _wikidata_id():
    return Element.donnees["wikidata_id"].as_string()


def liens_croises(db: Session, el: Element) -> list[tuple[str, list[tuple[str, str | None]]]]:
    """« Liée à » : relations Wikidata de la fiche (vers une fiche Weball quand elle existe), puis
    relations inverses (les fiches qui citent celle-ci, ex. « Conserve les archives de Victor Hugo »)."""
    d = el.donnees or {}
    rels = [r for r in d.get("relations") or [] if isinstance(r, dict) and r.get("nom")]
    if (d.get("territoire") or {}).get("communes"):  # déjà dans le tableau « Communes et maires »
        rels = [r for r in rels if r.get("relation") != "commune"]
    if (d.get("territoire") or {}).get("lieux"):  # déjà dans « Quartiers et villages »
        rels = [r for r in rels if r.get("relation") != "quartier"]
    if (d.get("territoire") or {}).get("culture"):  # déjà dans « Culture et histoire »
        rels = [r for r in rels if r.get("relation") not in ("né ici", "œuvre liée", "monument")]
    qids = {r.get("qid") for r in rels if r.get("qid")}
    cibles = {e.donnees.get("wikidata_id"): e for e in db.scalars(select(Element).where(_wikidata_id().in_(qids)))
              if e.type_slug in TYPES_PAR_SLUG and e.id != el.id} if qids else {}
    groupes: dict[str, list] = {}
    for r in rels:
        rel = r.get("relation") or ""
        cible = cibles.get(r.get("qid"))
        groupes.setdefault(rel[:1].upper() + rel[1:], []).append((cible.titre if cible else r["nom"],
                                                                   url_fiche(cible) if cible else None))
    qid = d.get("wikidata_id")
    if qid:
        for e in db.scalars(select(Element).where(func.cast(Element.donnees, String).contains(f'"{qid}"'),
                                                  Element.id != el.id)):
            if e.type_slug not in TYPES_PAR_SLUG:
                continue
            for r in (e.donnees or {}).get("relations") or []:
                if isinstance(r, dict) and r.get("qid") == qid:
                    lib = INVERSES.get(r.get("propriete"), "Cité par")
                    if (e.titre, url_fiche(e)) not in groupes.setdefault(lib, []):
                        groupes[lib].append((e.titre, url_fiche(e)))
    # Fiches Weball en tête de chaque groupe
    return [(k, sorted(v, key=lambda x: x[1] is None)) for k, v in groupes.items()]


def liens_des_faits(db: Session, el: Element) -> dict[str, str]:
    """Valeur d'un fait (« Besançon ») → adresse de sa fiche, pour rendre cliquable le lieu de naissance, le siège…"""
    rels = {r["qid"]: r["nom"] for r in (el.donnees or {}).get("relations") or []
            if isinstance(r, dict) and r.get("qid") and r.get("nom")}
    if not rels:
        return {}
    return {rels[e.donnees["wikidata_id"]]: url_fiche(e)
            for e in db.scalars(select(Element).where(_wikidata_id().in_(rels)))
            if e.type_slug in TYPES_PAR_SLUG and e.id != el.id}


LIEUX = {"quartier": "Quartiers et villages", "alimentation": "Commerces alimentaires", "marche": "Marchés",
         "centre_commercial": "Centres commerciaux", "boutique": "Boutiques", "artisanat": "Artisanat et produits du terroir",
         "restaurant": "Restaurants", "restauration_rapide": "Restauration rapide", "cafe": "Cafés, bars et glaciers",
         "hotel": "Hôtels et auberges", "gite": "Gîtes et maisons d'hôtes", "camping": "Campings",
         "gare": "Gares routières, ferroviaires et de téléphérique", "aeroport": "Aéroports et aérodromes", "port": "Ports",
         "concession": "Concessions auto et moto", "garage": "Garages, pièces et contrôle technique",
         "station_service": "Stations-service et recharge", "location_vehicule": "Location de véhicules",
         "auto_ecole": "Auto-écoles", "pharmacie": "Pharmacies", "hopital": "Hôpitaux",
         "sante": "Cliniques, centres de santé et laboratoires", "ecole": "Établissements d'enseignement",
         "service": "Services publics", "salle": "Maisons de quartier et salles", "banque": "Banques",
         "zone_activite": "Zones d'activité et sites industriels", "office_tourisme": "Offices de tourisme",
         "culte": "Lieux de culte", "musee": "Musées et galeries", "spectacle": "Cinémas, théâtres et centres d'art",
         "nuit": "Discothèques et casinos", "patrimoine": "Patrimoine", "sport": "Équipements sportifs",
         "activite": "Activités et loisirs", "parc": "Parcs et jardins", "pique_nique": "Aires de pique-nique",
         "point_de_vue": "Sites et points de vue", "plage": "Plages", "cascade": "Cascades", "plan_eau": "Bassins et plans d'eau",
         "sommet": "Sommets et volcans", "grotte": "Grottes et cavernes", "cap": "Caps et pointes"}


CULTURE = {"personnalites": "Personnalités nées ici", "oeuvres": "Œuvres et médias liés", "monuments": "Monuments protégés"}


def _chiffre(x: dict) -> str:
    """19110.0, « € » → « 19 110 € » ; 36.4, « % » → « 36,4 % »."""
    v = float(x["valeur"])
    n = f"{v:,.0f}" if v.is_integer() else f"{v:,.1f}"
    return f"{n.replace(',', chr(0x202f)).replace('.', ',')} {x.get('unite') or ''}".strip()


def _lien_externe(url) -> str | None:
    return url if isinstance(url, str) and url.startswith("https://") else None


def vue_territoire(db: Session, el: Element) -> dict | None:
    """Communes, maires, lieux et entreprises d'un territoire (INES, app/services/territoire.py), et ses points de carte."""
    t = (el.donnees or {}).get("territoire")
    if not isinstance(t, dict):
        return None
    communes = [dict(c) for c in t.get("communes") or [] if isinstance(c, dict) and c.get("nom")]
    quartiers = (t.get("lieux") or {}).get("quartier") or []
    culture = t.get("culture") or {}
    qids = [c["qid"] for c in [*communes, *quartiers, *(x for v in culture.values() for x in v)] if c.get("qid")]
    fiches = {e.donnees["wikidata_id"]: url_fiche(e) for e in db.scalars(select(Element).where(_wikidata_id().in_(qids)))
              if e.type_slug in TYPES_PAR_SLUG} if qids else {}
    points = []
    for c in communes:
        c["fiche"] = fiches.get(c.get("qid"))
        if c.get("lat") is not None:
            points.append({"g": "Communes", "n": c["nom"], "a": c["lat"], "o": c["lon"], "u": c["fiche"]})
    lieux = []
    for cle, nom in LIEUX.items():
        liste = [{**x, "url": fiches.get(x.get("qid")) or _lien_externe(x.get("url"))} for x in (t.get("lieux") or {}).get(cle) or []
                 if isinstance(x, dict) and x.get("nom")]
        if liste:
            lieux.append((nom, liste, max(len(liste), (t.get("nombres") or {}).get(cle) or 0)))
            points += [{"g": nom, "n": x["nom"], "a": x["lat"], "o": x["lon"], "u": x["url"]} for x in liste]
    cultures = []
    for cle, nom in CULTURE.items():
        liste = [{**x, "fiche": fiches.get(x.get("qid"))} for x in culture.get(cle) or [] if isinstance(x, dict) and x.get("nom")]
        if liste:
            cultures.append((nom, liste, max(len(liste), (t.get("culture_nombres") or {}).get(cle) or 0)))
            points += [{"g": nom, "n": x["nom"], "a": x["lat"], "o": x["lon"],
                        "u": x["fiche"] or f"https://www.wikidata.org/wiki/{x['qid']}"} for x in liste if x.get("lat") is not None]
    return {"chiffres": [{**x, "texte": _chiffre(x)} for x in t.get("chiffres") or [] if x.get("valeur") is not None],
            "culture": cultures, "population": t.get("population"), "maire": t.get("maire"), "communes": communes, "lieux": lieux,
            "nombres": [(nom, t["nombres"][k]) for k, nom in LIEUX.items() if (t.get("nombres") or {}).get(k)],
            "entreprises": [{**x, "url": _lien_externe(x.get("url"))} for x in t.get("entreprises") or [] if x.get("nom")],
            "entreprises_total": t.get("entreprises_total") or len(t.get("entreprises") or []),
            "sources": [x for x in t.get("sources") or [] if _lien_externe(x.get("url"))], "points": points}


def points_des_fiches(db: Session, requete) -> list[dict]:
    """Points de la carte d'une liste : toutes les fiches situées, pas seulement celles de la page."""
    points = []
    for e in db.scalars(requete):
        if (p := position(e.donnees or {})) and e.type_slug in TYPES_PAR_SLUG:
            points.append({"g": "Fiches", "n": e.titre, "a": p[0], "o": p[1], "u": url_fiche(e)})
    return points


def rangements(db: Session, el: Element) -> list[tuple]:
    """Où la fiche est rangée : [(groupe, type, [chemin de catégories]), ...], type principal en tête."""
    types = [el.type_slug] + list(db.scalars(select(element_type.c.type_slug)
                                             .where(element_type.c.element_id == el.id)))
    cats = db.execute(select(element_categorie.c.type_slug, element_categorie.c.categorie_slug)
                      .where(element_categorie.c.element_id == el.id)).all()
    sortie = []
    for t in dict.fromkeys(types):
        if t not in TYPES_PAR_SLUG:
            continue
        g, ty = TYPES_PAR_SLUG[t]
        chemins = [c for c in (arbre.chemin(ARBRE.get(t, ()), cs) for tt, cs in cats if tt == t) if c]
        sortie.append((g, ty, chemins))
    return sortie


def _coupe(texte: str, n: int) -> str:
    texte = " ".join((texte or "").split())
    return texte if len(texte) <= n else texte[:n - 1].rsplit(" ", 1)[0].rstrip(",;:.") + "…"


def seo_fiche(el: Element, type_el) -> dict:
    """Titre (≈ 60 caractères) et description (≈ 155) écrits pour les résultats de recherche."""
    d = el.donnees or {}
    principale = categorie_principale(el)
    qualite = el.sous_titre or (principale.nom if principale else None)
    suffixe = {"personnalite": "biographie, dates, œuvres", "autorite": "coordonnées, dirigeants, chiffres clés"
               }.get(el.type_slug, type_el.nom.lower())
    titre = f"{el.titre} ({qualite}) : {suffixe}" if qualite else f"{el.titre} : {suffixe}"
    if len(titre) > 62:
        titre = f"{el.titre} : {suffixe}" if len(f"{el.titre} : {suffixe}") <= 62 else el.titre
    faits = []
    if el.type_slug == "personnalite":
        if d.get("date_naissance"):
            faits.append(f"naissance : {date_fr(d['date_naissance'])}" + (f" à {d['lieu_naissance']}" if d.get("lieu_naissance") else ""))
        if d.get("date_deces"):
            faits.append(f"décès : {date_fr(d['date_deces'])}" + (f" à {d['lieu_deces']}" if d.get("lieu_deces") else ""))
    else:
        lieu = ", ".join(str(d[k]) for k in ("ville", "pays") if d.get(k))
        if lieu:
            faits.append(lieu)
        if d.get("dirigeant"):
            faits.append(f"dirigeant : {d['dirigeant']}")
    tete = f"{el.titre}" + (f", {el.sous_titre.lower()}" if el.sous_titre else "") + (f" ({', '.join(faits)})" if faits else "") + ". "
    texte = d.get("resume") or el.description or type_el.description
    return {"titre": titre, "description": _coupe(tete + (texte or ""), 158)}


def voisins(db: Session, el: Element, n: int = 6) -> tuple:
    """Fiches de la même catégorie, la plus précise d'abord, puis en remontant l'arbre."""
    principale = categorie_principale(el)
    chemin = arbre.chemin(ARBRE.get(el.type_slug, ()), principale.slug) if principale else []
    for c in reversed(chemin or []):
        proches = db.scalars(select(Element).where(Element.id != el.id, Element.id.in_(
            select(element_categorie.c.element_id).where(element_categorie.c.type_slug == el.type_slug,
                                                         element_categorie.c.categorie_slug.in_(arbre.descendants(c)))))
                             .order_by(Element.titre).limit(n)).all()
        if proches:
            return c, proches
    return None, []


SCHEMA_TYPES = {"personnalite": "Person", "localite": "Place", "ecole": "EducationalOrganization",
                "autorite": "Organization", "entite": "Thing", "banque": "Organization", "marche": "Product",
                "media": "Organization", "enseigne": "Store", "publication": "CreativeWork",
                "formation": "Course", "plateforme": "WebSite", "reseau": "WebSite"}


def _image_absolue(image: str | None) -> str | None:
    return f"{SITE_URL}{image}" if image and image.startswith("/") else image_url(image)


def jsonld_fiche(el: Element, groupe, type_el) -> list[dict]:
    """Données structurées schema.org de la fiche et de son fil d'Ariane."""
    d = el.donnees or {}
    url = f"{SITE_URL}{url_fiche(el)}"
    chose = {"@context": "https://schema.org", "@type": SCHEMA_TYPES.get(el.type_slug, "Thing"),
             "@id": url, "url": url, "name": el.titre, "mainEntityOfPage": url,
             "dateModified": el.modifie_le.date().isoformat() if el.modifie_le else None}
    chose = {k: v for k, v in chose.items() if v}
    if el.description:
        chose["description"] = el.description[:500]
    if el.image:
        chose["image"] = _image_absolue(el.image)
    liens = [url for _, url in liens_reseaux(d, set())]
    if liens:
        chose["sameAs"] = liens
    if el.type_slug == "personnalite":
        for cle, prop in (("date_naissance", "birthDate"), ("date_deces", "deathDate")):
            if isinstance(d.get(cle), str) and re.fullmatch(r"\d{4}(-\d{2}){0,2}", d[cle]):
                chose[prop] = d[cle]  # ISO 8601 seulement (pas « 44 av. J.-C. »)
        for cle, prop in (("lieu_naissance", "birthPlace"), ("lieu_deces", "deathPlace")):
            if isinstance(d.get(cle), str) and d[cle]:
                chose[prop] = {"@type": "Place", "name": d[cle]}
        for cle, prop in (("nationalite", "nationality"), ("profession", "jobTitle"), ("distinctions", "award")):
            if isinstance(d.get(cle), str) and d[cle]:
                chose[prop] = d[cle]
    else:
        for cle, prop in (("date_creation_org", "foundingDate"), ("telephone", "telephone"), ("email", "email")):
            if isinstance(d.get(cle), str) and d[cle]:
                chose[prop] = d[cle]
        if el.image:
            chose["logo"] = _image_absolue(el.image)
        adresse = {k: d[c] for c, k in (("adresse", "streetAddress"), ("code_postal", "postalCode"),
                                         ("ville", "addressLocality"), ("region", "addressRegion"),
                                         ("pays", "addressCountry")) if isinstance(d.get(c), str) and d[c]}
        if adresse:
            chose["address"] = {"@type": "PostalAddress", **adresse}
        try:
            chose["geo"] = {"@type": "GeoCoordinates", "latitude": float(d["latitude"]), "longitude": float(d["longitude"])}
        except (KeyError, TypeError, ValueError):
            pass
    ariane = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": nom, "item": f"{SITE_URL}{chemin}"}
        for i, (nom, chemin) in enumerate([("Weball", "/"), (groupe.nom, f"/{groupe.slug}"),
                                           (type_el.nom_pluriel, f"/{groupe.slug}/{type_el.slug}"),
                                           (el.titre, url_fiche(el))], start=1)]}
    return [chose, ariane]
