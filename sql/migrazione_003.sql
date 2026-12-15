-- =====================================================================
-- mcp-airbnb · MIGRAZIONE 003: tassa di soggiorno automatica e suggerimenti di prezzo
-- Da eseguire una volta in Supabase > SQL Editor (progetto mcp-home). Si può rieseguire.
-- =====================================================================

alter table airbnb_alloggi      add column if not exists tassa_tariffa   numeric(6,2) not null default 0;
alter table airbnb_alloggi      add column if not exists tassa_max_notti int;
alter table airbnb_prenotazioni add column if not exists adulti          int;
alter table airbnb_prenotazioni add column if not exists prenotata_il    date;

notify pgrst, 'reload schema';
