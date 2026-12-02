-- 0002 (intelligence): full per-conversation analysis.
-- JSON: {decisions: [str], source_message_ids: [str], method: "heuristic"|"llm", model_version, analyzed_at, notes}.
-- summary / primary_intent / topics / entities / language keep their own columns (0001).
ALTER TABLE conversations ADD COLUMN analysis TEXT;
