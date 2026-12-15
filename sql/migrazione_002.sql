-- =====================================================================
-- mcp-airbnb · MIGRAZIONE 002: import CSV Airbnb, ritenuta fiscale, codice prenotazione
-- Da eseguire una volta in Supabase > SQL Editor (progetto mcp-home).
-- Si può rieseguire senza problemi. Non tocca le tabelle di Casa AI e Conti AI.
-- =====================================================================

alter table airbnb_alloggi      add column if not exists annuncio_airbnb text;
alter table airbnb_canali       add column if not exists ritenuta_pct numeric(5,2) not null default 0;
alter table airbnb_prenotazioni add column if not exists codice   text;
alter table airbnb_prenotazioni add column if not exists ritenuta numeric(10,2) default 0;
create index if not exists idx_airbnb_prenotazioni_codice on airbnb_prenotazioni (codice);

-- Dal tuo CSV: Airbnb trattiene il 21% di ritenuta e, da agosto 2026, il 18,9% di commissione
update airbnb_canali set ritenuta_pct = 21 where nome = 'airbnb' and ritenuta_pct = 0;
update airbnb_canali set commissione_pct = 18.9 where nome = 'airbnb' and commissione_pct = 3;

-- Codici già salvati nelle note dalla sincronizzazione ("Codice HM...") -> colonna codice
update airbnb_prenotazioni
   set codice = substring(note from 'Codice ([A-Z0-9]+)'),
       note = nullif(trim(regexp_replace(note, 'Codice [A-Z0-9]+', '')), '')
 where codice is null and note ~ 'Codice [A-Z0-9]+';

-- Vista riepilogo con ritenuta e "versato" (quello che arriva in banca)
drop view if exists airbnb_v_riepilogo_mensile;
create or replace view airbnb_v_riepilogo_mensile as
with mesi as (
  select alloggio_id, date_trunc('month', check_in)::date as mese,
         count(*)                         as prenotazioni,
         sum(notti)                       as notti,
         coalesce(sum(importo_lordo), 0)  as lordo,
         coalesce(sum(commissione), 0)    as commissioni,
         coalesce(sum(netto), 0)          as netto,
         coalesce(sum(ritenuta), 0)       as ritenute,
         coalesce(sum(tassa_soggiorno),0) as tassa_soggiorno
  from airbnb_prenotazioni where stato = 'confermata'
  group by 1, 2
),
pul as (
  select alloggio_id, date_trunc('month', data)::date as mese, sum(costo) as pulizie
  from airbnb_pulizie group by 1, 2
),
sp_dirette as (
  select alloggio_id, date_trunc('month', data)::date as mese, sum(importo) as spese
  from airbnb_spese where alloggio_id is not null group by 1, 2
),
sp_comuni as (
  select date_trunc('month', data)::date as mese,
         sum(importo) / nullif((select count(*) from airbnb_alloggi where attivo), 0) as quota
  from airbnb_spese where alloggio_id is null group by 1
),
chiavi as (
  select alloggio_id, mese from mesi
  union select alloggio_id, mese from pul
  union select alloggio_id, mese from sp_dirette
  union select a.id, c.mese from sp_comuni c cross join airbnb_alloggi a where a.attivo
)
-- netto = dopo la commissione; versato = netto - ritenuta (quello che arriva in banca)
-- utile = versato - pulizie - spese
select al.nome as alloggio, k.mese,
       coalesce(m.prenotazioni, 0) as prenotazioni,
       coalesce(m.notti, 0)        as notti,
       coalesce(m.lordo, 0)        as lordo,
       coalesce(m.commissioni, 0)  as commissioni,
       coalesce(m.netto, 0)        as netto,
       coalesce(m.ritenute, 0)     as ritenute,
       coalesce(m.netto, 0) - coalesce(m.ritenute, 0) as versato,
       coalesce(p.pulizie, 0)      as pulizie,
       coalesce(d.spese, 0) + coalesce(c.quota, 0) as spese,
       coalesce(m.netto, 0) - coalesce(m.ritenute, 0) - coalesce(p.pulizie, 0)
         - coalesce(d.spese, 0) - coalesce(c.quota, 0) as utile,
       coalesce(m.tassa_soggiorno, 0) as tassa_soggiorno
from chiavi k
join airbnb_alloggi al on al.id = k.alloggio_id
left join mesi m       on m.alloggio_id = k.alloggio_id and m.mese = k.mese
left join pul p        on p.alloggio_id = k.alloggio_id and p.mese = k.mese
left join sp_dirette d on d.alloggio_id = k.alloggio_id and d.mese = k.mese
left join sp_comuni c  on c.mese = k.mese
order by k.mese desc, al.nome;

notify pgrst, 'reload schema';
