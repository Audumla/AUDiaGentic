"""Review CRUD and state transitions.

Reviews are items stored under the active/completed plan trees at:
  <state>/<plan>/reviews/<parent-id>/RV01.md
A review must target an active item; completed items cannot receive or reopen
active reviews. Create_review stores new reviews in active/ until closure.
Reviews use the same structure as regular items but with review-of frontmatter
and their own workflow (created → considered → closed), defined in workflows.yaml.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from audiagentic.components.planning import (
    durability,
    events,
    integrity,
    item_store,
    planning_paths,
)
from audiagentic.components.planning.identity import (
    validate_item_id,
    validate_plan_slug,
    validate_review_id,
)
from audiagentic.foundation.contracts.errors import AudiaGenticError
from audiagentic.foundation.workflow.frontmatter import (
    build_sectioned_body,
    parse_custom_headings,
    parse_frontmatter,
    parse_title,
)

logger = logging.getLogger(__name__)


def _validate_review_path_metadata(path: Path, fm: dict[str, Any]) -> None:
    """Reject a review whose frontmatter disagrees with its canonical path."""
    item_store.validate_record_path(path, fm, "review")


def _parse_review_sections(body: str) -> dict[str, str]:
    """Extract review sections (notes/findings/conclusion), last occurrence wins."""
    sections: dict[str, str] = {}
    for key, heading in item_store.REVIEW_SECTIONS.items():
        matches = list(
            re.finditer(rf"^## {heading}\n\n(.*?)(?=^## |\Z)", body, re.MULTILINE | re.DOTALL)
        )
        if matches:
            sections[key] = matches[-1].group(1).strip()
    return sections


@item_store.serialize_review_create
def create_review(project_root: Path, review: dict[str, Any]) -> dict[str, Any]:
    """Create a new review linked to a plan item.

    Required: review-of (parent item ID), title.
    Optional: notes, findings, conclusion, reviewed-by/reviewed_by/reviewer_id.
    The parent item must be active; completed items cannot receive active
    reviews.
    ID is auto-generated (e.g. RV01).
    Returns {id, title, review-of, plan, path}
    """
    review_id = review.get("id")
    parent_id = review.get("review-of") or review.get("review_of")
    title = review.get("title")

    if not parent_id:
        raise AudiaGenticError(
            code="VAL-PLN-008",
            kind="validation",
            message="review 'review-of' (or 'review_of') is required",
        )
    validate_item_id(parent_id)
    if not title:
        raise AudiaGenticError(
            code="VAL-PLN-009", kind="validation", message="review 'title' is required"
        )
    if review_id is not None:
        validate_review_id(review_id)

    # Verify parent item exists
    parent_path = item_store.find_item(project_root, parent_id)
    if parent_path is None:
        raise AudiaGenticError(
            code="VAL-PLN-010",
            kind="validation",
            message=f"parent item not found: {parent_id!r}",
        )

    slug = parent_path.parent.name
    parent_fm, _ = parse_frontmatter(parent_path.read_text(encoding="utf-8"))
    if parent_fm.get("plan") != slug:
        raise AudiaGenticError(
            code="VAL-PLN-035",
            kind="validation",
            message="parent item metadata does not match its canonical path",
        )
    if parent_fm.get("state") in item_store.terminal_states("item"):
        raise AudiaGenticError(
            code="VAL-PLN-041",
            kind="validation",
            message="completed items cannot receive active reviews",
            details={"parent_id": parent_id, "parent_state": parent_fm.get("state")},
        )

    if not review_id:
        review_id = item_store.next_review_id(project_root, slug, parent_path.stem)

    if item_store.find_item(project_root, review_id) is not None:
        raise AudiaGenticError(
            code="VAL-PLN-011",
            kind="validation",
            message=f"review already exists: {review_id!r}",
        )

    # Build frontmatter — reviews use review-of instead of plan prefix
    fm: dict[str, Any] = {
        "id": review_id,
        "review-of": parent_path.stem,
        "plan": parent_fm.get("plan", slug),
        "state": item_store.initial_state("review"),
        "reviewed-by": review.get("reviewed-by")
        or review.get("reviewed_by")
        or review.get("reviewer_id")
        or "",
        "reviewed-at": review.get("reviewed-at", ""),
    }
    raw_sections = {k: review.get(k, "") for k in item_store.REVIEW_SECTIONS}
    consumed = {
        "id", "review-of", "review_of", "title", "reviewed-by", "reviewed_by",
        "reviewer_id", "reviewed-at", *item_store.REVIEW_SECTIONS,
    }
    for key, value in review.items():
        if key not in consumed:
            raw_sections[key] = value
    # Serialize non-string values (dicts, lists) into markdown.
    sections = {k: item_store._serialize_section_value(v) for k, v in raw_sections.items()}
    body = build_sectioned_body(title, sections, item_store.REVIEW_SECTIONS)

    target = (
        planning_paths.plans_active_dir(project_root)
        / slug
        / "reviews"
        / parent_path.stem
        / f"{review_id}.md"
    )
    target = planning_paths.assert_contained(planning_paths.plans_active_dir(project_root), target)
    parent_body = item_store.parse_frontmatter(parent_path.read_text(encoding="utf-8"))[1]
    parent_body, _linked = item_store.append_review_link(parent_body, review_id)
    parent_rendered = item_store.render_item(parent_fm, parent_body)

    payload = {
        "id": review_id,
        "review-id": review_id,
        "title": title,
        "review-of": parent_id,
        "plan": slug,
        "state": fm["state"],
        "reviewed-by": fm.get("reviewed-by", ""),
        "path": str(target.relative_to(project_root)),
    }
    event_intent = events.build_planning_event(
        events.PLANNING_REVIEW_CREATED,
        payload,
        subject_kind="planning-review",
        subject_id=review_id,
    )
    durability.commit_mutation(
        project_root,
        {
            target: item_store.render_item(fm, body),
            parent_path: parent_rendered,
        },
        operation="planning.review.create",
        planning_event=event_intent,
    )
    events.publish_planning_event_intent(project_root, event_intent)
    logger.info(
        "review created", extra={"review_id": review_id, "review_of": parent_id, "plan": slug}
    )
    return {key: payload[key] for key in ("id", "title", "review-of", "plan", "path")}


def list_reviews(
    project_root: Path,
    state: str | None = None,
    plan: str | None = None,
    review_of: str | None = None,
    id_prefix: str | None = None,
    skipped: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """List reviews, optionally filtered by state, plan, parent item, or ID prefix.

    ``skipped``: when a list is given, a review whose metadata does not match its
    canonical path is added to it (path, reason, repair hint) and the listing carries
    on; without it the first such review raises.

    state: 'created'/'considered'/'open' → active; 'closed' → completed; None → all.
    plan: exact directory name like 'code-cleanup' (omit for all plans).
    review_of: parent item ID to filter by (omit for all).
    id_prefix: case-insensitive review-ID prefix (e.g. 'RV').
    """
    durability.reconcile_pending_mutations(project_root)
    valid_filters = {"open", "all", "created", "considered", "closed"}
    if state is not None and state not in valid_filters:
        raise AudiaGenticError(
            code="VAL-PLN-006", kind="validation", message="invalid review state filter"
        )
    if state in ("created", "considered", "open"):
        search_dirs = [planning_paths.plans_active_dir(project_root)]
    elif state == "closed":
        search_dirs = [planning_paths.plans_completed_dir(project_root)]
    else:
        search_dirs = [
            planning_paths.plans_active_dir(project_root),
            planning_paths.plans_completed_dir(project_root),
        ]

    slug = plan if plan else None
    if slug is not None:
        validate_plan_slug(slug)
    if review_of is not None:
        validate_item_id(review_of)
    prefix = id_prefix.upper() if id_prefix else None
    results: list[dict[str, Any]] = []

    for search_dir in search_dirs:
        if not search_dir.exists():
            continue
        for path in sorted(search_dir.glob("*/reviews/*/*.md")):
            # Reviews live under <plan>/reviews/<parent-id>/
            parts = path.relative_to(search_dir).parts
            if len(parts) != 4 or parts[1] != "reviews":
                continue
            if slug and parts[0] != slug:
                continue
            if review_of and parts[2] != review_of:
                continue
            planning_paths.assert_contained(search_dir, path)
            fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
            if not fm:
                continue
            review_id = fm.get("id", path.stem)
            try:
                item_store.validate_record_path(path, fm, "review")
                _validate_review_path_metadata(path, fm)
            except AudiaGenticError as exc:
                if skipped is None:
                    raise
                skipped.append(item_store.skipped_record(project_root, path, exc))
                continue
            persisted_state = fm.get("state", "created")
            if state not in (None, "all", "open") and persisted_state != state:
                continue
            if state == "open" and persisted_state not in {"created", "considered"}:
                continue
            if prefix and not str(review_id).upper().startswith(prefix):
                continue
            results.append(
                {
                    "id": review_id,
                    "review-of": fm.get("review-of", ""),
                    "plan": fm.get("plan", ""),
                    "state": persisted_state,
                    "reviewed-by": fm.get("reviewed-by", ""),
                    "reviewed-at": fm.get("reviewed-at", ""),
                    "title": parse_title(body) or "",
                    "path": str(path.relative_to(project_root)),
                }
            )

    return results


def list_reviews_page(
    project_root: Path,
    state: str | None = None,
    plan: str | None = None,
    review_of: str | None = None,
    id_prefix: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Paginated, bounded review listing - the shape the plan_list_reviews MCP tool returns.

    Mirrors list_items_page: state defaults to 'open' (created/considered,
    i.e. not yet closed) rather than everything, and results are capped by
    limit/offset with a total count.

    When ``id_prefix`` is provided and no reviews match within the current
    state filter, a secondary search across all states is performed. If
    matching reviews exist outside the requested state bucket, they are
    returned as ``overflow_items`` with an explanatory note so callers know
    the review exists but is in a different state (e.g., closed instead of open).
    """
    if not 1 <= limit <= 100:
        raise AudiaGenticError(
            code="VAL-PLN-006", kind="validation", message="review list limit must be between 1 and 100"
        )
    if offset < 0:
        raise AudiaGenticError(
            code="VAL-PLN-006", kind="validation", message="review list offset must be non-negative"
        )
    effective_state = state if state is not None else "open"
    query_state = None if effective_state == "all" else effective_state
    skipped: list[dict[str, Any]] = []
    reviews = list_reviews(project_root, query_state, plan, review_of, id_prefix, skipped)
    total = len(reviews)
    page = reviews[offset : offset + limit] if limit else reviews[offset:]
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

    # If id_prefix was provided and no reviews matched, check if matching
    # reviews exist in other state buckets so callers aren't left thinking
    # the review doesn't exist at all.
    if id_prefix and not reviews:
        overflow = list_reviews(project_root, None, plan, review_of, id_prefix, [])
        if overflow:
            result["overflow_items"] = overflow
            states = {it["state"] for it in overflow}
            state_label = "/".join(sorted(states))
            result["note"] = (
                f"No reviews match the current filter (state={effective_state}), "
                f"but {len(overflow)} review(s) with prefix '{id_prefix.upper()}' "
                f"exist in state(s): {state_label}. Use state='all' to include them."
            )

    return result


def get_review(project_root: Path, review_id: str) -> dict[str, Any]:
    """Read a review by ID, returning frontmatter + parsed body sections."""
    durability.reconcile_pending_mutations(project_root)
    path = item_store.require_item(project_root, review_id)
    fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_review(fm, review_id, "VAL-PLN-022")
    integrity.require_canonical_review_context(project_root, review_id)
    _validate_review_path_metadata(path, fm)
    sections = item_store.parse_item_sections(body)
    sections.update(_parse_review_sections(body))
    title = parse_title(body)
    return {
        **fm,
        **sections,
        "title": fm.get("title", title if title else review_id),
        "path": str(path.relative_to(project_root)),
    }


@item_store.serialize_planning_collection_item_write
def set_review_state(project_root: Path, review_id: str, new_state: str) -> dict[str, Any]:
    """Transition a review to a new state.

    'closed' moves the review to completed/.
    'created'/'considered' keep it in active/.
    Returns {id, state, path}
    """
    path = item_store.require_item(project_root, review_id)
    fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_review(fm, review_id, "VAL-PLN-013")
    context = integrity.require_canonical_review_context(project_root, review_id)
    _validate_review_path_metadata(path, fm)
    old_state = fm.get("state", "created")
    item_store.check_transition("review", old_state, new_state)
    if (
        new_state in item_store.active_states("review")
        and context.parent.get("state") in item_store.terminal_states("item")
    ):
        raise AudiaGenticError(
            code="VAL-PLN-041",
            kind="validation",
            message="completed items cannot have active reviews",
            details={"parent_id": context.parent.get("id"), "parent_state": context.parent.get("state")},
        )

    slug = path.parent.parent.parent.name
    parent_id = path.parent.name
    source_state_dir = path.parent.parent.parent.parent

    target_dir = item_store.state_dir(project_root, new_state, kind="review")
    fm["state"] = new_state
    target = target_dir / slug / "reviews" / parent_id / path.name
    result = {"id": review_id, "state": new_state, "path": str(target.relative_to(project_root))}
    event_intent = events.build_planning_event(
        events.PLANNING_REVIEW_STATE_CHANGED,
        {
            **result,
            "review-id": review_id,
            "review-of": parent_id,
            "plan": slug,
            "old_state": old_state,
            "new_state": new_state,
            "reviewed-by": fm.get("reviewed-by", ""),
        },
        subject_kind="planning-review",
        subject_id=review_id,
    )
    if target != path:
        durability.commit_mutation(
            project_root,
            {target: item_store.render_item(fm, body)},
            [path],
            operation="planning.review.state",
            planning_event=event_intent,
        )
    else:
        durability.commit_mutation(
            project_root,
            {target: item_store.render_item(fm, body)},
            operation="planning.review.state",
            planning_event=event_intent,
        )

    item_store.cleanup_empty_plan_dirs(project_root, slug, [source_state_dir])

    events.publish_planning_event_intent(project_root, event_intent)
    logger.info("review state changed", extra={"review_id": review_id, "state": new_state})
    return result


@item_store.serialize_planning_collection_item_write
def update_review(project_root: Path, review_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    """Update frontmatter fields and/or body sections of a review.

    Frontmatter keys: reviewed-by, reviewed-at.

    Every other key is a body section: notes/findings/conclusion are written
    under their canonical headings, and any other key becomes a custom section
    appended after them. Custom sections already in the file are preserved
    with their original heading text.
    Returns {id, path}
    """
    protected = {"id", "plan", "state", "review-of", "review_of", "created-at", "created_at"}
    forbidden = protected.intersection(updates)
    if forbidden:
        raise AudiaGenticError(
            code="VAL-PLN-029",
            kind="validation",
            message="protected fields cannot be written by review update",
            details={"operation": "plan_update_review", "field_count": len(forbidden)},
        )
    if not updates:
        raise AudiaGenticError(
            code="VAL-PLN-030",
            kind="validation",
            message="review update requires at least one field",
            details={"operation": "plan_update_review"},
        )
    path = item_store.require_item(project_root, review_id)
    fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_review(fm, review_id, "VAL-PLN-023")
    integrity.require_canonical_review_context(project_root, review_id)
    _validate_review_path_metadata(path, fm)
    title = parse_title(body) or review_id

    # Start from every heading in the file, so custom sections survive the
    # write; then overlay the known sections, whose parser deliberately keeps
    # the *last* occurrence when a heading is duplicated.
    sections = item_store.parse_item_sections(body)
    sections.pop("title", None)
    sections.update(_parse_review_sections(body))
    custom_headings = parse_custom_headings(body, item_store.REVIEW_SECTIONS)

    for key, value in updates.items():
        frontmatter_key = "reviewed-by" if key in ("reviewed_by", "reviewer_id") else key
        if frontmatter_key in (
            "reviewed-by",
            "reviewed-at",
            "review-of",
            "review_of",
            "id",
            "plan",
            "state",
        ):
            fm[frontmatter_key] = value
        elif key != "title":
            # Any non-frontmatter key is a body section — known, custom, or
            # newly created. An unrecognised key used to be discarded while
            # the call still reported success.
            # Serialize non-string values (dicts, lists) into markdown.
            sections[key] = (
                value if isinstance(value, str) else item_store._serialize_section_value(value)
            )

    if "title" in updates:
        title = updates["title"]

    new_body = build_sectioned_body(title, sections, item_store.REVIEW_SECTIONS, custom_headings)
    result = {"id": review_id, "path": str(path.relative_to(project_root))}
    event_intent = events.build_planning_event(
        events.PLANNING_REVIEW_UPDATED,
        {
            **result,
            "review-id": review_id,
            "review-of": fm.get("review-of", ""),
            "plan": fm.get("plan", ""),
            "updated_keys": list(updates.keys()),
            "reviewed-by": fm.get("reviewed-by", ""),
        },
        subject_kind="planning-review",
        subject_id=review_id,
    )
    durability.commit_mutation(
        project_root,
        {path: item_store.render_item(fm, new_body)},
        operation="planning.review.update",
        planning_event=event_intent,
    )

    events.publish_planning_event_intent(project_root, event_intent)
    logger.info("review updated", extra={"review_id": review_id})
    return result


@item_store.serialize_planning_collection_item_write
def delete_review(project_root: Path, review_id: str) -> dict[str, Any]:
    """Permanently delete a review."""
    path = item_store.require_item(project_root, review_id)
    fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    item_store.ensure_review(fm, review_id, "VAL-PLN-024")
    context = integrity.require_canonical_review_context(project_root, review_id)
    _validate_review_path_metadata(path, fm)
    slug = path.parent.parent.parent.name
    source_state_dir = path.parent.parent.parent.parent
    payload = {
        "id": review_id,
        "review-id": review_id,
        "review-of": fm.get("review-of", ""),
        "plan": slug,
        "state": fm.get("state", "created"),
        "reviewed-by": fm.get("reviewed-by", ""),
        "path": str(path.relative_to(project_root)),
    }
    parent_body = context.parent.get("_body", "")
    parent_body, _removed = item_store.remove_review_link(parent_body, review_id)
    parent_fm = {key: value for key, value in context.parent.items() if key != "_body"}
    parent_rendered = item_store.render_item(parent_fm, parent_body)
    event_intent = events.build_planning_event(
        events.PLANNING_REVIEW_DELETED,
        payload,
        subject_kind="planning-review",
        subject_id=review_id,
    )
    durability.commit_mutation(
        project_root,
        {context.parent_path: parent_rendered},
        [path],
        operation="planning.review.delete",
        planning_event=event_intent,
    )
    events.publish_planning_event_intent(project_root, event_intent)
    logger.info("review deleted", extra={"review_id": review_id})
    item_store.cleanup_empty_plan_dirs(project_root, slug, [source_state_dir])
    return {"id": review_id}
