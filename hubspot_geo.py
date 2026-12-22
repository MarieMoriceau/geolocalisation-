"""
Lecture directe de HubSpot pour l'outil de géolocalisation (22/12/2026).

Remplace l'import des deux exports Pipedrive (organisations + contacts).
Les données HubSpot sont rangées sous les MÊMES noms de colonnes que les
anciens exports (« Organisation - Nom », « Personne - PORTABLE »…) : la
recherche de proximité et l'export Excel n'ont pas eu à changer.

Jeton : variable Render HUBSPOT_TOKEN (lecture sociétés + contacts).
Rien n'est jamais écrit dans HubSpot.

La synchronisation tourne en arrière-plan (lecture HubSpot + géocodage BAN,
une vingtaine de minutes la première fois). Tout est écrit sur le disque au
fur et à mesure (base_locale.py) : le serveur Render n'a que 512 Mo de mémoire.
Les adresses déjà géocodées ne sont pas renvoyées à la BAN, même si la mise à
jour précédente a été interrompue.
"""
import json
import os
import threading
import time
import traceback
from datetime import datetime, timezone

import pandas as pd
import requests

import base_locale as bl

API = "https://api.hubapi.com"
PAUSE = 0.11                    # reste sous 100 appels / 10 s
TAILLE_LOT_BAN = 5000
PAUSE_APRES_ERREUR_MIN = 30     # pas de relance immédiate après un échec
PAUSE_APRES_PLANTAGE_H = 6      # après 2 arrêts brutaux du serveur

# Colonne « façon export Pipedrive » -> propriétés HubSpot (la première remplie gagne)
ORG = {
    "Organisation - Nom": ["name"],
    "Organisation - ADRESSE VERIFIEE": ["adresse_verifiee"],
    "Organisation - NBR DE POSTES": ["nbr_de_postes"],
    "Organisation - SURFACE OCCUPEE": ["surface_occupee_a_garder", "surface_occupee"],
    "Organisation - TYPE DE CONTRAT": ["type_de_contrat"],
    "Organisation - OPERATEUR FLEX": ["operateur_flex"],
    "Organisation - ANNEE DEBUT DE BAIL": ["annee_debut_de_bail"],
    "Organisation - PROCHAINE ECHEANCE DE CONTRAT": ["prochaine_echeance_de_contrat"],
    "Organisation - Date de fin de PROCHAINE ECHEANCE DE CONTRAT": ["date_de_fin_de_prochaine_echeance_de_contrat"],
    "Organisation - Profil LinkedIn": ["linkedin", "url_linkedin", "linkedin_company_page"],
}
PERS = {
    "Personne - Civilité": ["salutation"],
    "Personne - Prénom": ["firstname"],
    "Personne - Nom de famille": ["lastname"],
    "Personne - FONCTION INTITULE": ["jobtitle"],
    "Personne - E-mail - Travail": ["email"],
    "Personne - E-mail - Domicile": ["e_mail___domicile"],
    "Personne - E-mail - Autre": ["e_mail___autre"],
    "Personne - PORTABLE": ["mobilephone"],
    "Personne - Téléphone - Travail": ["phone"],
    "Personne - Téléphone - Mobile": ["telephone_portable_2"],
    "Personne - Téléphone - Domicile": ["telephone___domicile"],
    "Personne - Téléphone - Autre": ["telephone___autre"],
    "Personne - URL LINK": ["hs_linkedin_url"],
    "Personne - STATUT LINKEDIN": ["statut_linkedin"],
}

ETAT = {"en_cours": False, "etape": "", "erreur": "", "fin": ""}
_verrou = threading.Lock()


def configure():
    return bool(os.environ.get("HUBSPOT_TOKEN", "").strip())


def _txt(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _get(s, chemin, params):
    for essai in range(6):
        try:
            r = s.get(API + chemin, params=params, timeout=60)
        except requests.RequestException as e:
            if essai < 5:
                time.sleep(2 + 2 * essai)
                continue
            raise RuntimeError(f"HubSpot injoignable : {e}") from e
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 + 2 * essai)
            continue
        if r.status_code == 401:
            raise RuntimeError("HubSpot refuse le jeton (401) : vérifiez HUBSPOT_TOKEN sur Render.")
        if r.status_code == 403:
            raise RuntimeError("HubSpot refuse l'accès (403) : il manque un droit de lecture (sociétés ou contacts).")
        r.raise_for_status()
        return r.json()
    raise RuntimeError("HubSpot a atteint sa limite de requêtes, réessayez plus tard.")


def _pages(s, objet, props, associations=None, etape=""):
    apres, n = None, 0
    while True:
        params = {"limit": 100, "properties": ",".join(props), "archived": "false"}
        if associations:
            params["associations"] = associations
        if apres:
            params["after"] = apres
        d = _get(s, f"/crm/v3/objects/{objet}", params)
        for o in d.get("results") or []:
            n += 1
            yield o
        ETAT["etape"] = f"{etape} : " + f"{n:,}".replace(",", " ") + " lus…"
        apres = ((d.get("paging") or {}).get("next") or {}).get("after")
        if not apres:
            return
        time.sleep(PAUSE)


def _valeur(p, noms):
    for nom in noms:
        v = _txt(p.get(nom))
        if v is not None:
            return v
    return None


COLS_SOCIETES = ["Organisation - ID", "Organisation - Adresse"] + list(ORG) + bl.GEO
COLS_CONTACTS = ["Personne - ID", "Organisation - ID"] + list(PERS)


def lire_societes(s):
    """Une société à la fois (générateur)."""
    props = ["address", "address2", "zip", "city"] + [n for noms in ORG.values() for n in noms]
    for o in _pages(s, "companies", props, etape="HubSpot, sociétés"):
        p = o.get("properties") or {}
        rue = ", ".join(x for x in (_txt(p.get("address")), _txt(p.get("address2"))) if x)
        ville = " ".join(x for x in (_txt(p.get("zip")), _txt(p.get("city"))) if x)
        ligne = {"Organisation - ID": str(o["id"]),
                 "Organisation - Adresse": ", ".join(x for x in (rue, ville) if x) or None}
        for col, noms in ORG.items():
            ligne[col] = _valeur(p, noms)
        yield ligne


def _societe_principale(o):
    liens = (((o.get("associations") or {}).get("companies") or {}).get("results")) or []
    for l in liens:
        if l.get("type") == "contact_to_company":
            return str(l.get("id"))
    return str(liens[0].get("id")) if liens else None


def lire_contacts(s):
    """Un contact à la fois (générateur)."""
    props = [n for noms in PERS.values() for n in noms]
    for o in _pages(s, "contacts", props, associations="companies", etape="HubSpot, contacts"):
        p = o.get("properties") or {}
        ligne = {"Personne - ID": str(o["id"]), "Organisation - ID": _societe_principale(o)}
        for col, noms in PERS.items():
            ligne[col] = _valeur(p, noms)
        yield ligne


def _ecrire(base, table, lignes):
    lot, n = [], 0
    for l in lignes:
        lot.append(l)
        n += 1
        if len(lot) >= 500:
            base.ajouter(table, lot)
            lot = []
    base.ajouter(table, lot)
    return n


def _geocoder(base, chemin_geo, geocode_batch):
    """Envoie à la BAN les seules adresses inconnues, par lots enregistrés un à un."""
    db = bl.ouvrir_geocodage(chemin_geo)
    try:
        adresses = bl.adresses_a_geocoder(db, base.tmp)
        total = len(adresses)
        for debut in range(0, total, TAILLE_LOT_BAN):
            lot = adresses[debut:debut + TAILLE_LOT_BAN]
            ETAT["etape"] = "Géocodage BAN : " + f"{debut:,} / {total:,}".replace(",", " ") + " adresses…"
            envoi = pd.DataFrame({"id": [str(i) for i in range(len(lot))],
                                  "adresse_clean": [x.replace(", France", "").strip() for x in lot]})
            res = geocode_batch(envoi)
            res = res.astype(object).where(res.notna(), None)
            lignes = []
            for r in res.to_dict("records"):
                lignes.append((lot[int(r["id"])], r.get("latitude"), r.get("longitude"), r.get("result_score"),
                               r.get("result_label"), bl.texte_id(r.get("result_postcode")),
                               r.get("result_city"), r.get("result_type")))
            bl.noter_geocodage(db, lignes)
    finally:
        db.close()
    return total


# ─── Suivi des essais : évite la boucle « plantage, redémarrage, relance » ──
def _lire_essai(chemins):
    try:
        with open(chemins["essai"]) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _ecrire_essai(chemins, essai):
    os.makedirs(os.path.dirname(chemins["essai"]), exist_ok=True)
    with open(chemins["essai"], "w") as f:
        json.dump(essai, f)


def attente(chemins):
    """'' si une mise à jour automatique peut partir, sinon la raison d'attendre."""
    e = _lire_essai(chemins)
    if e.get("erreur") and time.time() - e.get("le", 0) < PAUSE_APRES_ERREUR_MIN * 60:
        return e["erreur"]
    if e.get("arrets", 0) >= 2 and time.time() - e.get("le", 0) < PAUSE_APRES_PLANTAGE_H * 3600:
        return "le serveur s'est arrêté deux fois pendant la mise à jour (mémoire ou redémarrage Render)"
    return ""


def synchroniser(chemins, geocode_batch, load_metadata, save_metadata):
    """Lecture HubSpot + géocodage, puis remplacement de la base. À lancer dans un thread."""
    base = None
    try:
        if not os.path.exists(chemins["base"]) and os.path.exists(chemins["geocode"]) \
                and os.path.exists(chemins["contacts"]):
            ETAT["etape"] = "Reprise des données déjà en place…"
            try:
                bl.reprendre_excel(chemins["base"], chemins["geocode"], chemins["contacts"])
            except Exception:                              # noqa: BLE001
                traceback.print_exc()

        s = requests.Session()
        s.headers["Authorization"] = f"Bearer {os.environ.get('HUBSPOT_TOKEN', '').strip()}"
        base = bl.Ecriture(chemins["base"])
        base.table("societes", COLS_SOCIETES)
        base.table("contacts", COLS_CONTACTS)
        nb_soc = _ecrire(base, "societes", lire_societes(s))
        if not nb_soc:
            raise RuntimeError("HubSpot n'a renvoyé aucune société : anciennes données conservées.")
        nb_con = _ecrire(base, "contacts", lire_contacts(s))
        envoyees = _geocoder(base, chemins["geo"], geocode_batch)

        ETAT["etape"] = "Enregistrement…"
        _, localisees = bl.reporter_geocodage(base, chemins["geo"])
        base.terminer()
        base = None

        now = datetime.now(timezone.utc).isoformat()
        meta = load_metadata()
        meta.update({
            "source": "hubspot",
            "orgs_uploaded_at": now, "orgs_rows": nb_soc,
            "contacts_uploaded_at": now, "contacts_rows": nb_con,
            "geocoded_at": now, "geocoded_rows": nb_soc,
            "geocoded_success": localisees,
            "geocoded_sent": envoyees,
        })
        save_metadata(meta)
        nb = lambda n: f"{n:,}".replace(",", " ")
        ETAT["fin"] = (f"{nb(nb_soc)} sociétés et {nb(nb_con)} contacts lus dans HubSpot, "
                       f"{nb(envoyees)} adresses envoyées à la BAN.")
        ETAT["erreur"] = ""
        _ecrire_essai(chemins, {})
    except Exception as e:                                 # noqa: BLE001
        ETAT["erreur"] = f"{type(e).__name__} : {e}"
        traceback.print_exc()
        if base is not None:
            base.abandonner()
        _ecrire_essai(chemins, {"le": time.time(), "arrets": 0, "erreur": ETAT["erreur"]})
    finally:
        ETAT["en_cours"] = False
        ETAT["etape"] = ""


def lancer(chemins, geocode_batch, load_metadata, save_metadata):
    with _verrou:
        if ETAT["en_cours"]:
            return False
        ETAT.update({"en_cours": True, "etape": "Démarrage…", "erreur": "", "fin": ""})
    # Compté comme un arrêt tant que la mise à jour n'est pas allée au bout.
    avant = _lire_essai(chemins).get("arrets", 0)
    _ecrire_essai(chemins, {"le": time.time(), "arrets": 1 if avant >= 2 else avant + 1})
    threading.Thread(target=synchroniser,
                     args=(chemins, geocode_batch, load_metadata, save_metadata),
                     daemon=True).start()
    return True
