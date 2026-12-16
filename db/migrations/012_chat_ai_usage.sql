CREATE TABLE chat_ai_usage (
    id INTEGER PRIMARY KEY,
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    submission_id TEXT NOT NULL,
    reserved_at TEXT NOT NULL,
    reserved_microsecond INTEGER NOT NULL CHECK (reserved_microsecond BETWEEN 0 AND 999999),
    status TEXT NOT NULL CHECK (
        status IN ('reserved', 'succeeded', 'incomplete', 'empty', 'failed', 'timeout')
    ),
    input_tokens INTEGER CHECK (input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens >= 0),
    UNIQUE (participant_id, submission_id)
);

CREATE INDEX idx_chat_ai_usage_participant_time
    ON chat_ai_usage (participant_id, reserved_at, reserved_microsecond);
