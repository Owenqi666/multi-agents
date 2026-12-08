CREATE TABLE continued_stage_acceptances (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    stage_run_id TEXT NOT NULL REFERENCES project_stage_runs(stage_run_id),
    proof TEXT NOT NULL,
    PRIMARY KEY (project_id, stage_run_id)
);
