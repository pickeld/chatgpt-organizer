# ChatGPT export format and how the importer maps it

The official export ("Settings → Data controls → Export data") is the read path for the organizer (spec §11).
OpenAI does not document or version this format, so everything below is from public third-party notes and our own
synthetic fixtures. **Known** facts are confirmed by more than one source; **uncertain** ones are handled
defensively. Code: `backend/organizer/integrations/export_importer.py`. Fixture generator:
`tests/fixtures/make_fixture_export.py`. A tiny sample: [`examples/conversations.sample.json`](examples/conversations.sample.json).

Sources:

- OpenAI Help: [How do I export my ChatGPT history and data?](https://help.openai.com/en/articles/7260999-how-do-i-export-my-chatgpt-history-and-data)
- slyubarskiy, [chatgpt-conversation-extractor SCHEMA_NOTES](https://github.com/slyubarskiy/chatgpt-conversation-extractor/blob/HEAD/docs/SCHEMA_NOTES.md)
- difegam, [chatgpt-to-markdown: export format](https://difegam.github.io/chatgpt-to-markdown/explanation/export-format)
- mohamed-chs, [convoviz](https://github.com/mohamed-chs/convoviz) (reads 2026 zips, split and multi-part exports)

## Files in the zip

| File | Status | Importer |
|---|---|---|
| `conversations.json` | known (single-file exports, e.g. early 2026) | read, streamed |
| `conversations-000.json` … / `conversations-0.json` … | known (split exports, mid 2026): JSON arrays of ~100 conversations, sharded by conversation id, not by date | read in index order; a gap in the numbering marks the export incomplete |
| `export_manifest.json` | known: `{"export_files": [{"path", "size_bytes"}]}` | used only to check that every listed `conversations*.json` is present |
| `conversation_asset_file_names.json` | uncertain: not publicly documented | read tolerantly (mapping `pointer → name`, or a list of `{asset_pointer/file_id, file_name/name}`) for attachment names |
| `file-<ID>-<name>.<ext>`, `file_<HEX>-<name>.<ext>` (also `.dat`) | known: uploaded files / generated images | never read; only the file id and name are indexed for attachment metadata |
| `<conversation-id>/image/…`, `dalle-generations/…`, `user-<id>/…` | known | ignored |
| `user.json`, `user_settings.json`, `message_feedback.json`, `shared_conversations.json` | known | ignored (personal data is not imported) |
| `chat.html` | known: a large HTML viewer embedding the same data | ignored |

Conversation files are accepted at the zip root or inside **one** top-level folder (`<folder>/conversations-000.json`),
matched by `^conversations(-\d+)?\.json$`. A bare `conversations.json` or `conversations-NNN.json` upload is also accepted.

## Conversation object

| Field | Notes | Mapping |
|---|---|---|
| `conversation_id` / `id` | stable id (UUID) | `conversations.id` (deduplicated; the newest `update_time` wins inside one export) |
| `title` | may be null | `title`; missing counted in `missing_fields.title` |
| `create_time`, `update_time` | epoch seconds (float), may be null | ISO-8601 UTC; null falls back to the earliest / latest message time |
| `mapping` | `{node_id: {id, parent, children, message}}`; root nodes have `message: null` | messages (below) |
| `current_node` | id of the active leaf; **may be missing** | when missing/invalid: the leaf with the latest message time (`metadata.active_branch_inferred`) |
| `conversation_template_id` | `g-p-<32 hex>` for project chats; for custom GPTs it is the GPT id (`g-…`) | project membership |
| `gizmo_type` | `"snorlax"` = project, `"gpt"` = custom GPT, null = plain chat | membership; custom GPTs are **not** projects (`metadata.custom_gpt_id`) |
| `gizmo_id` | conversation-level: present in early-2026 exports and the live API, **dropped from mid-2026 bulk exports** | fallback for the project id if it starts with `g-p-` |
| `is_archived` | bool | `is_archived` |
| `default_model_slug`, `is_starred`, `conversation_origin`, `async_status`, `memory_scope` | | `default_model` / `metadata` |
| `plugin_ids`, `safe_urls`, `blocked_urls`, `owner`, `pinned_time`, … | dropped from mid-2026 exports | not used |

### Project membership (known vs unknown)

- `project_id` = `conversation_template_id` (or legacy `gizmo_id`) when it starts with `g-p-`.
- `membership_known = true` when the object has a `conversation_template_id` or `gizmo_type` key: then "no project
  id" really means "not in a project". Older exports without these keys give `membership_known = false`, and the
  importer never overwrites a membership the user or the executor already recorded with "unknown".
- **Project names, instructions, files and sharing status are not in the export.** Projects only appear through
  their conversations, so an **empty project cannot be discovered from an export**. Projects are created with
  `name_known = 0`, `sharing_status = 'unknown'` and a placeholder display name (`Project <first 8 hex>`). Users
  supply real facts with `apply_project_metadata` / `POST /api/projects/metadata` / a sidecar JSON
  (`tests/fixtures/sample_project_names.json`).

### Deep links

- Conversation: `https://chatgpt.com/c/<conversation id>`
- Project page: `https://chatgpt.com/g/g-p-<32 hex>-<slug>/project`; a chat inside a project:
  `https://chatgpt.com/g/g-p-<32 hex>-<slug>/c/<conversation id>`.
  `parse_project_url` extracts the id (and slug) from these; the slug becomes a name only when no name is given,
  title-cased (`bambu-3d-printing` → `Bambu 3D Printing`, `metadata.name_source = "url_slug"`), and never replaces a
  name the user typed. Slugs lose case and non-Latin text, so a typed name is always preferred.

## Messages

Each `mapping` node with a `message` becomes at most one row in `messages`:

- **Active branch**: walk from `current_node` up through `parent` (cycle-safe). Active messages get `position`
  0…n-1 in order; nodes on other branches (regenerations, edited prompts) are kept with `on_active_branch = 0` and
  `position = NULL`. `branch_count` = number of leaves. `parent_id` is the nearest *kept* ancestor.
- `content_hash` = `discovery.hashing.content_hash(title, [(role, text) of the active branch])`, so a regeneration
  or new turn changes the hash and the incremental stages re-analyse the conversation.
- `role` ∈ user | assistant | system | tool (`author.name`, e.g. `python`, `browser`, goes to `author_name`;
  unknown roles become `tool` with `metadata.original_role`). `weight` = `ROLE_WEIGHTS[role]` (user-authored text
  weighs most).
- Skipped: `metadata.is_visually_hidden_from_conversation` (mid-2026 exports already trim hidden system nodes),
  empty system messages, and anything with no text after extraction.

| `content.content_type` | Text used for analysis |
|---|---|
| `text` | `parts` strings joined (null parts ignored) |
| `multimodal_text` | strings; `image_asset_pointer` → `[image]` + attachment metadata; `audio_transcription` → its `text`; other `*_asset_pointer` → attachment metadata only |
| `code` | `text` (`metadata.language`, `metadata.recipient` e.g. `python`) |
| `execution_output` | `text` |
| `tether_quote`, `sonic_webpage` | `title`, `url`, `text` |
| `tether_browsing_display` | skipped (browsing UI) |
| `thoughts`, `reasoning_recap` | skipped (model reasoning), counted in stats |
| `system_error` | skipped |
| `user_editable_context` (or any `metadata.user_context_message_data`) | **custom instructions: never imported as messages** |
| `model_editable_context`, `real_time_user_audio_video_asset_pointer` | skipped |
| anything else | best effort: `text` and string `parts`; the type is counted in `stats.content.unknown_content_types` and a warning |

Attachments are recorded (never their bytes) from three places: `metadata.attachments[]` (`id`, `name`, `size`,
`mime_type`), asset-pointer parts (`file-service://file-<ID>`, `sediment://file_<HEX>`), and part
`metadata.file_name`. Names come from the message, `conversation_asset_file_names.json`, or the attachment's
file name in the zip; duplicates for one asset are merged.

## Import semantics

`import_export(db, path, *, actor, progress=None, limits=ImportLimits(), assume_complete=None)`:

1. Hash the file, insert an `imports` row (`running`).
2. In **one transaction**: stream conversations, upsert projects (unknown names) and conversations, replace the
   messages of conversations whose content hash / active leaf / branch count changed, mark absent conversations
   `missing_in_source = 1` (never deleted) **only when the export looks complete**, write an immutable snapshot
   (`snapshots` + `snapshot_conversations` with membership exactly as the source stated it), finish the `imports`
   row, update `sync_state['export']`, and write audit entries (counts and ids only, never message bodies).
3. On any error the transaction rolls back and the `imports` row is marked `failed` with the reason.

An export is treated as **incomplete** (so nothing is marked missing and the snapshot has `is_complete = 0`) when:
it is a bare file other than `conversations.json`; split files are not numbered contiguously from 0;
`export_manifest.json` lists a conversation file that is not in the zip; a record had no id; or it contains less
than half of the conversations that were present before (with ≥ 20 known). `assume_complete` overrides this.

Re-importing the same file changes nothing but `last_seen_at` (`stats.conversations_unchanged = N`) and adds a new
import row and snapshot (with the same checksum).

`stats` = `{conversations_new, conversations_changed, conversations_unchanged, conversations_missing, projects_new,
projects_total (in this export), conversations_in_export, membership_changed, missing_marked, export_complete,
duplicates, messages_imported, content: {content_types, unknown_content_types, skipped_messages,
custom_instructions_skipped}}`.

## Untrusted input

The archive is never extracted: members are streamed from the zip in memory. The importer rejects
(`UnsafeExportError`) member names that are absolute, contain `..` or backslashes, symbolic links, more than
`max_members` members, a total uncompressed size over `max_uncompressed_bytes` (2 GiB), members with a suspicious
compression ratio, oversized conversation files / single conversations / auxiliary JSON, too many conversations,
and JSON nested too deeply. Conversation arrays are decoded one element at a time (`iter_json_array`), so memory is
bounded by the largest conversation, not the file. Chat text is stored as data and is always fenced before it
reaches a model (`llm.prompts.fence`).
