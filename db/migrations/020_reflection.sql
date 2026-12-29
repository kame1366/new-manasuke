CREATE INDEX idx_reflection_results_owner_target ON study_results(participant_id, study_target_id);

CREATE TABLE reflection_presentations (
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('milestone', 'followup')),
    event_key TEXT NOT NULL,
    study_day TEXT NOT NULL,
    PRIMARY KEY (participant_id, kind, event_key),
    UNIQUE (participant_id, kind, study_day)
);

CREATE TABLE reflection_preferences (
    participant_id TEXT PRIMARY KEY REFERENCES participants(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE reflection_summaries (
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    study_day TEXT NOT NULL,
    content TEXT NOT NULL CHECK (length(content) BETWEEN 1 AND 160),
    target_id INTEGER REFERENCES study_targets(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (participant_id, session_id)
);
CREATE INDEX idx_reflection_summaries_day ON reflection_summaries(participant_id, study_day DESC);

CREATE TABLE reflection_insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    target_id INTEGER NOT NULL REFERENCES study_targets(id) ON DELETE CASCADE,
    content TEXT NOT NULL CHECK (length(content) BETWEEN 1 AND 160),
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (participant_id, session_id) REFERENCES reflection_summaries(participant_id, session_id) ON DELETE CASCADE,
    UNIQUE (participant_id, target_id, content)
);
CREATE INDEX idx_reflection_insights_source ON reflection_insights(participant_id, session_id);

CREATE TABLE reflection_forgotten_sessions (
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    PRIMARY KEY (participant_id, session_id)
);

CREATE TABLE plan_reflection_methods (
    plan_item_id INTEGER PRIMARY KEY REFERENCES plan_items(id) ON DELETE CASCADE,
    insight_id INTEGER NOT NULL REFERENCES reflection_insights(id) ON DELETE CASCADE,
    insight_version INTEGER NOT NULL,
    participant_id TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE
);
CREATE INDEX idx_plan_reflection_methods_insight ON plan_reflection_methods(insight_id);
