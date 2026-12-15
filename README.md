# mcp-airbnb

Server MCP per gestire la stanza su Airbnb (predisposto per più stanze e Booking).

## Setup
Tutte le tabelle hanno il prefisso `airbnb_`: si possono creare nello stesso progetto Supabase di mcp-home senza conflitti.
1. Supabase > SQL Editor: esegui `sql/schema.sql` (poi inserisci link iCal, commissione e costo pulizia).
2. Render: build `pip install -r requirements.txt`, start `python server.py`.
3. Variabili d'ambiente: `SUPABASE_URL`, `SUPABASE_KEY` (service_role), `SYNC_TOKEN`, `APP_PASSWORD` (password della PWA; se manca vale `SYNC_TOKEN`).
4. cron-job.org: ogni ora `https://TUO-SERVIZIO.onrender.com/sync?token=SYNC_TOKEN`.
5. PWA: apri `https://TUO-SERVIZIO.onrender.com/` dal telefono e aggiungila alla schermata Home.
6. Connettore Claude: `https://TUO-SERVIZIO.onrender.com/mcp`.

## Aggiungere stanza 2 o Booking
```sql
insert into airbnb_alloggi (nome) values ('Stanza 2');
insert into airbnb_canali (alloggio_id, nome, ical_url, commissione_pct)
  select id, 'booking', 'LINK_ICAL_BOOKING', 15 from airbnb_alloggi where nome = 'Stanza 1';
```
