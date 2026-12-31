"""Revendication d'une fiche par son établissement, et droits des sources (moteurs de recherche, YouTube, photos)."""
import re
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from starlette.responses import Response

from test_weball import _client
from weball import courriels, droits, main, membres, revendications
from weball.db import CreditPhoto, Element, Etablissement, Revendication

SIRET = "73282932000074"  # exemple classique de clé de Luhn juste
PDF = b"%PDF-1.4\r\n--faux\r\n\r\n" + bytes(range(256)) * 20 + b"\r\n"


@pytest.fixture
def site(monkeypatch):
    client, Session = _client()
    monkeypatch.setenv("WEBALL_MODERATEURS", "modo")
    monkeypatch.setenv("INES_API_KEY", "cle")
    envois = []
    monkeypatch.setattr(courriels, "envoyer", lambda a, sujet, html, modele: envois.append((modele, a, sujet, html)))

    async def registre(siret):
        return {"denomination": "HOTEL DU TEST", "adresse": "1 rue du Test", "enseignes": None, "ouvert": True}
    monkeypatch.setattr(revendications, "lire_registre", registre)
    with Session() as db:
        db.add_all([Element(id=900, type_slug="autorite", slug="hotel", titre="Hôtel du Test", donnees={"site_web": "https://www.hotel-test.re/fr"}),
                    Element(id=901, type_slug="personnalite", slug="ada", titre="Ada", donnees={})])
        db.commit()

    def connecter(sub):
        tmp = Response()
        membres.ecrire_session(tmp, {"membre": {"sub": sub, "email": f"{sub}@exemple.fr", "nom": sub}, "csrf": "jeton"}, https=False)
        client.cookies.clear()
        client.cookies.set(membres.COOKIE, tmp.headers["set-cookie"].split(";")[0].split("=", 1)[1])

    def demander(fiche=900, fichier=None, **v):
        champs = {"csrf": "jeton", "siret": "732 829 320 00074", "fonction": "Gérante", "habilite": "oui", "preuve": "courriel",
                  "courriel_pro": "contact@hotel-test.re", **v}
        return client.post(f"/revendiquer/{fiche}", data=champs, files={"justificatif": ("k.pdf", fichier or b"")}, follow_redirects=False)
    return client, Session, connecter, demander, envois


def _poster(client, url, **v):
    return client.post(url, data={"csrf": "jeton", **v}, follow_redirects=False)


def test_regles_simples():
    assert revendications.siret_valide(SIRET) and not revendications.siret_valide("73282932000075")
    assert not revendications.siret_valide("0" * 14) and not revendications.siret_valide("7328293200007")
    ok = revendications.courriel_du_domaine
    assert revendications.domaine_du_site("https://www.Hotel-test.re/fr") == "hotel-test.re"
    assert ok("a@hotel-test.re", "hotel-test.re") and ok("a@pro.hotel-test.re", "hotel-test.re")
    assert not ok("a@autrehotel-test.re", "hotel-test.re") and not ok("a@hotel-test.re.pirate.com", "hotel-test.re")
    assert not ok("a@pirate.com\n@hotel-test.re", "hotel-test.re") and not ok("a@x.re", None)
    assert revendications.domaine_du_site("https://orange.fr/monsite") is None and revendications.domaine_du_site(None) is None


def test_parcours_par_courriel(site):
    client, Session, connecter, demander, envois = site
    page = client.get("/classeur/autorite/hotel").text
    assert "Votre établissement ?" in page and "/revendiquer/900" in page and "Vérifiée par" not in page
    assert "/revendiquer/" not in client.get("/classeur/personnalite/ada").text  # jamais une personnalité
    assert "/connexion?suite=/revendiquer/900" in client.get("/revendiquer/900", follow_redirects=False).headers["location"]
    connecter("gerante")
    assert client.get("/revendiquer/901").status_code == 404
    assert "@hotel-test.re" in client.get("/revendiquer/900").text
    # Refus : jeton, SIRET, domaine, habilitation
    assert demander(csrf="faux").status_code == 400
    for mauvais in ({"siret": "123"}, {"courriel_pro": "moi@gmail.com"}, {"habilite": ""}, {"preuve": ""}, {"fonction": ""}):
        assert demander(**mauvais).status_code == 422, mauvais
    r = demander()
    assert r.status_code == 303 and envois[-1][:2] == ("revendication_code", "contact@hotel-test.re")
    rid = int(r.headers["location"].rsplit("/", 1)[1])
    url, code = f"/revendication/{rid}", re.search(r"\d{6}", envois[-1][2]).group()
    assert demander().headers["location"] == "/revendiquer/900"  # une seule demande ouverte par fiche
    # Une autre personne ne voit pas la demande
    connecter("curieux")
    assert client.get(url).status_code == 404 and _poster(client, url, action="verifier", code=code).status_code == 404
    connecter("gerante")
    assert "etat=faux" in _poster(client, url, action="verifier", code=f"{(int(code) + 1) % 10**6:06d}").headers["location"]
    assert _poster(client, url, action="verifier", code=code).headers["location"] == url
    assert envois[-1][:2] == ("revendication_recue", "gerante@exemple.fr")
    assert "en cours de relecture" in client.get(url).text and "En relecture" in client.get("/espace").text
    # Pas encore gestionnaire, et pas modératrice
    assert client.get("/etablissement/900").status_code == 404
    assert _poster(client, f"/moderation/revendication/{rid}", action="accepter").status_code == 403
    connecter("modo")
    page = client.get("/moderation").text
    assert "HOTEL DU TEST" in page and "Code reçu à contact@hotel-test.re" in page
    assert _poster(client, f"/moderation/revendication/{rid}", action="refuser").status_code == 422  # motif obligatoire
    assert _poster(client, f"/moderation/revendication/{rid}", action="accepter").status_code == 303
    assert envois[-1][:2] == ("revendication_acceptee", "gerante@exemple.fr")
    # La gérante publie ses informations
    connecter("gerante")
    assert client.get("/etablissement/900").status_code == 200
    infos = dict(adresse="2 rue du Port\n97410 Saint-Pierre", telephone="0262 00 00 00", email="contact@hotel-test.re",
                 site_web="https://hotel-test.re", lundi="9 h à 18 h <b>")
    assert _poster(client, "/etablissement/900", **{**infos, "site_web": "javascript:alert(1)"}).status_code == 422
    assert _poster(client, "/etablissement/900", **{**infos, "email": "x\"onload=1@a.fr"}).status_code == 422
    assert _poster(client, "/etablissement/900", **infos).status_code == 303
    client.cookies.clear()
    page = client.get("/classeur/autorite/hotel").text
    assert "Informations fournies par l&#39;établissement" in page or "Informations fournies par l'établissement" in page
    assert "Vérifiée par" in page and "97410 Saint-Pierre" in page and "9 h à 18 h &lt;b&gt;" in page
    assert "gerante@exemple.fr" not in page and SIRET not in page and "Gérante" not in page


def test_informations_gardees_quand_ines_republie(site, monkeypatch):
    client, Session, *_ = site
    monkeypatch.setattr(main, "API_TOKEN", "jeton-test")
    with Session() as db:
        db.add(Etablissement(element_id=900, membre_sub="g", membre_email="g@x.fr", siret=SIRET, fonction="G",
                             infos={"telephone": "0262 11 11 11"}, infos_le=datetime(2027, 1, 1)))
        db.commit()
    f = {"title": "Hôtel du Test", "type_slug": "autorite", "weball_element_id": 900, "resume": "Texte INES. " * 30, "faits": {}}
    assert client.post("/api/fiches/import", json=f, headers={"Authorization": "Bearer jeton-test"}).json()["id"] == 900
    page = client.get("/classeur/autorite/hotel").text
    assert "0262 11 11 11" in page and "Texte INES." in page


def test_justificatif_litige_et_retrait(site):
    client, Session, connecter, demander, envois = site
    with Session() as db:
        db.add(Etablissement(element_id=900, membre_sub="ancien", membre_email="ancien@x.fr", siret=SIRET, fonction="G",
                             infos={"telephone": "0262 99 99 99"}, infos_le=datetime(2027, 1, 1)))
        db.commit()
    connecter("nouveau")
    assert demander(preuve="justificatif", fichier=b"<html>pas un pdf").status_code == 422
    assert demander(preuve="justificatif", fichier=b"%PDF-" + b"0" * (6 * 1024 * 1024)).status_code == 413
    rid = int(demander(preuve="justificatif", fichier=PDF).headers["location"].rsplit("/", 1)[1])
    assert {(e[0], e[1]) for e in envois} == {("revendication_recue", "nouveau@exemple.fr"), ("revendication_litige", "ancien@x.fr")}
    assert client.get(f"/moderation/justificatif/{rid}").status_code == 403
    connecter("modo")
    r = client.get(f"/moderation/justificatif/{rid}")
    assert r.content == PDF and r.headers["content-disposition"].startswith("attachment")
    assert "fiche déjà gérée par ancien@x.fr" in client.get("/moderation").text
    _poster(client, f"/moderation/revendication/{rid}", action="accepter")
    assert {e[0] for e in envois[-2:]} == {"gestion_retiree", "revendication_acceptee"}
    assert client.get(f"/moderation/justificatif/{rid}").status_code == 404  # effacé dès la décision
    assert "0262 99 99 99" not in client.get("/classeur/autorite/hotel").text
    with Session() as db:
        assert db.get(Etablissement, 900).membre_sub == "nouveau" and db.get(Revendication, rid).justificatif is None
    assert _poster(client, "/moderation/etablissement/900", note="Usurpation").status_code == 303
    assert envois[-1][:2] == ("gestion_retiree", "nouveau@exemple.fr")
    assert "Vérifiée par" not in client.get("/classeur/autorite/hotel").text


def test_code_limites_et_menage(site):
    client, Session, connecter, demander, envois = site
    connecter("g")
    rid = int(demander().headers["location"].rsplit("/", 1)[1])
    code = re.search(r"\d{6}", envois[-1][2]).group()
    for _ in range(revendications.CODE_ESSAIS):
        _poster(client, f"/revendication/{rid}", action="verifier", code="abc")
    _poster(client, f"/revendication/{rid}", action="verifier", code=code)  # bon code, mais trop d'essais
    for _ in range(5):
        _poster(client, f"/revendication/{rid}", action="renvoyer")
    assert len(envois) == revendications.CODE_ENVOIS
    with Session() as db:
        r = db.get(Revendication, rid)
        assert r.statut == "a_prouver"
        r.code_expire = revendications.maintenant() - timedelta(minutes=1)
        db.commit()
    _poster(client, f"/revendication/{rid}", action="verifier", code=re.search(r"\d{6}", envois[-1][2]).group())
    _poster(client, f"/revendication/{rid}", action="annuler")
    with Session() as db:
        r = db.get(Revendication, rid)
        assert r.statut == "annulee"
        revendications.effacer_anciennes(db)
        assert db.scalar(select(Revendication.id))
        r.cree_le -= timedelta(days=31)
        db.commit()
        revendications.effacer_anciennes(db)
        assert db.scalar(select(Revendication.id)) is None


def test_moteurs_et_youtube_effaces():
    client, Session = _client()
    vieux = {"titre": "Officielle", "url": "https://www.youtube.com/watch?v=1", "date": None, "image": "https://i.ytimg.com/vi/1/x.jpg", "plateforme": "X"}
    d = {"actualites": [{"titre": "Brave", "url": "https://a.fr", "date": None, "plateforme": "a.fr"},
                        {"titre": "Wikinews", "url": "https://fr.wikinews.org/wiki/A", "date": None, "plateforme": "wikinews.org"},
                        {"titre": "GDELT", "url": "https://b.fr", "date": None, "plateforme": "b.fr", "langue": None}],
         "videos": [vieux, {**vieux, "duree": "1:00"}, {"titre": "Ancien site", "url": "https://www.youtube.com/watch?v=2"}],
         "liens_web": [{"titre": "Brave", "url": "https://c.fr"}, {"titre": "VIAF", "url": "https://viaf.org/1", "base": True},
                       {"titre": "IMDb", "url": "https://www.imdb.com/name/nm1"}, {"titre": "IMDb", "url": "https://www.imdb.com/news/1"}],
         "chaine_youtube": "12 abonnés", "youtube_le": droits._maintenant().isoformat(timespec="seconds"),
         "historique_veille": [{"cle": "chaine_youtube"}, {"cle": "effectifs"}]}
    modifie = datetime(2026, 12, 1)
    with Session() as db:
        el = Element(type_slug="autorite", slug="x", titre="X", donnees=d, modifie_le=modifie)
        db.add(el)
        db.commit()
        assert droits.nettoyer(db, moteurs=True, essai=True) == 1
        assert droits.nettoyer(db, moteurs=True) == 1 and droits.nettoyer(db, moteurs=True) == 0  # rejouable
        db.refresh(el)
        assert [x["titre"] for x in el.donnees["actualites"]] == ["Wikinews", "GDELT"] and [x["titre"] for x in el.donnees["liens_web"]] == ["VIAF", "IMDb"]
        assert [x["titre"] for x in el.donnees["videos"]] == ["Officielle", "Ancien site"] and "chaine_youtube" in el.donnees
        assert el.donnees["historique_veille"] == [{"cle": "effectifs"}] and el.modifie_le == modifie
        el.donnees = {**el.donnees, "youtube_le": (droits._maintenant() - timedelta(days=29)).isoformat(timespec="seconds")}
        db.commit()
        droits.nettoyer(db)
        db.refresh(el)
        assert [x["titre"] for x in el.donnees["videos"]] == ["Ancien site"] and "chaine_youtube" not in el.donnees


def test_credits_des_photos():
    f = droits.fichier_commons
    assert f("https://commons.wikimedia.org/wiki/Special:FilePath/victor_Hugo%C3%A9.jpg?width=600") == "Victor Hugoé.jpg"
    assert f("https://upload.wikimedia.org/wikipedia/commons/thumb/5/50/Napoleon.jpg/330px-Napoleon.jpg") == "Napoleon.jpg"
    assert f("https://upload.wikimedia.org/wikipedia/fr/5/50/Logo.png") is None and f("/photos/x.jpg") is None
    client, Session = _client()

    def commons(req):
        return httpx.Response(200, json={"query": {
            "redirects": [{"from": "File:A.jpg", "to": "File:A2.jpg"}], "pages": [
                {"title": "File:A2.jpg", "imageinfo": [{"extmetadata": {
                    "Artist": {"value": '<a href="//x">Jean <b>Photo</b></a> &amp; <script>x</script>'}, "LicenseShortName": {"value": "CC BY-SA 4.0"},
                    "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0"}}}]},
                {"title": "File:B.jpg", "missing": True}]}})
    base = "https://commons.wikimedia.org/wiki/Special:FilePath/"
    with Session() as db:
        db.add(Element(type_slug="autorite", slug="x", titre="X", image="https://www.exemple.fr/logo.png",
                       donnees={"galerie_photos": [base + "A.jpg?width=800", base + "B.jpg?width=800"]}))
        db.commit()
        assert droits.completer_credits(db, client=httpx.Client(transport=httpx.MockTransport(commons))) == 2
        assert droits.completer_credits(db, client=httpx.Client(transport=httpx.MockTransport(commons))) == 0  # déjà lus
        assert db.get(CreditPhoto, "A.jpg").auteur == "Jean Photo & x"
    page = client.get("/classeur/autorite/x").text
    assert "Jean Photo &amp; x" in page and 'href="https://creativecommons.org/licenses/by-sa/4.0"' in page
    assert "https://commons.wikimedia.org/wiki/File:B.jpg" in page and ">exemple.fr</a>" in page


def test_pages_legales():
    client, _ = _client()
    page = client.get("/mentions-legales").text
    assert "TONY ALPHA 8.0" in page and "844 384 198" in page and "OVH" in page
    assert "API YouTube" in client.get("/confidentialite").text
    assert 'href="/mentions-legales"' in client.get("/").text and "/revendiquer" in client.get("/robots.txt").text


def test_lire_registre(monkeypatch):
    import asyncio
    reponse = {"results": [{"nom_complet": "TEST", "siege": {"siret": "1"}, "matching_etablissements": [
        {"siret": SIRET, "adresse": "1 rue", "etat_administratif": "F"}]}]}
    vrai = httpx.AsyncClient
    for corps, attendu in ((lambda r: httpx.Response(200, json=reponse), {"denomination": "TEST", "adresse": "1 rue", "enseignes": None, "ouvert": False}),
                           (lambda r: httpx.Response(200, json={"results": []}), {}), (lambda r: httpx.Response(503), None)):
        monkeypatch.setattr(revendications.httpx, "AsyncClient", lambda **k: vrai(transport=httpx.MockTransport(corps)))
        assert asyncio.run(revendications.lire_registre(SIRET)) == attendu
