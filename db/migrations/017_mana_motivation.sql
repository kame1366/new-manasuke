CREATE TABLE mana_reactions (
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    reaction_id TEXT NOT NULL,
    celebrate_on TEXT,
    PRIMARY KEY (participant_id, reaction_id)
);

ALTER TABLE participants ADD COLUMN last_mana_report_week TEXT;
