-- An explicit inventory browse does not use or change saved requirements.
-- Normal searches continue to reference the requirement version they used.
ALTER TABLE search_run
    ALTER COLUMN requirement_version DROP NOT NULL,
    ADD CONSTRAINT search_run_requirements_or_browse
        CHECK (requirement_version IS NOT NULL OR filters @> '{"public_inventory":true}');
