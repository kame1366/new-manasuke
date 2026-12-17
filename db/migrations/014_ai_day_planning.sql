ALTER TABLE ai_interactions ADD COLUMN request_status TEXT;
ALTER TABLE ai_interactions ADD COLUMN provider_id TEXT;
ALTER TABLE ai_interactions ADD COLUMN usage_json TEXT;

CREATE TABLE plan_item_reasons (
    plan_item_id INTEGER PRIMARY KEY REFERENCES plan_items(id) ON DELETE CASCADE,
    reason TEXT NOT NULL,
    item_signature TEXT NOT NULL
);

ALTER TABLE plan_items ADD COLUMN review_minutes INTEGER NOT NULL DEFAULT 0 CHECK (review_minutes >= 0);
