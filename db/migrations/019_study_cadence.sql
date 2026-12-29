ALTER TABLE study_targets ADD COLUMN study_cadence TEXT;
ALTER TABLE study_targets ADD COLUMN completed_at TEXT;
ALTER TABLE study_targets ADD COLUMN completed_plan_item_id INTEGER REFERENCES plan_items(id);
ALTER TABLE plan_items ADD COLUMN study_cycle INTEGER CHECK (study_cycle > 0);
ALTER TABLE plan_items ADD COLUMN continued_from_plan_item_id INTEGER REFERENCES plan_items(id);
CREATE UNIQUE INDEX one_study_continuation ON plan_items(continued_from_plan_item_id)
WHERE continued_from_plan_item_id IS NOT NULL AND is_cancelled = 0;

CREATE TABLE withdrawn_study_results (
    id INTEGER PRIMARY KEY,
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    withdrawn_at TEXT NOT NULL,
    result_json TEXT NOT NULL,
    revisions_json TEXT NOT NULL
);

CREATE TABLE independent_material_results (
    study_result_id INTEGER PRIMARY KEY REFERENCES study_results(id) ON DELETE CASCADE
);

-- Old themes with a time goal or an explicit learning rhythm retain that policy.
UPDATE study_targets
SET study_cadence = '{"pattern":"unconfirmed"}'
WHERE kind = 'THEME' AND continue_after_time_goal = 0
  AND NOT EXISTS (
      SELECT 1 FROM goals
      WHERE goals.study_target_id = study_targets.id
        AND goals.target_minutes IS NOT NULL
  )
  AND NOT EXISTS (
      SELECT 1 FROM learning_policies
      WHERE learning_policies.study_target_id = study_targets.id
        AND (normal_sessions_per_week > 0 OR minimum_sessions_per_week > 0)
  );
