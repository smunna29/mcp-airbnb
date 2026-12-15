"""Lettura del CSV "cronologia transazioni" di Airbnb (funzioni pure, senza database).

Il file ha una riga per movimento:
  - Prenotazione        -> lordo, commissione (costi del servizio), importo dopo commissione
  - Ritenuta fiscale    -> importo negativo (21% del lordo per gli host italiani)
  - Payout              -> bonifico verso la banca (ignorato: si ricava dalle altre righe)
  - Rettifica / altro   -> sommato al netto del soggiorno
Le righe dello stesso soggiorno vengono raggruppate per date di arrivo e partenza.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date

ALIAS = {
    "tipo": ["tipo", "type"],
    "codice": ["codice di conferma", "confirmation code"],
    "inizio": ["data di inizio", "start date"],
    "fine": ["data di fine", "end date"],
    "notti": ["notti", "nights"],
    "prenotata": ["data di prenotazione", "booking date"],
    "ospite": ["ospite", "guest"],
    "adulti": ["adulti", "adults"],
    "bambini": ["bambini", "children"],
    "neonati": ["neonati", "infants"],
    "annuncio": ["annuncio", "listing"],
    "importo": ["importo", "amount"],
    "servizio": ["costi del servizio", "service fee", "host fee"],
    "rapido": ["commissione per pagamento rapido", "fast pay fee"],
    "pulizia": ["spese di pulizia", "cleaning fee"],
    "lordo": ["guadagni lordi", "gross earnings"],
    "tassa": ["tassa versata da airbnb", "occupancy taxes", "taxes remitted by airbnb"],
}


def _righe(testo: str) -> list[list[str]]:
    """Legge il CSV. Alcune righe dell'export Airbnb sono racchiuse per intero tra
    virgolette: in quel caso il campo unico viene riletto come riga CSV."""
    testo = testo.lstrip("﻿")
    out = []
    for r in csv.reader(io.StringIO(testo)):
        if len(r) == 1 and "," in r[0]:
            r = next(csv.reader(io.StringIO(r[0])))
        if any(c.strip() for c in r):
            out.append(r)
    return out


def _num(v: str) -> float:
    v = (v or "").strip().replace("€", "").replace(" ", "")
    if not v:
        return 0.0
    if "," in v and "." in v:
        v = v.replace(".", "").replace(",", ".") if v.rfind(",") > v.rfind(".") else v.replace(",", "")
    elif "," in v:
        v = v.replace(",", ".")
    try:
        return float(v)
    except ValueError:
        return 0.0


def _formato_date(valori: list[str]) -> str:
    """'mdy' (export Airbnb, es. 10/31/2026) o 'dmy' se un giorno supera 12 nella prima posizione."""
    for v in valori:
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", v or "")
        if m and int(m.group(1)) > 12:
            return "dmy"
    return "mdy"


def _data(v: str, fmt: str) -> date | None:
    v = (v or "").strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", v)
    if not m:
        return None
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return date(y, a, b) if fmt == "mdy" else date(y, b, a)


def leggi_csv(testo: str) -> list[dict]:
    """Restituisce un soggiorno per gruppo, con importi già sommati."""
    righe = _righe(testo)
    if not righe:
        return []
    intest = [h.strip().lower() for h in righe[0]]
    col = {}
    for chiave, nomi in ALIAS.items():
        for n in nomi:
            if n in intest:
                col[chiave] = intest.index(n)
                break
    if not {"tipo", "inizio", "fine", "importo"} <= col.keys():
        raise ValueError("Non sembra il CSV delle transazioni Airbnb: mancano Tipo, Data di inizio, Data di fine o Importo.")

    get = lambda r, k: r[col[k]].strip() if k in col and col[k] < len(r) else ""
    fmt = _formato_date([get(r, "inizio") for r in righe[1:]])

    gruppi: dict[tuple, dict] = {}
    for r in righe[1:]:
        tipo = get(r, "tipo").lower()
        if not tipo or "payout" in tipo or "trasferimento" in tipo:
            continue
        inizio, fine = _data(get(r, "inizio"), fmt), _data(get(r, "fine"), fmt)
        if not inizio or not fine:
            continue
        chiave = (inizio, fine)
        g = gruppi.setdefault(chiave, {
            "annuncio": None, "check_in": inizio, "check_out": fine,
            "codice": None, "nome_ospite": None, "ospiti": None, "adulti": None, "notti": None,
            "prenotata_il": None,
            "importo_lordo": 0.0, "commissione": 0.0, "netto": 0.0, "ritenuta": 0.0,
            "tassa_soggiorno": 0.0, "pulizia_ospite": 0.0, "righe": 0,
        })
        g["righe"] += 1
        g["annuncio"] = g["annuncio"] or get(r, "annuncio") or None
        codice = get(r, "codice").upper()
        if re.fullmatch(r"HM[A-Z0-9]{6,}", codice) and not g["codice"]:
            g["codice"] = codice
        importo = _num(get(r, "importo"))
        if "ritenuta" in tipo or "withholding" in tipo:
            g["ritenuta"] += -importo
            continue
        if "prenotazione" in tipo or "reservation" in tipo:
            g["importo_lordo"] += _num(get(r, "lordo"))
            g["commissione"] += _num(get(r, "servizio")) + _num(get(r, "rapido"))
            g["pulizia_ospite"] += _num(get(r, "pulizia"))
            g["tassa_soggiorno"] += _num(get(r, "tassa"))
            g["nome_ospite"] = g["nome_ospite"] or get(r, "ospite") or None
            ospiti = sum(int(_num(get(r, k))) for k in ("adulti", "bambini", "neonati"))
            g["ospiti"] = g["ospiti"] or (ospiti or None)
            g["adulti"] = g["adulti"] or (int(_num(get(r, "adulti"))) or None)
            g["prenotata_il"] = g["prenotata_il"] or _data(get(r, "prenotata"), fmt)
            g["notti"] = g["notti"] or (int(_num(get(r, "notti"))) or None)
        g["netto"] += importo  # prenotazione, rettifiche, risoluzioni

    soggiorni = []
    for g in gruppi.values():
        for k in ("importo_lordo", "commissione", "netto", "ritenuta", "tassa_soggiorno", "pulizia_ospite"):
            g[k] = round(g[k], 2)
        g["versato"] = round(g["netto"] - g["ritenuta"], 2)
        soggiorni.append(g)
    return sorted(soggiorni, key=lambda g: g["check_in"])
