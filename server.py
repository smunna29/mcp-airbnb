"""mcp-airbnb · server MCP per gestire la stanza su Airbnb (predisposto per più stanze e Booking).

Variabili d'ambiente (Render > Environment):
  SUPABASE_URL   URL del progetto Supabase
  SUPABASE_KEY   service_role key (le tabelle hanno RLS attiva)
  SYNC_TOKEN     parola segreta per /sync (usata da un cron esterno)
  APP_PASSWORD   password per aprire la PWA (se manca si usa SYNC_TOKEN)
  MCP_SECRET     parte segreta dell'indirizzo MCP: /mcp-<MCP_SECRET> (se manca si usa SYNC_TOKEN)
  PORT           impostata da Render
"""
from __future__ import annotations

import calendar
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import csv
import io

import httpx
from mcp.server.fastmcp import FastMCP
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from supabase import create_client

from airbnb_csv import leggi_csv
from ical_sync import classifica_evento, codice_prenotazione, notti_libere, parse_ical

db = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
# L'endpoint MCP ha un indirizzo segreto: /mcp-<MCP_SECRET> (se manca, si usa SYNC_TOKEN)
MCP_SECRET = os.environ.get("MCP_SECRET") or os.environ.get("SYNC_TOKEN") or ""
MCP_PATH = f"/mcp-{MCP_SECRET}" if MCP_SECRET else "/mcp"
mcp = FastMCP("mcp-airbnb", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
              streamable_http_path=MCP_PATH)

CAMPI_PRENOTAZIONE = ("id,codice,check_in,check_out,notti,ospiti,adulti,prenotata_il,nome_ospite,stato,importo_lordo,"
                      "commissione,netto,ritenuta,tassa_soggiorno,tassa_versata,alloggiati_inviata,note,"
                      "airbnb_alloggi(nome),airbnb_canali(nome)")

CATEGORIE = ["bollette", "condominio", "internet", "scorte", "biancheria",
             "manutenzione", "arredo", "tasse", "altro"]


# ---------------------------------------------------------------- utilità
def _d(v) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def _alloggio_id(nome: str | None) -> int:
    """Se c'è un solo alloggio attivo, il nome si può omettere."""
    q = db.table("airbnb_alloggi").select("id,nome").eq("attivo", True)
    righe = q.execute().data
    if nome:
        for r in righe:
            if r["nome"].lower() == nome.lower():
                return r["id"]
        raise ValueError(f"Alloggio '{nome}' non trovato. Disponibili: {[r['nome'] for r in righe]}")
    if len(righe) == 1:
        return righe[0]["id"]
    raise ValueError(f"Specifica l'alloggio: {[r['nome'] for r in righe]}")


def _tassa(adulti: int | None, notti: int, alloggio: dict | None) -> float | None:
    """Imposta di soggiorno = adulti x notti (fino al massimo tassato) x tariffa per persona per notte."""
    tariffa = float((alloggio or {}).get("tassa_tariffa") or 0)
    if not adulti or not tariffa:
        return None
    massimo = (alloggio or {}).get("tassa_max_notti")
    return round(adulti * (min(notti, massimo) if massimo else notti) * tariffa, 2)


def _notti(ci, co) -> int:
    return (_d(co) - _d(ci)).days


def _mese(mese: str | None) -> tuple[str, str]:
    """'2026-12' -> ('2026-12-01', '2027-01-01'); default mese corrente."""
    inizio = date.fromisoformat((mese or date.today().strftime("%Y-%m")) + "-01")
    fine = (inizio.replace(day=28) + timedelta(days=4)).replace(day=1)
    return inizio.isoformat(), fine.isoformat()


# ---------------------------------------------------------------- sincronizzazione
def sincronizza() -> dict:
    oggi = date.today()
    canali = (db.table("airbnb_canali").select("id,nome,ical_url,alloggio_id")
                .eq("attivo", True).execute().data)
    esito = {"canali": 0, "nuove_o_aggiornate": 0, "cancellate": 0, "doppioni_ignorati": 0, "errori": []}
    canali.sort(key=lambda c: c["nome"] != "airbnb")  # Airbnb per primo: gli altri si confrontano con lui
    for c in canali:
        url = c.get("ical_url") or ""
        if not url.startswith("http"):
            continue
        try:
            r = httpx.get(url, timeout=30, follow_redirects=True)
            r.raise_for_status()
            eventi = parse_ical(r.text)
        except Exception as e:  # un canale che fallisce non blocca gli altri
            esito["errori"].append(f"{c['nome']}: {e}")
            continue

        # Prenotazioni create dall'import CSV (uid "csv-..."): si agganciano all'evento iCal
        da_csv = (db.table("airbnb_prenotazioni").select("id,codice,check_in,check_out")
                    .eq("canale_id", c["id"]).like("uid_ical", "csv-%").execute().data)

        # Date già occupate da prenotazioni di ALTRI canali sulla stessa stanza.
        # Se Booking riesporta il calendario Airbnb importato, quegli eventi non vanno contati due volte.
        altre = [] if c["nome"] == "airbnb" else (
            db.table("airbnb_prenotazioni").select("check_in,check_out")
              .eq("alloggio_id", c["alloggio_id"]).neq("canale_id", c["id"])
              .eq("stato", "confermata").execute().data)

        visti = set()
        for ev in eventi:
            visti.add(ev["uid"])
            codice = codice_prenotazione(ev)
            for x in da_csv:
                if (codice and x["codice"] == codice) or (
                        x["check_in"] == ev["check_in"].isoformat() and x["check_out"] == ev["check_out"].isoformat()):
                    db.table("airbnb_prenotazioni").update({"uid_ical": ev["uid"]}).eq("id", x["id"]).execute()
                    da_csv.remove(x)
                    break
            riga = {
                "alloggio_id": c["alloggio_id"],
                "canale_id": c["id"],
                "uid_ical": ev["uid"],
                "check_in": ev["check_in"].isoformat(),
                "check_out": ev["check_out"].isoformat(),
                "stato": classifica_evento(ev, c["nome"]),
            }
            ci, co = ev["check_in"].isoformat(), ev["check_out"].isoformat()
            if riga["stato"] == "confermata" and any(
                    str(a["check_in"])[:10] <= ci and co <= str(a["check_out"])[:10] for a in altre):
                riga["stato"] = "bloccata"  # stesse date di una prenotazione già presente da un altro canale
                esito["doppioni_ignorati"] += 1
            if codice:
                riga["codice"] = codice
            # Gli importi inseriti a mano o dal CSV non vengono toccati: l'upsert aggiorna solo questi campi
            db.table("airbnb_prenotazioni").upsert(riga, on_conflict="canale_id,uid_ical").execute()
            esito["nuove_o_aggiornate"] += 1

        # Prenotazioni future sparite dal calendario = cancellate (non quelle venute dal CSV)
        future = (db.table("airbnb_prenotazioni").select("id,uid_ical")
                    .eq("canale_id", c["id"]).neq("stato", "cancellata")
                    .gte("check_out", oggi.isoformat()).execute().data)
        for p in future:
            uid = p["uid_ical"] or ""
            if uid and not uid.startswith("csv-") and uid not in visti:
                db.table("airbnb_prenotazioni").update({"stato": "cancellata"}).eq("id", p["id"]).execute()
                esito["cancellate"] += 1

        db.table("airbnb_canali").update({"ultimo_sync": datetime.now(timezone.utc).isoformat()}).eq("id", c["id"]).execute()
        esito["canali"] += 1
    return esito


# ---------------------------------------------------------------- strumenti MCP
@mcp.tool()
def sincronizza_calendari() -> dict:
    """Scarica i calendari iCal (Airbnb, e Booking se aggiunto) e aggiorna le prenotazioni."""
    return sincronizza()


@mcp.tool()
def prenotazioni(dal: str | None = None, al: str | None = None,
                 alloggio: str | None = None, includi_bloccate: bool = False) -> list[dict]:
    """Elenco prenotazioni. Default: da oggi ai prossimi 60 giorni. Date in formato AAAA-MM-GG."""
    dal = dal or date.today().isoformat()
    al = al or (date.today() + timedelta(days=60)).isoformat()
    q = (db.table("airbnb_prenotazioni")
           .select(CAMPI_PRENOTAZIONE)
           .gte("check_out", dal).lte("check_in", al).order("check_in"))
    q = q.in_("stato", ["confermata", "bloccata"] if includi_bloccate else ["confermata"])
    if alloggio:
        q = q.eq("alloggio_id", _alloggio_id(alloggio))
    return q.execute().data


@mcp.tool()
def aggiorna_prenotazione(id: int, importo_lordo: float | None = None, netto: float | None = None,
                          commissione: float | None = None, ospiti: int | None = None,
                          nome_ospite: str | None = None, tassa_soggiorno: float | None = None,
                          alloggiati_inviata: bool | None = None, tassa_versata: bool | None = None,
                          note: str | None = None, ritenuta: float | None = None,
                          adulti: int | None = None) -> dict:
    """Completa i dati di una prenotazione. Se dai solo il lordo, commissione, netto e ritenuta
    fiscale vengono calcolati con le percentuali del canale (Airbnb: commissione e ritenuta 21%).
    netto = dopo la commissione; quello che arriva in banca è netto - ritenuta.
    adulti = ospiti soggetti alla tassa di soggiorno: se li dai, la tassa viene calcolata
    con la tariffa dell'alloggio (a meno che tu non indichi tassa_soggiorno)."""
    campi = {k: v for k, v in {
        "importo_lordo": importo_lordo, "netto": netto, "commissione": commissione,
        "ospiti": ospiti, "nome_ospite": nome_ospite, "tassa_soggiorno": tassa_soggiorno,
        "alloggiati_inviata": alloggiati_inviata, "tassa_versata": tassa_versata, "note": note,
        "ritenuta": ritenuta, "adulti": adulti,
    }.items() if v is not None}
    p = (db.table("airbnb_prenotazioni")
           .select("check_in,check_out,airbnb_canali(commissione_pct,ritenuta_pct),"
                   "airbnb_alloggi(tassa_tariffa,tassa_max_notti)")
           .eq("id", id).single().execute().data)
    if adulti is not None and tassa_soggiorno is None:
        t = _tassa(adulti, _notti(p["check_in"], p["check_out"]), p.get("airbnb_alloggi"))
        if t is not None:
            campi["tassa_soggiorno"] = t
    if importo_lordo is not None:
        canale = p.get("airbnb_canali") or {}
        if netto is None and commissione is None:
            campi["commissione"] = round(importo_lordo * float(canale.get("commissione_pct") or 0) / 100, 2)
            campi["netto"] = round(importo_lordo - campi["commissione"], 2)
        elif netto is not None and commissione is None:
            campi["commissione"] = round(importo_lordo - netto, 2)
        if ritenuta is None:
            campi["ritenuta"] = round(importo_lordo * float(canale.get("ritenuta_pct") or 0) / 100, 2)
    return db.table("airbnb_prenotazioni").update(campi).eq("id", id).execute().data[0]


@mcp.tool()
def aggiungi_prenotazione_manuale(check_in: str, check_out: str, alloggio: str | None = None,
                                  nome_ospite: str | None = None, importo_lordo: float | None = None,
                                  netto: float | None = None, ospiti: int | None = None) -> dict:
    """Prenotazione diretta (fuori da Airbnb/Booking): nessuna commissione."""
    riga = {"alloggio_id": _alloggio_id(alloggio), "check_in": check_in, "check_out": check_out,
            "nome_ospite": nome_ospite, "importo_lordo": importo_lordo,
            "netto": netto if netto is not None else importo_lordo, "commissione": 0, "ospiti": ospiti}
    return db.table("airbnb_prenotazioni").insert({k: v for k, v in riga.items() if v is not None}).execute().data[0]


@mcp.tool()
def pulizie(solo_da_fare: bool = True, giorni: int = 30) -> list[dict]:
    """Pulizie dei prossimi giorni (o tutte quelle non pagate se solo_da_fare=False)."""
    q = db.table("airbnb_pulizie").select("id,data,costo,avvisata,fatta,pagata,note,airbnb_alloggi(nome)").order("data")
    if solo_da_fare:
        q = q.eq("fatta", False).lte("data", (date.today() + timedelta(days=giorni)).isoformat())
    else:
        q = q.eq("pagata", False)
    return q.execute().data


@mcp.tool()
def aggiorna_pulizia(id: int, avvisata: bool | None = None, fatta: bool | None = None,
                     pagata: bool | None = None, costo: float | None = None,
                     note: str | None = None) -> dict:
    """Segna una pulizia come avvisata, fatta o pagata, o ne cambia il costo."""
    campi = {k: v for k, v in {"avvisata": avvisata, "fatta": fatta, "pagata": pagata,
                               "costo": costo, "note": note}.items() if v is not None}
    return db.table("airbnb_pulizie").update(campi).eq("id", id).execute().data[0]


@mcp.tool()
def aggiungi_spesa(importo: float, categoria: str, descrizione: str | None = None,
                   data: str | None = None, alloggio: str | None = None,
                   comune: bool = False) -> dict:
    """Registra una spesa. comune=True per spese di tutta la casa (bollette, condominio...),
    che vengono divise tra gli alloggi. Categorie: bollette, condominio, internet, scorte,
    biancheria, manutenzione, arredo, tasse, altro."""
    if categoria not in CATEGORIE:
        raise ValueError(f"Categoria non valida. Usa una di: {CATEGORIE}")
    riga = {"importo": importo, "categoria": categoria, "descrizione": descrizione,
            "data": data or date.today().isoformat(),
            "alloggio_id": None if comune else _alloggio_id(alloggio)}
    return db.table("airbnb_spese").insert(riga).execute().data[0]


@mcp.tool()
def spese(mese: str | None = None) -> list[dict]:
    """Spese di un mese (formato AAAA-MM, default mese corrente)."""
    inizio, fine = _mese(mese)
    return (db.table("airbnb_spese").select("id,data,categoria,descrizione,importo,airbnb_alloggi(nome)")
              .gte("data", inizio).lt("data", fine).order("data").execute().data)


@mcp.tool()
def riepilogo(mese: str | None = None, anno: int | None = None) -> dict:
    """Riepilogo economico: un mese (AAAA-MM) oppure un anno intero (con totali)."""
    q = db.table("airbnb_v_riepilogo_mensile").select("*")
    if anno:
        q = q.gte("mese", f"{anno}-01-01").lt("mese", f"{anno + 1}-01-01")
    else:
        inizio, _ = _mese(mese)
        q = q.eq("mese", inizio)
    righe = q.execute().data
    campi = ["prenotazioni", "notti", "lordo", "commissioni", "netto", "ritenute", "versato",
             "pulizie", "spese", "utile", "tassa_soggiorno"]
    totale = {k: round(sum(float(r[k] or 0) for r in righe), 2) for k in campi}
    if totale["notti"]:
        totale["netto_per_notte"] = round(totale["netto"] / totale["notti"], 2)
    return {"righe": righe, "totale": totale}


@mcp.tool()
def calendario_libero(giorni: int = 60, alloggio: str | None = None) -> list[dict]:
    """Notti libere nei prossimi giorni, utile per decidere sconti o prezzi."""
    aid = _alloggio_id(alloggio)
    dal, al = date.today(), date.today() + timedelta(days=giorni)
    occ = (db.table("airbnb_prenotazioni").select("check_in,check_out")
             .eq("alloggio_id", aid).in_("stato", ["confermata", "bloccata"])
             .gte("check_out", dal.isoformat()).lte("check_in", al.isoformat()).execute().data)
    occ = [{"check_in": _d(p["check_in"]), "check_out": _d(p["check_out"])} for p in occ]
    return [{**b, "dal": b["dal"].isoformat(), "al": b["al"].isoformat()}
            for b in notti_libere(occ, dal, al)]


@mcp.tool()
def promemoria() -> dict:
    """Cose da fare: schedine Alloggiati, pulizie da avvisare, importi mancanti,
    tasse di soggiorno da versare, doppie prenotazioni."""
    oggi = date.today()
    tra7 = (oggi + timedelta(days=7)).isoformat()
    base = CAMPI_PRENOTAZIONE
    return {
        "alloggiati_da_inviare": db.table("airbnb_prenotazioni").select(base).eq("stato", "confermata")
            .eq("alloggiati_inviata", False).gte("check_in", (oggi - timedelta(days=2)).isoformat())
            .lte("check_in", tra7).order("check_in").execute().data,
        "pulizie_da_avvisare": db.table("airbnb_pulizie").select("id,data,airbnb_alloggi(nome)")
            .eq("avvisata", False).eq("fatta", False).lte("data", tra7).order("data").execute().data,
        "importi_mancanti": db.table("airbnb_prenotazioni").select(base).eq("stato", "confermata")
            .is_("netto", "null").lte("check_in", tra7).order("check_in").execute().data,
        "tasse_soggiorno_da_versare": db.table("airbnb_prenotazioni").select(base)
            .eq("stato", "confermata").eq("tassa_versata", False).gt("tassa_soggiorno", 0)
            .lt("check_out", oggi.isoformat()).execute().data,
        "doppie_prenotazioni": db.table("airbnb_v_sovrapposizioni").select("*").execute().data,
    }


@mcp.tool()
def elimina_spesa(id: int) -> dict:
    """Elimina una spesa registrata per errore."""
    db.table("airbnb_spese").delete().eq("id", id).execute()
    return {"eliminata": id}


@mcp.tool()
def alloggi() -> list[dict]:
    """Elenco degli alloggi (stanze) e dei canali collegati."""
    return (db.table("airbnb_alloggi")
              .select("id,nome,tipo,posti_letto,costo_pulizia_default,prezzo_base,prezzo_minimo,attivo,"
                      "annuncio_airbnb,tassa_tariffa,tassa_max_notti,airbnb_canali(id,nome,ical_url,commissione_pct,ritenuta_pct,attivo,ultimo_sync)")
              .order("id").execute().data)


@mcp.tool()
def salva_alloggio(nome: str, id: int | None = None, tipo: str | None = None,
                   posti_letto: int | None = None, costo_pulizia_default: float | None = None,
                   prezzo_base: float | None = None, prezzo_minimo: float | None = None,
                   annuncio_airbnb: str | None = None, attivo: bool | None = None,
                   tassa_tariffa: float | None = None, tassa_max_notti: int | None = None) -> dict:
    """Crea un alloggio (senza id) o ne modifica i dati (con id): costo pulizia, prezzi, nome annuncio,
    tassa di soggiorno (tariffa per persona per notte e notti massime tassate; 0 = nessun limite)."""
    campi = {k: v for k, v in {
        "nome": nome, "tipo": tipo, "posti_letto": posti_letto,
        "costo_pulizia_default": costo_pulizia_default, "prezzo_base": prezzo_base,
        "prezzo_minimo": prezzo_minimo, "annuncio_airbnb": annuncio_airbnb, "attivo": attivo,
        "tassa_tariffa": tassa_tariffa,
    }.items() if v is not None}
    if tassa_max_notti is not None:
        campi["tassa_max_notti"] = tassa_max_notti or None
    if id:
        return db.table("airbnb_alloggi").update(campi).eq("id", id).execute().data[0]
    return db.table("airbnb_alloggi").insert(campi).execute().data[0]


@mcp.tool()
def salva_canale(alloggio_id: int, nome: str, ical_url: str | None = None,
                 commissione_pct: float | None = None, ritenuta_pct: float | None = None,
                 attivo: bool | None = None) -> dict:
    """Collega o modifica un calendario (airbnb, booking, diretto, altro) di un alloggio."""
    campi = {k: v for k, v in {
        "alloggio_id": alloggio_id, "nome": nome, "ical_url": ical_url,
        "commissione_pct": commissione_pct, "ritenuta_pct": ritenuta_pct, "attivo": attivo,
    }.items() if v is not None}
    return db.table("airbnb_canali").upsert(campi, on_conflict="alloggio_id,nome").execute().data[0]


@mcp.tool()
def importa_csv_airbnb(testo: str, pulizie_passate_pagate: bool = True,
                       tassa_passata_versata: bool = False) -> dict:
    """Importa il CSV "cronologia transazioni" di Airbnb: compila lordo, commissione, netto,
    ritenuta, ospite e codice delle prenotazioni, e crea quelle passate che mancano.
    pulizie_passate_pagate: segna come fatte e pagate le pulizie dei soggiorni già finiti.
    tassa_passata_versata: segna come già versata la tassa di soggiorno dei soggiorni finiti."""
    soggiorni = leggi_csv(testo)
    alloggi_db = (db.table("airbnb_alloggi").select("id,nome,annuncio_airbnb,tassa_tariffa,tassa_max_notti")
                    .eq("attivo", True).execute().data)
    canali_db = db.table("airbnb_canali").select("id,alloggio_id").eq("nome", "airbnb").execute().data
    oggi = date.today()
    esito = {"soggiorni": len(soggiorni), "aggiornate": 0, "create": 0, "senza_alloggio": [], "totale_versato": 0.0}

    for s in soggiorni:
        alloggio = next((a for a in alloggi_db if s["annuncio"] and a.get("annuncio_airbnb")
                         and a["annuncio_airbnb"].strip().lower() == s["annuncio"].strip().lower()), None)
        if not alloggio and len(alloggi_db) == 1:
            alloggio = alloggi_db[0]
        if not alloggio:
            esito["senza_alloggio"].append(f"{s['annuncio']} {s['check_in']}")
            continue
        canale_id = next((c["id"] for c in canali_db if c["alloggio_id"] == alloggio["id"]), None)
        ci, co = s["check_in"].isoformat(), s["check_out"].isoformat()

        esistente = None
        if s["codice"]:
            r = (db.table("airbnb_prenotazioni").select("id,nome_ospite,ospiti,tassa_soggiorno,tassa_versata")
                   .eq("codice", s["codice"]).execute().data)
            esistente = r[0] if r else None
        if not esistente:
            r = (db.table("airbnb_prenotazioni").select("id,nome_ospite,ospiti,tassa_soggiorno,tassa_versata")
                   .eq("alloggio_id", alloggio["id"]).eq("check_in", ci).eq("check_out", co)
                   .neq("stato", "cancellata").execute().data)
            esistente = r[0] if r else None

        campi = {"importo_lordo": s["importo_lordo"], "commissione": s["commissione"],
                 "netto": s["netto"], "ritenuta": s["ritenuta"]}
        if s["codice"]:
            campi["codice"] = s["codice"]
        if s["adulti"]:
            campi["adulti"] = s["adulti"]
        if s["prenotata_il"]:
            campi["prenotata_il"] = s["prenotata_il"].isoformat()
        finito = s["check_out"] < oggi
        if s["tassa_soggiorno"]:
            campi.update(tassa_soggiorno=s["tassa_soggiorno"], tassa_versata=True)  # versata da Airbnb
        elif not (esistente or {}).get("tassa_versata") and not float((esistente or {}).get("tassa_soggiorno") or 0):
            t = _tassa(s["adulti"], _notti(ci, co), alloggio)
            if t is not None:
                campi["tassa_soggiorno"] = t
                if finito and tassa_passata_versata:
                    campi["tassa_versata"] = True
        if esistente:
            if not esistente.get("nome_ospite") and s["nome_ospite"]:
                campi["nome_ospite"] = s["nome_ospite"]
            if not esistente.get("ospiti") and s["ospiti"]:
                campi["ospiti"] = s["ospiti"]
            pid = db.table("airbnb_prenotazioni").update(campi).eq("id", esistente["id"]).execute().data[0]["id"]
            esito["aggiornate"] += 1
        else:
            campi.update(alloggio_id=alloggio["id"], canale_id=canale_id, check_in=ci, check_out=co,
                         stato="confermata", nome_ospite=s["nome_ospite"], ospiti=s["ospiti"],
                         uid_ical="csv-" + (s["codice"] or f"{ci}-{co}"),
                         alloggiati_inviata=s["check_out"] < oggi)
            pid = db.table("airbnb_prenotazioni").insert(campi).execute().data[0]["id"]
            esito["create"] += 1
        if pulizie_passate_pagate and finito:
            db.table("airbnb_pulizie").update({"fatta": True, "pagata": True, "avvisata": True}).eq("prenotazione_id", pid).execute()
        esito["totale_versato"] += s["versato"]

    esito["totale_versato"] = round(esito["totale_versato"], 2)
    return esito


@mcp.tool()
def ricalcola_tassa_soggiorno(solo_non_versate: bool = True) -> dict:
    """Ricalcola la tassa di soggiorno (adulti x notti x tariffa) delle prenotazioni con gli adulti
    indicati. Di default solo quelle non ancora versate."""
    q = (db.table("airbnb_prenotazioni")
           .select("id,check_in,check_out,adulti,tassa_versata,airbnb_alloggi(tassa_tariffa,tassa_max_notti)")
           .eq("stato", "confermata"))
    if solo_non_versate:
        q = q.eq("tassa_versata", False)
    n = 0
    for p in q.execute().data:
        t = _tassa(p.get("adulti"), _notti(p["check_in"], p["check_out"]), p.get("airbnb_alloggi"))
        if t is not None:
            db.table("airbnb_prenotazioni").update({"tassa_soggiorno": t}).eq("id", p["id"]).execute()
            n += 1
    return {"ricalcolate": n}


@mcp.tool()
def segna_tassa_versata(fino_al: str | None = None) -> dict:
    """Segna come versata la tassa di soggiorno di tutti i soggiorni finiti entro la data (default oggi)."""
    fino_al = fino_al or date.today().isoformat()
    righe = (db.table("airbnb_prenotazioni").select("id,tassa_soggiorno").eq("stato", "confermata")
               .eq("tassa_versata", False).gt("tassa_soggiorno", 0).lte("check_out", fino_al).execute().data)
    for r in righe:
        db.table("airbnb_prenotazioni").update({"tassa_versata": True}).eq("id", r["id"]).execute()
    return {"soggiorni": len(righe), "totale": round(sum(float(r["tassa_soggiorno"]) for r in righe), 2)}


def _eur(v) -> str:
    return f"{float(v or 0):.2f}".replace(".", ",")


@mcp.tool()
def export_commercialista(anno: int | None = None) -> str:
    """CSV per il commercialista (separatore ; e virgola decimale, si apre con Excel): soggiorni
    dell'anno con lordo, commissioni, ritenute, versato e tassa di soggiorno; tassa per mese; spese; totali."""
    anno = anno or date.today().year
    da, a = f"{anno}-01-01", f"{anno + 1}-01-01"
    pren = (db.table("airbnb_prenotazioni").select(CAMPI_PRENOTAZIONE + ",airbnb_alloggi(nome,tassa_max_notti)")
              .eq("stato", "confermata").gte("check_in", da).lt("check_in", a).order("check_in").execute().data)
    sp = (db.table("airbnb_spese").select("data,categoria,descrizione,importo,airbnb_alloggi(nome)")
            .gte("data", da).lt("data", a).order("data").execute().data)
    pul = (db.table("airbnb_pulizie").select("data,costo").gte("data", da).lt("data", a).execute().data)

    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow([f"Riepilogo affitti brevi {anno}"])
    w.writerow([])
    w.writerow(["SOGGIORNI"])
    w.writerow(["Stanza", "Canale", "Codice", "Ospite", "Prenotato il", "Arrivo", "Partenza", "Notti", "Ospiti",
                "Adulti", "Lordo", "Commissione", "Netto", "Ritenuta", "Versato", "Tassa soggiorno", "Tassa versata"])
    tot = dict(lordo=0.0, comm=0.0, netto=0.0, rit=0.0, tassa=0.0)
    tassa_mese: dict[str, list] = {}
    for p in pren:
        n = _notti(p["check_in"], p["check_out"])
        lordo, comm = float(p.get("importo_lordo") or 0), float(p.get("commissione") or 0)
        netto, rit = float(p.get("netto") or 0), float(p.get("ritenuta") or 0)
        tassa = float(p.get("tassa_soggiorno") or 0)
        for k, v in (("lordo", lordo), ("comm", comm), ("netto", netto), ("rit", rit), ("tassa", tassa)):
            tot[k] += v
        w.writerow([(p.get("airbnb_alloggi") or {}).get("nome", ""), (p.get("airbnb_canali") or {}).get("nome", "diretto"),
                    p.get("codice") or "", p.get("nome_ospite") or "", p.get("prenotata_il") or "",
                    p["check_in"], p["check_out"], n, p.get("ospiti") or "", p.get("adulti") or "",
                    _eur(lordo), _eur(comm), _eur(netto), _eur(rit), _eur(netto - rit), _eur(tassa),
                    "sì" if p.get("tassa_versata") else "no"])
        mx = (p.get("airbnb_alloggi") or {}).get("tassa_max_notti")
        m = tassa_mese.setdefault(p["check_in"][:7], [0, 0, 0.0])
        m[0] += 1
        m[1] += (p.get("adulti") or 0) * (min(n, mx) if mx else n)
        m[2] += tassa
    w.writerow(["TOTALE", "", "", "", "", "", "", sum(_notti(p["check_in"], p["check_out"]) for p in pren), "", "",
                _eur(tot["lordo"]), _eur(tot["comm"]), _eur(tot["netto"]), _eur(tot["rit"]),
                _eur(tot["netto"] - tot["rit"]), _eur(tot["tassa"]), ""])
    w.writerow([])
    w.writerow(["TASSA DI SOGGIORNO PER MESE (mese di arrivo)"])
    w.writerow(["Mese", "Soggiorni", "Pernottamenti tassati", "Imposta"])
    for mese in sorted(tassa_mese):
        s, pern, imp = tassa_mese[mese]
        w.writerow([mese, s, pern, _eur(imp)])
    w.writerow([])
    w.writerow(["SPESE"])
    w.writerow(["Data", "Categoria", "Descrizione", "Stanza", "Importo"])
    for s in sp:
        w.writerow([s["data"], s["categoria"], s.get("descrizione") or "",
                    (s.get("airbnb_alloggi") or {}).get("nome", "comune"), _eur(s["importo"])])
    tot_spese = sum(float(s["importo"]) for s in sp)
    tot_pul = sum(float(x.get("costo") or 0) for x in pul)
    w.writerow(["TOTALE SPESE", "", "", "", _eur(tot_spese)])
    w.writerow([])
    w.writerow(["RIEPILOGO"])
    for etichetta, v in (("Lordo", tot["lordo"]), ("Commissioni", tot["comm"]), ("Ritenute fiscali trattenute", tot["rit"]),
                         ("Versato in banca", tot["netto"] - tot["rit"]), ("Pulizie", tot_pul), ("Altre spese", tot_spese),
                         ("Utile", tot["netto"] - tot["rit"] - tot_pul - tot_spese),
                         ("Tassa di soggiorno incassata dagli ospiti", tot["tassa"])):
        w.writerow([etichetta, _eur(v)])
    return out.getvalue()


@mcp.tool()
def suggerimenti_prezzo(alloggio: str | None = None) -> dict:
    """Analisi dello storico per decidere i prezzi: occupazione, prezzo medio per notte, anticipo di
    prenotazione per mese, notti libere nei prossimi 3 mesi, prezzo minimo di pareggio e consigli."""
    aid = _alloggio_id(alloggio)
    oggi = date.today()
    al = (db.table("airbnb_alloggi").select("costo_pulizia_default,airbnb_canali(nome,commissione_pct,ritenuta_pct)")
            .eq("id", aid).single().execute().data)
    canale = next((c for c in al.get("airbnb_canali") or [] if c["nome"] == "airbnb"), None) or \
        ((al.get("airbnb_canali") or [{}])[0])
    pren = (db.table("airbnb_prenotazioni").select("check_in,check_out,importo_lordo,netto,ritenuta,prenotata_il,stato")
              .eq("alloggio_id", aid).in_("stato", ["confermata", "bloccata"]).order("check_in").execute().data)
    pren.sort(key=lambda p: str(p["check_in"]))
    conf = [p for p in pren if p["stato"] == "confermata"]
    NOMI = ["", "gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"]

    # notti occupate per (anno, mese), contando ogni notte nel suo mese
    occupate: dict[tuple, int] = {}
    for p in conf:
        d = _d(p["check_in"])
        while d < _d(p["check_out"]):
            occupate[(d.year, d.month)] = occupate.get((d.year, d.month), 0) + 1
            d += timedelta(days=1)
    # mesi "osservati": dal primo soggiorno al mese scorso (il mese in corso non è completo)
    mesi_storici = []
    if conf:
        y, m = _d(conf[0]["check_in"]).year, _d(conf[0]["check_in"]).month
        while (y, m) < (oggi.year, oggi.month):
            mesi_storici.append((y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    per_mese = {}
    primo = _d(conf[0]["check_in"]) if conf else None
    for (y, m) in mesi_storici:
        x = per_mese.setdefault(m, {"mese": m, "nome": NOMI[m], "giorni": 0, "notti": 0, "lordo": 0.0,
                                    "notti_prezzo": 0, "versato": 0.0, "anticipi": [], "soggiorni": 0})
        giorni = calendar.monthrange(y, m)[1]
        if (y, m) == (primo.year, primo.month):  # primo mese: conta solo da quando hai iniziato
            giorni -= primo.day - 1
        x["giorni"] += giorni
        x["notti"] += occupate.get((y, m), 0)
    for p in conf:
        ci = _d(p["check_in"])
        if (ci.year, ci.month) not in mesi_storici or p.get("importo_lordo") is None:
            continue
        x = per_mese[ci.month]
        n = _notti(p["check_in"], p["check_out"])
        x["soggiorni"] += 1
        x["lordo"] += float(p["importo_lordo"])
        x["versato"] += float(p.get("netto") or 0) - float(p.get("ritenuta") or 0)
        x["notti_prezzo"] += n
        if p.get("prenotata_il"):
            x["anticipi"].append((ci - _d(p["prenotata_il"])).days)

    mesi = []
    for m in sorted(per_mese):
        x = per_mese[m]
        mesi.append({
            "mese": m, "nome": x["nome"], "soggiorni": x["soggiorni"], "notti": x["notti"],
            "occupazione": round(100 * x["notti"] / x["giorni"]) if x["giorni"] else None,
            "prezzo_notte": round(x["lordo"] / x["notti_prezzo"], 2) if x["notti_prezzo"] else None,
            "versato_notte": round(x["versato"] / x["notti_prezzo"], 2) if x["notti_prezzo"] else None,
            "anticipo_giorni": round(sum(x["anticipi"]) / len(x["anticipi"])) if x["anticipi"] else None,
        })

    tot_notti = sum(x["notti_prezzo"] for x in per_mese.values())
    prezzo_medio = round(sum(x["lordo"] for x in per_mese.values()) / tot_notti, 2) if tot_notti else None
    durate = [_notti(p["check_in"], p["check_out"]) for p in conf]
    durata_media = round(sum(durate) / len(durate), 1) if durate else None

    # pareggio: prezzo per notte sotto cui il soggiorno non copre la pulizia
    quota = 1 - (float(canale.get("commissione_pct") or 0) + float(canale.get("ritenuta_pct") or 0)) / 100
    pulizia = float(al.get("costo_pulizia_default") or 0)
    pareggio = {n: round(pulizia / (n * quota), 2) for n in (1, 2, 3, 5)} if quota > 0 and pulizia else {}

    # prossimi 3 mesi
    prossimi = []
    storico = {x["mese"]: x for x in mesi}
    y, m = oggi.year, oggi.month
    for _ in range(3):
        giorni = calendar.monthrange(y, m)[1]
        inizio = max(date(y, m, 1), oggi)
        fine = date(y, m, giorni) + timedelta(days=1)
        occ = sum(1 for p in pren for i in range((fine - inizio).days)
                  if _d(p["check_in"]) <= inizio + timedelta(days=i) < _d(p["check_out"]))
        tot = (fine - inizio).days
        prossimi.append({"mese": f"{y}-{m:02d}", "nome": NOMI[m], "notti_da_vendere": tot, "notti_libere": tot - occ,
                         "occupazione": round(100 * occ / tot) if tot else None,
                         "occupazione_storica": (storico.get(m) or {}).get("occupazione"),
                         "prezzo_storico": (storico.get(m) or {}).get("prezzo_notte")})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    consigli = []
    for x in mesi:
        if x["occupazione"] is None or x["prezzo_notte"] is None:
            continue
        if x["occupazione"] >= 75 and (x["anticipo_giorni"] or 0) >= 30:
            consigli.append(f"{x['nome'].capitalize()}: occupazione {x['occupazione']}% con prenotazioni "
                            f"{x['anticipo_giorni']} giorni prima. Domanda alta: prova a salire del 10-15% "
                            f"sopra {x['prezzo_notte']:.0f} €.")
        elif x["occupazione"] >= 75:
            consigli.append(f"{x['nome'].capitalize()}: occupazione {x['occupazione']}%. "
                            f"Puoi provare un +5-10% sopra {x['prezzo_notte']:.0f} €.")
        elif x["occupazione"] >= 60 and (x["anticipo_giorni"] or 0) >= 40:
            consigli.append(f"{x['nome'].capitalize()}: gli ospiti prenotano in media {x['anticipo_giorni']} giorni "
                            f"prima e l'occupazione è {x['occupazione']}%. Il prezzo ({x['prezzo_notte']:.0f} €/notte) "
                            f"è probabilmente basso per chi prenota in anticipo: prova +10% sulle date lontane.")
        elif x["occupazione"] < 45:
            consigli.append(f"{x['nome'].capitalize()}: occupazione solo {x['occupazione']}%. "
                            f"Valuta uno sconto, un soggiorno minimo più breve o offerte last minute.")
    for x in prossimi:
        if x["occupazione_storica"] and x["occupazione"] is not None and x["occupazione"] + 20 < x["occupazione_storica"] \
                and x["mese"] != oggi.strftime("%Y-%m"):
            consigli.append(f"{x['nome'].capitalize()} {x['mese'][:4]}: sei al {x['occupazione']}% contro il "
                            f"{x['occupazione_storica']}% dell'anno scorso. Se a 3-4 settimane è ancora vuoto, abbassa.")
    buchi = [b for b in calendario_libero(giorni=60, alloggio=alloggio) if b["notti"] <= 2 and b["dal"] != oggi.isoformat()]
    if buchi:
        consigli.append(f"Hai {len(buchi)} buchi di 1-2 notti nei prossimi 60 giorni: sbloccali con un "
                        f"soggiorno minimo più basso per quelle date o uno sconto.")
    if pareggio and durata_media and durata_media < 3:
        consigli.append(f"Soggiorni brevi (media {durata_media} notti): con la pulizia a {pulizia:.0f} € "
                        f"valuta di addebitare le spese di pulizia agli ospiti.")
    if not consigli:
        consigli.append("Nessun segnale forte: mantieni i prezzi e riguarda i dati tra un mese.")

    return {"mesi": mesi, "prossimi": prossimi, "buchi": buchi, "pareggio": pareggio,
            "prezzo_medio_notte": prezzo_medio, "durata_media": durata_media, "consigli": consigli}


# ---------------------------------------------------------------- PWA e API
STATIC = Path(__file__).parent / "static"
APP_PASSWORD = os.environ.get("APP_PASSWORD") or os.environ.get("SYNC_TOKEN") or ""


def _api(fn):
    """Controlla la password dell'app e trasforma gli errori in JSON."""
    async def handler(request: Request):
        if not APP_PASSWORD or request.headers.get("x-app-password") != APP_PASSWORD:
            return JSONResponse({"errore": "password non valida"}, status_code=401)
        try:
            body = await request.json() if request.method in ("POST", "PUT") else {}
            risultato = await run_in_threadpool(fn, request, body or {})
            return JSONResponse(risultato)
        except Exception as e:
            return JSONResponse({"errore": str(e)}, status_code=400)
    return handler


def _num(body: dict, *chiavi: str) -> dict:
    """Tiene solo i campi presenti; stringhe vuote = non toccare."""
    return {k: body[k] for k in chiavi if k in body and body[k] not in ("", None)}


ROTTE_API = {
    ("GET", "/api/promemoria"): lambda r, b: promemoria(),
    ("GET", "/api/alloggi"): lambda r, b: alloggi(),
    ("POST", "/api/sync"): lambda r, b: sincronizza(),
    ("GET", "/api/prenotazioni"): lambda r, b: prenotazioni(
        dal=r.query_params.get("dal"), al=r.query_params.get("al"),
        includi_bloccate=r.query_params.get("bloccate") == "1"),
    ("POST", "/api/prenotazioni"): lambda r, b: aggiungi_prenotazione_manuale(**_num(
        b, "check_in", "check_out", "alloggio", "nome_ospite", "importo_lordo", "netto", "ospiti")),
    ("POST", "/api/prenotazioni/{id:int}"): lambda r, b: aggiorna_prenotazione(
        id=r.path_params["id"], **_num(b, "importo_lordo", "netto", "commissione", "ospiti",
                                       "nome_ospite", "tassa_soggiorno", "alloggiati_inviata",
                                       "tassa_versata", "note", "ritenuta", "adulti")),
    ("GET", "/api/pulizie"): lambda r, b: pulizie(solo_da_fare=r.query_params.get("da_pagare") != "1"),
    ("POST", "/api/pulizie/{id:int}"): lambda r, b: aggiorna_pulizia(
        id=r.path_params["id"], **_num(b, "avvisata", "fatta", "pagata", "costo", "note")),
    ("GET", "/api/spese"): lambda r, b: spese(mese=r.query_params.get("mese")),
    ("POST", "/api/spese"): lambda r, b: aggiungi_spesa(**_num(
        b, "importo", "categoria", "descrizione", "data", "alloggio", "comune")),
    ("POST", "/api/spese/{id:int}/elimina"): lambda r, b: elimina_spesa(r.path_params["id"]),
    ("GET", "/api/riepilogo"): lambda r, b: riepilogo(
        mese=r.query_params.get("mese"),
        anno=int(r.query_params["anno"]) if r.query_params.get("anno") else None),
    ("POST", "/api/alloggi"): lambda r, b: salva_alloggio(**_num(
        b, "id", "nome", "tipo", "posti_letto", "costo_pulizia_default", "prezzo_base",
        "prezzo_minimo", "annuncio_airbnb", "attivo", "tassa_tariffa", "tassa_max_notti")),
    ("POST", "/api/canali"): lambda r, b: salva_canale(**_num(
        b, "alloggio_id", "nome", "ical_url", "commissione_pct", "ritenuta_pct", "attivo")),
    ("POST", "/api/importa_csv"): lambda r, b: importa_csv_airbnb(
        testo=b.get("testo", ""), pulizie_passate_pagate=b.get("pulizie_passate_pagate", True),
        tassa_passata_versata=b.get("tassa_passata_versata", False)),
    ("POST", "/api/tassa/ricalcola"): lambda r, b: ricalcola_tassa_soggiorno(),
    ("POST", "/api/tassa/versata"): lambda r, b: segna_tassa_versata(b.get("fino_al") or None),
    ("GET", "/api/prezzi"): lambda r, b: suggerimenti_prezzo(),
    ("GET", "/api/liberi"): lambda r, b: calendario_libero(giorni=int(r.query_params.get("giorni", 60))),
}
for (metodo, percorso), funzione in ROTTE_API.items():
    mcp.custom_route(percorso, methods=[metodo])(_api(funzione))


def _statico(nome: str, tipo: str):
    async def handler(_: Request):
        return FileResponse(STATIC / nome, media_type=tipo, headers={"Cache-Control": "no-cache"})
    return handler


for nome, tipo in [("index.html", "text/html"), ("manifest.json", "application/manifest+json"),
                   ("sw.js", "text/javascript"), ("icon-192.png", "image/png"),
                   ("icon-512.png", "image/png")]:
    mcp.custom_route(f"/{nome}", methods=["GET"])(_statico(nome, tipo))
mcp.custom_route("/", methods=["GET"])(_statico("index.html", "text/html"))


@mcp.custom_route("/api/export", methods=["GET"])
async def export_endpoint(request: Request):
    if not APP_PASSWORD or request.headers.get("x-app-password") != APP_PASSWORD:
        return JSONResponse({"errore": "password non valida"}, status_code=401)
    anno = int(request.query_params.get("anno") or date.today().year)
    testo = await run_in_threadpool(export_commercialista, anno)
    return Response("\ufeff" + testo, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="affitti-{anno}.csv"'})


# ---------------------------------------------------------------- endpoint HTTP
@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


@mcp.custom_route("/sync", methods=["GET", "POST"])
async def sync_endpoint(request: Request) -> JSONResponse:
    """Da chiamare ogni ora con un cron esterno: /sync?token=SYNC_TOKEN"""
    if request.query_params.get("token") != os.environ.get("SYNC_TOKEN"):
        return JSONResponse({"errore": "token non valido"}, status_code=401)
    return JSONResponse(sincronizza())


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
