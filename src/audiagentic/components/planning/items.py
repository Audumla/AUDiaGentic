"""Plan item CRUD and state transitions.

Storage layout, ID allocation, and markdown round-trips live in item_store.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from audiagentic.components.planning import durability, events, item_store, planning_paths
from audiagentic.components.planning.identity import validate_item_id, validate_plan_slug
from audiagentic.foundation.contracts.errors import AudiaGenticError
from audiagentic.foundation.workflow.frontmatter import parse_frontmatter, parse_title

logger = logging.getLogger(__name__)


def _require_completion_sections(sections: dict[str, Any]) -> None:
    """Reject completed items whose completion evidence was blanked."""
    missing = [
        name
        for name in ("validation", "acceptance_criteria")
        if not str(sections.get(name, "")).strip()
    ]
    if missing:
        raise AudiaGenticError(
            code="VAL-PLN-034",
            kind="validation",
            message="completed items require non-empty validation and acceptance criteria",
            details={"missing_sections": missing},
        )


@item_store.serialize_planning_collection_write
def create_item(project_root: Path, item: dict[str, Any]) -> dict[str, Any]:
    """Create a new plan item. Required keys: plan, title.

    If 'id' is not provided, it is auto-generated using the plan prefix
    and next available sequence number.
    """
    item_id = item.get("id")
    plan = item.get("plan")
    title = item.get("title")

    if not plan:
        raise AudiaGenticError(
            code="VAL-PLN-003", kind="validation", message="item 'plan' is required"
        )
    validate_plan_slug(plan)
    if not title:
        raise AudiaGenticError(
            code="VAL-PLN-004", kind="validation", message="item 'title' is required"
        )
    if item_id is not None:
        validate_item_id(item_id)

    created_by = (
        item.get("created-by") or item.get("created_by") or item.get("creator_id") or "agent"
    )
    if not created_by:
        raise AudiaGenticError(
            code="VAL-PLN-025", kind="validation", message="item 'created-by' is required"
        )

    if not item_id:
        item_id = item_store.next_item_id(project_root, plan)

    if item_store.find_item(project_root, item_id) is not None:
        raise AudiaGenticError(
            code="VAL-PLN-005",
            kind="validation",
            message=f"plan item already exists: {item_id!r}",
        )

    now = datetime.now(timezone.utc).isoformat()
    fm: dict[str, Any] = {
        "id": item_id,
        "order": item.get("order", 0),
        "plan": plan,
        "state": item_store.initial_state("item"),
        "created-at": now,
        "breadth": item.get("breadth", ""),
        "skill": item.get("skill", ""),
        "created-by": created_by,
    }

    # Populate frontmatter fields that are explicitly requested by the caller
    for field in item_store.FRONTMATTER_FIELDS:
        if field in fm:  # skip already-set fields (id, plan, state, etc.)
            continue
        if field in item:
            fm[field] = item[field]

    raw_sections = {k: item.get(k, "") for k in item_store.ITEM_SECTION_HEADING}
    # Include any custom section keys not consumed as frontmatter/metadata.
    _consumed = (
        item_store.FRONTMATTER_FIELDS
        | {
            "id",
            "order",
            "plan",
            "state",
            "breadth",
            "skill",
        }
        | item_store.METADATA_KEYS
    )
    for k, v in item.items():
        if k not in _consumed and k not in item_store.ITEM_SECTION_HEADING:
            raw_sections[k] = v
    # Serialize non-string values (dicts, lists) into markdown.
    sections = {k: item_store._serialize_section_value(v) for k, v in raw_sections.items()}
    body = item_store.build_item_body(title, sections)

    # Append creation change log entry
    body = item_store.append_change_log(body, now, "created-by", f"Created by {created_by}")

    slug = plan
    target = planning_paths.plans_active_dir(project_root) / slug / f"{item_id}.md"
    target = planning_paths.assert_contained(planning_paths.plans_active_dir(project_root), target)
    payload = {
        "id": item_id,
        "item-id": item_id,
        "title": title,
        "plan": slug,
        "state": fm["state"],
        "created-by": created_by,
        "created-at": now,
        "path": str(target.relative_to(project_root)),
    }
    event_intent = events.build_planning_event(
        events.PLANNING_ITEM_CREATED,
        payload,
        subject_kind="planning-item",
        subject_id=item_id,
    )
    durability.commit_mutation(
        project_root,
        {target: item_store.render_item(fm, body)},
        operation="planning.item.create",
        planning_event=event_intent,
    )
    events.publish_planning_event_intent(project_root, event_intent)
    logger.info("plan item created", extra={"item_id": item_id, "plan": slug})
    return {key: payload[key] for key in ("id", "title", "plan", "path")}


def list_items(
    project_root: Path,
    state: str | None = None,
    plan: str | None = None,
    id_prefix: str | None = None,
    skipped: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """List plan items, optionally filtered by state, plan name, or ID prefix.

    ``skipped``: when a list is given, a file that is not a valid current-schema item
    (an auxiliary note with front matter, say) is added to it with its path and reason
    and the listing carries on; without it the first such file raises.

    state: 'active'/'pending'/'in_progress' → active folder; 'completed'/'superseded'/'deprecated' → completed folder; None → all.
    plan: exact directory name like 'code-cleanup' (omit for all plans).
    id_prefix: case-insensitive item-ID prefix (e.g. 'CC' matches CC01, CC20, ...).
    """
    # Recovery is a precondition of every public read, not only of a later
    # mutation. This prevents a first read after a crash from observing a
    # half-applied move and then constructing a stale replacement.
    durability.reconcile_pending_mutations(project_root)
    valid_filters = {"active", "all", *item_store.VALID_STATES}
    if state is not None and state not in valid_filters:
        raise AudiaGenticError(
            code="VAL-PLN-006", kind="validation", message="invalid item state filter"
        )
    if state == "active" or state in item_store.active_states("item"):
        search_dirs = [planning_paths.plans_active_dir(project_root)]
    elif state in item_store.terminal_states("item"):
        search_dirs = [planning_paths.plans_completed_dir(project_root)]
    else:
        search_dirs = [
            planning_paths.plans_active_dir(project_root),
            planning_paths.plans_completed_dir(project_root),
        ]

    slug = plan if plan else None
    if slug is not None:
        validate_plan_slug(slug)
    prefix = id_prefix.upper() if id_prefix else None
    results: list[dict[str, Any]] = []

    for search_dir in search_dirs:
        if not search_dir.exists():
            continue
        for path in sorted(search_dir.rglob("*.md")):
            # Reviews are nested below <plan>/reviews/<parent-id>/ and are
            # exposed only through the review API.
            if len(path.relative_to(search_dir).parts) != 2:
                continue
            if slug and path.parent.name != slug:
                continue
            planning_paths.assert_contained(search_dir, path)
            fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
            if not fm:
                continue
            try:
                item_store.validate_record_path(path, fm, "item")
            except AudiaGenticError as exc:
                if skipped is None:
                    raise
                skipped.append(item_store.skipped_record(project_root, path, exc))
                continue
            item_id = fm.get("id", path.stem)
            persisted_state = fm.get("state", "pending")
            if state not in (None, "all", "active") and persisted_state != state:
                continue
            if state == "active" and persisted_state not in item_store.active_states("item"):
                continue
            if prefix and not str(item_id).upper().startswith(prefix):
                continue
            results.append(
                {
                    "id": item_id,
                    "plan": fm.get("plan", ""),
                    "state": persisted_state,
                    "work": fm.get("work", ""),
                    "skill": fm.get("skill", ""),
                    "created-by": fm.get("created-by", ""),
                    "created-at": fm.get("created-at", ""),
                    "title": parse_title(body) or "",
                    "path": str(path.relative_to(project_root)),
                }
            )

    return results


def list_items_page(
    project_root: Path,
    state: str | None = None,
    plan: str | None = None,
    id_prefix: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Paginated, bounded item listing — the shape the plan_list_items MCP tool returns.

    ``list_items`` above returns the full unbounded match (needed internally by
    list_items_grouped/planning_status, which want the complete picture); this
    wraps it for tool callers, where an unbounded result over hundreds of items
    across active+completed plans can exceed the tool-response token budget.
    Two changes from list_items: state defaults to 'active' (open work only —
    pass state='all' to include completed items), and results are capped by
    limit/offset with a total count so a caller can page through the rest.

    When ``id_prefix`` is provided and no items match within the current state
    filter, a secondary search across all states is performed. If matching
    items exist outside the requested state bucket, they are returned as
    ``overflow_items`` with an explanatory note so callers know the item exists
    but is in a different state (e.g., completed instead of active).
    """
    if not 1 <= limit <= 100:
        raise AudiaGenticError(
            code="VAL-PLN-006", kind="validation", message="item list limit must be between 1 and 100"
        )
    if offset < 0:
        raise AudiaGenticError(
            code="VAL-PLN-006", kind="validation", message="item list offset must be non-negative"
        )
    effective_state = state if state is not None else "active"
    query_state = None if effective_state == "all" else effective_state
    skipped: list[dict[str, Any]] = []
    items = list_items(project_root, query_state, plan, id_prefix, skipped)
    total = len(items)
    page = items[offset : offset + limit] if limit else items[offset:]
    result: dict[str, Any] = {
        "items": page,
        "total": total,
        "returned": len(page),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
    }
    if skipped:
        result["skipped_records"] = skipped

    # If id_prefix was provided and no items matched, check if matching items
    # exist in other state buckets so callers aren't left thinking the item
    # doesn't exist at all.
    if id_prefix and not items:
        overflow = list_items(project_root, None, plan, id_prefix, [])
        if overflow:
            result["overflow_items"] = overflow
            states = {it["state"] for it in overflow}
            state_label = "/".join(sorted(states))
            result["note"] = (
                f"No items match the current filter (state={effective_state}), "
                f"but {len(overflow)} item(s) with prefix '{id_prefix.upper()}' "
                f"exist in state(s): {state_label}. Use state='all' to include them."
            )

    return result


def list_items_grouped(
    project_root: Path,
    state: str | None = None,
    plan: str | None = None,
    skipped: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """List all matching plan groups; MCP callers apply bounded pagination.

    ``skipped`` collects files that are not valid items (see :func:`list_items`).
    """
    items = list_items(project_root, state, plan, None, skipped)

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        plan_key = item.get("plan", "ungrouped")
        if plan_key not in groups:
            groups[plan_key] = []
        groups[plan_key].append(item)

    result = []
    for plan_key, plan_items in sorted(groups.items()):
        active_count = sum(1 for i in plan_items if i["state"] in item_store.active_states("item"))
        completed_count = sum(
            1 for i in plan_items if i["state"] in item_store.terminal_states("item")
        )
        result.append(
            {
                "plan": plan_key,
                "item_count": len(plan_items),
                "active_count": active_count,
                "completed_count": completed_count,
                "items": plan_items,
            }
        )

    return result


def get_item(
    project_root: Path,
    item_id: str,
    include_history: bool = False,
) -> dict[str, Any]:
    """Read a plan item by ID, returning frontmatter + parsed body sections.

    When *include_history* is True the ``change_log`` key is populated with a
    list of {timestamp, actor, description} dicts.  By default the history is
    omitted to keep the response compact — callers that need it must opt in.
    """
    durability.reconcile_pending_mutations(project_root)
    path = item_store.require_item(project_root, item_id)
    fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_not_review(fm, item_id, "VAL-PLN-018")
    sections = item_store.parse_item_sections(body)
    # Change Log is durable audit history, not a normal item section.  The
    # shared parser exposes unknown headings by slug, so remove its reserved
    # ``change_log`` projection unless the caller explicitly opts in below.
    sections.pop("change_log", None)
    result = {**fm, **sections, "path": str(path.relative_to(project_root))}
    if include_history:
        result["change_log"] = item_store.parse_change_log(body)
    return result


@item_store.serialize_planning_collection_item_write
def set_state(project_root: Path, item_id: str, new_state: str) -> dict[str, Any]:
    """Transition item to new_state, moving to the appropriate folder."""
    target_dir = item_store.state_dir(project_root, new_state)  # raises on invalid state
    path = item_store.require_item(project_root, item_id, allow_placement_repair=True)
    fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_not_review(fm, item_id, "VAL-PLN-019")

    # Validate the state is known.
    if new_state not in item_store.VALID_STATES:
        raise AudiaGenticError(
            code="VAL-PLN-006",
            kind="validation",
            message=f"invalid item state: {new_state!r}",
            details={"valid": sorted(item_store.VALID_STATES)},
        )
    canonical_state = new_state
    old_state = fm.get("state", "pending")
    item_store.check_transition("item", old_state, canonical_state)
    if canonical_state == "completed":
        _require_completion_sections(item_store.parse_item_sections(body))
        open_reviews = [
            review_path
            for review_path in item_store.review_paths(project_root, item_id)
            if parse_frontmatter(review_path.read_text(encoding="utf-8"))[0].get("state")
            in item_store.active_states("review")
        ]
        if open_reviews:
            raise AudiaGenticError(
                code="VAL-PLN-041",
                kind="validation",
                message="completed items cannot have open reviews",
                details={"open_review_count": len(open_reviews)},
            )
    fm["state"] = canonical_state

    # Append change log entry for the state transition
    now = datetime.now(timezone.utc).isoformat()
    body = item_store.append_change_log(
        body,
        now,
        "state-transition",
        f"State: {old_state} → {canonical_state}",
    )

    target = target_dir / path.parent.name / path.name
    target = planning_paths.assert_contained(target_dir, target)
    event_intent = events.build_planning_event(
        events.PLANNING_ITEM_STATE_CHANGED,
        {
            "ok": True,
            "id": item_id,
            "state": canonical_state,
            "path": str(target.relative_to(project_root)),
            "item-id": item_id,
            "old_state": old_state,
            "new_state": canonical_state,
            "plan": path.parent.name,
            "created-by": fm.get("created-by", ""),
        },
        subject_kind="planning-item",
        subject_id=item_id,
    )
    if target != path:
        durability.commit_mutation(
            project_root,
            {target: item_store.render_item(fm, body)},
            [path],
            operation="planning.item.state",
            planning_event=event_intent,
        )
    else:
        durability.commit_mutation(
            project_root,
            {target: item_store.render_item(fm, body)},
            operation="planning.item.state",
            planning_event=event_intent,
        )

    # Clean up empty plan dirs in the source state (item was moved away)
    source_dir = item_store.state_dir(
        project_root,
        "completed" if canonical_state in item_store.active_states("item") else "pending",
    )
    item_store.cleanup_empty_plan_dirs(project_root, path.parent.name, [source_dir])

    result = {
        "ok": True,
        "id": item_id,
        "state": canonical_state,
        "path": str(target.relative_to(project_root)),
    }
    events.publish_planning_event_intent(project_root, event_intent)
    logger.info("plan item state changed", extra={"item_id": item_id, "state": canonical_state})
    return result


@item_store.serialize_planning_collection_item_write
def update_item(
    project_root: Path,
    item_id: str,
    updates: dict[str, Any],
    append: list[str] | None = None,
) -> dict[str, Any]:
    """Update frontmatter fields and/or body sections of a plan item.

    Frontmatter keys: id, order, plan, state, validate-first, priority,
    work (S/M/L), skill (1/2/3, optional — can be set later), created-by.

    Every other key is a body section. Configured sections are written under
    their canonical heading in the configured order; any other key becomes a
    custom section appended after them, created if it does not yet exist.
    Custom headings already in the file keep their original text.

    By default a key in `updates` replaces its section's entire content —
    this loses prior content if the caller doesn't fetch-then-concatenate
    first. Pass the key's name in `append` (e.g. append=["notes"]) to instead
    add the new value after the existing content (blank-line separated),
    which is almost always what repeated narrative sections like `notes`
    actually want. `append` has no effect on frontmatter fields (order,
    state, etc. are scalar, not narrative — replace is the only sensible
    semantic there) and is silently ignored for any key not also present in
    `updates`.

    `notes` defaults to append even when `append` is omitted (append=None),
    since accidentally replacing accumulated incident history is a real,
    previously-hit failure mode and narrative history should be hard to
    destroy by default. Pass `append=[]` explicitly (an empty list, not
    None) to opt out and force a full replace of `notes` too — e.g. when
    deliberately rewriting notes to fix corruption.
    """
    protected = {"id", "plan", "state", "created-at", "created_at"}
    protected.update({"review-of", "review_of"})
    forbidden = protected.intersection(updates)
    if forbidden:
        raise AudiaGenticError(
            code="VAL-PLN-029",
            kind="validation",
            message="protected fields cannot be written by item update",
            details={"operation": "plan_update_item", "field_count": len(forbidden)},
        )
    if append and not updates:
        raise AudiaGenticError(
            code="VAL-PLN-027",
            kind="validation",
            message="append was provided without update content",
            details={
                "append_entry_count": len(append),
                "expected": "updates={<section>: <text>}, append=[<section>]",
            },
        )
    if append and len(append) != len(set(append)):
        raise AudiaGenticError(
            code="VAL-PLN-031",
            kind="validation",
            message="append contains duplicate section names",
            details={"duplicate_count": len(append) - len(set(append))},
        )
    if not updates:
        raise AudiaGenticError(
            code="VAL-PLN-030",
            kind="validation",
            message="item update requires at least one field",
            details={"operation": "plan_update_item"},
        )
    # ``append`` is a mode selector, not the content to append.  Historically
    # an invocation such as ``updates={}, append=["some text"]`` was accepted
    # and written back unchanged, producing a misleading success response and
    # a ``Updated (no visible changes)`` log entry.  Reject that shape (and
    # unknown section names) at the boundary so callers cannot silently lose
    # an update through a malformed append request.
    if append:
        if not updates:
            raise AudiaGenticError(
                code="VAL-PLN-027",
                kind="validation",
                message="append was provided without update content",
                details={
                    "append_entry_count": len(append),
                    "expected": "updates={<section>: <text>}, append=[<section>]",
                },
            )
        unknown = sorted(set(append) - set(updates))
        if unknown:
            raise AudiaGenticError(
                code="VAL-PLN-028",
                kind="validation",
                message="append contains section names that are absent from updates",
                details={
                    "unknown_section_count": len(unknown),
                    "updated_section_count": len(updates),
                    "expected": "append entries must be keys in updates",
                },
            )

    path = item_store.require_item(project_root, item_id)
    fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_not_review(fm, item_id, "VAL-PLN-020")
    sections = item_store.parse_item_sections(body)
    custom_headings = item_store.parse_item_custom_headings(body)
    append_keys = set(append) if append is not None else {"notes"}

    # Snapshot old values before mutating — needed for change-log diffing.
    old_fm = dict(fm)
    old_sections = dict(sections)

    for key, value in updates.items():
        frontmatter_key = "created-by" if key in ("created_by", "creator_id") else key
        if frontmatter_key in item_store.FRONTMATTER_FIELDS:
            fm[frontmatter_key] = value
        else:
            # Any other key is a body section: one of the configured sections,
            # a custom section already in the file, or a new custom section
            # being created. Previously an unrecognised key fell off the end
            # of this chain and was discarded while the call still reported
            # success — writing it is what callers always meant.
            # Serialize non-string values (dicts, lists) into markdown.
            new_value = (
                value if isinstance(value, str) else item_store._serialize_section_value(value)
            )
            if key in append_keys:
                existing = old_sections.get(key, "").rstrip()
                sections[key] = f"{existing}\n\n{new_value}" if existing else new_value
            else:
                sections[key] = new_value

    # Determine which fields actually changed for the change log.
    changed_keys: list[str] = []
    for key, value in updates.items():
        frontmatter_key = "created-by" if key in ("created_by", "creator_id") else key
        if frontmatter_key in item_store.FRONTMATTER_FIELDS:
            old_value = old_fm.get(frontmatter_key)
            if old_value != value:
                changed_keys.append(f"{frontmatter_key}={value!r}")
        else:
            old_value = old_sections.get(key, "")
            if old_value != value:
                changed_keys.append(f"section:{key}")

    title = sections.pop("title", None)
    if title is None:
        title = parse_title(body) or item_id

    new_body = item_store.build_item_body(title, sections, custom_headings)
    if fm.get("state") == "completed":
        _require_completion_sections(item_store.parse_item_sections(new_body))

    # Append change log entry
    now = datetime.now(timezone.utc).isoformat()
    if changed_keys:
        change_desc = "Updated: " + ", ".join(changed_keys)
    else:
        change_desc = "Updated (no visible changes)"
    new_body = item_store.append_change_log(
        new_body,
        now,
        "updated-by",
        change_desc,
    )

    event_intent = events.build_planning_event(
        events.PLANNING_ITEM_UPDATED,
        {
            "ok": True,
            "id": item_id,
            "path": str(path.relative_to(project_root)),
            "item-id": item_id,
            "plan": path.parent.name,
            "updated_keys": list(updates.keys()),
            "created-by": fm.get("created-by", ""),
        },
        subject_kind="planning-item",
        subject_id=item_id,
    )
    durability.commit_mutation(
        project_root,
        {path: item_store.render_item(fm, new_body)},
        operation="planning.item.update",
        planning_event=event_intent,
    )

    result = {"ok": True, "id": item_id, "path": str(path.relative_to(project_root))}
    events.publish_planning_event_intent(project_root, event_intent)
    logger.info("plan item updated", extra={"item_id": item_id})
    return result


@item_store.serialize_planning_collection_item_write
def delete_item(project_root: Path, item_id: str) -> dict[str, Any]:
    """Permanently delete a plan item."""
    path = item_store.require_item(project_root, item_id)
    fm, _body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_not_review(fm, item_id, "VAL-PLN-021")
    linked_reviews = item_store.review_paths(project_root, item_id)
    if linked_reviews:
        raise AudiaGenticError(
            code="VAL-PLN-037",
            kind="validation",
            message="cannot delete plan item while reviews exist",
            details={"review_count": len(linked_reviews)},
        )
    slug = path.parent.name
    payload = {
        "id": item_id,
        "item-id": item_id,
        "plan": slug,
        "state": fm.get("state", "pending"),
        "created-by": fm.get("created-by", ""),
        "path": str(path.relative_to(project_root)),
    }
    event_intent = events.build_planning_event(
        events.PLANNING_ITEM_DELETED,
        payload,
        subject_kind="planning-item",
        subject_id=item_id,
    )
    durability.commit_mutation(
        project_root,
        {},
        [path],
        operation="planning.item.delete",
        planning_event=event_intent,
    )
    events.publish_planning_event_intent(project_root, event_intent)
    logger.info("plan item deleted", extra={"item_id": item_id})
    state_dirs = [
        planning_paths.plans_active_dir(project_root),
        planning_paths.plans_completed_dir(project_root),
    ]
    item_store.cleanup_empty_plan_dirs(project_root, slug, state_dirs)
    return {"ok": True, "id": item_id}
