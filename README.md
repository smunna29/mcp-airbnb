# mcp-airbnb

App (PWA + server MCP) per gestire la casa su Airbnb: calendario, pulizie, conti, ritenuta fiscale.
Predisposta per più stanze e per Booking. Tutte le tabelle hanno il prefisso `airbnb_`:
convivono nello stesso progetto Supabase di mcp-home senza conflitti.

## Installazione nuova
1. Supabase > SQL Editor: esegui `sql/schema.sql`.
2. Render: build `pip install -r requirements.txt`, start `python server.py`, `PYTHON_VERSION=3.12.8`.
3. Variabili: `SUPABASE_URL`, `SUPABASE_KEY` (service_role), `SYNC_TOKEN`, `APP_PASSWORD` (facoltativa, altrimenti vale `SYNC_TOKEN`),
   `MCP_SECRET` (facoltativa: l'indirizzo per il connettore Claude è `/mcp-<MCP_SECRET>`, altrimenti `/mcp-<SYNC_TOKEN>`).
4. Apri `https://mcp-airbnb.onrender.com/`, entra con la password, vai in Impostazioni e incolla il link iCal di Airbnb.
5. cron-job.org: ogni ora `https://mcp-airbnb.onrender.com/sync?token=SYNC_TOKEN`.

## Aggiornamenti del database
- `sql/migrazione_002.sql`: import CSV Airbnb, ritenuta fiscale, codice prenotazione.
- `sql/migrazione_003.sql`: tassa di soggiorno automatica, adulti, data di prenotazione (per i suggerimenti di prezzo).

## Uso
- Oggi: cose da fare, prossimi soggiorni, buchi nel calendario.
- Calendario: mese con occupazione, arrivi e pulizie; sotto, suggerimenti di prezzo e storico per mese.
- Conti: utile, versato in banca, ritenuta, spese. In fondo "Importa CSV Airbnb"
  (Airbnb > Guadagni > cronologia transazioni > esporta CSV), consigliato una volta al mese.
  "Scarica riepilogo" crea il file per il commercialista.
- Impostazioni: stanze, costo pulizia, tassa di soggiorno, link iCal, commissione e ritenuta, collegamento a Booking.
