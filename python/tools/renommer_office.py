"""Le type « Office » devient « Édifice » (décision d'Anthony, 29/12/2026) : déplace les fiches et leurs classements.

Les anciennes adresses disparaissent, sans redirection. Une enseigne (Ikea, Zara) perd son type secondaire :
une chaîne de magasins n'est pas un édifice. Idempotent : sans effet une fois fait.
    python -m tools.renommer_office [--url sqlite:///weball.db]
"""
import argparse

from sqlalchemy import delete, select, update

from weball.db import DATABASE_URL, Element, Proposition, element_categorie, element_type, make_session_factory


def renommer(db) -> int:
    """Renvoie le nombre de fiches déplacées."""
    enseignes = select(Element.id).where(Element.type_slug == "enseigne")
    enseignes = enseignes.union(select(element_type.c.element_id).where(element_type.c.type_slug == "enseigne"))
    db.execute(delete(element_type).where(element_type.c.type_slug == "office", element_type.c.element_id.in_(enseignes)))
    for table in (element_type, element_categorie):
        db.execute(update(table).where(table.c.type_slug == "office").values(type_slug="edifice"))
    db.execute(update(Proposition).where(Proposition.type_slug == "office").values(type_slug="edifice"))
    return db.execute(update(Element).where(Element.type_slug == "office").values(type_slug="edifice")).rowcount


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--url", default=DATABASE_URL)
    _, Session = make_session_factory(a.parse_args().url)
    with Session() as session:
        print(renommer(session), "fiches déplacées")
        session.commit()
