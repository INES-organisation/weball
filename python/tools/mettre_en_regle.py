"""Mise en règle des sources, une fois, après la mise en ligne : efface les résultats de moteurs de recherche et les
données YouTube périmées déjà enregistrés, puis lit les crédits des photos. Sauvegarder la base avant.

    python -m tools.mettre_en_regle             # essai : compte seulement
    python -m tools.mettre_en_regle --appliquer
"""
import sys

from weball import droits
from weball.db import Base, make_session_factory

if __name__ == "__main__":
    engine, Session = make_session_factory()
    Base.metadata.create_all(engine)
    appliquer = "--appliquer" in sys.argv
    with Session() as db:
        n = droits.nettoyer(db, moteurs=True, essai=not appliquer)
        print(f"{n} fiche(s) {'nettoyée(s)' if appliquer else 'à nettoyer (essai, rien de modifié)'}")
        if appliquer:
            print(f"{droits.completer_credits(db, maximum=100_000)} photo(s) lue(s) dans Wikimedia Commons")
