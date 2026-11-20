ALTER TABLE onboarding_draft
    ADD COLUMN review_status TEXT NOT NULL DEFAULT 'draft'
        CHECK (review_status IN ('draft', 'submitted', 'changes_requested', 'approved')),
    ADD COLUMN reopened_section SMALLINT CHECK (reopened_section BETWEEN 1 AND 5),
    ADD COLUMN reviewer_email TEXT,
    ADD CHECK ((review_status = 'changes_requested') = (reopened_section IS NOT NULL));

CREATE TABLE onboarding_reviewer_session (
    token_hash TEXT PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    principal TEXT NOT NULL,
    email TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX onboarding_reviewer_session_expires ON onboarding_reviewer_session (expires_at);

CREATE TABLE onboarding_review_event (
    draft_id UUID NOT NULL REFERENCES onboarding_draft (id),
    source_revision INTEGER NOT NULL CHECK (source_revision >= 0),
    action TEXT NOT NULL CHECK (action IN ('submitted', 'resubmitted', 'claimed', 'note', 'returned', 'approved')),
    actor_email TEXT NOT NULL,
    note TEXT CHECK (char_length(note) BETWEEN 1 AND 2000),
    section SMALLINT CHECK (section BETWEEN 1 AND 5),
    snapshot JSONB,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (draft_id, source_revision),
    CHECK ((action IN ('submitted', 'resubmitted')) = (snapshot IS NOT NULL)),
    CHECK ((action = 'returned') = (section IS NOT NULL)),
    CHECK (action NOT IN ('note', 'returned') OR note IS NOT NULL)
);

REVOKE ALL ON onboarding_reviewer_session, onboarding_review_event FROM PUBLIC, manzil_app;
GRANT SELECT, INSERT, DELETE ON onboarding_reviewer_session TO manzil_app;
GRANT SELECT, INSERT ON onboarding_review_event TO manzil_app;
GRANT UPDATE (review_status, reopened_section, reviewer_email) ON onboarding_draft TO manzil_app;
ALTER TABLE onboarding_reviewer_session ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_reviewer_session FORCE ROW LEVEL SECURITY;
ALTER TABLE onboarding_review_event ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_review_event FORCE ROW LEVEL SECURITY;

CREATE POLICY onboarding_reviewer_token ON onboarding_reviewer_session TO manzil_app
    USING (token_hash = current_setting('app.onboarding_review_token', true));

DO $migration$
BEGIN
    EXECUTE format('CREATE POLICY onboarding_reviewer_session_owner ON onboarding_reviewer_session TO %I USING (true)',
                   current_user);
END
$migration$;

-- Review access ends at the onboarding tables. Membership, uploads and live agency
-- records keep their own policies. Review snapshots contain the submitted file set.
CREATE POLICY onboarding_review_drafts ON onboarding_draft TO manzil_app
    USING (review_status <> 'draft' AND EXISTS (
        SELECT FROM onboarding_reviewer_session s WHERE s.expires_at > statement_timestamp()
    ));

CREATE POLICY onboarding_review_owners ON onboarding_invitation FOR SELECT TO manzil_app
    USING (accepted_at IS NOT NULL AND EXISTS (
        SELECT FROM onboarding_reviewer_session s WHERE s.expires_at > statement_timestamp()
    ) AND EXISTS (SELECT FROM onboarding_draft d WHERE d.id = onboarding_invitation.draft_id));

CREATE POLICY onboarding_client_history ON onboarding_review_event TO manzil_app
    USING (EXISTS (
        SELECT FROM onboarding_membership m WHERE m.draft_id = onboarding_review_event.draft_id
    ))
    WITH CHECK (
        action IN ('submitted', 'resubmitted') AND EXISTS (
            SELECT FROM onboarding_membership m WHERE m.draft_id = onboarding_review_event.draft_id
        )
    );

CREATE POLICY onboarding_team_history ON onboarding_review_event TO manzil_app
    USING (EXISTS (SELECT FROM onboarding_reviewer_session s WHERE s.expires_at > statement_timestamp()))
    WITH CHECK (
        action IN ('claimed', 'note', 'returned', 'approved') AND EXISTS (
            SELECT FROM onboarding_reviewer_session s
            WHERE s.expires_at > statement_timestamp() AND s.email = onboarding_review_event.actor_email
        ) AND EXISTS (SELECT FROM onboarding_draft d WHERE d.id = onboarding_review_event.draft_id)
    );
