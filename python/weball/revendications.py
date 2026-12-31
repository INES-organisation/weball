"""Revendication gratuite d'une fiche par son établissement : preuves, contrôle du SIRET, formulaire avec pièce jointe.

Parcours : demande (SIRET et fonction) → preuve (code envoyé à une adresse du site officiel, ou justificatif) →
relecture par un modérateur → gestion des coordonnées et des horaires. Ce que l'établissement écrit vit dans sa
propre table (`etablissement`) : INES ne l'écrase jamais, et le texte de la fiche n'est pas modifiable.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from email.message import Message
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException, Request
from sqlalchemy import and_, delete, or_

from .db import Revendication

# Types qui peuvent représenter un établissement. Jamais les personnalités ni les communes.
TYPES = ("autorite", "annuaire", "edifice", "plateforme", "banque", "reseau", "enseigne")
OUVERTES = ("a_prouver", "en_attente")
MAX_PAR_JOUR = 5        # demandes par membre et par 24 h, annulées comprises
CODE_MINUTES, CODE_ESSAIS, CODE_ENVOIS = 30, 5, 3
FICHIER_MAX = 5 * 1024 * 1024
SIGNATURES = ((b"%PDF-", "application/pdf", "pdf"), (b"\xff\xd8\xff", "image/jpeg", "jpg"), (b"\x89PNG\r\n\x1a\n", "image/png", "png"))
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
# Messageries grand public : une adresse chez elles ne prouve rien, même si le site officiel y est hébergé
MESSAGERIES = {"gmail.com", "googlemail.com", "outlook.com", "outlook.fr", "hotmail.com", "hotmail.fr", "live.com", "live.fr", "msn.com",
               "yahoo.com", "yahoo.fr", "icloud.com", "me.com", "orange.fr", "wanadoo.fr", "free.fr", "sfr.fr", "laposte.net", "bbox.fr",
               "proton.me", "protonmail.com", "aol.com", "gmx.fr", "gmx.com"}
REGISTRE = "https://recherche-entreprises.api.gouv.fr/search"


def maintenant() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def siret_valide(s: str) -> bool:
    """14 chiffres et clé de Luhn ; les établissements de La Poste (356 000 000) suivent leur propre règle."""
    if not re.fullmatch(r"[0-9]{14}", s) or not int(s):
        return False
    if s.startswith("356000000") and sum(map(int, s)) % 5 == 0:
        return True
    return sum(sum(divmod(int(c) * (1 + i % 2), 10)) for i, c in enumerate(reversed(s))) % 10 == 0


def domaine_du_site(site) -> str | None:
    """Domaine du site officiel, si une adresse e-mail à ce domaine peut servir de preuve."""
    hote = ((urlparse(site).hostname if isinstance(site, str) else None) or "").lower().removeprefix("www.")
    return hote if "." in hote and hote not in MESSAGERIES else None


def courriel_du_domaine(adresse: str, domaine: str | None) -> bool:
    m = re.fullmatch(r"[A-Za-z0-9._%+-]{1,64}@([A-Za-z0-9.-]{3,190})", adresse or "")
    if not m or not domaine:
        return False
    d = m.group(1).lower()
    return d == domaine or d.endswith("." + domaine)


def _empreinte(r: Revendication, code: str) -> str:
    from .membres import _SECRET
    return hmac.new(_SECRET, f"{r.id}:{r.courriel_pro}:{code}".encode(), hashlib.sha256).hexdigest()


def nouveau_code(r: Revendication) -> str:
    code = f"{secrets.randbelow(10 ** 6):06d}"
    r.code_empreinte, r.code_essais = _empreinte(r, code), 0
    r.code_expire = maintenant() + timedelta(minutes=CODE_MINUTES)
    r.code_envois = (r.code_envois or 0) + 1
    return code


def code_juste(r: Revendication, code: str) -> bool:
    """Compte l'essai ; faux si le code a expiré ou après CODE_ESSAIS essais."""
    if not r.code_empreinte or r.code_expire < maintenant() or r.code_essais >= CODE_ESSAIS:
        return False
    r.code_essais += 1
    return hmac.compare_digest(r.code_empreinte, _empreinte(r, re.sub(r"\s", "", code or "")))


def type_du_fichier(contenu: bytes) -> tuple[str, str] | None:
    return next(((mime, ext) for debut, mime, ext in SIGNATURES if contenu.startswith(debut)), None)


async def formulaire_avec_fichier(request: Request) -> tuple[dict[str, str], bytes]:
    """Champs et contenu du fichier « justificatif » d'un formulaire multipart/form-data, taille limitée à la lecture."""
    corps = bytearray()
    async for morceau in request.stream():
        corps += morceau
        if len(corps) > FICHIER_MAX + 64 * 1024:
            raise HTTPException(413, "Le justificatif doit faire 5 Mo au plus.")
    entete = Message()
    entete["Content-Type"] = request.headers.get("content-type", "")
    limite = entete.get_param("boundary")
    if entete.get_content_type() != "multipart/form-data" or not isinstance(limite, str):
        raise HTTPException(400, "Formulaire illisible.")
    champs, fichier = {}, b""
    for partie in (b"\r\n" + bytes(corps)).split(b"\r\n--" + limite.encode())[1:-1]:
        tete, _, contenu = partie.partition(b"\r\n\r\n")
        m = re.search(rb'name="([^"]*)"', tete)
        nom = m.group(1).decode("utf-8", "replace") if m else ""
        if nom == "justificatif":
            fichier = contenu
        elif nom:
            champs[nom] = contenu.decode("utf-8", "replace").strip()
    return champs, fichier


async def lire_registre(siret: str) -> dict | None:
    """Établissement au registre public des entreprises. {} s'il n'y est pas, None si le registre ne répond pas."""
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(REGISTRE, params={"q": siret, "per_page": 1})
            r.raise_for_status()
            resultats = r.json().get("results") or []
    except (httpx.HTTPError, ValueError):
        return None
    for e in resultats:
        for etab in [e.get("siege") or {}, *(e.get("matching_etablissements") or [])]:
            if etab.get("siret") == siret:
                return {"denomination": e.get("nom_complet"), "adresse": etab.get("adresse"),
                        "enseignes": etab.get("liste_enseignes") or None, "ouvert": etab.get("etat_administratif") == "A"}
    return {}


def effacer_anciennes(db) -> None:
    """Demandes jamais prouvées ou annulées : 30 jours. Demandes refusées : un an. Le justificatif, lui, est effacé
    dès la décision."""
    t = maintenant()
    db.execute(delete(Revendication).where(or_(
        and_(Revendication.statut.in_(("a_prouver", "annulee")), Revendication.cree_le < t - timedelta(days=30)),
        and_(Revendication.statut == "refusee", Revendication.traite_le < t - timedelta(days=365)))))
    db.commit()
