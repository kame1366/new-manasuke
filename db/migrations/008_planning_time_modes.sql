ALTER TABLE participants
ADD COLUMN planning_time_mode TEXT
    CHECK (
        planning_time_mode IS NULL
        OR planning_time_mode IN (
            'DETAILED',
            'DAILY_TARGET',
            'UNSPECIFIED'
        )
    );

ALTER TABLE participants
ADD COLUMN daily_target_minutes INTEGER
    CHECK (
        daily_target_minutes IS NULL
        OR (
            daily_target_minutes > 0
            AND daily_target_minutes % 5 = 0
        )
    );

UPDATE participants
SET planning_time_mode = 'DETAILED';

ALTER TABLE plans
ADD COLUMN planning_time_mode TEXT NOT NULL DEFAULT 'DETAILED'
    CHECK (
        planning_time_mode IN (
            'DETAILED',
            'DAILY_TARGET',
            'UNSPECIFIED'
        )
    );

ALTER TABLE plans
ADD COLUMN daily_target_minutes INTEGER
    CHECK (
        daily_target_minutes IS NULL
        OR (
            daily_target_minutes > 0
            AND daily_target_minutes % 5 = 0
        )
    );