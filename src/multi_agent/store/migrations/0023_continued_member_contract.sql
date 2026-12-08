CREATE TABLE continued_member_contracts (
    stage_run_id TEXT PRIMARY KEY REFERENCES project_stage_runs(stage_run_id),
    proof TEXT NOT NULL
);
