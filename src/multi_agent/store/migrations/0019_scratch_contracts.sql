CREATE TABLE scratch_execution_contracts (
    planning_run_id TEXT PRIMARY KEY REFERENCES planning_runs(run_id),
    document TEXT NOT NULL,
    sha256 TEXT NOT NULL
);
CREATE TABLE scratch_fork_providers (
    stage_run_id TEXT PRIMARY KEY REFERENCES project_stage_runs(stage_run_id),
    document TEXT NOT NULL,
    sha256 TEXT NOT NULL
);
