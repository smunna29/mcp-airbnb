"""mcp-airbnb · server MCP per gestire la stanza su Airbnb (predisposto per più stanze e Booking).

Variabili d'ambiente (Render > Environment):
  SUPABASE_URL   URL del progetto Supabase
  SUPABASE_KEY   service_role key (le tabelle hanno RLS attiva)
  SYNC_TOKEN     parola segreta per /sync (usata da un cron esterno)
  APP_PASSWORD   password per aprire la PWA (se manca si usa SYNC_TOKEN)
  PORT           impostata da Render
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from supabase import create_client

from ical_sync import classifica_evento, codice_prenotazione, notti_libere, parse_ical

db = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
mcp = FastMCP("mcp-airbnb", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))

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
    esito = {"canali": 0, "nuove_o_aggiornate": 0, "cancellate": 0, "errori": []}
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

        visti = set()
        for ev in eventi:
            visti.add(ev["uid"])
            riga = {
                "alloggio_id": c["alloggio_id"],
                "canale_id": c["id"],
                "uid_ical": ev["uid"],
                "check_in": ev["check_in"].isoformat(),
                "check_out": ev["check_out"].isoformat(),
                "stato": classifica_evento(ev, c["nome"]),
            }
            # Gli importi inseriti a mano non vengono toccati: l'upsert aggiorna solo questi campi
            db.table("airbnb_prenotazioni").upsert(riga, on_conflict="canale_id,uid_ical").execute()
            codice = codice_prenotazione(ev)
            if codice:
                (db.table("airbnb_prenotazioni").update({"note": f"Codice {codice}"})
                   .eq("canale_id", c["id"]).eq("uid_ical", ev["uid"]).is_("note", "null").execute())
            esito["nuove_o_aggiornate"] += 1

        # Prenotazioni future sparite dal calendario = cancellate
        future = (db.table("airbnb_prenotazioni").select("id,uid_ical")
                    .eq("canale_id", c["id"]).neq("stato", "cancellata")
                    .gte("check_out", oggi.isoformat()).execute().data)
        for p in future:
            if p["uid_ical"] and p["uid_ical"] not in visti:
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
           .select("id,check_in,check_out,notti,ospiti,nome_ospite,stato,importo_lordo,"
                   "commissione,netto,tassa_soggiorno,alloggiati_inviata,note,"
                   "airbnb_alloggi(nome),airbnb_canali(nome)")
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
                          note: str | None = None) -> dict:
    """Completa i dati di una prenotazione. Se dai solo il lordo, commissione e netto
    vengono calcolati con la percentuale del canale."""
    campi = {k: v for k, v in {
        "importo_lordo": importo_lordo, "netto": netto, "commissione": commissione,
        "ospiti": ospiti, "nome_ospite": nome_ospite, "tassa_soggiorno": tassa_soggiorno,
        "alloggiati_inviata": alloggiati_inviata, "tassa_versata": tassa_versata, "note": note,
    }.items() if v is not None}
    if importo_lordo is not None and netto is None and commissione is None:
        p = db.table("airbnb_prenotazioni").select("airbnb_canali(commissione_pct)").eq("id", id).single().execute().data
        pct = float((p.get("airbnb_canali") or {}).get("commissione_pct") or 0)
        campi["commissione"] = round(importo_lordo * pct / 100, 2)
        campi["netto"] = round(importo_lordo - campi["commissione"], 2)
    elif netto is not None and importo_lordo is not None and commissione is None:
        campi["commissione"] = round(importo_lordo - netto, 2)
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
    campi = ["prenotazioni", "notti", "lordo", "commissioni", "netto", "pulizie",
             "spese", "utile", "tassa_soggiorno"]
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
    base = "id,check_in,check_out,nome_ospite,airbnb_alloggi(nome),airbnb_canali(nome)"
    return {
        "alloggiati_da_inviare": db.table("airbnb_prenotazioni").select(base).eq("stato", "confermata")
            .eq("alloggiati_inviata", False).gte("check_in", (oggi - timedelta(days=2)).isoformat())
            .lte("check_in", tra7).order("check_in").execute().data,
        "pulizie_da_avvisare": db.table("airbnb_pulizie").select("id,data,airbnb_alloggi(nome)")
            .eq("avvisata", False).eq("fatta", False).lte("data", tra7).order("data").execute().data,
        "importi_mancanti": db.table("airbnb_prenotazioni").select(base).eq("stato", "confermata")
            .is_("netto", "null").lte("check_in", tra7).order("check_in").execute().data,
        "tasse_soggiorno_da_versare": db.table("airbnb_prenotazioni").select(base + ",tassa_soggiorno")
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
                      "airbnb_canali(nome,commissione_pct,attivo,ultimo_sync)")
              .order("id").execute().data)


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
                                       "tassa_versata", "note")),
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
