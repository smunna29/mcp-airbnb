"""Lettura dei calendari iCal (Airbnb, Booking) senza librerie esterne.

Funzioni pure, testabili senza rete né database:
- parse_ical(testo)        -> lista di eventi
- classifica_evento(ev, canale) -> 'confermata' | 'bloccata'
- notti_libere(prenotazioni, dal, al) -> buchi nel calendario
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta


def _unfold(testo: str) -> list[str]:
    """Riunisce le righe spezzate (RFC 5545: continuano con spazio o tab)."""
    righe: list[str] = []
    for riga in testo.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if riga[:1] in (" ", "\t") and righe:
            righe[-1] += riga[1:]
        else:
            righe.append(riga)
    return righe


def _unescape(valore: str) -> str:
    return (valore.replace("\\n", "\n").replace("\\N", "\n")
                  .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\"))


def _data(valore: str) -> date:
    """Accetta 20261220 oppure 20261220T150000(Z)."""
    return datetime.strptime(valore[:8], "%Y%m%d").date()


def parse_ical(testo: str) -> list[dict]:
    """Restituisce gli eventi con uid, check_in, check_out, summary, description."""
    eventi: list[dict] = []
    corrente: dict | None = None
    for riga in _unfold(testo):
        if riga == "BEGIN:VEVENT":
            corrente = {}
            continue
        if riga == "END:VEVENT":
            if corrente and "DTSTART" in corrente:
                inizio = _data(corrente["DTSTART"])
                fine = _data(corrente["DTEND"]) if "DTEND" in corrente else inizio + timedelta(days=1)
                if fine <= inizio:
                    fine = inizio + timedelta(days=1)
                eventi.append({
                    "uid": corrente.get("UID") or f"{inizio}-{fine}",
                    "check_in": inizio,
                    "check_out": fine,
                    "summary": _unescape(corrente.get("SUMMARY", "")),
                    "description": _unescape(corrente.get("DESCRIPTION", "")),
                })
            corrente = None
            continue
        if corrente is None or ":" not in riga:
            continue
        chiave, valore = riga.split(":", 1)
        nome = chiave.split(";", 1)[0].upper()
        corrente[nome] = valore.strip()
    return eventi


def classifica_evento(evento: dict, canale: str) -> str:
    """Airbnb: 'Reserved' = prenotazione, 'Not available' = data bloccata da te.
    Booking: l'iCal non distingue, quindi ogni evento è trattato come prenotazione."""
    testo = evento["summary"].lower()
    if canale == "airbnb":
        if "reserved" in testo or "prenotat" in testo:
            return "confermata"
        return "bloccata"
    return "confermata"


def codice_prenotazione(evento: dict) -> str | None:
    """Estrae il codice Airbnb (es. HMABC12345) dalla descrizione, se c'è."""
    m = re.search(r"/details/([A-Z0-9]{6,})", evento.get("description", ""))
    return m.group(1) if m else None


def notti_libere(prenotazioni: list[dict], dal: date, al: date) -> list[dict]:
    """Buchi tra le prenotazioni confermate/bloccate nell'intervallo [dal, al).
    prenotazioni: dict con check_in / check_out (date)."""
    occupate = sorted(
        ((p["check_in"], p["check_out"]) for p in prenotazioni if p["check_out"] > dal and p["check_in"] < al),
        key=lambda x: x[0],
    )
    buchi: list[dict] = []
    cursore = dal
    for inizio, fine in occupate:
        if inizio > cursore:
            buchi.append({"dal": cursore, "al": inizio, "notti": (inizio - cursore).days})
        cursore = max(cursore, fine)
    if cursore < al:
        buchi.append({"dal": cursore, "al": al, "notti": (al - cursore).days})
    return buchi
