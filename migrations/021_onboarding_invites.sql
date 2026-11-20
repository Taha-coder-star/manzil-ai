-- Onboarding draft IDs have no relation to live agency IDs or webhook routing.
CREATE TABLE onboarding_draft (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    agency_name TEXT NOT NULL CHECK (char_length(btrim(agency_name)) BETWEEN 1 AND 200),
    current_step SMALLINT NOT NULL DEFAULT 1 CHECK (current_step BETWEEN 1 AND 5),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE onboarding_invitation (
    draft_id UUID PRIMARY KEY REFERENCES onboarding_draft (id),
    email TEXT NOT NULL UNIQUE CHECK (email = lower(btrim(email)) AND email <> ''),
    token_hash TEXT NOT NULL UNIQUE CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    expires_at TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ
);

CREATE TABLE onboarding_membership (
    draft_id UUID PRIMARY KEY REFERENCES onboarding_draft (id),
    principal TEXT NOT NULL UNIQUE CHECK (principal <> ''),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE onboarding_session (
    token_hash TEXT PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    principal TEXT NOT NULL REFERENCES onboarding_membership (principal) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX onboarding_session_expires ON onboarding_session (expires_at);

DO $migration$
DECLARE
    table_name TEXT;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'onboarding_draft', 'onboarding_invitation', 'onboarding_membership', 'onboarding_session'
    ] LOOP
        EXECUTE format('REVOKE ALL ON %I FROM PUBLIC, manzil_app', table_name);
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', table_name);
    END LOOP;

    -- The migration/table owner issues and reissues invites via the operator CLI.
    FOREACH table_name IN ARRAY ARRAY[
        'onboarding_draft', 'onboarding_invitation', 'onboarding_session'
    ] LOOP
        EXECUTE format('CREATE POLICY onboarding_owner ON %I TO %I USING (true)',
                       table_name, current_user);
    END LOOP;
END
$migration$;

GRANT SELECT, UPDATE (current_step, revision, updated_at) ON onboarding_draft TO manzil_app;
GRANT SELECT, UPDATE (accepted_at) ON onboarding_invitation TO manzil_app;
GRANT SELECT, INSERT ON onboarding_membership TO manzil_app;
GRANT SELECT, INSERT, DELETE ON onboarding_session TO manzil_app;

CREATE POLICY onboarding_member_read ON onboarding_membership FOR SELECT TO manzil_app
    USING (principal = current_setting('app.onboarding_principal', true));

CREATE POLICY onboarding_invitation_match ON onboarding_invitation TO manzil_app
    USING (token_hash = current_setting('app.onboarding_invite', true))
    WITH CHECK (token_hash = current_setting('app.onboarding_invite', true));

CREATE POLICY onboarding_member_accept ON onboarding_membership FOR INSERT TO manzil_app
    WITH CHECK (
        principal = current_setting('app.onboarding_principal', true)
        AND EXISTS (
            SELECT FROM onboarding_invitation i
            WHERE i.draft_id = onboarding_membership.draft_id
              AND i.email = current_setting('app.onboarding_email', true)
              AND i.accepted_at IS NULL AND i.expires_at > statement_timestamp()
        )
    );

CREATE POLICY onboarding_own_draft ON onboarding_draft TO manzil_app
    USING (EXISTS (SELECT FROM onboarding_membership m WHERE m.draft_id = onboarding_draft.id));

CREATE POLICY onboarding_session_read ON onboarding_session FOR SELECT TO manzil_app
    USING (token_hash = current_setting('app.onboarding_session', true));

CREATE POLICY onboarding_session_start ON onboarding_session FOR INSERT TO manzil_app
    WITH CHECK (
        token_hash = current_setting('app.onboarding_session', true)
        AND principal = current_setting('app.onboarding_principal', true)
    );

CREATE POLICY onboarding_session_end ON onboarding_session FOR DELETE TO manzil_app
    USING (token_hash = current_setting('app.onboarding_session', true));
