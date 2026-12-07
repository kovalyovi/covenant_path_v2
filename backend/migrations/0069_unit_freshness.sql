-- 0069: per-unit sync freshness + the stale-data watchdog's alert state.
--
-- WHY: in Nov 2026 the daily sync died in CI ("Install dependencies") for ~3 weeks and NOBODY
-- knew — the only feedback was GitHub's red X, members' `updated_at` quietly froze, and leaders
-- reported weeks later that "the app HASN'T BEEN UPDATING". The failure alerts that existed all
-- lived INSIDE daily_sync.py, so a job that died before the script started could never fire one.
--
-- This table is the independent record the watchdog (scripts/freshness_watchdog.py, run by the
-- freshness-watchdog workflow on its own runner with its own minimal deps) reads:
--   * backend/sync.py stamps every unit a successful sync covered (last_synced_at = now(),
--     consecutive_missed_days = 0, alert state cleared → the next stale streak re-alerts);
--   * the watchdog counts missed ET days per unit and, at 2+ in a row, claims the alert
--     (last_alerted_at + alerted_for) so the owner gets ONE aggregated email per streak —
--     never one per unit, never one per day (the claim_stale_notification pattern, per unit).
--
-- A unit with zero covenant-path members still gets stamped: "covered by today's sync" is a
-- property of the sync, not of having rows to upsert, so empty units never false-alarm.
--
-- Additive + idempotent. Backfill: existing units inherit their stake's last good sync.

create table if not exists unit_freshness (
    unit_id                 uuid primary key references units(id) on delete cascade,
    stake_id                uuid references stakes(id) on delete cascade,
    last_synced_at          timestamptz,
    consecutive_missed_days integer not null default 0,
    last_alerted_at         timestamptz,
    alerted_for             timestamptz,  -- last_synced_at the current alert streak anchors to
    updated_at              timestamptz not null default now()
);

create index if not exists unit_freshness_stake_idx on unit_freshness (stake_id);

-- Ops-internal: written by the sync (DB connection) and the watchdog, read by neither clients
-- nor PostgREST. RLS on with no client policies (service-role / direct DB access bypasses it).
alter table unit_freshness enable row level security;

insert into unit_freshness (unit_id, stake_id, last_synced_at)
select u.id, u.stake_id, s.last_synced_at
  from units u join stakes s on s.id = u.stake_id
 where s.last_synced_at is not null
on conflict (unit_id) do nothing;

comment on table unit_freshness is
  'Per-unit daily-sync freshness (0069): stamped by every successful sync; counted by the '
  'freshness watchdog, which emails the owner once per streak when a unit misses 2+ daily '
  'updates in a row.';

notify pgrst, 'reload schema';
