CREATE TABLE plan_items_backup AS
SELECT * FROM plan_items;

CREATE TABLE plan_item_adjustments_backup AS
SELECT * FROM plan_item_adjustments;

CREATE TABLE study_results_backup AS
SELECT * FROM study_results;

CREATE TABLE study_result_revisions_backup AS
SELECT * FROM study_result_revisions;

DROP TABLE study_result_revisions;
DROP TABLE study_results;
DROP TABLE plan_item_adjustments;
DROP TABLE plan_items;

CREATE TABLE plan_items (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL,
    study_target_id INTEGER NOT NULL,
    start_at TEXT,
    end_at TEXT,
    study_date TEXT,
    sequence_in_day INTEGER,
    work_description TEXT,
    origin TEXT NOT NULL
        CHECK (origin IN ('SYSTEM_GENERATED', 'USER_MODIFIED', 'USER_CREATED')),
    is_cancelled INTEGER NOT NULL DEFAULT 0
        CHECK (is_cancelled IN (0, 1)),
    cancelled_at TEXT,
    carried_from_plan_item_id INTEGER,
    planned_minutes INTEGER NOT NULL
        CHECK (planned_minutes > 0),
    range_start INTEGER,
    range_end INTEGER,
    created_at TEXT NOT NULL,
    CHECK (
        (start_at IS NOT NULL AND end_at IS NOT NULL
            AND study_date IS NULL AND sequence_in_day IS NULL
            AND start_at < end_at)
        OR
        (start_at IS NULL AND end_at IS NULL
            AND study_date IS NOT NULL AND sequence_in_day IS NOT NULL
            AND sequence_in_day >= 0)
    ),
    CHECK (
        (range_start IS NULL AND range_end IS NULL)
        OR (range_start IS NOT NULL AND range_end IS NOT NULL
            AND range_start <= range_end)
    ),
    CHECK (
        (is_cancelled = 0 AND cancelled_at IS NULL)
        OR (is_cancelled = 1 AND cancelled_at IS NOT NULL)
    ),
    FOREIGN KEY (plan_id) REFERENCES plans(id) ON DELETE CASCADE,
    FOREIGN KEY (study_target_id) REFERENCES study_targets(id) ON DELETE CASCADE,
    FOREIGN KEY (carried_from_plan_item_id) REFERENCES plan_items(id) ON DELETE SET NULL
);

INSERT INTO plan_items (
    id, plan_id, study_target_id, start_at, end_at,
    study_date, sequence_in_day, work_description, origin, is_cancelled, cancelled_at,
    carried_from_plan_item_id, planned_minutes, range_start, range_end, created_at
)
SELECT
    id, plan_id, study_target_id, start_at, end_at,
    NULL, NULL, NULL, origin, is_cancelled, cancelled_at,
    carried_from_plan_item_id, planned_minutes, range_start, range_end, created_at
FROM plan_items_backup;

CREATE TABLE plan_item_adjustments (
    id INTEGER PRIMARY KEY,
    plan_item_id INTEGER NOT NULL,
    adjustment_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    old_snapshot_json TEXT NOT NULL,
    new_snapshot_json TEXT NOT NULL,
    FOREIGN KEY (plan_item_id) REFERENCES plan_items(id) ON DELETE CASCADE
);

INSERT INTO plan_item_adjustments
SELECT * FROM plan_item_adjustments_backup;

CREATE TABLE study_results (
    id INTEGER PRIMARY KEY,
    participant_id TEXT NOT NULL,
    plan_item_id INTEGER NOT NULL,
    study_target_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('COMPLETED', 'PARTIAL', 'NOT_DONE')),
    actual_end_position INTEGER,
    actual_minutes INTEGER CHECK (actual_minutes IS NULL OR actual_minutes >= 0),
    time_feeling TEXT,
    memo TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (plan_item_id),
    FOREIGN KEY (participant_id) REFERENCES participants(id) ON DELETE CASCADE,
    FOREIGN KEY (plan_item_id) REFERENCES plan_items(id) ON DELETE CASCADE,
    FOREIGN KEY (study_target_id) REFERENCES study_targets(id) ON DELETE CASCADE
);

INSERT INTO study_results
SELECT * FROM study_results_backup;

CREATE TABLE study_result_revisions (
    id INTEGER PRIMARY KEY,
    study_result_id INTEGER NOT NULL,
    revised_at TEXT NOT NULL,
    old_snapshot_json TEXT NOT NULL,
    new_snapshot_json TEXT NOT NULL,
    FOREIGN KEY (study_result_id) REFERENCES study_results(id) ON DELETE CASCADE
);

INSERT INTO study_result_revisions
SELECT * FROM study_result_revisions_backup;

DROP TABLE study_result_revisions_backup;
DROP TABLE study_results_backup;
DROP TABLE plan_item_adjustments_backup;
DROP TABLE plan_items_backup;