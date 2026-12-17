CREATE TABLE account_sessions (
    token_hash TEXT PRIMARY KEY NOT NULL,
    participant_id TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    FOREIGN KEY (participant_id)
        REFERENCES participant_credentials(participant_id)
        ON DELETE CASCADE
);

CREATE INDEX idx_account_sessions_expires_at
    ON account_sessions(expires_at);

CREATE INDEX idx_account_sessions_participant_id
    ON account_sessions(participant_id);

CREATE TRIGGER revoke_account_sessions_after_password_change
AFTER UPDATE OF password_hash ON participant_credentials
WHEN OLD.password_hash <> NEW.password_hash
BEGIN
    DELETE FROM account_sessions WHERE participant_id = NEW.participant_id;
END;
