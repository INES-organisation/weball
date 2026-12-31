"""E-mails de Weball, envoyés par INES (fournisseur : Brevo), comme DIGITA, MultiProShop et Tony Alpha.

Seulement des e-mails de service, liés à une proposition de fiche : reçue, acceptée ou refusée, et une alerte
à la modération. Aucun membre n'est ajouté à une liste de contacts.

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


def _page(titre: str, paragraphes: list[str], bouton: str, url: str) -> str:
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
        "d’une proposition de fiche faite sur Weball.</p></div></div>")


def proposition_recue(p, site: str) -> list[tuple[str, str, str, str]]:
    nature = "correction" if p.element_id else "fiche"
    envois = [(p.auteur_email, "Votre proposition est bien arrivée", _page(
        "Merci pour votre proposition.",
        [f"Nous avons bien reçu votre {nature} : « {p.titre} ».", "Elle est relue avant d’être publiée. Vous recevrez un e-mail dès qu’elle aura été traitée."],
        "Voir mes propositions", f"{site}/mes-propositions"), "proposition_recue")]
    for adresse in os.environ.get("WEBALL_MODERATION_EMAIL", "").split(","):
        if adresse.strip():
            envois.append((adresse.strip(), f"À relire : {p.titre}", _page(
                "Une proposition attend votre avis.", [f"« {p.titre} » ({nature}) vient d’être proposée."],
                "Ouvrir la modération", f"{site}/moderation"), "moderation_alerte"))
    return envois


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


def envoyer_tout(envois: list[tuple[str, str, str, str]]) -> None:
    for a, sujet, html, modele in envois:
        envoyer(a, sujet, html, modele)
