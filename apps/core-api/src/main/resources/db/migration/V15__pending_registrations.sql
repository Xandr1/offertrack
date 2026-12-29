-- Each user has at most one shortcut. The existing email links stay usable independently.
create table pending_registrations (
    user_id uuid primary key references users(id) on delete cascade,
    mail_id uuid not null references auth_mail_outbox(id) on delete cascade,
    proof_hash bytea not null check (octet_length(proof_hash) = 32),
    password_hash varchar(255) not null,
    verification_token_hash varchar(64),
    expires_at timestamptz not null
);

create index pending_registrations_expiry_idx on pending_registrations(expires_at);
create index pending_registrations_mail_idx on pending_registrations(mail_id);
