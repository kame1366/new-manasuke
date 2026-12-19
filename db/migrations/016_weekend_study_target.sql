ALTER TABLE participants
ADD COLUMN weekend_target_minutes INTEGER
    CHECK (
        weekend_target_minutes IS NULL
        OR (
            weekend_target_minutes > 0
            AND weekend_target_minutes % 5 = 0
        )
    );

UPDATE participants SET weekend_target_minutes = daily_target_minutes;

ALTER TABLE plans
ADD COLUMN weekend_target_minutes INTEGER
    CHECK (
        weekend_target_minutes IS NULL
        OR (
            weekend_target_minutes > 0
            AND weekend_target_minutes % 5 = 0
        )
    );

UPDATE plans SET weekend_target_minutes = daily_target_minutes;
