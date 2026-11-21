CREATE TABLE onboarding_activation (
    draft_id UUID PRIMARY KEY REFERENCES onboarding_draft (id),
    submission_revision INTEGER NOT NULL CHECK (submission_revision >= 0),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    agency_id UUID UNIQUE REFERENCES agency (id),
    phone_number_id TEXT,
    customer_number TEXT,
    broker_number TEXT,
    preview JSONB,
    approval JSONB,
    imported_at TIMESTAMPTZ,
    verified_at TIMESTAMPTZ,
    customer_passed_at TIMESTAMPTZ,
    broker_passed_at TIMESTAMPTZ,
    live_at TIMESTAMPTZ,
    CHECK ((agency_id IS NULL) = (phone_number_id IS NULL)),
    CHECK (approval IS NULL OR preview IS NOT NULL),
    CHECK (agency_id IS NULL OR approval IS NOT NULL),
    CHECK (imported_at IS NULL OR agency_id IS NOT NULL),
    CHECK (verified_at IS NULL OR imported_at IS NOT NULL),
    CHECK (customer_passed_at IS NULL OR verified_at IS NOT NULL),
    CHECK (broker_passed_at IS NULL OR customer_passed_at IS NOT NULL),
    CHECK (live_at IS NULL OR broker_passed_at IS NOT NULL)
);

CREATE TABLE onboarding_activation_event (
    draft_id UUID NOT NULL REFERENCES onboarding_activation (draft_id),
    revision INTEGER NOT NULL CHECK (revision > 0),
    action TEXT NOT NULL CHECK (action IN (
        'inventory_previewed', 'inventory_approved', 'agency_prepared', 'inventory_imported',
        'whatsapp_verified', 'customer_passed', 'broker_passed', 'went_live'
    )),
    reviewer_email TEXT NOT NULL,
    note TEXT CHECK (char_length(note) BETWEEN 1 AND 2000),
    details JSONB,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (draft_id, revision)
);

-- Only these two numbers can exercise an inactive assistant during the call.
CREATE TABLE onboarding_test_window (
    agency_id UUID PRIMARY KEY REFERENCES onboarding_activation (agency_id),
    customer_number TEXT NOT NULL CHECK (customer_number ~ '^[1-9][0-9]{6,14}$'),
    broker_number TEXT NOT NULL CHECK (broker_number ~ '^[1-9][0-9]{6,14}$'),
    started_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    CHECK (customer_number <> broker_number AND expires_at > started_at)
);

REVOKE ALL ON onboarding_activation, onboarding_activation_event, onboarding_test_window FROM PUBLIC, manzil_app;
GRANT SELECT, INSERT, UPDATE ON onboarding_activation TO manzil_app;
GRANT SELECT, INSERT ON onboarding_activation_event TO manzil_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON onboarding_test_window TO manzil_app;
ALTER TABLE onboarding_activation ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_activation FORCE ROW LEVEL SECURITY;
ALTER TABLE onboarding_activation_event ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_activation_event FORCE ROW LEVEL SECURITY;
ALTER TABLE onboarding_test_window ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_test_window FORCE ROW LEVEL SECURITY;

CREATE POLICY onboarding_activation_team ON onboarding_activation TO manzil_app USING (
    EXISTS (SELECT FROM onboarding_reviewer_session s WHERE s.expires_at > statement_timestamp())
    AND EXISTS (SELECT FROM onboarding_draft d WHERE d.id = onboarding_activation.draft_id)
);
CREATE POLICY onboarding_activation_client ON onboarding_activation FOR SELECT TO manzil_app USING (
    EXISTS (SELECT FROM onboarding_membership m WHERE m.draft_id = onboarding_activation.draft_id)
);
CREATE POLICY onboarding_activation_event_team ON onboarding_activation_event TO manzil_app USING (
    EXISTS (SELECT FROM onboarding_reviewer_session s WHERE s.expires_at > statement_timestamp())
    AND EXISTS (SELECT FROM onboarding_activation a WHERE a.draft_id = onboarding_activation_event.draft_id)
);
CREATE POLICY onboarding_test_team ON onboarding_test_window TO manzil_app USING (
    EXISTS (SELECT FROM onboarding_reviewer_session s WHERE s.expires_at > statement_timestamp())
    AND EXISTS (SELECT FROM onboarding_activation a WHERE a.agency_id = onboarding_test_window.agency_id)
);
CREATE POLICY onboarding_test_tenant ON onboarding_test_window FOR SELECT TO manzil_app
    USING (agency_id = current_agency_id());
