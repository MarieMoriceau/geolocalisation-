"""
Base locale de l'outil (SQLite, sur le disque Render).

Remplace les deux gros fichiers Excel rechargés entièrement en mémoire : ils
faisaient monter le serveur à ~700 Mo pour 512 Mo disponibles (erreur 502).
On écrit page par page et on ne lit que la zone recherchée.

  base.db       sociétés + contacts, remplacée d'un coup en fin de mise à jour
  geocodage.db  adresses déjà géocodées, conservées même si la mise à jour s'arrête
"""
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from math import cos, radians

import pandas as pd

GEO = ["Latitude", "Longitude", "Score_geocodage", "Adresse_normalisee",
       "Code_postal", "Ville", "Type_matching"]
REESSAI_JOURS = 30          # adresse inconnue de la BAN : retentée au bout d'un mois


def _q(c):
    return '"' + c.replace('"', '""') + '"'


def texte_id(v):
    """475001 / 475001.0 / « 475001 » -> « 475001 »"""
    if v is None:
        return None
    if isinstance(v, float):
        if v != v:
            return None
        v = int(v)
    s = str(v).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s or None


def _valeur(v):
    if v is None or isinstance(v, (str, int, float)):
        return v
    return str(v)


class Ecriture:
    """Écrit une nouvelle base à côté de l'ancienne ; elle ne la remplace qu'à la fin."""

    def __init__(self, chemin):
        self.chemin, self.tmp = chemin, chemin + ".tmp"
        os.makedirs(os.path.dirname(chemin), exist_ok=True)
        if os.path.exists(self.tmp):
            os.remove(self.tmp)
        self.db = sqlite3.connect(self.tmp)
        self.db.execute("PRAGMA journal_mode=OFF")
        self.db.execute("PRAGMA synchronous=OFF")
        self.colonnes = {}

    def table(self, nom, colonnes):
        self.colonnes[nom] = list(colonnes)
        self.db.execute(f"CREATE TABLE {nom} ({', '.join(_q(c) for c in colonnes)})")

    def ajouter(self, nom, lignes):
        cols = self.colonnes[nom]
        self.db.executemany(
            f"INSERT INTO {nom} VALUES ({','.join('?' * len(cols))})",
            [[_valeur(l.get(c)) for c in cols] for l in lignes])
        self.db.commit()

    def terminer(self):
        self.db.execute('CREATE INDEX i_lat ON societes ("Latitude")')
        self.db.execute('CREATE INDEX i_org ON contacts ("Organisation - ID")')
        self.db.commit()
        self.db.close()
        os.replace(self.tmp, self.chemin)

    def abandonner(self):
        self.db.close()
        if os.path.exists(self.tmp):
            os.remove(self.tmp)


# ─── Géocodage conservé ─────────────────────────────────────────────────────
def ouvrir_geocodage(chemin):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    db = sqlite3.connect(chemin)
    db.execute("CREATE TABLE IF NOT EXISTS geo (adresse TEXT PRIMARY KEY, "
               + ", ".join(_q(c) for c in GEO) + ", essaye_le TEXT)")
    db.commit()
    return db


def noter_geocodage(db, lignes):
    """lignes : (adresse, lat, lon, score, normalisée, code postal, ville, type)"""
    now = datetime.now(timezone.utc).isoformat()
    db.executemany(f"INSERT OR REPLACE INTO geo VALUES ({','.join('?' * (len(GEO) + 2))})",
                   [list(l) + [now] for l in lignes])
    db.commit()


def adresses_a_geocoder(db, chemin_base):
    limite = (datetime.now(timezone.utc) - timedelta(days=REESSAI_JOURS)).isoformat()
    db.execute("ATTACH DATABASE ? AS b", (chemin_base,))
    try:
        return [r[0] for r in db.execute(
            'SELECT DISTINCT s."Organisation - Adresse" FROM b.societes s '
            'LEFT JOIN geo g ON g.adresse = s."Organisation - Adresse" '
            'WHERE s."Organisation - Adresse" IS NOT NULL '
            'AND (g.adresse IS NULL OR (g."Latitude" IS NULL AND g.essaye_le < ?))', (limite,))]
    finally:
        db.execute("DETACH DATABASE b")


def reporter_geocodage(ecriture, chemin_geo):
    db = ecriture.db
    db.execute("ATTACH DATABASE ? AS g", (chemin_geo,))
    cols = ", ".join(_q(c) for c in GEO)
    db.execute(f'UPDATE societes SET ({cols}) = (SELECT {cols} FROM g.geo '
               'WHERE g.geo.adresse = societes."Organisation - Adresse")')
    db.commit()
    db.execute("DETACH DATABASE g")
    total, ok = db.execute('SELECT COUNT(*), COUNT("Latitude") FROM societes').fetchone()
    return total, ok


# ─── Recherche ──────────────────────────────────────────────────────────────
def lire_zone(chemin, lat, lon, rayon_m):
    """Sociétés du carré entourant le cercle (le tri fin par distance se fait ensuite)."""
    dlat = rayon_m / 111000 * 1.01
    dlon = rayon_m / (111000 * cos(radians(lat))) * 1.01
    with sqlite3.connect(f"file:{chemin}?mode=ro", uri=True) as db:
        return pd.read_sql_query(
            'SELECT * FROM societes WHERE "Latitude" BETWEEN ? AND ? AND "Longitude" BETWEEN ? AND ?',
            db, params=(lat - dlat, lat + dlat, lon - dlon, lon + dlon))


def lire_contacts_de(chemin, ids):
    ids, morceaux = list(ids), []
    with sqlite3.connect(f"file:{chemin}?mode=ro", uri=True) as db:
        for i in range(0, max(len(ids), 1), 500):
            lot = ids[i:i + 500]
            morceaux.append(pd.read_sql_query(
                f'SELECT * FROM contacts WHERE "Organisation - ID" IN ({",".join("?" * len(lot))})',
                db, params=lot))
    pleins = [m for m in morceaux if not m.empty]
    return pd.concat(pleins, ignore_index=True) if pleins else morceaux[0]


# ─── Reprise des anciens fichiers Excel (une seule fois) ────────────────────
def reprendre_excel(chemin_base, geocode_xlsx, contacts_xlsx):
    """Recopie les anciens fichiers ligne à ligne : la recherche marche pendant la 1re lecture HubSpot."""
    from openpyxl import load_workbook
    e = Ecriture(chemin_base)
    try:
        for table, fichier in (("societes", geocode_xlsx), ("contacts", contacts_xlsx)):
            wb = load_workbook(fichier, read_only=True, data_only=True)
            ws = wb.worksheets[0]
            ws.reset_dimensions()      # certains exports annoncent une taille fausse
            it = ws.iter_rows(values_only=True)
            entetes = [str(c) if c is not None else f"col{i}" for i, c in enumerate(next(it))]
            e.table(table, entetes + ([c for c in GEO if c not in entetes] if table == "societes" else []))
            lot = []
            for r in it:
                l = dict(zip(entetes, r))
                for c in ("Organisation - ID", "Personne - ID"):
                    if c in l:
                        l[c] = texte_id(l[c])
                lot.append(l)
                if len(lot) >= 1000:
                    e.ajouter(table, lot)
                    lot = []
            e.ajouter(table, lot)
            wb.close()
        e.terminer()
    except Exception:
        e.abandonner()
        raise
