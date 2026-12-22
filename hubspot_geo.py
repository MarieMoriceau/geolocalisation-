"""
Lecture directe de HubSpot pour l'outil de géolocalisation (22/12/2026).

Remplace l'import des deux exports Pipedrive (organisations + contacts).
Les données HubSpot sont rangées sous les MÊMES noms de colonnes que les
anciens exports (« Organisation - Nom », « Personne - PORTABLE »…) : la
recherche de proximité et l'export Excel n'ont pas eu à changer.

Jeton : variable Render HUBSPOT_TOKEN (lecture sociétés + contacts).
Rien n'est jamais écrit dans HubSpot.

La synchronisation tourne en arrière-plan (lecture HubSpot + géocodage BAN,
une vingtaine de minutes la première fois). Les adresses déjà géocodées lors
d'une synchronisation précédente ne sont pas renvoyées à la BAN.
"""
import io
import json
import os
import threading
import time
import traceback
from datetime import datetime, timezone

import pandas as pd
import requests

API = "https://api.hubapi.com"
PAUSE = 0.11                    # reste sous 100 appels / 10 s
TAILLE_LOT_BAN = 15000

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


def lire_societes(s):
    props = ["address", "address2", "zip", "city"] + [n for noms in ORG.values() for n in noms]
    lignes = []
    for o in _pages(s, "companies", props, etape="HubSpot, sociétés"):
        p = o.get("properties") or {}
        rue = ", ".join(x for x in (_txt(p.get("address")), _txt(p.get("address2"))) if x)
        ville = " ".join(x for x in (_txt(p.get("zip")), _txt(p.get("city"))) if x)
        ligne = {"Organisation - ID": str(o["id"]),
                 "Organisation - Adresse": ", ".join(x for x in (rue, ville) if x) or None}
        for col, noms in ORG.items():
            ligne[col] = _valeur(p, noms)
        lignes.append(ligne)
    return pd.DataFrame(lignes)


def _societe_principale(o):
    liens = (((o.get("associations") or {}).get("companies") or {}).get("results")) or []
    for l in liens:
        if l.get("type") == "contact_to_company":
            return str(l.get("id"))
    return str(liens[0].get("id")) if liens else None


def lire_contacts(s):
    props = [n for noms in PERS.values() for n in noms]
    lignes = []
    for o in _pages(s, "contacts", props, associations="companies", etape="HubSpot, contacts"):
        p = o.get("properties") or {}
        ligne = {"Personne - ID": str(o["id"]), "Organisation - ID": _societe_principale(o)}
        for col, noms in PERS.items():
            ligne[col] = _valeur(p, noms)
        lignes.append(ligne)
    return pd.DataFrame(lignes)


def _geocoder(df, ancien, geocode_batch):
    """Reprend le géocodage précédent pour les adresses inchangées, envoie le reste à la BAN."""
    geo_cols = ["Latitude", "Longitude", "Score_geocodage", "Adresse_normalisee",
                "Code_postal", "Ville", "Type_matching"]
    df = df.copy()
    if ancien is not None and not ancien.empty and "Organisation - Adresse" in ancien.columns:
        a = ancien[["Organisation - ID", "Organisation - Adresse"] + [c for c in geo_cols if c in ancien.columns]].copy()
        a["Organisation - ID"] = a["Organisation - ID"].astype(str)
        a = a.dropna(subset=["Latitude"]).drop_duplicates(subset=["Organisation - ID"])
        df = df.merge(a, on=["Organisation - ID", "Organisation - Adresse"], how="left")
    for c in geo_cols:
        if c not in df.columns:
            df[c] = None

    a_faire = df[df["Organisation - Adresse"].notna() & df["Latitude"].isna()].copy()
    a_faire["adresse_clean"] = (a_faire["Organisation - Adresse"]
                                .str.replace(", France", "", regex=False).str.strip())
    entree = a_faire[["Organisation - ID", "adresse_clean"]].rename(columns={"Organisation - ID": "id"})
    total = len(entree)
    for debut in range(0, total, TAILLE_LOT_BAN):
        lot = entree.iloc[debut:debut + TAILLE_LOT_BAN]
        ETAT["etape"] = "Géocodage BAN : " + f"{debut:,} / {total:,}".replace(",", " ") + " adresses…"
        res = geocode_batch(lot)
        res["id"] = res["id"].astype(str)
        res = res.set_index("id")
        for src, dst in [("latitude", "Latitude"), ("longitude", "Longitude"),
                         ("result_score", "Score_geocodage"), ("result_label", "Adresse_normalisee"),
                         ("result_postcode", "Code_postal"), ("result_city", "Ville"),
                         ("result_type", "Type_matching")]:
            if src in res.columns:
                m = df["Organisation - ID"].map(res[src])
                df[dst] = df[dst].where(df[dst].notna(), m)
    return df, total


def synchroniser(chemins, geocode_batch, load_metadata, save_metadata):
    """Lecture HubSpot + géocodage, puis remplacement des deux fichiers. À lancer dans un thread."""
    try:
        s = requests.Session()
        s.headers["Authorization"] = f"Bearer {os.environ.get('HUBSPOT_TOKEN', '').strip()}"
        societes = lire_societes(s)
        if societes.empty:
            raise RuntimeError("HubSpot n'a renvoyé aucune société : anciennes données conservées.")
        contacts = lire_contacts(s)

        ancien = None
        if os.path.exists(chemins["geocode"]):
            try:
                ancien = pd.read_excel(chemins["geocode"], dtype={"Organisation - ID": str})
            except Exception:                              # noqa: BLE001
                ancien = None
        geo, envoyees = _geocoder(societes, ancien, geocode_batch)

        ETAT["etape"] = "Enregistrement…"
        os.makedirs(os.path.dirname(chemins["geocode"]), exist_ok=True)
        tmp_g, tmp_c = chemins["geocode"] + ".tmp.xlsx", chemins["contacts"] + ".tmp.xlsx"
        geo.to_excel(tmp_g, index=False)
        contacts.to_excel(tmp_c, index=False)
        os.replace(tmp_g, chemins["geocode"])
        os.replace(tmp_c, chemins["contacts"])

        now = datetime.now(timezone.utc).isoformat()
        meta = load_metadata()
        meta.update({
            "source": "hubspot",
            "orgs_uploaded_at": now, "orgs_rows": int(len(geo)),
            "contacts_uploaded_at": now, "contacts_rows": int(len(contacts)),
            "geocoded_at": now, "geocoded_rows": int(len(geo)),
            "geocoded_success": int(geo["Latitude"].notna().sum()),
            "geocoded_sent": int(envoyees),
        })
        save_metadata(meta)
        nb = lambda n: f"{n:,}".replace(",", " ")
        ETAT["fin"] = (f"{nb(len(geo))} sociétés et {nb(len(contacts))} contacts lus dans HubSpot, "
                       f"{nb(envoyees)} adresses envoyées à la BAN.")
        ETAT["erreur"] = ""
    except Exception as e:                                 # noqa: BLE001
        ETAT["erreur"] = f"{type(e).__name__} : {e}"
        traceback.print_exc()
    finally:
        ETAT["en_cours"] = False
        ETAT["etape"] = ""


def lancer(chemins, geocode_batch, load_metadata, save_metadata):
    with _verrou:
        if ETAT["en_cours"]:
            return False
        ETAT.update({"en_cours": True, "etape": "Démarrage…", "erreur": "", "fin": ""})
    threading.Thread(target=synchroniser,
                     args=(chemins, geocode_batch, load_metadata, save_metadata),
                     daemon=True).start()
    return True
