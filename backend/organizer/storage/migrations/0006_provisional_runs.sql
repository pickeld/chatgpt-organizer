-- 0006: live sync previews. A stored flag on the run row replaces parsing every run's JSON stats: readers look the
-- flag up by the run's primary key. Backfilled from stats.provisional (preview runs written before this column).
-- The run_id index serves reads of one run's results (a preview batch, a pipeline stage summary); the partial
-- index lets "latest result per conversation" read the latest rows only, not every superseded preview and result.
ALTER TABLE classification_runs ADD COLUMN provisional INTEGER NOT NULL DEFAULT 0;
UPDATE classification_runs SET provisional = 1
  WHERE CASE WHEN json_valid(stats) THEN json_extract(stats, '$.provisional') END = 1;
CREATE INDEX idx_runs_provisional ON classification_runs(provisional) WHERE provisional = 1;
CREATE INDEX idx_results_run ON classification_results(run_id);
CREATE INDEX idx_results_latest ON classification_results(conversation_id) WHERE is_latest = 1;
