"""Base de données : PostgreSQL `weball` en production, SQLite possible en local et en tests."""
import os
from datetime import UTC, date, datetime


from sqlalchemy import (JSON, Column, Date, DateTime, ForeignKey, Integer, LargeBinary, String, Table, Text,
                        UniqueConstraint, create_engine)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

def _maintenant():
    return datetime.now(UTC).replace(tzinfo=None)


DATABASE_URL = os.environ.get("WEBALL_DATABASE_URL", "postgresql+psycopg://weball@localhost/weball")


class Base(DeclarativeBase):
    pass


element_terme = Table(
    "element_terme", Base.metadata,
    Column("element_id", ForeignKey("element.id", ondelete="CASCADE"), primary_key=True),
    Column("terme_id", ForeignKey("terme.id", ondelete="CASCADE"), primary_key=True),
)


# Catégories de l'arbre ACTIVE (lu dans INES, voir arbre.py) : liées par slug, sans table
# des catégories, puisque l'arbre vit dans INES.
element_categorie = Table(
    "element_categorie", Base.metadata,
    Column("element_id", ForeignKey("element.id", ondelete="CASCADE"), primary_key=True),
    Column("type_slug", String(50), primary_key=True),
    Column("categorie_slug", String(120), primary_key=True, index=True),
)

# Une même fiche peut appartenir à plusieurs types (décision d'Anthony, 15/12/2026) :
# `element.type_slug` reste le type principal, qui fait l'URL ; les autres sont ici.
element_type = Table(
    "element_type", Base.metadata,
    Column("element_id", ForeignKey("element.id", ondelete="CASCADE"), primary_key=True),
    Column("type_slug", String(50), primary_key=True, index=True),
)


class Terme(Base):
    """Taxonomie propre à un type d'élément : genre (ex. Artiste) > catégorie (ex. Peintre)."""
    __tablename__ = "terme"
    __table_args__ = (UniqueConstraint("type_slug", "kind", "slug"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    type_slug: Mapped[str] = mapped_column(String(50), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # 'genre' | 'categorie'
    slug: Mapped[str] = mapped_column(String(120))
    nom: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    icone: Mapped[str | None] = mapped_column(String(50))
    ordre: Mapped[int] = mapped_column(Integer, default=0)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("terme.id", ondelete="CASCADE"))

    parent: Mapped["Terme | None"] = relationship(remote_side=[id], back_populates="enfants")
    enfants: Mapped[list["Terme"]] = relationship(back_populates="parent", order_by="Terme.ordre")


class Element(Base):
    """Un élément de l'annuaire, quel que soit son type (personnalité, autorité, enseigne...)."""
    __tablename__ = "element"
    __table_args__ = (UniqueConstraint("type_slug", "slug"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    type_slug: Mapped[str] = mapped_column(String(50), index=True)
    slug: Mapped[str] = mapped_column(String(200))
    titre: Mapped[str] = mapped_column(String(300))
    sous_titre: Mapped[str | None] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text)
    image: Mapped[str | None] = mapped_column(String(500))
    # Champs propres au type (dates, œuvres, citations, adresse...), clés d'origine du PHP.
    donnees: Mapped[dict] = mapped_column(JSON, default=dict)
    source_table: Mapped[str | None] = mapped_column(String(50))
    source_id: Mapped[int | None] = mapped_column(Integer)
    cree_le: Mapped[datetime] = mapped_column(DateTime, default=_maintenant)
    modifie_le: Mapped[datetime] = mapped_column(DateTime, default=_maintenant, onupdate=_maintenant)

    # Anciens badges du site PHP (genre › spécialité) : devenus les niveaux 4 et 5 de l'arbre ACTIVE (19/12/2026),
    # gardés pour mémoire mais plus affichés.
    termes: Mapped[list[Terme]] = relationship(secondary=element_terme, order_by=Terme.ordre)
    classements: Mapped[list["ElementCategorie"]] = relationship(viewonly=True, lazy="selectin")


class Proposition(Base):
    """Fiche proposée (ou correction signalée) par un membre WAO, publiée après validation."""
    __tablename__ = "proposition"

    id: Mapped[int] = mapped_column(primary_key=True)
    type_slug: Mapped[str] = mapped_column(String(50), index=True)
    categorie_slug: Mapped[str | None] = mapped_column(String(120))
    element_id: Mapped[int | None] = mapped_column(ForeignKey("element.id", ondelete="SET NULL"))  # correction ou fiche créée
    titre: Mapped[str] = mapped_column(String(300))
    sous_titre: Mapped[str | None] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text)
    image: Mapped[str | None] = mapped_column(String(500))
    site_web: Mapped[str | None] = mapped_column(String(500))
    wikipedia_url: Mapped[str | None] = mapped_column(String(500))
    # Identité INES du membre : jamais affichée publiquement.
    auteur_sub: Mapped[str] = mapped_column(String(64), index=True)
    auteur_email: Mapped[str] = mapped_column(String(320))
    auteur_nom: Mapped[str | None] = mapped_column(String(200))
    statut: Mapped[str] = mapped_column(String(20), default="en_attente", index=True)  # en_attente | acceptee | refusee
    note_moderation: Mapped[str | None] = mapped_column(Text)
    cree_le: Mapped[datetime] = mapped_column(DateTime, default=_maintenant)
    traite_le: Mapped[datetime | None] = mapped_column(DateTime)


class Revendication(Base):
    """Demande d'un établissement pour gérer sa fiche : preuve, puis relecture par un modérateur (revendications.py)."""
    __tablename__ = "revendication"

    id: Mapped[int] = mapped_column(primary_key=True)
    element_id: Mapped[int] = mapped_column(ForeignKey("element.id", ondelete="CASCADE"), index=True)
    # Identité INES du membre : jamais affichée publiquement.
    membre_sub: Mapped[str] = mapped_column(String(64), index=True)
    membre_email: Mapped[str] = mapped_column(String(320))
    membre_nom: Mapped[str | None] = mapped_column(String(200))
    siret: Mapped[str] = mapped_column(String(14))
    fonction: Mapped[str] = mapped_column(String(120))
    message: Mapped[str | None] = mapped_column(Text)
    registre: Mapped[dict | None] = mapped_column(JSON)  # ce que dit le registre public pour ce SIRET
    preuve: Mapped[str] = mapped_column(String(20))  # courriel | justificatif
    courriel_pro: Mapped[str | None] = mapped_column(String(320))
    courriel_verifie_le: Mapped[datetime | None] = mapped_column(DateTime)
    code_empreinte: Mapped[str | None] = mapped_column(String(64))
    code_expire: Mapped[datetime | None] = mapped_column(DateTime)
    code_essais: Mapped[int] = mapped_column(Integer, default=0)
    code_envois: Mapped[int] = mapped_column(Integer, default=0)
    justificatif: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)  # effacé dès la décision
    justificatif_type: Mapped[str | None] = mapped_column(String(40))
    # a_prouver | en_attente | acceptee | refusee | annulee
    statut: Mapped[str] = mapped_column(String(20), default="a_prouver", index=True)
    note_moderation: Mapped[str | None] = mapped_column(Text)
    cree_le: Mapped[datetime] = mapped_column(DateTime, default=_maintenant)
    traite_le: Mapped[datetime | None] = mapped_column(DateTime)


class Etablissement(Base):
    """Gestionnaire vérifié d'une fiche et ce qu'il y publie. Rangé à part de `element` : INES ne l'écrase jamais."""
    __tablename__ = "etablissement"

    element_id: Mapped[int] = mapped_column(ForeignKey("element.id", ondelete="CASCADE"), primary_key=True)
    membre_sub: Mapped[str] = mapped_column(String(64), index=True)
    membre_email: Mapped[str] = mapped_column(String(320))
    membre_nom: Mapped[str | None] = mapped_column(String(200))
    siret: Mapped[str] = mapped_column(String(14))
    fonction: Mapped[str] = mapped_column(String(120))
    verifie_le: Mapped[datetime] = mapped_column(DateTime, default=_maintenant)
    infos: Mapped[dict] = mapped_column(JSON, default=dict)  # adresse, telephone, email, site_web, horaires
    infos_le: Mapped[datetime | None] = mapped_column(DateTime)


class CreditPhoto(Base):
    """Auteur et licence d'une photo de Wikimedia Commons (droits.py), par nom de fichier."""
    __tablename__ = "credit_photo"

    fichier: Mapped[str] = mapped_column(String(255), primary_key=True)
    auteur: Mapped[str | None] = mapped_column(String(300))
    licence: Mapped[str | None] = mapped_column(String(120))
    licence_url: Mapped[str | None] = mapped_column(String(300))
    lu_le: Mapped[datetime] = mapped_column(DateTime, default=_maintenant)


class MembreDirect(Base):
    """Recherche en direct (direct.py) : conditions acceptées par le membre et nombre de recherches du jour.
    Ni la recherche ni ses résultats ne sont gardés."""
    __tablename__ = "membre_direct"

    membre_sub: Mapped[str] = mapped_column(String(64), primary_key=True)
    conditions: Mapped[str] = mapped_column(String(20))  # version acceptée
    accepte_le: Mapped[datetime] = mapped_column(DateTime)
    jour: Mapped[date | None] = mapped_column(Date)
    nombre: Mapped[int] = mapped_column(Integer, default=0)


def make_session_factory(url: str = DATABASE_URL):
    engine = create_engine(url, future=True)
    return engine, sessionmaker(engine, expire_on_commit=False)


class ElementCategorie(Base):
    """Lecture de `element_categorie` : où une fiche est rangée dans l'arbre ACTIVE."""
    __table__ = element_categorie
