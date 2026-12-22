"""Mise à jour HubSpot et recherche, avec un faux HubSpot et une fausse BAN."""
import json
import os
import random
import sys
import time

import pandas as pd
import pytest

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RACINE)
import base_locale as bl  # noqa: E402
import hubspot_geo as H  # noqa: E402

N = 1200


@pytest.fixture
def env(tmp_path, monkeypatch):
    d = str(tmp_path)
    ch = {"base": d + "/base.db", "geo": d + "/geocodage.db", "essai": d + "/maj_essai.json",
          "geocode": d + "/organisations_geocodees.xlsx", "contacts": d + "/contacts.xlsx"}
    monkeypatch.setattr(H, "PAUSE", 0)
    monkeypatch.setenv("HUBSPOT_TOKEN", "x")
    H.ETAT.update(en_cours=False, etape="", erreur="", fin="")
    rnd = random.Random(3)
    coord = {f"{i} rue Test, 75002 Paris": (48.86 + rnd.uniform(-.03, .03), 2.33 + rnd.uniform(-.03, .03))
             for i in range(N)}
    appels = []

    def faux(s, chemin, params):
        a = int(params.get("after") or 0)
        soc = chemin.endswith("companies")
        res = []
        for i in range(a, min(a + 100, N)):
            if soc:
                res.append({"id": str(475000000 + i), "properties": {
                    "name": f"S{i}", "address": f"{i} rue Test" if i % 10 else None,
                    "zip": "75002" if i % 10 else None, "city": "Paris" if i % 10 else None}})
            else:
                res.append({"id": str(94400000 + i), "properties": {"firstname": "A", "lastname": f"N{i}", "phone": "01"},
                            "associations": {"companies": {"results": [
                                {"id": "1", "type": "autre"},
                                {"id": str(475000000 + i // 2), "type": "contact_to_company"}]}}})
        r = {"results": res}
        if a + 100 < N:
            r["paging"] = {"next": {"after": str(a + 100)}}
        return r

    def ban(lot, progress_bar=None):
        appels.append(len(lot))
        c = [coord.get(x, (None, None)) for x in lot["adresse_clean"]]
        # adresse n° 7 inconnue de la BAN
        c = [(None, None) if x.startswith("7 rue") else y for x, y in zip(lot["adresse_clean"], c)]
        return pd.DataFrame({"id": lot["id"].values, "latitude": [x[0] for x in c], "longitude": [x[1] for x in c],
                             "result_score": .9, "result_label": "l", "result_postcode": 75002.0,
                             "result_city": "Paris", "result_type": "housenumber"})

    monkeypatch.setattr(H, "_get", faux)
    return {"ch": ch, "ban": ban, "appels": appels, "coord": coord, "dir": d, "faux": faux}


def _maj(env, meta=None):
    meta = {} if meta is None else meta
    H.synchroniser(env["ch"], env["ban"], lambda: dict(meta), meta.update)
    return meta


def test_maj_complete_puis_sans_renvoi_ban(env):
    m = _maj(env)
    assert H.ETAT["erreur"] == ""
    assert (m["orgs_rows"], m["contacts_rows"]) == (N, N)
    assert m["geocoded_sent"] == 1080 and m["geocoded_success"] == 1079
    m2 = _maj(env)
    assert m2["geocoded_sent"] == 0 and m2["geocoded_success"] == 1079


def test_zone_identique_au_calcul_complet(env):
    _maj(env)
    from math import asin, cos, radians, sin, sqrt

    def hav(a, b, c, d):
        a, b, c, d = map(radians, (a, b, c, d))
        return 2 * 6371000 * asin(sqrt(sin((c - a) / 2) ** 2 + cos(a) * cos(c) * sin((d - b) / 2) ** 2))
    for rayon in (100, 500, 1500, 5000):
        attendu = {str(475000000 + i) for i in range(N) if i % 10 and i != 7
                   and hav(48.86, 2.33, *env["coord"][f"{i} rue Test, 75002 Paris"]) <= rayon}
        z = bl.lire_zone(env["ch"]["base"], 48.86, 2.33, rayon)
        trouve = {r["Organisation - ID"] for r in z.to_dict("records")
                  if hav(48.86, 2.33, r["Latitude"], r["Longitude"]) <= rayon}
        assert trouve == attendu
    c = bl.lire_contacts_de(env["ch"]["base"], attendu)
    assert len(c) == sum(1 for i in range(N) if str(475000000 + i // 2) in attendu)


def test_echec_garde_les_donnees_et_attend(env, monkeypatch):
    m = _maj(env)
    avant = open(env["ch"]["base"], "rb").read()

    def panne(s, chemin, params):
        if chemin.endswith("contacts"):
            raise RuntimeError("HubSpot injoignable")
        return env["faux"](s, chemin, params)
    monkeypatch.setattr(H, "_get", panne)
    date = m["orgs_uploaded_at"]
    _maj(env, m)
    assert open(env["ch"]["base"], "rb").read() == avant and m["orgs_uploaded_at"] == date
    assert "injoignable" in H.attente(env["ch"])
    assert not os.path.exists(env["ch"]["base"] + ".tmp")


def test_geocodage_conserve_si_arret_au_milieu(env, monkeypatch):
    monkeypatch.setattr(H, "TAILLE_LOT_BAN", 400)
    bon, n = env["ban"], [0]

    def coupe(lot, progress_bar=None):
        n[0] += 1
        if n[0] == 3:
            raise RuntimeError("coupure")
        return bon(lot)
    m = {}
    H.synchroniser(env["ch"], coupe, lambda: dict(m), m.update)
    assert not m
    assert _maj(env)["geocoded_sent"] == 280


def test_pas_de_boucle_apres_deux_arrets(env, monkeypatch):
    monkeypatch.setattr(H.threading, "Thread", lambda **k: type("T", (), {"start": lambda s: None})())
    for i in range(2):
        assert H.attente(env["ch"]) == ""
        assert H.lancer(env["ch"], env["ban"], dict, dict)
        H.ETAT["en_cours"] = False            # le serveur redémarre
    assert "deux fois" in H.attente(env["ch"])
    e = json.load(open(env["ch"]["essai"]))
    e["le"] = time.time() - 7 * 3600
    json.dump(e, open(env["ch"]["essai"], "w"))
    assert H.attente(env["ch"]) == ""


def _anciens_excel(ch):
    pd.DataFrame({"Organisation - ID": [101, 102], "Organisation - Nom": ["Ancienne", "Loin"],
                  "Organisation - Adresse": ["a", "b"], "Latitude": [48.86, 45.0], "Longitude": [2.33, 5.0],
                  }).to_excel(ch["geocode"], index=False)
    pd.DataFrame({"Personne - ID": [1, 2], "Organisation - ID": [101.0, None],
                  "Personne - Nom de famille": ["Dupont", "Seul"],
                  "Personne - E-mail - Travail": ["d@x.fr", None], "Personne - URL LINK": [None, None],
                  }).to_excel(ch["contacts"], index=False)


def _ecran(env, monkeypatch):
    from streamlit.testing.v1 import AppTest
    import requests

    class R:
        status_code = 200

        def json(self):
            return {"features": [{"geometry": {"coordinates": [2.33, 48.86]},
                                  "properties": {"label": "Pivot", "score": .97}}]}
    monkeypatch.setattr(requests, "get", lambda *a, **k: R())
    monkeypatch.setenv("DATA_DIR", env["dir"])
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    return AppTest.from_file(os.path.join(RACINE, "app.py"), default_timeout=60)


def test_ecran_recherche_sur_anciennes_donnees_pendant_la_lecture(env, monkeypatch):
    _anciens_excel(env["ch"])
    bl.reprendre_excel(env["ch"]["base"], env["ch"]["geocode"], env["ch"]["contacts"])
    H.ETAT.update(en_cours=True, etape="HubSpot, sociétés : 100 lus…")
    at = _ecran(env, monkeypatch).run()
    assert not at.exception
    [b for b in at.button if "Lancer" in b.label][0].click().run()
    assert not at.exception and not at.error
    v = {m.label: m.value for m in at.metric}
    assert v["Sociétés zone"] == "1" and v["Avec contact"] == "1"
    assert at.session_state["last_xlsx"][:2] == b"PK"


def test_ecran_recherche_apres_maj(env, monkeypatch):
    m = _maj(env)
    json.dump(m, open(env["dir"] + "/metadata.json", "w"))
    at = _ecran(env, monkeypatch).run()
    assert not at.exception and not at.warning and not H.ETAT["en_cours"]
    [b for b in at.button if "Lancer" in b.label][0].click().run()
    assert not at.exception and not at.error
    assert int({m.label: m.value for m in at.metric}["Sociétés zone"]) > 0


def test_ecran_rayon_vide(env, monkeypatch):
    _anciens_excel(env["ch"])
    bl.reprendre_excel(env["ch"]["base"], env["ch"]["geocode"], env["ch"]["contacts"])
    import sqlite3
    with sqlite3.connect(env["ch"]["base"]) as db:
        db.execute('UPDATE societes SET "Latitude"=40')
    H.ETAT.update(en_cours=True, etape="x")
    at = _ecran(env, monkeypatch).run()
    [b for b in at.button if "Lancer" in b.label][0].click().run()
    assert not at.exception
