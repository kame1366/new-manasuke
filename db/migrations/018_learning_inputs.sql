ALTER TABLE study_targets
ADD COLUMN use_auto_estimate INTEGER NOT NULL DEFAULT 0
CHECK (use_auto_estimate = 0 OR (use_auto_estimate = 1 AND kind = 'MATERIAL'));

CREATE TABLE learning_policies_with_optional_purpose (
    id INTEGER PRIMARY KEY,

    participant_id TEXT NOT NULL,
    study_target_id INTEGER NOT NULL,

    purpose TEXT NOT NULL,

    policy_priority TEXT NOT NULL
        CHECK (
            policy_priority IN (
                'HIGH',
                'MEDIUM',
                'LOW'
            )
        ),

    normal_sessions_per_week INTEGER NOT NULL
        CHECK (
            normal_sessions_per_week
            BETWEEN 0 AND 7
        ),

    normal_minutes INTEGER NOT NULL
        CHECK (
            normal_minutes >= 0
            AND normal_minutes % 5 = 0
        ),

    minimum_sessions_per_week INTEGER NOT NULL
        CHECK (
            minimum_sessions_per_week
            BETWEEN 0 AND 7
        ),

    minimum_minutes INTEGER NOT NULL
        CHECK (
            minimum_minutes >= 0
            AND minimum_minutes % 5 = 0
        ),

    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,

    UNIQUE (
        participant_id,
        study_target_id
    ),

    FOREIGN KEY (participant_id)
        REFERENCES participants(id)
        ON DELETE CASCADE,

    FOREIGN KEY (study_target_id)
        REFERENCES study_targets(id)
        ON DELETE CASCADE
);

INSERT INTO learning_policies_with_optional_purpose
SELECT * FROM learning_policies;
DROP TABLE learning_policies;
ALTER TABLE learning_policies_with_optional_purpose RENAME TO learning_policies;
