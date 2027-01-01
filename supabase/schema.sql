-- Run this SQL in Supabase Dashboard -> SQL Editor once you create your project.
-- Follows Supabase Postgres best practices: timestamptz, constraints, index, and RLS enabled.

create table if not exists public.events (
  id text primary key,
  name text not null,
  date text not null,
  drive_folder_id text,
  drive_folder_name text,
  status text not null default 'Ready',
  photo_count integer not null default 0 check (photo_count >= 0),
  face_count integer not null default 0 check (face_count >= 0),
  access_pin text,
  watermark_enabled boolean not null default false,
  watermark_text text not null default '',
  allow_download boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- Safe idempotent migration for existing Supabase projects
alter table public.events add column if not exists access_pin text;
alter table public.events add column if not exists watermark_enabled boolean not null default false;
alter table public.events add column if not exists watermark_text text not null default '';
alter table public.events add column if not exists allow_download boolean not null default true;

create index if not exists events_created_at_idx
  on public.events (created_at desc);

create table if not exists public.admin_settings (
  id text primary key default 'default' check (id = 'default'),
  admin_name text not null default 'Sushant',
  admin_email text not null default 'admin@example.com',
  face_threshold double precision not null default 0.45
    check (face_threshold >= 0.30 and face_threshold <= 0.90),
  auto_index boolean not null default true,
  auto_sync boolean not null default true,
  index_after_sync boolean not null default true,
  updated_at timestamptz not null default now()
);

insert into public.admin_settings (id)
values ('default')
on conflict (id) do nothing;

create table if not exists public.oauth_tokens (
  provider text primary key,
  email text,
  encrypted_payload text not null,
  updated_at timestamptz not null default now()
);

create table if not exists public.takedown_requests (
  id text primary key,
  event_id text not null,
  event_name text not null default '',
  filename text not null,
  requester_name text not null default '',
  requester_email text not null default '',
  reason text not null default '',
  status text not null default 'pending',
  created_at timestamptz not null default now(),
  resolved_at timestamptz
);

create index if not exists takedown_requests_status_created_idx
  on public.takedown_requests (status, created_at desc);

create table if not exists public.revoked_tokens (
  jti text primary key,
  expires_at double precision not null
);

create table if not exists public.job_progress (
  job_key text primary key,
  payload text not null,
  updated_at timestamptz not null default now()
);

create table if not exists public.event_locks (
  event_id text primary key,
  owner text not null,
  expires_at double precision not null
);

create table if not exists public.search_sessions (
  sid text primary key,
  payload text not null,
  expires_at double precision not null
);

-- Enable RLS on all exposed public tables.
-- No anon/authenticated policies are added because only the Flask backend
-- accesses these tables using SUPABASE_SERVICE_ROLE_KEY (server-side only).
alter table public.events enable row level security;
alter table public.admin_settings enable row level security;
alter table public.oauth_tokens enable row level security;
alter table public.takedown_requests enable row level security;
alter table public.revoked_tokens enable row level security;
alter table public.job_progress enable row level security;
alter table public.event_locks enable row level security;
alter table public.search_sessions enable row level security;
