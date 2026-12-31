"""Vérifie l'import d'un export mysqldump et les pages principales, sur une base SQLite jetable."""
import os

os.environ["WEBALL_DATABASE_URL"] = "sqlite://"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from tools.import_mysql_dump import importer, parse_dump  # noqa: E402
from weball import main  # noqa: E402
from weball.db import Base, Element, element_categorie  # noqa: E402

DUMP = r"""
CREATE TABLE `personnalite_types` (
  `id` int(11) NOT NULL,
  `nom` varchar(100) NOT NULL,
  `slug` varchar(100) NOT NULL,
  `ordre` int(11) DEFAULT 0
) ENGINE=InnoDB;
INSERT INTO `personnalite_types` VALUES
(1,'Artiste','artiste',1);
CREATE TABLE `personnalite_categories` (
  `id` int(11) NOT NULL,
  `type_id` int(11) NOT NULL,
  `nom` varchar(100) NOT NULL,
  `slug` varchar(100) NOT NULL
) ENGINE=InnoDB;
INSERT INTO `personnalite_categories` VALUES
(7,1,'Peintre','peintre');
CREATE TABLE `personnalite` (
  `id` int(11) NOT NULL,
  `nom` varchar(255) NOT NULL,
  `prenom` varchar(255) NOT NULL,
  `biographie` text,
  `email` varchar(255),
  `citations` text,
  `date_deces` date,
  `type_id` int(11),
  `categories_ids` text
) ENGINE=InnoDB;
INSERT INTO `personnalite` VALUES
('1','Dupont','Jean',NULL,NULL,NULL,NULL,NULL,NULL),
('30','Kahlo','Frida','Peintre mexicaine, l\'une des plus célèbres.\nNée à Coyoacán.','frida@example.com','[\"Pies, para qué los quiero\"]','1954-07-13','1','[7]'),
('31','Kahlo','Frida',NULL,NULL,NULL,'0000-00-00',NULL,NULL);
CREATE TABLE `users` (
  `id` int(11) NOT NULL,
  `password` varchar(255)
) ENGINE=InnoDB;
INSERT INTO `users` VALUES (1,'secret');
CREATE TABLE `entite` (
  `id` int(11) NOT NULL,
  `nom` varchar(255) NOT NULL
) ENGINE=InnoDB;
INSERT INTO `entite` VALUES (1,'TechCorp Solutions');
"""


def _client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(engine, expire_on_commit=False)
    lignes = {t: r for t, r in parse_dump(DUMP).items() if t != "users"}
    with Session() as s:
        assert importer(lignes, s) == {"personnalite": 2}
    main.SessionLocal = Session
    return TestClient(main.app), Session


def test_import_et_pages():
    client, Session = _client()
    with Session() as s:
        frida = s.query(Element).filter_by(source_id=30).one()
        assert frida.slug == "frida-kahlo" and frida.titre == "Frida Kahlo"
        assert frida.description.startswith("Peintre mexicaine, l'une") and "\n" in frida.description
        assert "email" not in frida.donnees  # coordonnées privées jamais publiées
        assert frida.donnees["citations"] == ["Pies, para qué los quiero"]
        assert sorted(t.nom for t in frida.termes) == ["Artiste", "Peintre"]
        doublon = s.query(Element).filter_by(source_id=31).one()
        assert doublon.slug == "frida-kahlo-2" and "date_deces" not in doublon.donnees

    assert client.get("/").status_code == 200
    # Anciens filtres par badge : redirigés vers la catégorie de l'arbre qui les remplace
    r = client.get("/classeur/personnalite?genre=artiste", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/classeur/personnalite/categorie/arts-visuels"
    assert client.get("/classeur/personnalite?categorie=artiste-peintre").status_code == 404
    fiche = client.get("/classeur/personnalite/frida-kahlo").text
    assert "Pies, para qué los quiero" in fiche and "frida@example.com" not in fiche
    assert client.get("/registre/personnalite/frida-kahlo").status_code == 404  # mauvais groupe
    r = client.get("/personnalite_detail?id=30", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/classeur/personnalite/frida-kahlo"
    assert "Frida" in client.get("/recherche?q=kahlo").text


def test_synchro_ines():
    from weball.ines import charger_groupes, fusionner, noeuds_weball
    arbre = [{"id": "ines", "children": [{"id": "weball", "children": [{"id": "univers", "children": [
        {"id": "weball-classeur", "name": "Classeur INES", "color": "#123456", "children": [
            {"id": "weball-personnalite", "name": "Personnalité", "description": "Depuis INES"}]},
        {"id": "weball-inconnu", "name": "Ignoré"}]}]}]}]
    groupes = fusionner(noeuds_weball(arbre))
    classeur = groupes[0]
    assert (classeur.slug, classeur.nom, classeur.couleur) == ("classeur", "Classeur INES", "#3b5bdb")
    assert classeur.types[0].description == "Depuis INES"
    assert classeur.types[1].nom == "Autorité" and len(groupes) == 5  # le reste vient du catalogue
    assert charger_groupes("http://127.0.0.1:9", timeout=0.2)[0].nom == "Classeur"  # INES injoignable


def test_reparer_image_tronquee():
    from tools.import_mysql_dump import reparer_image
    base = "https://upload.wikimedia.org/wikipedia/commons/thumb/5/50/Napoleon.jpg"
    assert reparer_image(f"{base}/220px-Napol") == f"{base}/220px-Napoleon.jpg"
    assert reparer_image(f"{base}/220px-Napoleon.jpg") == f"{base}/220px-Napoleon.jpg"
    assert reparer_image("/photos/x.jpg") == "/photos/x.jpg"


def test_seo():
    client, _ = _client()
    fiche = client.get("/classeur/personnalite/frida-kahlo?utm_source=x").text
    assert '<link rel="canonical" href="https://weball.weballone.com/classeur/personnalite/frida-kahlo">' in fiche
    assert '"@type": "Person"' in fiche and '"deathDate": "1954-07-13"' in fiche and "BreadcrumbList" in fiche
    assert "13 juillet 1954" in fiche  # date affichée en français
    plan = client.get("/sitemap.xml").text
    assert "/classeur/personnalite/frida-kahlo</loc>" in plan and "/guide/campagne</loc>" in plan
    assert "Sitemap: https://weball.weballone.com/sitemap.xml" in client.get("/robots.txt").text


def test_reparer_texte_et_vignettes():
    from tools.import_mysql_dump import reparer_texte, resume_court
    from weball.fiches import image_url
    assert reparer_texte("80 895 employÃ©s") == "80 895 employés"
    assert reparer_texte("805 000 000 â‚¬") == "805 000 000 €"
    assert reparer_texte({"a": ["sociÃ©tÃ©"]}) == {"a": ["société"]}
    assert reparer_texte("Déjà correct, château, Âme") == "Déjà correct, château, Âme"
    assert reparer_texte("d\u2019Ã©tat\u202f: Ã\xa0 jour") == "d\u2019état\u202f: à jour"
    assert resume_court("Leader mondial.\n\n📍 Adresse: 2 rue X\n📞 Téléphone: 05") == "Leader mondial."
    base = "https://upload.wikimedia.org/wikipedia/commons/thumb/8/8d/Obama.jpg"
    assert image_url(f"{base}/220px-Obama.jpg") == f"{base}/250px-Obama.jpg"  # largeur non standard refusée
    assert image_url(f"{base}/330px-Obama.jpg") == f"{base}/330px-Obama.jpg"
    assert image_url("/photos/x.jpg") == "/photos/x.jpg"


def test_vue_fiches_detaillees():
    from weball.fiches import vue_fiche
    vue = vue_fiche("personnalite", {
        "date_naissance": "1856-07-10", "date_deces": "1943-01-07", "statut": "decede",
        "citations": ["Le présent est à eux"], "timeline": [{"annee": 1882, "evenement": "Moteur à induction"}],
        "reseaux_sociaux": {"twitter": "https://twitter.com/x"}, "wikipedia_url": "https://fr.wikipedia.org/wiki/T",
        "champ_inconnu": "gardé quand même"})
    assert ("Décès", "7 janvier 1943", "à 86 ans") in vue.faits and vue.statut == "Décédé"
    assert [s.ancre for s in vue.sections] == ["citations", "chronologie"]
    assert [n for n, _ in vue.boutons] == ["Wikipédia", "X (Twitter)"]
    assert ("Champ inconnu", "gardé quand même") in vue.encadres[0].lignes  # rien ne se perd
    vue = vue_fiche("autorite", {"adresse": "2 rond-point", "ville": "Blagnac", "latitude": 43.6, "longitude": 1.35,
                                 "missions": "Construire", "valeurs": "Innovation", "siret": "383 474 814",
                                 "chiffres_cles": [{"label": "Avions", "valeur": "661"}]})
    assert vue.carte == (43.6, 1.35)
    assert [s.ancre for s in vue.sections] == ["coordonnees", "missions", "chiffres"]
    assert vue.sections[1].complement == [("Valeurs", "Innovation")]
    assert vue.encadres[0].titre == "Informations légales"


def test_fiche_et_liste_enrichies():
    client, _ = _client()
    fiche = client.get("/classeur/personnalite/frida-kahlo").text
    assert 'class="citation"' in fiche and "Fiche ajoutée le" in fiche
    liste = client.get("/classeur/personnalite?q=frida&tri=recent").text
    assert "Frida Kahlo" in liste and "2 résultats" in liste and "Peintre mexicaine" in liste
    assert "Aucune fiche ne correspond" in client.get("/classeur/personnalite?q=zzz").text


def test_donnees_douteuses_et_wikidata():
    from tools.completer_wikidata import date_wikidata
    from weball.fiches import date_fr, vue_fiche
    assert date_wikidata({"time": "+1912-06-23T00:00:00Z", "precision": 11}) == "1912-06-23"
    assert date_wikidata({"time": "+1162-00-00T00:00:00Z", "precision": 9}) == "1162"
    assert date_wikidata({"time": "-0100-07-12T00:00:00Z", "precision": 11}) == "100 av. J.-C."
    assert date_fr("1972-05") == "mai 1972"
    # Né il y a plus de 110 ans sans date de décès : ni « Vivant » ni âge absurde
    vue = vue_fiche("personnalite", {"date_naissance": "1912-06-23", "statut": "vivant"})
    assert vue.statut is None and vue.faits[0] == ("Naissance", "23 juin 1912", None)
    vue = vue_fiche("personnalite", {"date_naissance": "100 av. J.-C.", "date_deces": "44 av. J.-C."})
    assert ("Décès", "44 av. J.-C.", "à environ 56 ans") in vue.faits
    # Le secteur déjà affiché en sous-titre n'est pas répété
    vue = vue_fiche("autorite", {"secteur": "banque", "ville": "Paris"}, "banque")
    assert [f[0] for f in vue.faits] == ["Siège"]


def test_seo_pages():
    client, _ = _client()
    fiche = client.get("/classeur/personnalite/frida-kahlo").text
    assert "biographie, dates, œuvres | Weball</title>" in fiche
    assert '"mainEntityOfPage"' in fiche and "/static/weball.css?v=" in fiche
    liste = client.get("/classeur/personnalite").text
    assert '"CollectionPage"' in liste and '"ItemList"' in liste and "noindex" not in liste
    assert "noindex" in client.get("/classeur/personnalite?q=frida").text
    assert "noindex" in client.get("/recherche?q=frida").text


def test_arbre_active_et_types_multiples():
    from tools.classer_fiches import classer
    from weball import arbre
    from weball.catalogue import GROUPES
    assert [g.slug for g in GROUPES] == ["classeur", "collection", "guide", "registre", "selection"]
    repli = arbre.depuis_repli()
    assert len(repli) == 25 and [c.nom for c in repli["entite"]][:2] == ["Animal", "Végétal"]
    assert [c.nom for c in arbre.chemin(repli["personnalite"], "politique-president")] == \
        ["Politique et gouvernance", "Politique", "Président"]
    # Format de l'API INES /api/active-matrix/tree : Classes > types > catégories (niveaux 3 à 5)
    ines = arbre.depuis_ines([{"slug": "classeur", "children": [{"slug": "entite", "children": [
        {"name": "Marin", "slug": "marin", "order_index": 2, "children": [{"name": "Cétacé", "order_index": 1}]},
        {"name": "Terrestre", "slug": "terrestre", "order_index": 1}]}]}])
    assert [c.slug for c in ines["entite"]] == ["terrestre", "marin"]
    assert [c.nom for c in arbre.chemin(ines["entite"], "cetace")] == ["Marin", "Cétacé"]
    assert arbre.descendants(ines["entite"][1]) == ["marin", "cetace"]

    client, Session = _client()
    with Session() as db:
        db.add(Element(type_slug="autorite", slug="musee-du-louvre", titre="Musée du Louvre", donnees={}))
        db.commit()
        assert classer(db) == 1
        db.commit()
    page = client.get("/classeur/autorite/categorie/etablissement-public").text
    assert "Musée du Louvre" in page and "Établissement public : autorités" in page
    assert "Musée du Louvre" in client.get("/collection/edifice/categorie/culture-loisirs").text
    r = client.get("/collection/edifice/musee-du-louvre", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/classeur/autorite/musee-du-louvre"
    fiche = client.get("/classeur/autorite/musee-du-louvre").text
    assert "Aussi dans" in fiche and "/collection/edifice/categorie/culture-loisirs" in fiche
    assert "noindex" in client.get("/classeur/entite/categorie/marin").text  # catégorie vide
    page = client.get("/classeur/autorite/categorie/institution-culturelle").text  # niveau 4
    assert "Musée du Louvre" in page
    assert client.get("/classeur/entite/categorie/inconnue").status_code == 404
    assert "/classeur/autorite/categorie/etablissement-public</loc>" in client.get("/sitemap.xml").text


def test_propositions_des_membres(monkeypatch):
    """Un membre WAO propose une fiche puis une correction ; un modérateur les publie."""
    from weball import membres
    from weball.db import Proposition, element_categorie
    monkeypatch.setenv("WEBALL_MODERATEURS", "modo-1")
    client, Session = _client()
    assert client.get("/proposer", follow_redirects=False).headers["location"].startswith("/connexion?suite=")
    assert client.get("/moderation", follow_redirects=False).status_code == 303

    def connecter(sub):
        from fastapi.responses import Response
        tmp = Response()
        membres.ecrire_session(tmp, {"membre": {"sub": sub, "email": f"{sub}@exemple.fr", "nom": sub}}, https=False)
        client.cookies.clear()
        client.cookies.set(membres.COOKIE, tmp.headers["set-cookie"].split(";")[0].split("=", 1)[1])
        r = client.get("/proposer")
        client.cookies.clear()
        client.cookies.set(membres.COOKIE, r.cookies[membres.COOKIE])  # session avec son jeton anti-CSRF
        return r.text.split('name="csrf" value="')[1].split('"')[0]

    csrf = connecter("membre-1")
    base = {"csrf": csrf, "type": "personnalite", "categorie": "artiste", "titre": "Ada Lovelace",
            "description": "Mathématicienne anglaise, autrice du premier programme informatique publié."}
    assert client.post("/proposer", data={**base, "description": "court"}).status_code == 422
    assert client.post("/proposer", data={**base, "csrf": "faux"}).status_code == 400
    assert client.post("/proposer", data={**base, "image": "javascript:alert(1)"}).status_code == 422
    r = client.post("/proposer", data=base, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/mes-propositions?merci=1"
    assert "En attente" in client.get("/mes-propositions").text
    assert client.get("/moderation").status_code == 403  # pas modérateur
    assert client.get("/classeur/personnalite/ada-lovelace").status_code == 404  # pas encore publiée

    csrf = connecter("modo-1")
    page = client.get("/moderation").text
    assert "Ada Lovelace" in page and "membre-1@exemple.fr" in page
    with Session() as db:
        pid = db.query(Proposition).one().id
    client.post(f"/moderation/{pid}", data={"csrf": csrf, "action": "accepter"})
    fiche = client.get("/classeur/personnalite/ada-lovelace").text
    assert "premier programme" in fiche and "membre-1" not in fiche
    with Session() as db:
        el = db.query(Element).filter_by(slug="ada-lovelace").one()
        assert db.execute(element_categorie.select()).first().categorie_slug == "artiste"
    # Correction d'une fiche existante : mêmes URL et slug, texte remplacé après validation
    csrf = connecter("membre-1")
    assert "Proposer une correction" in fiche
    client.post("/proposer", data={"csrf": csrf, "fiche": el.id, "titre": "Ada Lovelace",
                                   "description": "Mathématicienne et pionnière de l'informatique, née à Londres en 1815."})
    csrf = connecter("modo-1")
    with Session() as db:
        pid = db.query(Proposition).filter_by(statut="en_attente").one().id
    client.post(f"/moderation/{pid}", data={"csrf": csrf, "action": "refuser", "note": "Source ?"})
    assert "née à Londres" not in client.get("/classeur/personnalite/ada-lovelace").text
    csrf = connecter("membre-1")
    assert "Refusée" in client.get("/mes-propositions").text and "Source ?" in client.get("/mes-propositions").text


def test_entete_espaces_et_api(monkeypatch):
    """Boutons Connexion / Inscription, menu du compte, tableaux de bord membre et admin, API des fiches."""
    from fastapi.responses import Response
    from weball import membres
    monkeypatch.setenv("WEBALL_MODERATEURS", "modo-1")
    client, Session = _client()
    accueil = client.get("/").text
    assert 'class="lien-connexion"' in accueil and 'href="/inscription"' in accueil and "<details class=\"menu-compte\"" not in accueil
    monkeypatch.setenv("INES_OIDC_CLIENT_ID", "weball")
    monkeypatch.setenv("INES_OIDC_CLIENT_SECRET", "x")
    loc = client.get("/connexion?creer=1", follow_redirects=False).headers["location"]
    assert "prompt=create" in loc and "/authorize?" in loc
    assert client.get("/espace", follow_redirects=False).headers["location"] == "/connexion?suite=/espace"

    def connecter(sub):
        tmp = Response()
        membres.ecrire_session(tmp, {"membre": {"sub": sub, "email": f"{sub}@exemple.fr", "nom": "Ada Test"}}, https=False)
        client.cookies.clear()
        client.cookies.set(membres.COOKIE, tmp.headers["set-cookie"].split(";")[0].split("=", 1)[1])

    connecter("membre-1")
    page = client.get("/espace").text
    assert "Bonjour Ada" in page and "<details class=\"menu-compte\"" in page and "Administration" not in page
    assert client.get("/admin").status_code == 403
    connecter("modo-1")
    page = client.get("/admin").text
    assert "Tableau de bord" in page and "fiches publiées" in page
    assert 'href="/admin"' in client.get("/").text
    with Session() as db:
        db.add(Element(type_slug="personnalite", slug="ada", titre="Ada", donnees={}))
        db.commit()
    data = client.get("/api/fiches.json").json()
    f = next(x for x in data["fiches"] if x["titre"] == "Ada")
    assert f["groupe"]["slug"] == "classeur" and f["url"].endswith("/classeur/personnalite/ada") and f["fiche_ines"]


def test_import_depuis_ines(monkeypatch):
    """Un Item validé dans INES crée la fiche, puis la complète sans écraser ce qui existe."""
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    f = {"qid": "Q535", "title": "Victor Hugo", "type_slug": "personnalite", "categorie": "ecrivain-penseur",
         "description": "écrivain français", "resume": "Victor Hugo est un poète, dramaturge et romancier français.",
         "image": "https://commons.wikimedia.org/wiki/Special:FilePath/Victor_Hugo.jpg?width=600",
         "wikipedia_url": "https://fr.wikipedia.org/wiki/Victor_Hugo", "reseaux": {},
         "faits": {"date_naissance": "1802-02-26", "date_deces": "1885-05-22", "lieu_naissance": "Besançon",
                   "occupation": "dramaturge, romancier"},
         "relations": [{"propriete": "P485", "relation": "archives conservées à", "qid": "Q193563",
                        "nom": "Bibliothèque nationale de France"}],
         "sources": ["https://www.wikidata.org/wiki/Q535"]}
    assert client.post("/api/fiches/import", json=f).status_code == 401
    entete = {"Authorization": "Bearer jeton-test"}
    assert client.post("/api/fiches/import", json={**f, "type_slug": "inconnu"}, headers=entete).status_code == 422
    r = client.post("/api/fiches/import", json=f, headers=entete).json()
    assert r["cree"] and r["url"].endswith("/classeur/personnalite/victor-hugo")
    page = client.get("/classeur/personnalite/victor-hugo").text
    assert "poète, dramaturge" in page and "Liée à" in page and "Bibliothèque nationale de France" in page
    assert "Q535" not in page.split("<main")[1].split("</main>")[0] or "wikidata.org/wiki/Q535" in page
    assert "Victor Hugo" in client.get("/classeur/personnalite/categorie/ecrivain-penseur").text
    # Deuxième publication : même fiche ; créée par INES, elle suit INES
    r2 = client.post("/api/fiches/import", json={**f, "resume": "Autre texte", "faits": {**f["faits"], "nationalite": "France"}},
                     headers=entete).json()
    assert not r2["cree"] and r2["id"] == r["id"]
    page = client.get("/classeur/personnalite/victor-hugo").text
    assert "Autre texte" in page and "France" in page
    # Fiche de l'ancienne base : textes conservés, seuls les champs manquants sont ajoutés
    with Session() as db:
        db.add(Element(type_slug="personnalite", slug="marie-curie", titre="Marie Curie", description="Texte d'origine. " + "Physicienne et chimiste. " * 10,
                       donnees={"lieu_naissance": "Varsovie"}))
        db.commit()
    client.post("/api/fiches/import", headers=entete, json={**f, "qid": "Q7186", "title": "Marie Curie", "resume": "Autre",
                                                            "faits": {"lieu_naissance": "X", "nationalite": "Pologne"}})
    page = client.get("/classeur/personnalite/marie-curie").text
    assert "Texte d'origine." in page and "Varsovie" in page and "Pologne" in page and ">X<" not in page


def test_liens_croises_et_identification(monkeypatch):
    """Relations Wikidata cliquables vers les fiches existantes, et relations inverses."""
    from tools.identifier_wikidata import identifier
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    with Session() as db:
        db.add(Element(type_slug="autorite", slug="bnf", titre="Bibliothèque nationale de France",
                       donnees={"wikipedia_url": "https://fr.wikipedia.org/wiki/Biblioth%C3%A8que_nationale_de_France"}))
        db.add(Element(type_slug="autorite", slug="sans-wiki", titre="Sans article", donnees={}))
        db.commit()
        vus = []
        assert identifier(db, chercher=lambda t: vus.append(t) or {"id": "Q193563"}) == 1
        assert vus == ["Bibliothèque nationale de France"]
        assert identifier(db, chercher=lambda t: {"id": "Q1"}) == 0  # idempotent
    f = {"qid": "Q535", "title": "Victor Hugo", "type_slug": "personnalite", "resume": "Poète français, né en 1802.",
         "faits": {"occupation": "romancier"},
         "relations": [{"propriete": "P485", "relation": "archives conservées à", "qid": "Q193563",
                        "nom": "Bibliothèque nationale de France"},
                       {"propriete": "P463", "relation": "membre de", "qid": "Q161806", "nom": "Académie française"}]}
    entete = {"Authorization": "Bearer jeton-test"}
    client.post("/api/fiches/import", json=f, headers=entete)
    hugo = client.get("/classeur/personnalite/victor-hugo").text
    assert 'href="/classeur/autorite/bnf">Bibliothèque nationale de France</a>' in hugo and "Académie française" in hugo
    bnf = client.get("/classeur/autorite/bnf").text
    assert "Conserve les archives de" in bnf and 'href="/classeur/personnalite/victor-hugo">Victor Hugo</a>' in bnf
    # Fiche créée par INES : republier la met à jour (sous-titre corrigé)
    client.post("/api/fiches/import", json={**f, "faits": {"occupation": "poète"}}, headers=entete)
    assert "poète" in client.get("/classeur/personnalite/victor-hugo").text.split("<h1")[1][:600]
    assert client.get("/api/fiches.json").json()["fiches"][-1]["wikidata_id"] in ("Q535", "Q193563", None)


def test_import_veille_web(monkeypatch):
    """Montants et bases de référence venus d'INES ; les résultats de moteurs de recherche ne sont pas gardés."""
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    f = {"qid": "Q32055", "title": "Bernard Arnault", "type_slug": "personnalite", "faits": {"fortune": "143 milliards $ (2022)"},
         "actualites": [{"titre": "Visite à LVMH", "url": "https://b.fr/2", "source": "b.fr", "date": "2026-12-15"}],
         "videos": [{"titre": "Interview", "url": "https://www.youtube.com/watch?v=abc", "image": "https://i.ytimg.com/vi/abc/hqdefault.jpg",
                     "source": "youtube.com", "chaine": "BFM"}],
         "web": [{"titre": "Forbes", "url": "https://www.forbes.com/x", "source": "Forbes"}],
         "references": [{"nom": "Crunchbase", "url": "https://www.crunchbase.com/person/bernard-arnault"}]}
    assert client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"}).status_code == 200
    page = client.get("/classeur/personnalite/bernard-arnault").text
    for attendu in ("Ailleurs sur le web", "Crunchbase", "143 milliards $ (2022)", "Fortune"):
        assert attendu in page, attendu
    for refuse in ("Visite à LVMH", "i.ytimg.com/vi/abc", "forbes.com"):
        assert refuse not in page, refuse


def test_import_sources_complementaires(monkeypatch):
    """Biographie sourcée, registre officiel, pages du site, presse internationale, YouTube, publications."""
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    f = {"qid": "Q504998", "title": "LVMH", "type_slug": "autorite",
         "actualites": [{"titre": "A", "url": "https://a.fr/1", "source": "a.fr"}],
         "presse_internationale": [{"titre": "A", "url": "https://a.fr/1"}, {"titre": "Luxury giant", "url": "https://wwd.com/x",
                                                                             "source": "wwd.com", "langue": "English"}],
         "biographie": {"texte": "LVMH est un groupe français [1].\n\nIl réunit 75 maisons [2].", "sources": ["https://www.lvmh.com/"]},
         "entreprise_fr": {"siren": "775670417", "denomination": "LVMH MOET HENNESSY LOUIS VUITTON", "commune_siege": "Paris",
                           "finances": {"annee": "2025", "ca": 80807000000, "resultat_net": 11222000000},
                           "dirigeants": [{"nom": "Bernard Arnault", "qualite": "Président"}]},
         "site_officiel": {"pages": [{"titre": "Investisseurs", "url": "https://www.lvmh.com/en/investors"}]},
         "youtube": {"titre": "LVMH", "abonnes": "120000", "dernieres": [{"titre": "Défilé", "url": "https://www.youtube.com/watch?v=z",
                                                                          "image": "https://i.ytimg.com/vi/z/hqdefault.jpg"}]}}
    assert client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"}).status_code == 200
    page = client.get("/classeur/autorite/lvmh").text
    for attendu in ("Présentation détaillée", "Il réunit 75 maisons", "80,8 milliards € (2025)", "Bernard Arnault", "Président",
                    "Luxury giant", "Sur le site officiel", "Investisseurs", "Défilé", "120 000 abonnés",
                    "Sources de la présentation détaillée"):
        assert attendu in page, attendu
    assert page.count(">A<") <= 1  # l'article en double n'apparaît qu'une fois


def test_sources_presentation_lisibles():
    from weball.fiches import sources_lisibles
    s = sources_lisibles(["https://www.whitehouse.gov/people/donald-j-trump/", "https://example.com/"])
    assert s == [{"titre": "[1] Donald j trump", "url": "https://www.whitehouse.gov/people/donald-j-trump/"},
                 {"titre": "[2] Example.com", "url": "https://example.com/"}]


def test_categorie_en_tete_galerie_et_bouton_enrichir(monkeypatch):
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    f = {"qid": "Q76", "title": "Barack Obama", "type_slug": "personnalite", "categorie": "dirigeant-entrepreneur",
         "resume": "Barack Obama, né en 1961 à Honolulu, est un homme d'État américain. " * 5,
         "images": ["https://commons.wikimedia.org/wiki/Special:FilePath/Obama.jpg?width=600",
                    "https://commons.wikimedia.org/wiki/Special:FilePath/Obama2.jpg?width=600"]}
    with Session() as db:  # fiche de l'ancienne base au texte très court
        db.add(Element(type_slug="personnalite", slug="barack-obama", titre="Barack Obama", description="Président.",
                       donnees={"wikidata_id": "Q76"}))
        db.commit()
    cats = {c for c, _ in next((cs for g, ts in main._choix_types() for t, cs in ts if t.slug == "personnalite"), [])}
    if "dirigeant-entrepreneur" not in cats:
        f["categorie"] = sorted(cats)[0] if cats else None
    assert client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"}).status_code == 200
    page = client.get("/classeur/personnalite/barack-obama").text
    assert "homme d'État américain" in page and "Président.</p>" not in page  # texte court remplacé
    assert "Galerie photos" in page and "Obama2.jpg" in page
    assert '<div class="galerie portfolio">' in page and '<img src="https://commons.wikimedia.org/wiki/Special:FilePath/Obama2.jpg' in page
    if f["categorie"]:
        assert 'class="classement"' in page and 'niveau-active' in page
    assert "Enrichir la fiche avec INES" not in page  # réservé aux modérateurs
    assert client.post("/fiche/1/enrichir").status_code in (401, 403)


def test_galerie_moderee(monkeypatch):
    """Un modérateur retire une photo (elle ne revient pas à l'enrichissement suivant) et choisit la photo principale."""
    from fastapi.responses import Response

    from weball import membres
    monkeypatch.setenv("WEBALL_MODERATEURS", "modo-1")
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    photos = [f"https://commons.wikimedia.org/wiki/Special:FilePath/Eminem{i}.jpg?width=800" for i in range(3)]
    f = {"qid": "Q5608", "title": "Eminem", "type_slug": "personnalite", "image": photos[0], "images": photos}
    importer = lambda: client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"})
    r = importer()
    assert r.status_code == 200
    eid = r.json()["id"]
    page = client.get("/classeur/personnalite/eminem").text
    assert 'class="galerie portfolio"' in page and "data-visionneuse" in page and "width=1280" in page
    assert "✕ Retirer" not in page and "Fiche mise à jour le" in page
    assert client.post(f"/fiche/{eid}/galerie", data={"url": photos[1], "action": "retirer"}).status_code == 403

    tmp = Response()
    membres.ecrire_session(tmp, {"membre": {"sub": "modo-1", "email": "m@exemple.fr", "nom": "Modo"}, "csrf": "jeton-csrf"},
                           https=False)
    client.cookies.set(membres.COOKIE, tmp.headers["set-cookie"].split(";")[0].split("=", 1)[1])
    page = client.get("/classeur/personnalite/eminem").text
    assert "✕ Retirer" in page and 'value="jeton-csrf"' in page
    assert client.post(f"/fiche/{eid}/galerie", data={"url": photos[1], "action": "retirer", "csrf": "faux"}).status_code == 400
    r = client.post(f"/fiche/{eid}/galerie", data={"url": photos[1], "action": "retirer", "csrf": "jeton-csrf"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert "galerie=retiree" in r.headers["location"]
    client.post(f"/fiche/{eid}/galerie", data={"url": photos[2], "action": "principale", "csrf": "jeton-csrf"})
    assert importer().status_code == 200  # nouvel enrichissement par INES
    with Session() as db:
        el = db.get(Element, eid)
        assert el.donnees["galerie_photos"] == [photos[0], photos[2]] and el.image == photos[2]


def test_classement_sur_cinq_niveaux(monkeypatch):
    """INES range la fiche à sa place la plus précise ; l'ancienne forme (badges) y mène aussi."""
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    f = {"qid": "Q22686", "title": "Donald Trump", "type_slug": "personnalite", "categorie": "politique-gouvernance"}
    eid = client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"}).json()["id"]
    f["termes_choisis"] = [{"kind": "genre", "slug": "politique"}, {"kind": "categorie", "slug": "politique-president"}]
    f["categorie"] = None
    client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"})
    page = client.get("/classeur/personnalite/donald-trump").text
    fil = page[page.index('class="classement"'):page.index("</nav>", page.index('class="classement"'))]
    for nom in ("Politique et gouvernance", "Politique", "Président"):
        assert f">{nom}</a>" in fil
    f["categorie"] = "politique-gouvernance"  # une catégorie parente ne remplace pas la place plus précise
    client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"})
    with Session() as db:
        assert db.scalars(select(element_categorie.c.categorie_slug)
                          .where(element_categorie.c.element_id == eid)).all() == ["politique-president"]
        charge = main.charge_enrichissement(db, db.get(Element, eid))
        assert charge["categorie"] == "politique-president"
        assert {"slug": "politique-president", "nom": "Politique et gouvernance › Politique › Président"} in charge["categories"]
    liste = client.get("/classeur/personnalite/categorie/politique-gouvernance").text
    aside = liste[liste.index('class="filtres"'):liste.index("</aside>")]
    assert "dans Politique et gouvernance" in aside and '/categorie/politique">Politique</a>' in aside
    assert '/categorie/politique-president">Président</a>' in aside


def test_migrer_classement_des_badges():
    from tools.migrer_classement import migrer
    from weball.db import Terme
    client, Session = _client()
    with Session() as db:
        g = Terme(type_slug="personnalite", kind="genre", slug="activiste", nom="Activiste")
        el = Element(type_slug="personnalite", slug="greta-thunberg", titre="Greta Thunberg", termes=[g])
        db.add(el)
        db.flush()
        db.execute(element_categorie.insert().values(element_id=el.id, type_slug="personnalite",
                                                     categorie_slug="ecrivain-penseur"))
        r = migrer(db)
        assert r["inconnues"] == []
        assert db.scalars(select(element_categorie.c.categorie_slug)
                          .where(element_categorie.c.element_id == el.id)).all() == ["activiste"]


def test_types_secondaires_et_faits_par_type(monkeypatch):
    """INES propose les types secondaires et les faits propres au type (œuvre, espèce…) : affichés en « En bref »."""
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    f = {"qid": "Q25338", "title": "Le Petit Prince", "type_slug": "publication", "categorie": "livre",
         "types": ["publication", "media", "inconnu"],
         "faits": {"date_publication": "1943-04-06", "auteur": "Antoine de Saint-Exupéry", "genre": "conte"}}
    eid = client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"}).json()["id"]
    with Session() as db:
        from weball.db import element_type
        assert db.scalars(select(element_type.c.type_slug).where(element_type.c.element_id == eid)).all() == ["media"]
    page = client.get("/registre/publication/le-petit-prince").text
    assert "En bref" in page and "Antoine de Saint-Exupéry" in page and "Publication" in page and "1943" in page


def test_faits_lisibles():
    from weball.fiches import date_fr, nombre_fr, vue_fiche
    assert date_fr("-300") == "300 av. J.-C." and date_fr("1943-04-06") == "6 avril 1943"
    assert nombre_fr("2089752") == "2\u202f089\u202f752" and nombre_fr("environ 3000") == "environ 3000"
    vue = vue_fiche("discipline", {"sport": "judo", "pays_origine": "Japon", "population": "2089752"}, None, "Judo")
    bref = dict(next(e for e in vue.encadres if e.titre == "En bref").lignes)
    assert "Sport" not in bref and bref["Pays d'origine"] == "Japon" and bref["Population"] == "2\u202f089\u202f752"


def test_titre_de_fiche():
    assert main.titre_de_fiche("médecin", "carriere") == "Médecin"
    assert main.titre_de_fiche("avocat ou avocate", "carriere") == "Avocat"
    assert main.titre_de_fiche("homme ou femme politique", "personnalite") == "Homme ou femme politique"
    assert main.titre_de_fiche("iPhone", "marche") == "iPhone"


def test_boutique_devient_enseigne():
    client, _ = _client()
    r = client.get("/selection/boutique/minecraft?x=1", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/selection/enseigne/minecraft?x=1"
    r = client.get("/selection/boutique", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/selection/enseigne"
    assert client.get("/selection/enseigne").status_code == 200


def test_faits_sources_de_l_enquete_web(monkeypatch):
    """Fiche sans Wikidata (enquête web d'INES) : chaque fait renvoie à ses sources numérotées."""
    client, Session = _client()
    monkeypatch.setattr(main, "API_TOKEN", "jeton")
    f = {"title": "Sérénis", "type_slug": "enseigne", "description": "Boutique en ligne de bien-être",
         "resume": "Sérénis est une boutique en ligne [1].", "site_web": "https://serenis.example",
         "faits": {"date_creation": "2026", "siege": "Lille", "fondateurs": "MultiProShop"},
         "faits_sources": {"date_creation": {"sources": [1, 2], "confiance": 2}, "siege": {"sources": [2], "confiance": 1}},
         "sources_enquete": [{"n": 1, "titre": "Sérénis", "url": "https://serenis.example", "site": "serenis.example"},
                             {"n": 2, "titre": "Article", "url": "https://presse.example/a", "site": "presse.example"}]}
    r = client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton"})
    assert r.status_code == 200, r.text
    page = client.get(r.json()["url"].replace(main.SITE_URL, "")).text
    assert "Sources de la fiche" in page and "[2] Article" in page
    assert page.count('class="renvoi"') == 3  # création [1][2], siège [2]
    with Session() as s:
        el = s.get(main.Element, r.json()["id"])
        assert el.donnees["faits_sources"]["ville"]["sources"] == [2] and el.donnees["fondateurs"] == "MultiProShop"


def test_veille_historique_desaccords_et_tableau(monkeypatch):
    """Étape 3 : la veille note les faits qui changent ; les désaccords Wikidata / web vont aux modérateurs ;
    le tableau de bord /admin résume sources et veille."""
    import asyncio
    from datetime import datetime

    from fastapi.responses import Response
    from weball import membres, veille
    monkeypatch.setenv("WEBALL_MODERATEURS", "modo-1")
    monkeypatch.setattr(main, "API_TOKEN", "jeton")
    client, Session = _client()
    monkeypatch.setattr(main, "SessionLocal", Session)
    f = {"qid": "Q1", "title": "Fnac", "type_slug": "enseigne", "faits": {"nombre_magasins": "1 000", "pays": "France"},
         "faits_sources": {"nombre_magasins": {"sources": [1], "confiance": 1}},
         "sources_enquete": [{"n": 1, "titre": "Fnac", "url": "https://www.fnac.com/a", "site": "fnac.com"}]}
    r = client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton"})
    ident = r.json()["id"]

    async def ines_republie(db, el):  # INES enrichit : la fiche revient avec un chiffre à jour et un désaccord
        g = {**f, "faits": {"nombre_magasins": "1 484 (2025)", "pays": "France"},
             "contradictions": [{"cle": "date_creation", "wikidata": "1954", "web": "1957", "sources": [1]}]}
        assert client.post("/api/fiches/import", json=g, headers={"Authorization": "Bearer jeton"}).status_code == 200
    monkeypatch.setattr(main, "demander_enrichissement", ines_republie)

    with Session() as db:  # fiche tout juste importée : pas encore due
        assert veille.a_veiller(db, main.Element, ["enseigne"]) is None
        el = db.get(main.Element, ident)
        el.modifie_le = datetime(2020, 1, 1)
        db.commit()
    res = asyncio.run(veille.un_tour())
    assert res["etat"] == "ok" and res["changements"][0]["apres"] == "1 484 (2025)"
    with Session() as db:
        d = db.get(main.Element, ident).donnees
        assert d["veille_le"] and d["historique_veille"][0]["avant"] == "1 000"
        assert d["contradictions"][0]["cle"] == "date_creation_org"
        assert veille.a_veiller(db, main.Element, ["enseigne"]) is None  # vérifiée : plus due avant 30 jours
    url = r.json()["url"].replace(main.SITE_URL, "")
    page = client.get(url).text
    assert "Vérifiée sur le web le" in page and "Changements récents (1)" in page and "1 000 → 1 484 (2025)" in page
    assert "Wikidata et le web ne disent pas la même chose" not in page  # réservé aux modérateurs

    tmp = Response()
    membres.ecrire_session(tmp, {"membre": {"sub": "modo-1", "email": "m@exemple.fr", "nom": "Modo"}}, https=False)
    client.cookies.set(membres.COOKIE, tmp.headers["set-cookie"].split(";")[0].split("=", 1)[1])
    assert "Wikidata et le web ne disent pas la même chose" in client.get(url).text
    admin = client.get("/admin").text
    assert "Sources et veille" in admin and "fnac.com (1)" in admin and "1 000 → 1 484 (2025)" in admin
    assert "« 1954 » ou « 1957 »" in admin


def test_territoire_carte_et_faits_cliquables(monkeypatch):
    """Localité publiée par INES : communes, maires, lieux, carte ; le lieu de naissance mène à sa fiche."""
    monkeypatch.setattr(main, "API_TOKEN", "jeton")
    client, _ = _client()
    entete = {"Authorization": "Bearer jeton"}

    def publier(**f):
        r = client.post("/api/fiches/import", json=f, headers=entete)
        assert r.status_code == 200, r.text
        return r.json()["url"].replace(main.SITE_URL, "")
    assert "plan-points" not in client.get("/classeur/localite").text  # aucune fiche située : pas de carte
    denis = publier(qid="Q47045", title="Saint-Denis", type_slug="localite", coordonnees={"lat": -20.87, "lon": 55.44},
                    territoire={"niveau": "commune", "maire": "Anne Dupont", "population": 155634, "nombres": {"pharmacie": 900},
                                "lieux": {"quartier": [{"nom": "Le Chaudron", "qid": "Q9", "lat": -20.9, "lon": 55.4}], "pharmacie": [
                        {"nom": "</script><b>Pharmacie", "lat": -20.9, "lon": 55.4, "url": "javascript:alert(1)"}]}})
    ile = publier(qid="Q17070", title="La Réunion", type_slug="localite", coordonnees={"lat": -21.1, "lon": 55.5},
                  territoire={"niveau": "departement", "population": 889679, "nombres": {"restaurant": 954},
                              "communes": [{"nom": "Saint-Denis", "qid": "Q47045", "maire": "Anne Dupont", "population": 155634,
                                            "lat": -20.9, "lon": 55.4}, {"nom": "Salazie", "population": 7000}],
                              "sources": [{"nom": "Répertoire national des élus", "url": "https://www.data.gouv.fr/x"}]})
    page = client.get(ile).text
    assert f'<a href="{denis}">Saint-Denis</a>' in page and "Anne Dupont" in page and "889\u202f679" in page
    assert "Restaurants" in page and 'id="plan-points"' in page and "Répertoire national des élus" in page
    page = client.get(denis).text
    assert "Pharmacies (1 affichés sur 900)" in page and "Quartiers et villages (1)" in page and "javascript:" not in page and "</script><b>" not in page
    assert client.get("/classeur/localite").text.count('"g": "Fiches"') == 2
    hugo = publier(qid="Q535", title="Victor Hugo", type_slug="personnalite", faits={"lieu_naissance": "Saint-Denis"},
                   coordonnees={"lat": 1, "lon": 1}, relations=[{"propriete": "P19", "relation": "lieu de naissance",
                                                                 "qid": "Q47045", "nom": "Saint-Denis"}])
    page = client.get(hugo).text
    assert page.count(f'<a href="{denis}">Saint-Denis</a>') == 2  # le fait et « Liée à »
    assert "plan" not in page.split("<article")[1].split("</article>")[0]  # une personne n'est jamais située
    assert "Lieu de naissance de" in client.get(denis).text


def test_admin_pilote_la_boucle_dans_ines(monkeypatch):
    """/admin lit et écrit les réglages de la boucle dans INES, sans copie ; INES muet, la page s'affiche quand même."""
    import httpx
    from fastapi.responses import Response
    from weball import arbre, membres
    monkeypatch.setenv("WEBALL_MODERATEURS", "modo-1")
    monkeypatch.setattr(main, "API_TOKEN", "jeton")
    client, Session = _client()
    with Session() as db:
        db.add(Element(type_slug="localite", slug="ile", titre="Île", donnees={"wikidata_id": "Q1", "territoire": {
            "niveau": "departement", "population": 10, "communes": [{"nom": "A", "qid": "Q2", "maire": "M"}]}}))
        db.commit()

    def connecter(sub):
        tmp = Response()
        membres.ecrire_session(tmp, {"membre": {"sub": sub, "email": "m@exemple.fr", "nom": "Modo"}, "csrf": "jeton-csrf"}, https=False)
        client.cookies.clear()
        client.cookies.set(membres.COOKIE, tmp.headers["set-cookie"].split(";")[0].split("=", 1)[1])
    appels = []

    def lire(url, headers, params, timeout):
        assert headers == {"Authorization": "Bearer jeton"} and url.endswith("/api/weball/liaisons")
        return httpx.Response(200, json={"active": False, "par_jour": 20, "priorite": "Q17070", "aujourdhui": 3,
                                         "comptes": {"a_valider": 1}, "lignes": [{
                                             "qid": "Q5", "nom": "Le Chaudron", "description": "quartier", "type_slug": "localite",
                                             "raison": "À voir", "citations": 1, "weball_url": None,
                                             "cite_par": [{"qid": "Q1", "nom": "Saint-Denis", "relation": "quartier"}]}]})

    class Ines:
        def __init__(self, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass

        async def request(self, methode, url, headers, json):
            appels.append((methode, url.split("/liaisons")[1], json))
            return httpx.Response(409, json={"detail": "Fiche déjà créée"}) if url.endswith("Q6") else httpx.Response(200, json={})
    monkeypatch.setattr(main.httpx, "get", lire)
    monkeypatch.setattr(main.httpx, "AsyncClient", Ines)
    connecter("modo-1")
    page = client.get("/admin").text
    assert "À l’arrêt" in page and "Le Chaudron" in page and 'value="Q17070"' in page and ">Écarter<" in page
    assert "Fiches des communes (0/1)" in page  # complétude : ce qui manque au territoire

    def agir(**v):
        return client.post("/admin/liaisons", data={"csrf": "jeton-csrf", **v}, follow_redirects=False)
    assert agir(action="demarrer").status_code == 303
    agir(action="regler", par_jour="30", priorite="Q17070")
    agir(action="ecarter", qid="Q5")
    assert appels == [("PATCH", "", {"active": True}), ("PATCH", "", {"par_jour": 30, "priorite": "Q17070"}),
                      ("POST", "/Q5", {"action": "ecarter"})]
    assert "Fiche+d%C3%A9j%C3%A0" in agir(action="creer", qid="Q6").headers["location"]
    assert agir(action="regler", par_jour="999").status_code == 422
    assert agir(action="creer", qid="../relever").status_code == 422
    assert client.post("/admin/liaisons", data={"csrf": "faux", "action": "demarrer"}).status_code == 400
    connecter("membre-1")
    assert agir(action="demarrer").status_code == 403

    def panne(*a, **k):
        raise httpx.ConnectError("non")
    monkeypatch.setattr(main.httpx, "get", panne)
    connecter("modo-1")
    r = client.get("/admin")
    assert r.status_code == 200 and "INES ne répond pas" in r.text

    # L'arbre suit INES ; INES muet, l'arbre en service reste
    en_service = {"localite": ()}
    monkeypatch.setattr(arbre, "SOURCE", "ines")
    monkeypatch.setattr(arbre, "INES_API_URL", "")
    assert arbre.rafraichir(en_service) is False and en_service == {"localite": ()} and arbre.SOURCE == "ines"


def test_completude():
    from types import SimpleNamespace as N
    from weball import completude
    vide = N(type_slug="personnalite", titre="X", image=None, description=None, classements=[], donnees={})
    assert completude.score(vide)[0] == 0 and "Naissance" in completude.score(vide)[1]
    plein = N(type_slug="personnalite", titre="Y", image="x.jpg", description="a" * 700, classements=[1], donnees={
        "wikidata_id": "Q1", "sources": ["a", "b"], "relations": [{"qid": "Q2"}], "date_naissance": "1950", "nationalite": "France"})
    assert completude.score(plein, {"Q2"}) == (100, [])
    assert completude.score(plein)[1] == ["Liens vers d'autres fiches"]
    assert completude.tableau([vide, plein])["faibles"][0][2] is vide


def test_portrait_et_culture_d_un_territoire():
    client, Session = _client()
    with Session() as db:
        db.add(Element(type_slug="localite", slug="reunion", titre="La Réunion", donnees={"wikidata_id": "Q17070", "territoire": {
            "niveau": "departement", "chiffres": [{"nom": "Niveau de vie", "valeur": 19110.0, "unite": "€", "annee": "2023"},
                                                  {"nom": "Pauvreté", "valeur": 36.4, "unite": "%", "annee": "2023"}],
            "culture_nombres": {"personnalites": 117}, "culture": {"personnalites": [{"nom": "Roland Garros", "qid": "Q7", "description": "aviateur"}],
                        "monuments": [{"nom": "Villa Folio", "qid": "Q8", "lat": -21.0, "lon": 55.4}]}},
            "relations": [{"propriete": "~P19", "relation": "né ici", "qid": "Q7", "nom": "Roland Garros"}]}))
        db.add(Element(type_slug="personnalite", slug="garros", titre="Roland Garros", donnees={"wikidata_id": "Q7"}))
        db.commit()
        page = client.get(main.url_fiche(db.query(Element).filter_by(slug="reunion").one())).text
        garros = main.url_fiche(db.query(Element).filter_by(slug="garros").one())
    assert "19\u202f110 €" in page and "36,4 %" in page
    assert f'<a href="{garros}">Roland Garros</a>' in page and "Monuments protégés (1)" in page and "(les 1 plus connus sur 117)" in page
    assert page.count("Villa Folio") >= 2  # liste et carte


def test_office_devient_edifice():
    from sqlalchemy import insert, select

    from tools.renommer_office import renommer
    from weball.db import element_categorie, element_type
    client, Session = _client()
    with Session() as db:
        ritz = Element(type_slug="office", slug="hotel-ritz-paris", titre="Hôtel Ritz Paris", donnees={})
        ikea = Element(type_slug="enseigne", slug="ikea", titre="Ikea", donnees={})
        db.add_all([ritz, ikea])
        db.flush()
        db.execute(insert(element_categorie).values(element_id=ritz.id, type_slug="office", categorie_slug="hebergement-restauration"))
        db.execute(insert(element_type).values(element_id=ikea.id, type_slug="office"))
        assert renommer(db) == 1 and renommer(db) == 0
        assert not db.scalars(select(element_type.c.type_slug).where(element_type.c.element_id == ikea.id)).all()
        db.commit()
    assert "Hôtel Ritz Paris" in client.get("/collection/edifice/categorie/hebergement-restauration").text
    assert client.get("/collection/edifice/hotel-ritz-paris").status_code == 200
    assert client.get("/collection/office/hotel-ritz-paris", follow_redirects=False).status_code == 404  # sans redirection


def test_vitrine_accueil_et_groupes():
    """Le fil de l'accueil ne lie que des fiches existantes, et pas le Saint-Denis de métropole."""
    client, Session = _client()
    page = client.get("/").text
    assert "Je veux comprendre." in page and page.count('class="fil-nom') == 12
    assert '"/classeur/localite/' not in page
    with Session() as db:
        db.add(Element(type_slug="localite", slug="la-reunion", titre="La Réunion", donnees={}))
        db.add(Element(type_slug="localite", slug="saint-denis", titre="Saint-Denis", donnees={}))
        db.commit()
    page = client.get("/").text
    assert 'href="/classeur/localite/la-reunion"' in page and "/classeur/localite/saint-denis" not in page
    with Session() as db:
        db.add(Element(type_slug="localite", slug="saint-denis-2", titre="Saint-Denis",
                       donnees={"relations": [{"nom": "La Réunion", "qid": "Q17070"}]}))
        db.commit()
    assert 'href="/classeur/localite/saint-denis-2"' in client.get("/").text
    for g in main.GROUPES:
        page = client.get(f"/{g.slug}").text
        assert "FAQPage" in page and all(f'href="/{g.slug}/{t.slug}"' in page for t in g.types)
    assert 'class="recherche"' in client.get("/classeur/localite").text  # le reste du site garde son en-tête
    # Symbole de Weball : étoile à 12 pointes, l'ancienne à 10 pointes redirige
    assert client.get("/static/decagramme.svg", follow_redirects=False).headers["location"] == "/static/dodecagramme.svg"
    import re
    assert len(re.search(r'points="([^"]+)"', client.get("/static/dodecagramme.svg").text)[1].split()) == 12
    # Le petit logo (W et balle) dans l'en-tête, le symbole en pied de page
    for url, logo in (("/", "logo-clair.svg"), ("/classeur/localite", "logo.svg")):
        page = client.get(url).text
        assert f'/static/{logo}' in page.split("</header>")[0] and "/static/dodecagramme-clair.svg" in page.split("<footer")[1]
        # Pied de page : les 25 rubriques partout ; la colonne latérale partout sauf sur l'accueil
        pied = page.split("<footer")[1]
        assert all(f'href="/{g.slug}/{t.slug}"' in pied for g in main.GROUPES for t in g.types)
        # Connexion et inscription : uniquement dans l'en-tête
        assert page.count('href="/inscription"') == page.split("</header>")[0].count('href="/inscription"') == 1
        assert ('id="lateral"' in page) == (url != "/") == ('class="menu-ouvrir"' in page)
    colonne = client.get("/classeur/localite").text.split('id="lateral"')[1].split('class="lateral-voile"')[0]
    icones = client.get("/static/icones.svg").text
    assert all(f'href="/{g.slug}/{t.slug}"' in colonne and f'id="{t.slug}"' in icones for g in main.GROUPES for t in g.types)
    assert all(f'href="/{g.slug}"' not in colonne for g in main.GROUPES)
    assert "<h1>Localités" in client.get("/classeur/localite").text  # le menu ne doit pas écraser les variables des pages


def test_import_retire_ce_que_ines_retire(monkeypatch):
    """Un fait retiré dans INES quitte la fiche ; une panne ou une charge partielle n'efface rien."""
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    client, Session = _client()
    faits = {"date_creation": "1918", "siege": "France", "pays": "France", "secteur": "aviation"}
    f = {"qid": "Q2723467", "title": "Aéropostale", "type_slug": "autorite", "faits": faits,
         "presse_internationale": [{"titre": "Mode", "url": "https://wwd.com/x", "source": "wwd.com"}]}

    def importer(**plus):
        assert client.post("/api/fiches/import", json={**f, **plus}, headers={"Authorization": "Bearer jeton-test"}).status_code == 200
        with Session() as db:
            return dict(db.scalar(select(Element).where(Element.slug == "aeropostale")).donnees)

    ident = importer() and client.get("/api/fiches.json").json()["fiches"][0]["id"]
    sans_siege = {k: v for k, v in faits.items() if k != "siege"}
    # Pannes et charges partielles : rien ne disparaît
    assert importer(faits={}).get("ville") == "France"
    assert importer(faits={"pays": "France"}).get("ville") == "France"  # trois faits sur quatre d'un coup
    assert importer(qid=None, faits=sans_siege, weball_element_id=ident).get("ville") == "France"
    g = {k: v for k, v in f.items() if k != "presse_internationale"}
    client.post("/api/fiches/import", json=g, headers={"Authorization": "Bearer jeton-test"})
    assert importer(presse_internationale=[]).get("actualites")
    # Vrai retrait
    d = importer(faits=sans_siege, presse_internationale=None)
    assert "ville" not in d and "actualites" not in d and d["pays"] == "France" and d["date_creation_org"] == "1918"
    # Un fait qu'INES n'a jamais envoyé (ancienne enquête), ou qui vient de l'enquête web, reste sur la fiche
    with Session() as db:
        el = db.scalar(select(Element).where(Element.slug == "aeropostale"))
        el.donnees = {**el.donnees, "nom_officiel": "Compagnie générale aéropostale"}
        db.commit()
    assert importer(faits=sans_siege)["nom_officiel"] and importer(faits=sans_siege)["nom_officiel"]
    importer(faits={**sans_siege, "surnom": "La Ligne"}, faits_sources={"surnom": [1]})
    assert importer(faits=sans_siege)["surnom"] == "La Ligne"
    assert "faits_ines" not in client.get("/classeur/autorite/aeropostale").text
    # Fiche venue d'ailleurs (membre) : ses champs restent
    with Session() as db:
        el = db.scalar(select(Element).where(Element.slug == "aeropostale"))
        el.source_table, el.donnees = "membres", {**el.donnees, "ville": "Toulouse"}
        db.commit()
    assert importer(faits=sans_siege)["ville"] == "Toulouse"


def test_tenue_interne_jamais_affichee():
    """Photos retirées, désaccords et suivi interne ne deviennent pas des sections publiques de la fiche."""
    client, Session = _client()
    with Session() as db:
        db.add(Element(type_slug="personnalite", slug="x", titre="X", donnees={
            "photos_retirees": ["https://exemple.fr/retiree.jpg"], "image_choisie": True, "veille_erreur": "panne-interne",
            "contradictions": [{"cle": "surnom", "wikidata": "a", "web": "desaccord-interne"}], "faits_ines": ["surnom"]}))
        db.commit()
    page = client.get("/classeur/personnalite/x").text
    assert not any(m in page for m in ("retiree.jpg", "Image choisie", "panne-interne", "desaccord-interne", "Faits ines"))


def test_courriels_des_propositions(monkeypatch):
    """E-mails envoyés par INES (Brevo) : rien sans clé ; reçue, acceptée, refusée ; un échec ne bloque rien."""
    from types import SimpleNamespace
    import httpx
    from weball import courriels
    from weball.db import Proposition
    envois = []

    def post(url, json, headers, timeout):
        envois.append((url, json, headers))
        return httpx.Response(200, request=httpx.Request("POST", url))
    monkeypatch.setattr(courriels.httpx, "post", post)
    p = SimpleNamespace(titre="<b>Ada</b>", element_id=None, auteur_email="ada@exemple.fr", statut="refusee", note_moderation="Source ?")
    monkeypatch.delenv("INES_API_KEY", raising=False)
    courriels.envoyer_tout(courriels.proposition_recue(p, "https://w"))
    assert not envois
    monkeypatch.setenv("INES_API_KEY", "cle-test")
    monkeypatch.setenv("WEBALL_MODERATION_EMAIL", "modo@exemple.fr")
    courriels.envoyer_tout(courriels.proposition_recue(p, "https://w") + courriels.proposition_traitee(p, "https://w", None))
    assert [e[1]["to"] for e in envois] == ["ada@exemple.fr", "modo@exemple.fr", "ada@exemple.fr"]
    assert all(e[1]["site"] == "weball" and "<b>" not in e[1]["html"] and "from_address" not in e[1] for e in envois)
    assert envois[0][0].endswith("/api/v1/emails/transactional") and envois[0][2]["Authorization"] == "Bearer cle-test"
    assert "Source ?" in envois[2][1]["html"]

    # Par les pages : proposer, puis accepter ; INES en panne ne bloque pas la page
    client, Session = _client()
    monkeypatch.setattr(main.membres, "csrf_valide", lambda s, c: True)
    monkeypatch.setattr(main.membres, "est_moderateur", lambda m: True)
    monkeypatch.setattr(main, "membre_de", lambda r: {"sub": "m1", "email": "ada@exemple.fr", "nom": "Ada"})
    envois.clear()
    v = {"type": "personnalite", "titre": "Ada Lovelace", "description": "Mathématicienne, autrice du premier programme informatique."}
    assert client.post("/proposer", data=v, follow_redirects=False).status_code == 303
    assert [e[1]["template"] for e in envois] == ["proposition_recue", "moderation_alerte"]
    with Session() as db:
        pid = db.scalar(select(Proposition.id))
    client.post(f"/moderation/{pid}", data={"action": "accepter"}, follow_redirects=False)
    assert envois[-1][1]["template"] == "proposition_acceptee" and "/classeur/personnalite/ada-lovelace" in envois[-1][1]["html"]

    def panne(*a, **k):
        raise httpx.ConnectError("panne")
    monkeypatch.setattr(courriels.httpx, "post", panne)
    assert client.post("/proposer", data={**v, "titre": "Grace Hopper"}, follow_redirects=False).status_code == 303
