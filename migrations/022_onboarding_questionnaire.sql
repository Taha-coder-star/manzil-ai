ALTER TABLE onboarding_draft ADD COLUMN questionnaire JSONB NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(questionnaire) = 'object');

GRANT UPDATE (questionnaire) ON onboarding_draft TO manzil_app;

-- The accepted invitation supplies the coordinator's verified email to their own draft.
CREATE POLICY onboarding_member_invitation_read ON onboarding_invitation FOR SELECT TO manzil_app
    USING (
        accepted_at IS NOT NULL AND EXISTS (
            SELECT FROM onboarding_membership m WHERE m.draft_id = onboarding_invitation.draft_id
        )
    );
