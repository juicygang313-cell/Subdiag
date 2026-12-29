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
