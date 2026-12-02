-- 0001: initial schema (spec §12 plus production entities).
-- Conventions: ids are TEXT; timestamps are ISO-8601 UTC strings; JSON columns are TEXT holding JSON.
-- Unknown values stay NULL ("unknown"), never guessed.

CREATE TABLE imports (
  id TEXT PRIMARY KEY,
  source_name TEXT NOT NULL,            -- original file name (no path)
  source_sha256 TEXT NOT NULL,
  imported_at TEXT NOT NULL,
  status TEXT NOT NULL,                 -- running | succeeded | failed
  snapshot_id TEXT,
  stats TEXT,                           -- JSON: counts of new/changed/unchanged/removed
  missing_fields TEXT,                  -- JSON: field -> count of records lacking it
  error TEXT
);

-- Immutable snapshots: what the source said at one point in time.
CREATE TABLE snapshots (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  import_id TEXT REFERENCES imports(id),
  source TEXT NOT NULL,                 -- export | provider
  is_complete INTEGER NOT NULL DEFAULT 0, -- 1 only when the listing is known to be complete
  conversation_count INTEGER NOT NULL DEFAULT 0,
  project_count INTEGER NOT NULL DEFAULT 0,
  checksum TEXT NOT NULL                -- hash over (conversation id, content hash, project id) rows
);

CREATE TABLE snapshot_conversations (
  snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
  conversation_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  project_id TEXT,                      -- membership as seen in this snapshot (NULL = none or unknown)
  membership_known INTEGER NOT NULL DEFAULT 0,
  update_time TEXT,
  PRIMARY KEY (snapshot_id, conversation_id)
);

CREATE TABLE projects (
  id TEXT PRIMARY KEY,                  -- e.g. g-p-<hex> from the export
  original_name TEXT NOT NULL,          -- first name we learned (may equal id when unknown)
  current_name TEXT NOT NULL,
  name_known INTEGER NOT NULL DEFAULT 0, -- 0 when the export lacks the name and the user has not provided it
  suggested_name TEXT,
  description TEXT,
  instructions TEXT,
  semantic_profile TEXT,                -- JSON ProjectProfile
  profile_confidence REAL,
  profile_version INTEGER NOT NULL DEFAULT 0,
  sharing_status TEXT NOT NULL DEFAULT 'unknown', -- unknown | private | shared
  is_active INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'export', -- export | user
  first_seen_at TEXT,
  last_seen_at TEXT,
  last_synced_at TEXT,
  metadata TEXT                         -- JSON
);

CREATE TABLE project_aliases (
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  alias TEXT NOT NULL,
  source TEXT NOT NULL,                 -- previous_name | user | profile
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, alias)
);

CREATE TABLE project_profiles (
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  snapshot_id TEXT REFERENCES snapshots(id),
  profile TEXT NOT NULL,                -- JSON ProjectProfile
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, version)
);

CREATE TABLE conversations (
  id TEXT PRIMARY KEY,
  title TEXT,
  current_project_id TEXT REFERENCES projects(id),
  membership_known INTEGER NOT NULL DEFAULT 0, -- 1 when the source states membership (incl. "no project")
  membership_source TEXT NOT NULL DEFAULT 'unknown', -- export | user | applied | unknown
  content_hash TEXT NOT NULL,
  summary TEXT,
  primary_intent TEXT,
  topics TEXT,                          -- JSON list
  entities TEXT,                        -- JSON list
  language TEXT,                        -- he | en | mixed | unknown
  is_archived INTEGER,                  -- NULL = unknown
  default_model TEXT,
  message_count INTEGER NOT NULL DEFAULT 0,
  user_message_count INTEGER NOT NULL DEFAULT 0,
  branch_count INTEGER NOT NULL DEFAULT 1,
  active_leaf_id TEXT,
  created_at TEXT,
  updated_at TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  analyzed_hash TEXT,                   -- content_hash the analysis was computed for
  missing_in_source INTEGER NOT NULL DEFAULT 0,
  metadata TEXT                         -- JSON (gizmo ids, template id, async status, ...)
);
CREATE INDEX idx_conversations_project ON conversations(current_project_id);

CREATE TABLE messages (
  id TEXT NOT NULL,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  parent_id TEXT,
  role TEXT NOT NULL,                   -- user | assistant | system | tool
  author_name TEXT,
  content_type TEXT,
  text TEXT NOT NULL,
  created_at TEXT,
  position INTEGER,                     -- order along the active branch (NULL if off-branch)
  on_active_branch INTEGER NOT NULL DEFAULT 1,
  weight REAL NOT NULL DEFAULT 1.0,     -- user-authored messages weigh more
  metadata TEXT,
  PRIMARY KEY (conversation_id, id)
);
CREATE INDEX idx_messages_conv_pos ON messages(conversation_id, position);

CREATE TABLE chunks (
  id TEXT PRIMARY KEY,                  -- <conversation_id>:<seq>
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  text TEXT NOT NULL,
  message_ids TEXT NOT NULL,            -- JSON list
  weight REAL NOT NULL DEFAULT 1.0,
  content_hash TEXT NOT NULL
);
CREATE INDEX idx_chunks_conv ON chunks(conversation_id);

CREATE TABLE embeddings (
  owner_type TEXT NOT NULL,             -- conversation | chunk | project
  owner_id TEXT NOT NULL,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  vector BLOB NOT NULL,                 -- float32 little endian, L2-normalised
  content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (owner_type, owner_id, model)
);

CREATE TABLE name_proposals (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  current_name TEXT NOT NULL,
  proposed_name TEXT,                   -- NULL = keep current name
  confidence REAL,
  calibrated_confidence REAL,
  evidence TEXT,                        -- JSON list
  rationale TEXT,
  status TEXT NOT NULL,                 -- keep | review | auto_eligible | approved | rejected | applied
  blocked_reasons TEXT,                 -- JSON list
  profile_version INTEGER,
  created_at TEXT NOT NULL,
  is_latest INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE overlaps (
  id TEXT PRIMARY KEY,
  project_a TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  project_b TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  similarity REAL NOT NULL,
  relation TEXT NOT NULL,               -- duplicate | parent_child | overlapping | distinct
  suggestion TEXT,
  evidence TEXT,                        -- JSON
  created_at TEXT NOT NULL,
  is_latest INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE classification_runs (
  id TEXT PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,                 -- running | succeeded | failed
  snapshot_id TEXT REFERENCES snapshots(id),
  model_version TEXT,
  calibrator_id TEXT,
  stats TEXT                            -- JSON
);

CREATE TABLE classification_results (
  id TEXT PRIMARY KEY,
  run_id TEXT REFERENCES classification_runs(id),
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  current_project_id TEXT,
  target_project_id TEXT REFERENCES projects(id), -- NULL = NO_MATCH
  raw_score REAL,                       -- combined feature score before calibration
  confidence REAL,                      -- calibrated confidence (NULL when uncalibrated)
  runner_up_project_id TEXT,
  runner_up_confidence REAL,
  candidates TEXT,                      -- JSON list of Candidate
  features TEXT,                        -- JSON feature vector of the leader
  evidence TEXT,                        -- JSON list of {message_id, reason}
  contradictions TEXT,                  -- JSON list
  reasoning_summary TEXT,
  verification_status TEXT NOT NULL,    -- PASS | FAIL | UNSURE | SKIPPED
  verifier_notes TEXT,
  decision TEXT NOT NULL,               -- AUTO_MOVE | REVIEW | NO_CHANGE | NO_MATCH | ALREADY_CORRECT | BLOCKED
  decision_reasons TEXT,                -- JSON list of strings (which gates failed)
  model_version TEXT,
  profile_version INTEGER,
  calibrator_id TEXT,
  content_hash TEXT NOT NULL,
  is_latest INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_results_conv ON classification_results(conversation_id, is_latest);
CREATE INDEX idx_results_decision ON classification_results(decision, is_latest);

-- Human decisions from the review queue; they become calibration labels.
CREATE TABLE review_decisions (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  result_id TEXT REFERENCES classification_results(id),
  action TEXT NOT NULL,                 -- accept | choose | no_match | skip
  chosen_project_id TEXT,               -- label (NULL with action no_match)
  reviewer TEXT NOT NULL,
  note TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE labels (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  project_id TEXT,                      -- NULL = NO_MATCH
  source TEXT NOT NULL,                 -- review | import | weak_membership
  dataset TEXT NOT NULL DEFAULT 'default',
  group_key TEXT,                       -- related conversations share a group (split together)
  created_at TEXT NOT NULL,
  UNIQUE (conversation_id, dataset, source)
);

CREATE TABLE calibrators (
  id TEXT PRIMARY KEY,
  method TEXT NOT NULL,                 -- platt | isotonic | identity
  params TEXT NOT NULL,                 -- JSON
  trained_on INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  is_active INTEGER NOT NULL DEFAULT 0,
  evaluation_run_id TEXT
);

CREATE TABLE evaluation_runs (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  dataset TEXT NOT NULL,
  split TEXT,                           -- JSON: sizes of train/calibration/test
  metrics TEXT NOT NULL,                -- JSON
  reliability TEXT,                     -- JSON bins
  gate_passed INTEGER NOT NULL DEFAULT 0,
  gate_reasons TEXT,                    -- JSON list
  config TEXT                           -- JSON
);

CREATE TABLE plans (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  mode TEXT NOT NULL,                   -- dry_run | live
  status TEXT NOT NULL,                 -- ready | applying | applied | partially_applied | superseded
  snapshot_id TEXT REFERENCES snapshots(id),
  summary TEXT,                         -- JSON counts
  config TEXT                           -- JSON policy used
);

CREATE TABLE plan_items (
  id TEXT PRIMARY KEY,
  plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,                   -- move | rename
  entity_id TEXT NOT NULL,              -- conversation id or project id
  from_value TEXT,                      -- previous project id / previous name (NULL = none)
  to_value TEXT,                        -- target project id / new name
  confidence REAL,
  result_id TEXT,
  reason TEXT,
  evidence TEXT,                        -- JSON
  idempotency_key TEXT NOT NULL,
  deep_link TEXT,
  status TEXT NOT NULL,                 -- pending | marked_applied | verified | skipped | failed | stale | superseded
  marked_at TEXT,
  verified_at TEXT,
  operation_id TEXT
);
CREATE INDEX idx_plan_items_plan ON plan_items(plan_id, seq);

CREATE TABLE operations (
  id TEXT PRIMARY KEY,
  idempotency_key TEXT UNIQUE NOT NULL,
  plan_item_id TEXT REFERENCES plan_items(id),
  operation_type TEXT NOT NULL,         -- move_conversation | rename_project | remove_from_project | rollback
  entity_id TEXT NOT NULL,
  adapter TEXT NOT NULL,                -- manual | <adapter name>
  previous_state TEXT,                  -- JSON
  new_state TEXT,                       -- JSON
  status TEXT NOT NULL,                 -- intent | applying | verifying | succeeded | failed | unknown | rolled_back
  rollback_status TEXT,                 -- NULL | possible | rolled_back | conflict | unsupported
  error TEXT,
  created_at TEXT NOT NULL,
  executed_at TEXT,
  verified_at TEXT
);

CREATE TABLE operation_attempts (
  id TEXT PRIMARY KEY,
  operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
  attempt INTEGER NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  outcome TEXT,                         -- ok | error | timeout | unknown
  error TEXT
);

CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,                  -- user:<name> | system | scheduler | cli | mcp
  action TEXT NOT NULL,
  entity_type TEXT,
  entity_id TEXT,
  details TEXT                          -- JSON, never secrets or message bodies
);
CREATE INDEX idx_audit_ts ON audit_log(ts);

CREATE TABLE sync_state (
  id TEXT PRIMARY KEY,
  last_sync_at TEXT,
  cursor TEXT,
  status TEXT,
  details TEXT
);

CREATE TABLE jobs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,                   -- import | pipeline | classify | evaluate | sync
  status TEXT NOT NULL,                 -- queued | running | succeeded | failed
  stage TEXT,
  progress REAL NOT NULL DEFAULT 0,
  message TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  error TEXT,
  result TEXT                           -- JSON
);

CREATE TABLE kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
