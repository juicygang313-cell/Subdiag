-- SubaruDiag: общая база отчётов и знаний.
-- Выполнить один раз: Supabase → SQL Editor → New query → вставить всё → Run.
--
-- Права:
--   программа у пользователей (ключ anon) может только ДОБАВЛЯТЬ отчёты, журналы и сообщения,
--   и ЧИТАТЬ общую базу знаний (названия блоков, расшифровки кодов);
--   читать отчёты и публиковать знания может только разработчик (ключ service_role).

create table if not exists scans (
  id            bigint generated always as identity primary key,
  created_at    timestamptz not null default now(),
  install_id    text not null check (length(install_id) <= 64),
  car_id        text check (length(car_id) <= 64),          -- хеш VIN: считать разные машины, не раскрывая VIN
  vin_model     text check (length(vin_model) <= 20),       -- первые 11 знаков VIN (модель, год, завод) + звёздочки
  app_version   text check (length(app_version) <= 20),
  adapter       text check (length(adapter) <= 160),
  voltage       real,
  total_codes   int,
  unknown_codes text[] default '{}',
  modules       jsonb not null,
  constraint scans_size check (pg_column_size(modules) < 200000)
);

create table if not exists logs (
  id          bigint generated always as identity primary key,
  created_at  timestamptz not null default now(),
  install_id  text not null check (length(install_id) <= 64),
  note        text check (length(note) <= 2000),
  log         text not null check (length(log) <= 800000)
);

create table if not exists feedback (
  id          bigint generated always as identity primary key,
  created_at  timestamptz not null default now(),
  install_id  text not null check (length(install_id) <= 64),
  contact     text check (length(contact) <= 200),
  message     text not null check (length(message) <= 4000)
);

create table if not exists kb_modules (
  module_id   text primary key check (length(module_id) <= 8),
  name        text not null check (length(name) <= 120),
  updated_at  timestamptz not null default now()
);

create table if not exists kb_codes (
  code        text primary key check (length(code) <= 12),
  title       text not null check (length(title) <= 300),
  severity    text not null default 'medium' check (severity in ('high', 'medium', 'low')),
  checks      jsonb not null default '[]',
  updated_at  timestamptz not null default now()
);

alter table scans      enable row level security;
alter table logs       enable row level security;
alter table feedback   enable row level security;
alter table kb_modules enable row level security;
alter table kb_codes   enable row level security;

drop policy if exists app_insert on scans;
drop policy if exists app_insert on logs;
drop policy if exists app_insert on feedback;
drop policy if exists app_read on kb_modules;
drop policy if exists app_read on kb_codes;
create policy app_insert on scans    for insert to anon with check (true);
create policy app_insert on logs     for insert to anon with check (true);
create policy app_insert on feedback for insert to anon with check (true);
create policy app_read   on kb_modules for select to anon using (true);
create policy app_read   on kb_codes   for select to anon using (true);

-- Сводки для разработчика (anon их не увидит: security_invoker + RLS)
create or replace view unknown_codes_summary with (security_invoker = on) as
  select code,
         count(*)                   as times,
         count(distinct car_id)     as cars,
         max(created_at)            as last_seen
  from scans, unnest(unknown_codes) as code
  where code not in (select k.code from kb_codes k)
  group by code
  order by times desc;

create or replace view modules_summary with (security_invoker = on) as
  select m->>'id'                   as module_id,
         max(m->>'name')            as name,
         max(m->>'protocol')        as protocol,
         count(*)                   as times,
         count(distinct s.car_id)   as cars,
         string_agg(distinct s.vin_model, ', ') as models,
         bool_or(coalesce(m->>'name', '') like '%имя не задано%'
                 and (m->>'id') not in (select k.module_id from kb_modules k)) as unnamed
  from scans s, jsonb_array_elements(s.modules) as m
  group by m->>'id'
  order by unnamed desc, times desc;

-- ===== Версия 1.0: что помогло от ошибки (статистика ремонтов) =====
-- Пользователи присылают короткий текст. Остальным он показывается только после того,
-- как вы поставите галочку approved в таблице fixes (Table Editor) — защита от мусора и спама.
create table if not exists fixes (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  install_id text, app_version text,
  code text not null, model text, fix text not null,
  approved boolean not null default false
);
alter table fixes enable row level security;
drop policy if exists app_insert on fixes;
create policy app_insert on fixes for insert to anon
  with check (approved = false and char_length(fix) between 3 and 200 and char_length(code) <= 12);
create or replace view fixes_summary as
  select upper(code) as code, min(fix) as fix, count(*) as votes
  from fixes where approved group by upper(code), lower(trim(fix));
grant select on fixes_summary to anon;
