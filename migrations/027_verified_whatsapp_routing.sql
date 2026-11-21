ALTER TABLE agency ADD CONSTRAINT agency_sender_identity UNIQUE (id, meta_phone_number_id);

-- This directory contains only verified routing identifiers. Credentials, agency
-- state and onboarding records stay in their tenant-scoped tables.
CREATE TABLE whatsapp_sender_route (
    phone_number_id TEXT PRIMARY KEY CHECK (btrim(phone_number_id) <> ''),
    agency_id UUID NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK (source IN ('legacy', 'assisted')),
    verified_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    FOREIGN KEY (agency_id, phone_number_id) REFERENCES agency (id, meta_phone_number_id)
);

REVOKE ALL ON whatsapp_sender_route FROM PUBLIC, manzil_app;
GRANT SELECT, INSERT ON whatsapp_sender_route TO manzil_app;
ALTER TABLE whatsapp_sender_route ENABLE ROW LEVEL SECURITY;
ALTER TABLE whatsapp_sender_route FORCE ROW LEVEL SECURITY;
CREATE POLICY whatsapp_route_discovery ON whatsapp_sender_route FOR SELECT TO manzil_app USING (true);
CREATE POLICY whatsapp_route_tenant_insert ON whatsapp_sender_route FOR INSERT TO manzil_app
    WITH CHECK (agency_id = current_agency_id());
