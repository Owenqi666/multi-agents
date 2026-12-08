ALTER TABLE project_stage_runs ADD COLUMN implementation_template TEXT
    CHECK (implementation_template IS NULL OR
           (mode = 'direct' AND implementation_template IN ('auto', 'v1', 'v2')));
