"""« Actualités et vidéos du moment » : recherche en direct chez Brave, par INES, sans rien enregistrer.

Les conditions de Brave Search interdisent de garder ses résultats et demandent que chaque utilisateur soit lié par des
conditions d'utilisation : le bouton est réservé aux membres qui les ont acceptées. Weball ne garde que cette
acceptation et le nombre de recherches du jour. Une recherche coûte deux requêtes à Brave (environ 1 centime).

Variables (facultatives) : WEBALL_DIRECT_PAR_MEMBRE (5 par jour), WEBALL_DIRECT_PAR_JOUR (20 pour tout le site).
"""
import os
from datetime import UTC, date, datetime
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import MembreDirect

VERSION_CONDITIONS = "2026-12-31"  # à changer avec le texte de conditions.html : chacun devra accepter de nouveau
PAR_MEMBRE = int(os.environ.get("WEBALL_DIRECT_PAR_MEMBRE") or 5)
PAR_JOUR = int(os.environ.get("WEBALL_DIRECT_PAR_JOUR") or 20)


def aujourdhui() -> date:
    return datetime.now(UTC).date()


def a_accepte(db: Session, sub: str) -> bool:
    m = db.get(MembreDirect, sub)
    return bool(m and m.conditions == VERSION_CONDITIONS)


def accepter(db: Session, sub: str) -> None:
    m = db.get(MembreDirect, sub) or MembreDirect(membre_sub=sub, nombre=0)
    m.conditions, m.accepte_le = VERSION_CONDITIONS, datetime.now(UTC).replace(tzinfo=None)
    db.add(m)
    db.commit()


def refus(db: Session, sub: str) -> str | None:
    """Message si le plafond du jour est atteint."""
    m = db.get(MembreDirect, sub)
    if m and m.jour == aujourdhui() and m.nombre >= PAR_MEMBRE:
        return f"Vous avez fait vos {PAR_MEMBRE} recherches du jour. Revenez demain."
    if (db.scalar(select(func.sum(MembreDirect.nombre)).where(MembreDirect.jour == aujourdhui())) or 0) >= PAR_JOUR:
        return "Toutes les recherches du jour ont été utilisées sur Weball. Revenez demain."
    return None


def compter(db: Session, sub: str) -> None:
    m = db.get(MembreDirect, sub)
    m.nombre = m.nombre + 1 if m.jour == aujourdhui() else 1
    m.jour = aujourdhui()
    db.commit()


async def chercher(adresse: dict, nom: str) -> dict | None:
    """Résultats d'INES, dans la forme des listes de la fiche. None si la recherche n'a pas abouti."""
    try:
        async with httpx.AsyncClient(timeout=25) as c:
            r = await c.post(**adresse, json={"nom": nom})
        r.raise_for_status()
        d = r.json()
    except (httpx.HTTPError, ValueError):
        return None

    def propres(cle):
        return [x for x in d.get(cle) or [] if urlsplit(x.get("url") or "").scheme in ("http", "https")]
    # Seules les vignettes de YouTube sont affichées : les autres enverraient l'adresse IP du membre à Brave
    return {"actualites": propres("actualites"),
            "videos": [{**v, "image": v["image"] if str(v.get("image")).startswith("https://i.ytimg.com/") else None}
                       for v in propres("videos")]}
