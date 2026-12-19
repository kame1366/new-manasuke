ALTER TABLE study_targets ADD COLUMN continue_after_time_goal INTEGER NOT NULL DEFAULT 0
    CHECK (continue_after_time_goal IN (0, 1) AND (kind = 'THEME' OR continue_after_time_goal = 0));
