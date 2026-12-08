CREATE TABLE integration_acceptance_plans (
    integration_id TEXT NOT NULL REFERENCES integrations(integration_id),
    revision INTEGER NOT NULL,
    plan TEXT NOT NULL,
    registered_ns INTEGER NOT NULL,
    PRIMARY KEY (integration_id, revision)
);
