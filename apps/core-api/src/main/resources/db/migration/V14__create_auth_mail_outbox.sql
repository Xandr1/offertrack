create table auth_mail_outbox (
    id uuid primary key,
    enqueue_order bigint generated always as identity unique,
    user_id uuid not null references users(id) on delete cascade,
    purpose varchar(40) not null check (purpose in ('EMAIL_VERIFICATION', 'PASSWORD_RESET', 'PASSWORD_CHANGED')),
    address_binding varchar(64) not null check (address_binding ~ '^[0-9a-f]{64}$'),
    created_at timestamptz not null,
    expires_at timestamptz not null,
    due_at timestamptz not null,
    attempts integer not null default 0 check (attempts >= 0),
    state varchar(20) not null check (state in ('PENDING', 'CLAIMED', 'COMPLETE', 'CANCELLED', 'FAILED')),
    attempt_id uuid,
    lease_until timestamptz,
    finished_at timestamptz,
    outcome varchar(32),
    check (expires_at > created_at),
    check ((state = 'CLAIMED') = (attempt_id is not null and lease_until is not null)),
    check ((state in ('COMPLETE', 'CANCELLED', 'FAILED')) = (finished_at is not null))
);

create unique index auth_mail_outbox_active_idx on auth_mail_outbox (user_id, purpose)
    where state in ('PENDING', 'CLAIMED') and purpose in ('EMAIL_VERIFICATION', 'PASSWORD_RESET');
create index auth_mail_outbox_active_order_idx on auth_mail_outbox (user_id, purpose, enqueue_order)
    where state in ('PENDING', 'CLAIMED');
create index auth_mail_outbox_due_idx on auth_mail_outbox (due_at, id)
    where state = 'PENDING';
create index auth_mail_outbox_lease_idx on auth_mail_outbox (lease_until, id)
    where state = 'CLAIMED';
create index auth_mail_outbox_finished_idx on auth_mail_outbox (finished_at, id)
    where finished_at is not null;
