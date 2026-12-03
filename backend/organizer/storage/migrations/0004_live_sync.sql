-- 0004 (live sync): which snapshot rows the source actually stated in that import.
-- 0 = repeated from earlier evidence (a stale export copy, or a row a partial provider run carried forward
-- without observing it). Such rows keep membership visible to profiles and planning, but plan verification and
-- reconciliation only trust rows with observed = 1.
ALTER TABLE snapshot_conversations ADD COLUMN observed INTEGER NOT NULL DEFAULT 1;
