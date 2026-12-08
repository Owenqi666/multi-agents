CREATE TABLE scratch_leaf_deliveries (
    planning_run_id TEXT PRIMARY KEY REFERENCES planning_runs(run_id),
    stage_run_id TEXT NOT NULL REFERENCES project_stage_runs(stage_run_id),
    card_hash TEXT NOT NULL,
    slot_device INTEGER NOT NULL,
    slot_inode INTEGER NOT NULL,
    files_device INTEGER NOT NULL,
    files_inode INTEGER NOT NULL,
    manifest_sha256 TEXT
);
