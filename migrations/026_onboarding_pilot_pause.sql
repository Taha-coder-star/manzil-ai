ALTER TABLE onboarding_activation
    ADD COLUMN paused_at TIMESTAMPTZ CHECK (paused_at IS NULL OR live_at IS NOT NULL);

ALTER TABLE onboarding_activation_event DROP CONSTRAINT onboarding_activation_event_action_check;
ALTER TABLE onboarding_activation_event ADD CHECK (action IN (
    'inventory_previewed', 'inventory_approved', 'agency_prepared', 'inventory_imported',
    'whatsapp_verified', 'customer_passed', 'broker_passed', 'went_live', 'paused'
));
