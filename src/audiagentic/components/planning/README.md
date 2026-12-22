# components/planning/

Plan item management for tracking multi-step implementation work across sessions.

## Purpose

Provides MCP tools for creating, listing, updating, transitioning, and deleting plan items.
Items are markdown documents with YAML frontmatter and structured body sections.

## Owns

- Plan item CRUD and state transitions
- Markdown serialization/deserialization for plan items
- MCP tool interface for plan operations

## Must not own

- Plan item rendering or display (provider/surface concern)
- Job orchestration or agent scheduling
- Source control operations

## Key modules

- **planning_api.py**: Pure logic — parse, render, create, list, get, update, transition, delete
- **planning_mcp.py**: MCP server exposing the `ag-planning` tool surface

## Item structure

```
docs/planning/
  active/
    <plan-name>/
      <ID>.md       ← pending items
  completed/
    <plan-name>/
      <ID>.md       ← completed items
  TEMPLATE_ITEM.md
```

Reviews live alongside plan items:

```
docs/planning/
  active/<plan>/reviews/<ITEM-ID>/RV##.md
  completed/<plan>/reviews/<ITEM-ID>/RV##.md
```

New reviews may be created for active items. Completed items cannot receive or
reopen an active review; create a new planning item when post-completion work
needs independent review. A newly created review starts in `active/` with
review state `created`; moving the review itself to `closed` archives it under
`completed/`.

Each item has YAML frontmatter (`id`, `order`, `plan`, `state`, `priority`, `work`)
and standard markdown sections: Description, Steps, Files, Validation, Acceptance
Criteria, Effort & Risk, Standards, and Notes.

## States

| State | Folder | Meaning |
|---|---|---|
| `pending` | `active/` | Work not yet started |
| `in_progress` | `active/` | Active implementation |
| `deferred` | `completed/` | Paused, resumable after explicit re-entry; **not completed** |
| `completed` | `completed/` | Work finished |
| `superseded` | `completed/` | Replaced by another item |
| `deprecated` | `completed/` | Outdated but retained for reference |

States and transitions are defined in `workflows.yaml`; the Python code reads them at runtime.

## Review lifecycle

| Review state | Folder | Meaning |
|---|---|---|
| `created` | `active/` | New finding or feedback to consider |
| `considered` | `active/` | Triaged / incorporated but still open |
| `closed` | `completed/` | Review handled and archived |

Reviews target active items. This keeps the completed-item invariant truthful:
completed items retain evidence and have no active reviews.

An item cannot be completed while a linked review is still `created` or
`considered`; resolve and close those reviews first.

Completion gate: an item may enter `completed` only when both `Validation` and
`Acceptance Criteria` are non-empty and every linked review is `closed`.

The workflow contract is authoritative in `workflows.yaml`: items start in
`pending`, may move between the listed item states only through its declared
transitions, and reviews start in `created` and follow the declared
`created`/`considered`/`closed` transitions. The placement map, not a state-name
special case, selects `active/` versus `completed/`.
Items start in `pending`; reviews start in `created`.

Item placement mapping: `pending` → `active/`; `in_progress` → `active/`; `deferred` → `completed/`; `completed` → `completed/`; `superseded` → `completed/`; `deprecated` → `completed/`. Review placement mapping: `created` → `active/`; `considered` → `active/`; `closed` → `completed/`.

Item transitions: `pending` → `in_progress`, `deferred`, `completed`, `superseded`, `deprecated`; `in_progress` → `pending`, `deferred`, `completed`, `superseded`, `deprecated`; `deferred` → `pending`, `in_progress`, `completed`, `superseded`, `deprecated`; `completed` → `pending`, `in_progress`, `deferred`, `superseded`, `deprecated`; `superseded` → `pending`, `in_progress`, `deferred`; `deprecated` → `pending`, `in_progress`, `deferred`.

Review transitions: `created` → `considered`, `closed`; `considered` →
`created`, `closed`; `closed` → `created`, `considered`.

Each newly created review is recorded in the parent's `Reviews` section. That
link is part of the local repository integrity contract: review mutations fail
closed when the review, parent, plan, or backlink disagree. Planning writes use
a local roll-forward journal under `.audiagentic/runtime/planning/`; a later
planning API use reconciles prepared moves before serving the request. Planning
events use a durable outbox with at-least-once delivery; consumers must be idempotent.
Recording a ledger event never edits a plan file: the ledger derives a plan item's events from each event's
`plan-item-ids` (`get_plan_item_events`).

## Repair and merge tools

- Listings (`plan_list_items`, `plan_list_groups`, `plan_list_reviews`) do not fail on a file that
  is not a valid record: they return it in `skipped_records` with its path and reason.
- `plan_repair_review_plans` re-labels reviews whose `plan` differs from the plan folder they sit in
  (report only unless `apply=true`).
- `plan_move_item` moves an item and its reviews to another plan, keeping every ID; it refuses when
  the target already holds one of them. Use it to merge plans.
- Duplicate IDs (two branches allocating the same number) are renumbered automatically on the next
  planning tool call. A completed record, then the older one, keeps the ID; listings report the
  change in `renumbered_ids`, and a call naming a renumbered ID is refused so the caller can check
  which record it meant.

## Implementations

Declared in `config/components/planning/`. The `planning-local-docs` implementation stores
items as markdown files in the project tree. The current runtime contract is local Markdown;
hosted backends require a separate implementation adapter before they can be selected.
