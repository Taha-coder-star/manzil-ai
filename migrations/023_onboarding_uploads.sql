-- Draft attachments have no foreign keys into the live property or media tables.
CREATE TABLE onboarding_upload (
    draft_id UUID NOT NULL REFERENCES onboarding_draft (id),
    id UUID NOT NULL,
    attempt_id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('inventory', 'photo', 'branding', 'brochure')),
    filename TEXT NOT NULL CHECK (char_length(filename) BETWEEN 1 AND 200),
    size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 15728640),
    content_type TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    property_reference TEXT CHECK (char_length(property_reference) BETWEEN 1 AND 80),
    bucket TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    s3_version TEXT,
    validation_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (draft_id, id),
    CHECK ((kind = 'photo') = (property_reference IS NOT NULL)),
    CHECK (
        (status = 'pending' AND s3_version IS NULL AND validation_error IS NULL) OR
        (status = 'staged' AND s3_version IS NOT NULL AND validation_error IS NULL) OR
        (status = 'rejected' AND s3_version IS NULL AND validation_error IS NOT NULL)
    )
);

REVOKE ALL ON onboarding_upload FROM PUBLIC, manzil_app;
GRANT SELECT, INSERT, UPDATE (attempt_id, bucket, status, s3_version, validation_error, updated_at)
    ON onboarding_upload TO manzil_app;
ALTER TABLE onboarding_upload ENABLE ROW LEVEL SECURITY;
ALTER TABLE onboarding_upload FORCE ROW LEVEL SECURITY;

CREATE POLICY onboarding_own_upload ON onboarding_upload TO manzil_app USING (
    EXISTS (SELECT FROM onboarding_membership m WHERE m.draft_id = onboarding_upload.draft_id)
);
