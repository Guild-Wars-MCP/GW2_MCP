-- Budget reservation ledger (credible-challenge C1). Admission reserves an
-- estimated cost atomically under an advisory lock; the run settles the
-- reservation with actual cost. The monthly budget is the sum of settled
-- rows plus still-live (unexpired) reservations, so concurrent admissions
-- cannot all claim the same remaining capacity, and a write-failing DB now
-- fails CLOSED (no reservation insert -> no admission).
create table if not exists budget_ledger (
    reservation_id  uuid primary key,
    amount_usd      numeric(10,6) not null,
    state           text not null check (state in ('reserved', 'settled')),
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);
create index if not exists budget_ledger_created_idx on budget_ledger (created_at);

-- Backfill the current month's committed spend so the budget sum is
-- continuous across the cutover from sum(run_traces.cost_usd).
insert into budget_ledger (reservation_id, amount_usd, state, created_at)
select run_id, coalesce(cost_usd, 0), 'settled', created_at
from run_traces
where created_at >= date_trunc('month', now())
on conflict (reservation_id) do nothing;
