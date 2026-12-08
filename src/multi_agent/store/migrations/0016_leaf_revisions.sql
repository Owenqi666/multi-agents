CREATE TABLE project_leaf_revisions (
    stage_run_id TEXT NOT NULL REFERENCES project_stage_runs(stage_run_id),
    card_id TEXT NOT NULL,
    rejected_planning_run_id TEXT NOT NULL UNIQUE REFERENCES project_stage_leaves(planning_run_id),
    split_run_id TEXT NOT NULL UNIQUE REFERENCES planning_runs(run_id),
    blocked_reason TEXT,
    PRIMARY KEY (stage_run_id, card_id)
);
