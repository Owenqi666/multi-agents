CREATE TABLE scratch_stage_acceptances (
    stage_run_id TEXT PRIMARY KEY NOT NULL REFERENCES project_stage_runs(stage_run_id),
    proof TEXT NOT NULL,
    files TEXT NOT NULL
);
