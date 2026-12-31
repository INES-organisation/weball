"""E-mails de Weball, envoyés par INES (fournisseur : Brevo), comme DIGITA, MultiProShop et Tony Alpha.

Seulement des e-mails de service, liés à une proposition de fiche ou à la revendication d'une fiche par son
établissement : reçue, acceptée ou refusée, code de vérification, et une alerte à la modération. Aucun membre n'est ajouté à une liste de contacts.

Variables : INES_API_KEY (sans elle, aucun e-mail ne part), WEBALL_INES_API_URL, MAIL_FROM (facultatif :
sinon l'expéditeur d'INES), WEBALL_MODERATION_EMAIL (facultatif : adresses alertées, séparées par des virgules).
Un échec d'envoi ne bloque jamais la page, et les adresses ne sont pas écrites dans les journaux.
"""
import logging
import os
from html import escape

import httpx

log = logging.getLogger("weball.courriels")


def actif() -> bool:
    return bool(os.environ.get("INES_API_KEY"))


def envoyer(a: str, sujet: str, html: str, modele: str) -> bool:
    if not actif() or not a:
        return False
    corps = {"to": a, "subject": sujet, "html": html, "from_name": "Weball", "site": "weball", "template": modele}
    if os.environ.get("MAIL_FROM"):
        corps["from_address"] = os.environ["MAIL_FROM"]
    base = os.environ.get("WEBALL_INES_API_URL", "http://ines-backend:8000").rstrip("/")
    try:
        httpx.post(f"{base}/api/v1/emails/transactional", json=corps, timeout=30,
                   headers={"Authorization": f"Bearer {os.environ['INES_API_KEY']}"}).raise_for_status()
        return True
    except httpx.HTTPStatusError as e:
        log.error("e-mail « %s » refusé par INES : %s", modele, e.response.status_code)
    except httpx.HTTPError as e:
        log.error("e-mail « %s » non envoyé : %s", modele, type(e).__name__)
    return False


def _page(titre: str, paragraphes: list[str], bouton: str, url: str,
          raison: str = "d’une proposition de fiche faite sur Weball") -> str:
    """Mise en page simple, lisible dans toutes les messageries. Les paragraphes sont du texte, échappé ici."""
    textes = "".join(f'<p style="margin:0 0 16px">{escape(p)}</p>' for p in paragraphes if p)
    return (
        '<div style="background:#eef2fb;padding:24px 12px;font:16px/1.6 Arial,sans-serif;color:#101a4d">'
        '<div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden">'
        '<div style="background:#2c4499;color:#ffffff;padding:18px 28px;font:bold 22px Georgia,serif">Weball</div>'
        f'<div style="padding:28px"><h1 style="margin:0 0 16px;font:bold 24px/1.25 Georgia,serif">{escape(titre)}</h1>{textes}'
        f'<p style="margin:24px 0 0"><a href="{escape(url)}" style="display:inline-block;background:#ff7a59;color:#101a4d;'
        f'font-weight:bold;text-decoration:none;padding:12px 22px;border-radius:999px">{escape(bouton)}</a></p></div>'
        '<p style="margin:0;padding:0 28px 24px;font-size:13px;color:#4a5380">Vous recevez cet e-mail à la suite '
        f"{escape(raison)}.</p></div></div>")


def proposition_recue(p, site: str) -> list[tuple[str, str, str, str]]:
    nature = "correction" if p.element_id else "fiche"
    envois = [(p.auteur_email, "Votre proposition est bien arrivée", _page(
        "Merci pour votre proposition.",
        [f"Nous avons bien reçu votre {nature} : « {p.titre} ».", "Elle est relue avant d’être publiée. Vous recevrez un e-mail dès qu’elle aura été traitée."],
        "Voir mes propositions", f"{site}/mes-propositions"), "proposition_recue")]
    return envois + _alertes(f"À relire : {p.titre}", _page(
        "Une proposition attend votre avis.", [f"« {p.titre} » ({nature}) vient d’être proposée."],
        "Ouvrir la modération", f"{site}/moderation"))


def _alertes(sujet: str, html: str) -> list[tuple[str, str, str, str]]:
    return [(a.strip(), sujet, html, "moderation_alerte")
            for a in os.environ.get("WEBALL_MODERATION_EMAIL", "").split(",") if a.strip()]


def proposition_traitee(p, site: str, url_fiche: str | None) -> list[tuple[str, str, str, str]]:
    if p.statut == "acceptee":
        return [(p.auteur_email, f"« {p.titre} » est en ligne", _page(
            "Votre proposition est publiée.", [f"« {p.titre} » est maintenant sur Weball. Merci pour votre contribution."],
            "Voir la fiche", f"{site}{url_fiche}"), "proposition_acceptee")]
    return [(p.auteur_email, "Votre proposition n’a pas été retenue", _page(
        "Votre proposition n’a pas été retenue.",
        [f"Nous avons relu « {p.titre} » et ne l’avons pas publiée.",
         f"Message de la modération : {p.note_moderation}" if p.note_moderation else "",
         "Vous pouvez la compléter et la proposer à nouveau."],
        "Proposer une fiche", f"{site}/proposer"), "proposition_refusee")]


REVENDICATION = "d’une demande de gestion de fiche faite sur Weball"


def revendication_code(r, titre: str, code: str, site: str) -> list[tuple[str, str, str, str]]:
    return [(r.courriel_pro, f"{code} : votre code Weball", _page(
        f"Votre code : {code}",
        [f"Une personne demande à gérer la fiche « {titre} » sur Weball, avec la fonction « {r.fonction} ».",
         "Si c’est bien vous, ou votre établissement, saisissez ce code sur la page de la demande. Il est valable 30 minutes.",
         "Si vous n’êtes pas au courant, ne transmettez ce code à personne : sans lui, la demande n’aboutit pas."],
        "Ouvrir la demande", f"{site}/revendication/{r.id}", REVENDICATION), "revendication_code")]


def revendication_recue(r, titre: str, site: str, gestionnaire: str | None) -> list[tuple[str, str, str, str]]:
    """Accusé de réception, alerte à la modération et, si la fiche est déjà gérée, avis au gestionnaire actuel."""
    envois = [(r.membre_email, "Votre demande est bien arrivée", _page(
        "Votre demande est en cours de relecture.",
        [f"Nous avons bien reçu votre demande de gestion de la fiche « {titre} ».",
         "Un modérateur vérifie chaque demande. Vous recevrez un e-mail dès qu’elle aura été traitée."],
        "Suivre ma demande", f"{site}/revendication/{r.id}", REVENDICATION), "revendication_recue")]
    if gestionnaire:
        envois.append((gestionnaire, f"Une autre personne demande à gérer « {titre} »", _page(
            "Votre fiche fait l’objet d’une autre demande.",
            [f"Une autre personne demande à gérer la fiche « {titre} ». Rien ne change pour l’instant : un modérateur examine la demande.",
             "Si votre établissement a changé de responsable, vous n’avez rien à faire. Sinon, écrivez-nous à contact@digita.buzz."],
            "Voir ma fiche", f"{site}/etablissement/{r.element_id}", REVENDICATION), "revendication_litige"))
    return envois + _alertes(f"Fiche à attribuer : {titre}", _page(
        "Une demande de gestion attend votre avis.",
        [f"Un établissement demande à gérer « {titre} »." + (" Cette fiche a déjà un gestionnaire." if gestionnaire else "")],
        "Ouvrir la modération", f"{site}/moderation", REVENDICATION))


def revendication_traitee(r, titre: str, site: str) -> list[tuple[str, str, str, str]]:
    if r.statut == "acceptee":
        return [(r.membre_email, f"Vous gérez la fiche « {titre} »", _page(
            "Votre fiche est vérifiée.",
            [f"Votre demande pour « {titre} » est acceptée. La fiche porte maintenant la mention « Vérifiée par l’établissement ».",
             "Vous pouvez y ajouter vos coordonnées et vos horaires, gratuitement."],
            "Compléter ma fiche", f"{site}/etablissement/{r.element_id}", REVENDICATION), "revendication_acceptee")]
    return [(r.membre_email, "Votre demande n’a pas été acceptée", _page(
        "Votre demande n’a pas été acceptée.",
        [f"Nous avons relu votre demande de gestion de la fiche « {titre} ».", f"Motif : {r.note_moderation}",
         "Vous pouvez faire une nouvelle demande avec une autre preuve."],
        "Refaire une demande", f"{site}/revendiquer/{r.element_id}", REVENDICATION), "revendication_refusee")]


def gestion_retiree(e, titre: str, site: str, motif: str) -> list[tuple[str, str, str, str]]:
    return [(e.membre_email, f"Vous ne gérez plus « {titre} »", _page(
        "Vous ne gérez plus cette fiche.", [f"La gestion de la fiche « {titre} » vous a été retirée.", f"Motif : {motif}"],
        "Refaire une demande", f"{site}/revendiquer/{e.element_id}", REVENDICATION), "gestion_retiree")]


def envoyer_tout(envois: list[tuple[str, str, str, str]]) -> None:
    for a, sujet, html, modele in envois:
        envoyer(a, sujet, html, modele)
