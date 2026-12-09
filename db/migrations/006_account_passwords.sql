CREATE TABLE participant_credentials (
    participant_id TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (participant_id)
        REFERENCES participants(id)
        ON DELETE CASCADE
);
