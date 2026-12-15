-- =====================================================================
-- mcp-airbnb · AGGIORNAMENTO per chi ha eseguito lo schema vecchio (senza prefisso)
-- Rinomina le tabelle in airbnb_*, conservando i dati, poi crea trigger e viste nuovi.
-- Si può eseguire anche più volte: ogni passaggio salta se è già stato fatto.
-- Tocca solo gli oggetti dell'Airbnb, non le tabelle di Casa AI e Conti AI.
-- =====================================================================

-- 1. Via viste, trigger e funzione vecchi
drop view if exists v_riepilogo_mensile;
drop view if exists v_sovrapposizioni;
drop trigger if exists trg_prenotazioni_updated on prenotazioni;
drop trigger if exists trg_prenotazioni_pulizia on prenotazioni;
drop function if exists sync_pulizia();

-- 2. Tabelle rinominate (i dati restano)
alter table if exists alloggi       rename to airbnb_alloggi;
alter table if exists canali        rename to airbnb_canali;
alter table if exists prenotazioni  rename to airbnb_prenotazioni;
alter table if exists pulizie       rename to airbnb_pulizie;
alter table if exists spese         rename to airbnb_spese;
alter table if exists regole_prezzo rename to airbnb_regole_prezzo;
alter index if exists idx_prenotazioni_date rename to idx_airbnb_prenotazioni_date;

-- 3. Schema nuovo (le tabelle esistono già e vengono saltate)
-- =====================================================================
-- mcp-airbnb · Schema Supabase (PostgreSQL)
-- Oggi: 1 stanza + Airbnb. Predisposto per più stanze e per Booking:
-- basta inserire nuove righe in "airbnb_alloggi" e "airbnb_canali", senza toccare il codice.
-- Eseguire tutto in Supabase > SQL Editor.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. ALLOGGI: ogni unità affittabile (stanza o appartamento intero)
-- ---------------------------------------------------------------------
create table if not exists airbnb_alloggi (
  id                      bigint generated always as identity primary key,
  nome                    text not null unique,          -- es. "Stanza 1"
  tipo                    text not null default 'stanza'
                          check (tipo in ('stanza', 'appartamento')),
  posti_letto             int  not null default 2,
  costo_pulizia_default   numeric(10,2) not null default 0, -- quanto paghi la signora
  prezzo_base             numeric(10,2),                  -- prezzo per notte di riferimento
  prezzo_minimo           numeric(10,2),                  -- sotto questo non conviene
  attivo                  boolean not null default true,
  note                    text,
  created_at              timestamptz not null default now()
);

-- ---------------------------------------------------------------------
-- 2. CANALI: i calendari collegati a ogni alloggio (Airbnb, Booking, ...)
-- ---------------------------------------------------------------------
create table if not exists airbnb_canali (
  id                bigint generated always as identity primary key,
  alloggio_id       bigint not null references airbnb_alloggi(id) on delete cascade,
  nome              text not null
                    check (nome in ('airbnb', 'booking', 'diretto', 'altro')),
  ical_url          text,                                -- link iCal di esportazione
  commissione_pct   numeric(5,2) not null default 0,     -- % trattenuta dal canale
  attivo            boolean not null default true,
  ultimo_sync       timestamptz,
  created_at        timestamptz not null default now(),
  unique (alloggio_id, nome)
);

-- ---------------------------------------------------------------------
-- 3. PRENOTAZIONI
-- iCal fornisce solo date e un codice: gli importi si completano a mano
-- (o con Claude via MCP) dopo l'importazione.
-- ---------------------------------------------------------------------
create table if not exists airbnb_prenotazioni (
  id                  bigint generated always as identity primary key,
  alloggio_id         bigint not null references airbnb_alloggi(id) on delete cascade,
  canale_id           bigint references airbnb_canali(id) on delete set null,
  uid_ical            text,                               -- UID dell'evento iCal
  check_in            date not null,
  check_out           date not null,
  notti               int generated always as (check_out - check_in) stored,
  ospiti              int,
  nome_ospite         text,
  stato               text not null default 'confermata'
                      check (stato in ('confermata', 'cancellata', 'bloccata')),
  importo_lordo       numeric(10,2),                      -- pagato dall'ospite
  commissione         numeric(10,2),                      -- trattenuta dal canale
  netto               numeric(10,2),                      -- incassato da te
  tassa_soggiorno     numeric(10,2) default 0,
  tassa_versata       boolean not null default false,
  alloggiati_inviata  boolean not null default false,     -- schedina Alloggiati Web
  note                text,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  check (check_out > check_in),
  unique (canale_id, uid_ical)                            -- evita doppie importazioni
);

create index if not exists idx_airbnb_prenotazioni_date
  on airbnb_prenotazioni (alloggio_id, check_in, check_out);

-- ---------------------------------------------------------------------
-- 4. PULIZIE: una per check-out, create in automatico (vedi trigger)
-- ---------------------------------------------------------------------
create table if not exists airbnb_pulizie (
  id               bigint generated always as identity primary key,
  alloggio_id      bigint not null references airbnb_alloggi(id) on delete cascade,
  prenotazione_id  bigint unique references airbnb_prenotazioni(id) on delete cascade,
  data             date not null,
  costo            numeric(10,2) not null default 0,
  avvisata         boolean not null default false,  -- hai avvisato la signora
  fatta            boolean not null default false,
  pagata           boolean not null default false,
  note             text,
  created_at       timestamptz not null default now()
);

-- ---------------------------------------------------------------------
-- 5. SPESE: alloggio_id NULL = spesa comune a tutta la casa
-- (bollette, condominio, internet), ripartita tra gli alloggi.
-- ---------------------------------------------------------------------
create table if not exists airbnb_spese (
  id            bigint generated always as identity primary key,
  alloggio_id   bigint references airbnb_alloggi(id) on delete set null,
  data          date not null default current_date,
  categoria     text not null
                check (categoria in ('bollette', 'condominio', 'internet',
                                     'scorte', 'biancheria', 'manutenzione',
                                     'arredo', 'tasse', 'altro')),
  descrizione   text,
  importo       numeric(10,2) not null,
  ripartizione  text not null default 'uguale'
                check (ripartizione in ('uguale', 'notti')), -- solo per spese comuni
  created_at    timestamptz not null default now()
);

-- ---------------------------------------------------------------------
-- 6. REGOLE DI PREZZO: stagioni, weekend, ponti (fase 3)
-- ---------------------------------------------------------------------
create table if not exists airbnb_regole_prezzo (
  id              bigint generated always as identity primary key,
  alloggio_id     bigint references airbnb_alloggi(id) on delete cascade, -- NULL = tutti
  nome            text not null,                    -- es. "Alta stagione"
  data_da         date,
  data_a          date,
  giorni_sett     int[],                            -- 1=lun ... 7=dom; NULL = tutti
  variazione_pct  numeric(6,2),                     -- es. +20 o -15
  prezzo_fisso    numeric(10,2),                    -- in alternativa alla %
  priorita        int not null default 0,
  attiva          boolean not null default true
);

-- =====================================================================
-- TRIGGER
-- =====================================================================

-- updated_at automatico sulle prenotazioni
create or replace function airbnb_set_updated_at() returns trigger as $$
begin
  new.updated_at := now();
  return new;
end;
$$ language plpgsql;

drop trigger if exists trg_airbnb_prenotazioni_updated on airbnb_prenotazioni;
create trigger trg_airbnb_prenotazioni_updated
  before update on airbnb_prenotazioni
  for each row execute function airbnb_set_updated_at();

-- Pulizia creata/aggiornata/cancellata insieme alla prenotazione
create or replace function airbnb_sync_pulizia() returns trigger as $$
begin
  if new.stato = 'confermata' then
    insert into airbnb_pulizie (alloggio_id, prenotazione_id, data, costo)
    select new.alloggio_id, new.id, new.check_out, a.costo_pulizia_default
    from airbnb_alloggi a where a.id = new.alloggio_id
    on conflict (prenotazione_id)
      do update set data = excluded.data, alloggio_id = excluded.alloggio_id;
  else
    delete from airbnb_pulizie where prenotazione_id = new.id and not fatta;
  end if;
  return new;
end;
$$ language plpgsql;

drop trigger if exists trg_airbnb_prenotazioni_pulizia on airbnb_prenotazioni;
create trigger trg_airbnb_prenotazioni_pulizia
  after insert or update of check_out, stato, alloggio_id on airbnb_prenotazioni
  for each row execute function airbnb_sync_pulizia();

-- =====================================================================
-- VISTE
-- =====================================================================

-- Doppie prenotazioni sullo stesso alloggio (es. Airbnb + Booking)
create or replace view airbnb_v_sovrapposizioni as
select a.nome as alloggio,
       p1.id as prenotazione_1, c1.nome as canale_1,
       p2.id as prenotazione_2, c2.nome as canale_2,
       greatest(p1.check_in, p2.check_in)  as dal,
       least(p1.check_out, p2.check_out)   as al
from airbnb_prenotazioni p1
join airbnb_prenotazioni p2
  on p1.alloggio_id = p2.alloggio_id
 and p1.id < p2.id
 and p1.check_in < p2.check_out
 and p2.check_in < p1.check_out
join airbnb_alloggi a on a.id = p1.alloggio_id
left join airbnb_canali c1 on c1.id = p1.canale_id
left join airbnb_canali c2 on c2.id = p2.canale_id
where p1.stato = 'confermata' and p2.stato = 'confermata';

-- Riepilogo mensile per alloggio (spese comuni ripartite in parti uguali
-- tra gli alloggi attivi; la ripartizione per notti si calcola nell'app)
create or replace view airbnb_v_riepilogo_mensile as
with mesi as (
  select alloggio_id, date_trunc('month', check_in)::date as mese,
         count(*)                         as prenotazioni,
         sum(notti)                       as notti,
         coalesce(sum(importo_lordo), 0)  as lordo,
         coalesce(sum(commissione), 0)    as commissioni,
         coalesce(sum(netto), 0)          as netto,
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
select al.nome as alloggio, k.mese,
       coalesce(m.prenotazioni, 0) as prenotazioni,
       coalesce(m.notti, 0)        as notti,
       coalesce(m.lordo, 0)        as lordo,
       coalesce(m.commissioni, 0)  as commissioni,
       coalesce(m.netto, 0)        as netto,
       coalesce(p.pulizie, 0)      as pulizie,
       coalesce(d.spese, 0) + coalesce(c.quota, 0) as spese,
       coalesce(m.netto, 0) - coalesce(p.pulizie, 0)
         - coalesce(d.spese, 0) - coalesce(c.quota, 0) as utile,
       coalesce(m.tassa_soggiorno, 0) as tassa_soggiorno
from chiavi k
join airbnb_alloggi al on al.id = k.alloggio_id
left join mesi m       on m.alloggio_id = k.alloggio_id and m.mese = k.mese
left join pul p        on p.alloggio_id = k.alloggio_id and p.mese = k.mese
left join sp_dirette d on d.alloggio_id = k.alloggio_id and d.mese = k.mese
left join sp_comuni c  on c.mese = k.mese
order by k.mese desc, al.nome;

-- =====================================================================
-- SICUREZZA: RLS attiva senza policy = accesso solo dal server
-- (che usa la service_role key, come nelle altre app)
-- =====================================================================
alter table airbnb_alloggi        enable row level security;
alter table airbnb_canali         enable row level security;
alter table airbnb_prenotazioni   enable row level security;
alter table airbnb_pulizie        enable row level security;
alter table airbnb_spese          enable row level security;
alter table airbnb_regole_prezzo  enable row level security;

-- =====================================================================
-- DATI INIZIALI: 1 stanza + Airbnb
-- Sostituisci costo pulizia, commissione e link iCal con i tuoi valori.
-- Link iCal: Airbnb > Calendario > Disponibilità > Esporta calendario.
-- =====================================================================
insert into airbnb_alloggi (nome, tipo, posti_letto, costo_pulizia_default)
values ('Stanza 1', 'stanza', 2, 0)
on conflict (nome) do nothing;

insert into airbnb_canali (alloggio_id, nome, ical_url, commissione_pct)
select id, 'airbnb', 'INCOLLA_QUI_IL_LINK_ICAL_AIRBNB', 3
from airbnb_alloggi where nome = 'Stanza 1'
on conflict (alloggio_id, nome) do nothing;

-- In futuro, per aggiungere stanza 2 e Booking basterà:
-- insert into airbnb_alloggi (nome) values ('Stanza 2');
-- insert into airbnb_canali (alloggio_id, nome, ical_url, commissione_pct)
--   select id, 'booking', 'LINK_ICAL_BOOKING', 15 from airbnb_alloggi where nome = 'Stanza 1';

-- 4. Fa vedere subito le tabelle nuove all'API di Supabase
notify pgrst, 'reload schema';
