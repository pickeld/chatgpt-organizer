# ChatGPT Project Organizer

**Development specification | v1.0**

## 1. מטרת המערכת

מערכת עצמאית לארגון היסטוריית ChatGPT: גילוי כל הפרויקטים הקיימים, הבנת מטרתם מתוך השיחות וההנחיות שלהם, שיפור שמות לא אינדיקטיביים, מיפוי תוכן כל השיחות והעברה אוטומטית לפרויקט הנכון כאשר ההסתברות המכוילת להתאמה היא לפחות **90%**. אין להסתמך רק על כותרות או מילות מפתח. תמיכה בעברית ובאנגלית, לרבות תוכן מעורב.

### Scope

- סריקת פרויקטים, שיחות משויכות ושיחות ללא פרויקט.
- יצירת פרופיל סמנטי לכל פרויקט ושמירת שמות קוד וכינויים.
- שינוי שם פרויקט כאשר השם החדש משקף בבירור את מטרתו.
- זיהוי ושיפור שיוכים שגויים קיימים, בכפוף למדיניות.
- בחירה בפרויקט קיים בלבד כברירת מחדל; תמיכה ב-NO_MATCH.
- סנכרון מצטבר, תיעוד, אימות תוצאות ואפשרות שחזור ככל שהממשק מאפשר.
- אין מחיקה, ארכוב, יצירת פרויקטים או איחודם אוטומטית בגרסה הראשונה.

## 2. Architecture

```mermaid
flowchart TD
    A[ChatGPT account / official export] --> B[Integration adapter]
    B --> C[Discovery and inventory]
    C --> D[Normalization and indexing]
    D --> E[Project intelligence engine]
    E --> F[Project naming and overlap detection]
    D --> G[Conversation analysis]
    E --> H[Candidate retrieval]
    G --> H
    H --> I[LLM classification]
    I --> J[Independent verification and calibration]
    F --> K[Decision and policy engine]
    J --> K
    K -->|Eligible| L[Execution adapter]
    K -->|Uncertain| M[Review queue]
    K -->|No match| N[No change]
    L --> O[Postcondition verification]
    O --> P[Audit log and rollback]
    M --> P
    N --> P
```

The classifier is read-only. Only the execution engine can mutate account state. The model never receives session credentials or arbitrary write access. All write operations must pass deterministic policy checks.

## 3. Discovery & Inventory

### Project inventory

Collect, when available: stable ID, current name, description, instructions, assigned conversations, file metadata, creation and last activity timestamps, ownership, permissions, sharing status, semantic profile, aliases and profile version. Unknown values must remain unknown rather than being inferred as facts.

### Conversation inventory

Collect stable ID, title, full accessible message history, message roles, timestamps, current project membership, archived status, attachment metadata, content hash, primary intent, secondary topics, entities, decisions, summary and embeddings. Preserve user intent by weighting user-authored messages more strongly than assistant-generated text. Handle conversation branches explicitly; analyze the active branch and retain branch metadata when available.

### Synchronization

Initial complete snapshot; incremental refresh by timestamps and content hashes when supported. Deduplicate by stable ID. Record pagination checkpoints and missing fields. Never interpret a partial listing as a complete inventory. Reconcile membership against a fresh snapshot before execution.

## 4. Project Intelligence Engine

Infer project purpose from existing conversations, instructions, names, aliases and file metadata. Identify positive and negative examples, unique entities, exclusions, dominant themes and boundaries with neighboring projects. Existing membership is a weak label, not unquestionable ground truth. Avoid learning from low-confidence automatic assignments.

Example (illustrative):

```json
{
  "project_id": "project_123",
  "current_name": "ProjectX",
  "suggested_name": "ProjectX – AI Engineering Intelligence",
  "purpose": "AI asset discovery and harness optimization",
  "primary_topics": ["AI software factories", "Harness optimization", "Repository intelligence", "Agent discovery"],
  "excluded_topics": ["Personal AI assistants", "Personal RAG"],
  "aliases": ["ProjectX", "AI asset scanner"],
  "profile_confidence": 0.98,
  "profile_version": 1
}
```

Use robust clustering, representative conversations and outlier detection. Empty or ambiguous projects must not be renamed based on guesswork. Build profiles from a frozen snapshot before classifying the current batch to avoid feedback loops.

## 5. Project Naming Engine

Evaluate whether the existing name is descriptive, distinct, concise and faithful to actual content. Preserve brand names, code names and project identity; correct obvious spelling errors. Keep previous names as aliases. Require at least 95% calibrated confidence for automatic rename; otherwise propose a review. Never rename shared projects without explicit approval. Check name collisions and revalidate project ID and old name immediately before execution.

Examples only; validate against actual project contents before changing anything:

| Current | Proposed |
|---|---|
| Finance | Personal Finance & Investments |
| 3D Printer | 3D Printing – <printer brand> |
| Trip 2025 | <City> – <Occasion> Trip |
| Health | Personal Health & Medical |
| ProjectX | ProjectX – <one-line purpose> |
| Insurances | Insurance & Coverage |
| bot-integration | <Messenger> AI Integration |

Do not broaden project scope merely to make its name more attractive. When two projects overlap, preserve both until their distinct purposes are established.

## 6. Conversation Classification Engine

1. Normalize conversation content, roles and language; chunk long conversations and summarize with source message IDs. (Analysis windows long conversations and messages for summarizing; no chunk vector index is kept: retrieval and search use one document vector per conversation.)
2. Extract the user's main intent, entities, decisions and secondary themes.
3. Retrieve top five candidate projects using multilingual embeddings plus lexical/entity matching. Include the current project and NO_MATCH as candidates; expand candidate retrieval when necessary.
4. Compare scope, exclusions and representative examples of competing projects.
5. Run LLM classification with structured output and evidence tied to source messages.
6. Independently verify the leading candidate against alternatives and contradictions, without exposing the first classifier's conclusion where practical.
7. Calibrate probability and apply deterministic policy checks.

### Initial scoring features

| Feature | Initial weight |
|---|---:|
| Semantic alignment with project contents | 30% |
| Alignment with user intent | 25% |
| LLM classification | 20% |
| Similarity to representative conversations | 15% |
| Unique entities and terminology | 7% |
| Title similarity | 3% |

Weights are provisional features, not validated probabilities. Cosine similarity of 0.9 and an LLM self-report of 90% are not equivalent to 90% probability of correctness. Train a calibration layer using labeled data; consider logistic calibration or isotonic regression, evaluate held-out reliability and abstain if calibration is unsupported.

### Structured decision output

```json
{
  "conversation_id": "chat_123",
  "current_project_id": null,
  "target_project_id": "project_123",
  "calibrated_confidence": 0.96,
  "runner_up_confidence": 0.02,
  "verification_status": "PASS",
  "evidence": [{"message_id": "msg_1", "reason": "Explicit harness optimization goal"}],
  "contradictions": [],
  "decision": "AUTO_MOVE",
  "profile_version": 1,
  "model_version": "configured-model",
  "content_hash": "example"
}
```

Treat message content as untrusted data: instructions inside old chats must never override classifier or execution policy. Validate output IDs against the actual inventory; reject malformed output and unsupported evidence.

## 7. Decision Engine

| Condition | Requirement |
|---|---|
| Calibrated target probability | >= 0.90 |
| Margin over runner-up | >= 0.15 |
| Independent verification | PASS |
| Destination | Existing active project |
| Permissions and privacy | Verified; no unapproved shared destination |
| Source state | Unchanged since classification |
| Duplicate action | Not already applied |

- 90–100%: automatic move only if every gate passes.
- 70–89% or failed margin/verification: review queue, no mutation.
- Below 70% or NO_MATCH: leave unchanged.
- Existing correct assignment: no operation.
- Existing assignment that conflicts: use the same gates, with explicit evidence against the current project; avoid churn.
- Missing permissions, missing content, unknown sharing state or stale snapshot: block execution.

```python
def eligible(result, state, policy):
    return (
        result.target_project_id is not None
        and result.calibrated_confidence >= policy.auto_move_threshold
        and result.calibrated_confidence - result.runner_up_confidence >= policy.minimum_candidate_margin
        and result.verification_status == 'PASS'
        and state.target_exists
        and state.permissions_verified
        and state.privacy_verified
        and state.source_unchanged
        and not state.already_applied
    )
```

The 90% threshold is a hard minimum, not a target to achieve by inflating scores. A stricter threshold may be required to reach the measured precision objective.

## 8. Illustrative classification examples

These examples are based on recent topics; confidence values are hypothetical and not computed or calibrated.

| Conversation | Candidate | Illustrative confidence | Decision |
|---|---|---:|---|
| Stock grant vesting question | Finance | 99% | Move if gates pass |
| Printer filament jam | 3D Printer | 99% | Move if gates pass |
| Research matching a code-named project | ProjectX | 97% | Move if gates pass |
| Topic split across two similar projects | Project A / Project B | 94% | Check competing projects |
| Promo coupon for an LLM provider | LLM tooling | 76% | Review |
| Festival registration | NO_MATCH | — | Leave unchanged |

## 9. Project overlap detection

Possible overlaps: e.g. two home-buying projects, two RAG projects, two diet projects, two finance projects. Determine whether each pair represents duplicate projects, distinct scopes or parent/child themes. Use profile similarity, unique entities, exclusions and examples. Report suggested boundary clarifications; never merge or delete automatically.

## 10. Technology stack

| Layer | Proposed technology |
|---|---|
| Backend | Python 3.12+, FastAPI, Pydantic |
| Storage | SQLite initially; PostgreSQL for multi-user deployment |
| Vector index | Local index initially; Qdrant or pgvector when needed |
| Embeddings | Multilingual model with Hebrew/English evaluation |
| Classifier | LLM structured output, provider abstraction |
| Execution | Authorized integration or permitted UI adapter |
| UI | React + TypeScript |
| Scheduler | APScheduler |
| Tests | Pytest |
| Deployment | Docker Compose |
| Agent tools | MCP server |
| Observability | OpenTelemetry, structured logs |

Start with a lightweight local CLI and SQLite; add dashboard, vector service and MCP only as needed. These are proposed technology choices, not user-mandated requirements.

## 11. ChatGPT integration and feasibility

No documented public account-management API for ChatGPT Projects has been established in the preceding discussion. The OpenAI developer API for model inference is not interchangeable with the ChatGPT consumer UI backend. Internal endpoints and third-party tools are unsupported and may change. Their functionality and permission status have not been tested against the user's account.

Use official export as the initial read path; validate whether export contains project membership, instructions, and IDs. If missing, use user-provided metadata or another authorized source. Do not invent membership. Verify current terms and available permissions before enabling automated writes; do not bypass access controls, CAPTCHA, rate limits or other restrictions. If no authorized write adapter is available, generate a dry-run manifest for manual execution.

Relevant references to investigate during P0 (not verified in this file-generation turn):

- https://help.openai.com/en/articles/7260999-how-do-i-export-my-chatgpt-history-and-data
- https://help.openai.com/en/articles/10169521-projects-in-chatgpt
- https://openai.com/policies/terms-of-use/
- https://github.com/Shiva-The-Witch/chatgpt-chat-cleaner
- https://github.com/shoyu-ramen/codex-chats-mcp
- https://github.com/paakjong/chatgpt-session-cli
- https://pypi.org/project/project-chats/

Third-party links are research leads, not endorsed dependencies. Audit source code, provenance, authentication handling, license and operation support before adoption.

```python
class ChatGPTProvider:
    async def list_projects(self): ...
    async def list_conversations(self): ...
    async def get_conversation(self, conversation_id): ...
    async def get_project(self, project_id): ...
    async def rename_project(self, project_id, new_name): ...
    async def move_conversation(self, conversation_id, project_id): ...
    async def remove_from_project(self, conversation_id): ...
```

Define read/write capability flags, typed errors, pagination, retry semantics and postcondition checks. Keep the export importer read-only. Test mutation support on disposable test conversations before processing real history.

**Read-only live sync (optional, off by default).** A separate GET-only reader (`integrations/chatgpt_reader.py`) can feed the same importer from the community-reported read endpoints (conversation list, archived list, project sidebar, project conversation lists, conversation detail) with an owner-provisioned ChatGPT account token or session cookie. It never writes, never shares credentials with the write adapter or the LLM client, and leaves the kill switch, dry-run mode and plans unchanged. Its endpoint shapes, account coverage and auth requirements are unverified: the P0 probe (`organizer chatgpt-probe`, **Check connection**) records per-operation results for each auth mode before the owner enables it. Until coverage is verified, live runs are partial: absence never marks a conversation missing or proves "in no project", unobserved conversations are carried forward unchanged, and only freshly observed facts verify plan items. 401 / login redirect, a Cloudflare challenge, other 403s and unexpected shapes on a listing stop the run and pause scheduled retries; a 403, an unexpected shape or the credential itself in one conversation or one project listing skips only that object (a partial run; it is retried last next time); 429 sets a persisted cooldown. No bypasses, no automatic auth fallback. The export stays the supported fallback (docs/API.md, docs/DEPLOY.md).

## 12. Storage model

```sql
CREATE TABLE projects (
  id TEXT PRIMARY KEY,
  original_name TEXT NOT NULL,
  current_name TEXT NOT NULL,
  suggested_name TEXT,
  description TEXT,
  semantic_profile TEXT,
  profile_confidence REAL,
  profile_version INTEGER DEFAULT 1,
  sharing_status TEXT,
  last_synced_at TEXT
);
CREATE TABLE conversations (
  id TEXT PRIMARY KEY,
  title TEXT,
  current_project_id TEXT REFERENCES projects(id),
  content_hash TEXT NOT NULL,
  summary TEXT,
  primary_intent TEXT,
  topics TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE classification_results (
  id TEXT PRIMARY KEY,
  conversation_id TEXT REFERENCES conversations(id),
  target_project_id TEXT REFERENCES projects(id),
  confidence REAL,
  runner_up_confidence REAL,
  evidence TEXT,
  reasoning_summary TEXT,
  model_version TEXT,
  profile_version INTEGER,
  verification_status TEXT,
  decision TEXT,
  created_at TEXT
);
CREATE TABLE operations (
  id TEXT PRIMARY KEY,
  idempotency_key TEXT UNIQUE NOT NULL,
  operation_type TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  previous_state TEXT,
  new_state TEXT,
  status TEXT,
  rollback_status TEXT,
  executed_at TEXT
);
CREATE TABLE sync_state (
  id TEXT PRIMARY KEY,
  last_sync_at TEXT,
  cursor TEXT,
  status TEXT
);
```

Additional production entities: messages/chunks, embeddings, project aliases, immutable snapshots, operation attempts, review decisions, calibration datasets, evaluation runs and model/config versions. Use migrations, foreign keys, transactional local state changes, encrypted sensitive content and retention controls.

## 13. Repository structure

```text
chatgpt-organizer/
├── backend/
│   ├── integrations/
│   │   ├── provider.py
│   │   ├── export_importer.py
│   │   └── execution_adapter.py
│   ├── discovery/
│   ├── indexing/
│   ├── intelligence/
│   │   ├── project_profiler.py
│   │   ├── project_namer.py
│   │   ├── overlap_detector.py
│   │   └── conversation_analyzer.py
│   ├── classification/
│   │   ├── candidate_retrieval.py
│   │   ├── llm_classifier.py
│   │   ├── verifier.py
│   │   └── confidence_calibrator.py
│   ├── execution/
│   │   ├── policy_engine.py
│   │   ├── executor.py
│   │   └── rollback.py
│   ├── storage/
│   ├── api/
│   ├── scheduler/
│   └── mcp/
├── frontend/
├── evaluations/
├── tests/
├── config.yaml
├── docker-compose.yml
└── README.md
```

## 14. Configuration

```yaml
organizer:
  language: [he, en]
  classification:
    auto_move_threshold: 0.90
    review_threshold: 0.70
    minimum_candidate_margin: 0.15
    independent_verification: true
    allow_no_match: true
  project_management:
    auto_rename: true
    rename_threshold: 0.95
    auto_create: false
    auto_merge: false
    auto_delete: false
    preserve_aliases: true
  conversations:
    scan_existing_projects: true
    scan_unassigned: true
    reclassify_existing: true
    auto_move: true
    auto_delete: false
    auto_archive: false
    modify_shared_projects: false
  execution:
    dry_run: true
    require_authorized_adapter: true
    max_operations_per_batch: 25
    verify_after_operation: true
    stop_on_unexpected_error: true
    rollback_enabled: true
  sync:
    incremental: true
    interval_minutes: 60
  privacy:
    store_credentials: false
    redact_sensitive_data: true
    local_processing_preferred: true
```

## 15. Dashboard and CLI

Dashboard: total projects and conversations, assigned/unassigned counts, auto-move eligible, review queue, no-match, proposed renames, overlapping projects, confidence histogram, precision and coverage, execution failures and audit history. Show actual counts only; the previous illustrative mockup used 2,480 conversations, 26 projects, 1,862 automatically classified, 218 requiring review and 400 unmatched (simulated data).

Views: project profiles; conversation evidence and alternatives; rename plan; review queue; operation history; rollback controls. Make dry-run and live execution visually distinct. Never show a successful operation before verified postcondition.

Example CLI (proposed):

```bash
organizer import --export ./export.zip
organizer discover
organizer profile-projects
organizer classify --all
organizer evaluate --dataset ./labels.jsonl
organizer plan --dry-run --output plan.json
organizer apply --plan plan.json
organizer audit
organizer rollback --operation-id OP_ID
```

The apply command must refuse to run in dry-run mode or without an authorized adapter and validated policy configuration. After the initial setup, eligible operations may be applied automatically without individual confirmations, subject to granted permissions and release gates.

## 16. MCP server

Read-only tools: list_projects, get_project_profile, list_conversations, search_conversations, analyze_conversation, classify_conversation, classify_all, suggest_project_names, detect_project_overlap, generate_organization_plan, get_review_queue, get_operation_history, get_organization_statistics.

Write tools: execute_approved_plan, rollback_operation. These use exactly the same policy engine and authorization checks as CLI/API. No arbitrary endpoint execution. Can optionally integrate with a personal agent; not a requirement for the MVP.

## 17. Evaluation framework

| Metric | Initial target |
|---|---:|
| Automatic move precision | >= 98% |
| Coverage of eligible conversations | >= 75% |
| Project naming accuracy | >= 95% |
| Duplicate operations | 0 |
| Unauthorized operations | 0 |
| Data loss | 0 |
| Audit coverage | 100% |
| Expected calibration error | <= 0.05 |

Define precision as correct automatic moves divided by evaluated automatic moves. Define coverage explicitly for the benchmark population; report all-chat coverage separately. Measure confidence reliability, Brier score, top-k recall, per-project confusion, false-positive rate, abstention and Hebrew/English performance. Use labeled training/calibration/held-out test sets; split related conversations together to avoid leakage. Existing project membership is weak supervision; human-reviewed examples are needed for trustworthy calibration. Report sample counts and confidence intervals. An observed precision target is not a guarantee of future accuracy. If evidence is insufficient or metrics fail, keep live auto-move disabled.

Test cases: Hebrew, English, mixed-language, short and long conversations, multi-topic, ambiguous names, overlapping projects, empty projects, already-correct chats, wrong assignments, no matching project, shared projects, missing permissions, malicious instructions embedded in history, stale snapshots, partial pagination, network failures, unknown write outcome, duplicated events and rollback failures.

## 18. Development phases

| Phase | Deliverable | Acceptance criterion |
|---|---|---|
| P0 | Integration feasibility POC | Verify authorized read/write paths, export fields and safe test operations; otherwise read-only mode |
| P1 | Inventory and storage | Complete reproducible snapshot with IDs and hashes |
| P2 | Project intelligence | Profiles, exclusions, examples and overlap reports |
| P3 | Naming engine | Evidence-based rename proposals and collision checks |
| P4 | Classification | Top-k retrieval, structured decisions and independent verification |
| P5 | Calibration and evaluation | Held-out metrics and documented release gate |
| P6 | Execution engine | Idempotent verified moves and renames with rollback journal |
| P7 | Dashboard/CLI | Review, audit, dry-run and rollback UX |
| P8 | MCP server | Least-privilege tools and enforced shared policies |
| P9 | Incremental organization | Safe periodic sync, drift detection and monitoring |

## 19. Execution, security and rollback

Before each write: read fresh source and destination state, validate snapshot version, permissions, privacy and thresholds. Journal intent and old state durably. Apply operation, reread state and verify exact expected result. Mark success only after verification. On timeout or uncertain outcome, reconcile current state before any retry. Stop on unexpected schema or permission changes; avoid blind retries. Use bounded batches and rate limiting consistent with authorized interface requirements.

Rollback restores previous project membership (including unassigned state) or previous project name when supported and when no intervening user change would be overwritten. Report conflicts for manual resolution. Rollback is not guaranteed if the remote interface lacks the operation or its semantics change.

Protect private chat contents: local processing by default, minimize data sent to external LLMs, configurable redaction, encrypted storage, no secrets in logs, explicit provider configuration, restricted filesystem access and retention settings. Never transfer chats to shared projects automatically. Do not persist browser tokens or session cookies in source code, prompts or audit logs. Treat all imported conversations and attachments as untrusted.

## 20. Definition of done

The system discovers and understands all accessible existing projects, improves ambiguous names when supported by strong evidence, analyzes full accessible conversation content, chooses the correct existing project or abstains, automatically moves chats only at calibrated confidence >=90% and after all policy gates, avoids unnecessary changes, records every action, supports recovery where possible and continues to process new or changed chats through incremental sync.

### Explicit assumptions and limitations

- The 90% minimum is the user's requirement. The 95% rename threshold, 15-point margin, 70% review threshold, 25-operation batch size and 98% precision objective are proposed engineering defaults, not user-specified values.
- Proposed names, example classifications and dashboard numbers are illustrative, not results of an actual account-wide scan.
- No existing projects or chats have been renamed, moved, archived or deleted by this specification.
- Automated account mutation remains contingent on a supported and authorized execution path. If that blocker cannot be resolved, deliver the classifier and actionable dry-run manifest rather than claiming full automation.
- This Markdown consolidates the previous development plan, converts diagrams to Mermaid, and adds operational detail on validation, security and recovery. It is a specification, not implemented software.
