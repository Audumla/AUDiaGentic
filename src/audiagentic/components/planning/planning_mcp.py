"""Planning MCP server — tools for managing plan items in docs/planning/."""

from __future__ import annotations

from typing import Any

from audiagentic.components.planning import planning_api
from audiagentic.components.planning.contracts import (
    ItemState,
    ItemStateFilter,
    Offset,
    PageLimit,
    PlanItemCreate,
    PlanItemUpdates,
    PlanReviewCreate,
    PlanReviewUpdates,
    ReviewState,
    ReviewStateFilter,
    ensure_model,
    model_mapping,
)
from audiagentic.foundation.mcp.component_server import (
    mcp_server,
    project_root_from_env,
    tool_boundary,
)

mcp = mcp_server(__name__)


def _repaired(*ids: str) -> tuple[Any, dict[str, list]]:
    """Return the project root after renumbering any duplicate IDs.

    A call that names a renumbered ID is refused: the caller may have meant
    either record and has to say which.
    """
    root = project_root_from_env()
    report = planning_api.repair_duplicate_ids(root)
    hit = [r for r in report["renamed"] if r["old_id"] in ids]
    if hit:
        from audiagentic.foundation.contracts.errors import AudiaGenticError

        raise AudiaGenticError(
            code="VAL-PLN-042",
            kind="validation",
            message="a duplicate ID was just renumbered; check which record you meant and retry: "
            + "; ".join(f"{r['old_id']} -> {r['new_id']} ({r['path']})" for r in hit),
            details={"renamed": hit},
        )
    return root, report


def _with_repairs(result: dict[str, Any], report: dict[str, list]) -> dict[str, Any]:
    extra = {}
    if report["renamed"]:
        extra["renumbered_ids"] = report["renamed"]
    if report["unresolved"]:
        extra["unresolved_duplicates"] = report["unresolved"]
    return {**result, **extra}


@mcp.tool()
@tool_boundary
def plan_create_item(item: PlanItemCreate) -> dict[str, Any]:
    """Create a plan item; custom sections are preserved."""
    return planning_api.create_item(_repaired()[0], model_mapping(ensure_model(item, PlanItemCreate)))


@mcp.tool()
@tool_boundary
def plan_list_groups(
    state: ItemStateFilter | None = None,
    plan: str | None = None,
    limit: PageLimit = 20,
    offset: Offset = 0,
) -> dict[str, Any]:
    """List plan groups with bounded pagination."""
    root, repairs = _repaired()
    skipped: list[dict[str, Any]] = []
    groups = planning_api.list_items_grouped(root, state, plan, skipped)
    page = groups[offset : offset + limit]
    return _with_repairs({
        **({"skipped_records": skipped} if skipped else {}),
        "groups": page,
        "total": len(groups),
        "returned": len(page),
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < len(groups),
    }, repairs)


@mcp.tool()
@tool_boundary
def plan_list_items(
    plan: str | None = None,
    id_prefix: str | None = None,
    state: ItemStateFilter | None = None,
    limit: PageLimit = 20,
    offset: Offset = 0,
) -> dict[str, Any]:
    """List filtered plan items; provide ``plan`` or ``id_prefix``."""
    from audiagentic.foundation.contracts.errors import AudiaGenticError

    if plan is None and id_prefix is None:
        raise AudiaGenticError(
            code="VAL-PLN-026",
            kind="validation",
            message=(
                "plan_list_items requires at least one of 'plan' or 'id_prefix'."
                " Use plan='code-cleanup' to filter by plan, or id_prefix='CC'"
                " to filter by ID prefix."
            ),
        )
    root, repairs = _repaired()
    return _with_repairs(
        planning_api.list_items_page(root, state, plan, id_prefix, limit, offset), repairs
    )


@mcp.tool()
@tool_boundary
def plan_get_item(item_id: str, include_history: bool = False) -> dict[str, Any]:
    """Read one plan item; omit change history unless explicitly requested."""
    return planning_api.get_item(_repaired(item_id)[0], item_id, include_history)


@mcp.tool()
@tool_boundary
def plan_set_state(item_id: str, new_state: ItemState) -> dict[str, Any]:
    """Transition a plan item to a validated lifecycle state."""
    return planning_api.set_state(_repaired(item_id)[0], item_id, new_state)


@mcp.tool()
@tool_boundary
def plan_update_item(
    item_id: str, updates: PlanItemUpdates, append: list[str] | None = None
) -> dict[str, Any]:
    """Update editable item fields; use ``append`` for additive sections."""
    return planning_api.update_item(
        _repaired(item_id)[0], item_id, model_mapping(ensure_model(updates, PlanItemUpdates)), append
    )


@mcp.tool()
@tool_boundary
def plan_delete_item(item_id: str) -> dict[str, Any]:
    """Delete one plan item."""
    return planning_api.delete_item(_repaired(item_id)[0], item_id)


@mcp.tool()
@tool_boundary
def plan_rekey_duplicate_active_item(
    plan: str, item_id: str, new_item_id: str
) -> dict[str, Any]:
    """Repair an active/terminal duplicate by rekeying only the active item.

    Requires both records in the same plan, a globally unused target ID and no
    linked reviews. The terminal record is never edited or deleted.
    """
    return planning_api.rekey_duplicate_active_item(
        project_root_from_env(), plan, item_id, new_item_id
    )


@mcp.tool()
@tool_boundary
def plan_move_item(item_id: str, to_plan: str) -> dict[str, Any]:
    """Move an item and its reviews to another plan, keeping every ID.

    Refuses when the target plan already holds the item or any of its reviews.
    """
    return planning_api.move_item(_repaired(item_id)[0], item_id, to_plan)


@mcp.tool()
@tool_boundary
def plan_repair_review_plans(plan: str | None = None, apply: bool = False) -> dict[str, Any]:
    """Re-label reviews whose ``plan`` disagrees with their plan folder.

    Reports what would change; pass ``apply=True`` to write it. Reviews whose ID
    or ``review-of`` does not match their path are listed, never changed.
    """
    return planning_api.repair_review_plans(project_root_from_env(), plan, apply)


@mcp.tool()
@tool_boundary
def plan_list_standards() -> list:
    """List configured planning standards."""
    return planning_api.list_standards(project_root_from_env())


# ---------------------------------------------------------------------------
# Review tools
# ---------------------------------------------------------------------------


@mcp.tool()
@tool_boundary
def plan_create_review(review: PlanReviewCreate) -> dict[str, Any]:
    """Create a review linked to an existing plan item."""
    return planning_api.create_review(
        _repaired()[0], model_mapping(ensure_model(review, PlanReviewCreate))
    )


@mcp.tool()
@tool_boundary
def plan_list_reviews(
    state: ReviewStateFilter | None = None,
    plan: str | None = None,
    review_of: str | None = None,
    id_prefix: str | None = None,
    limit: PageLimit = 50,
    offset: Offset = 0,
) -> dict[str, Any]:
    """List filtered reviews with bounded pagination."""
    root, repairs = _repaired()
    return _with_repairs(
        planning_api.list_reviews_page(root, state, plan, review_of, id_prefix, limit, offset),
        repairs,
    )


@mcp.tool()
@tool_boundary
def plan_get_review(review_id: str) -> dict[str, Any]:
    """Read one review."""
    return planning_api.get_review(_repaired(review_id)[0], review_id)


@mcp.tool()
@tool_boundary
def plan_set_review_state(review_id: str, new_state: ReviewState) -> dict[str, Any]:
    """Transition a review to a validated lifecycle state."""
    return planning_api.set_review_state(_repaired(review_id)[0], review_id, new_state)


@mcp.tool()
@tool_boundary
def plan_update_review(review_id: str, updates: PlanReviewUpdates) -> dict[str, Any]:
    """Update review content without changing identity or state."""
    return planning_api.update_review(
        _repaired(review_id)[0], review_id, model_mapping(ensure_model(updates, PlanReviewUpdates))
    )


@mcp.tool()
@tool_boundary
def plan_delete_review(review_id: str) -> dict[str, Any]:
    """Delete one review."""
    return planning_api.delete_review(_repaired(review_id)[0], review_id)


def main() -> None:
    from audiagentic.foundation.logging import bootstrap

    bootstrap("planning")
    mcp.run()


if __name__ == "__main__":
    main()
