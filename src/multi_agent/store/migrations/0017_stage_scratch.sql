ALTER TABLE project_stage_runs ADD COLUMN scratch_identity TEXT
    CHECK (scratch_identity IS NULL OR mode = 'delegate');
