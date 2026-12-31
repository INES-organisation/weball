"""Actualités et vidéos du moment : membres, conditions acceptées, plafonds, et rien d'enregistré."""
from sqlalchemy import select

from test_revendications import _poster, site  # noqa: F401
from weball import direct
from weball.db import Element, MembreDirect

URL = "/fiche/900/en-direct"


def test_parcours(site, monkeypatch):  # noqa: F811
    client, Session, connecter, _, _ = site
    appels = []

    async def chercher(adresse, nom):
        appels.append(nom)
        return {"actualites": [{"titre": "Titre du jour", "url": "https://a.fr/1", "date": "2026-12-30"}], "videos": []}
    monkeypatch.setattr(direct, "chercher", chercher)
    monkeypatch.setattr(direct, "PAR_MEMBRE", 2)
    monkeypatch.setattr(direct, "PAR_JOUR", 3)
    assert "Se connecter pour les voir" in client.get("/classeur/autorite/hotel").text
    assert "/connexion?suite=" + URL in client.get(URL, follow_redirects=False).headers["location"]
    assert "/connexion" in _poster(client, URL, conditions="oui").headers["location"] and not appels
    connecter("a")
    assert client.post(URL, data={"csrf": "faux", "conditions": "oui"}).status_code == 400
    assert 'name="conditions"' in _poster(client, URL).text and not appels  # conditions pas encore acceptées
    r = _poster(client, URL, conditions="oui")
    assert "Titre du jour" in r.text and r.headers["cache-control"] == "no-store" and appels == ["Hôtel du Test"]
    assert _poster(client, URL).status_code == 200 and _poster(client, URL).status_code == 429  # 2 par membre
    connecter("b")
    assert _poster(client, URL, conditions="oui").status_code == 200 and _poster(client, URL).status_code == 429  # 3 pour le site
    assert len(appels) == 3
    with Session() as db:
        assert "Titre du jour" not in str(db.get(Element, 900).donnees)
        assert sorted(db.execute(select(MembreDirect.membre_sub, MembreDirect.nombre)).all()) == [("a", 2), ("b", 1)]
    monkeypatch.setattr(direct, "VERSION_CONDITIONS", "plus tard")
    monkeypatch.setattr(direct, "PAR_JOUR", 9)
    assert 'name="conditions"' in _poster(client, URL).text  # nouveau texte : à accepter de nouveau


def test_panne_non_comptee(site, monkeypatch):  # noqa: F811
    client, Session, connecter, _, _ = site

    async def panne(adresse, nom):
        return None
    monkeypatch.setattr(direct, "chercher", panne)
    connecter("a")
    assert _poster(client, URL, conditions="oui").status_code == 503
    with Session() as db:
        assert db.get(MembreDirect, "a").nombre == 0
    assert "Brave Search" in client.get("/conditions-utilisation").text
