"""Plan-level repairs that move or re-label records without changing their IDs.

``move_item`` merges plans: it moves one item, with its reviews, to another plan
and keeps every ID. ``repair_review_plans`` re-labels reviews whose ``plan``
front matter disagrees with the plan folder they sit in (the folder is the
truth, as it is for items), so listings stop skipping them.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from audiagentic.components.planning import (
    durability,
    events,
    item_store,
    planning_paths,
)
from audiagentic.components.planning.identity import (
    validate_item_id,
    validate_plan_slug,
    validate_review_id,
)
from audiagentic.foundation.contracts.errors import AudiaGenticError
from audiagentic.foundation.workflow.frontmatter import parse_frontmatter

_BATCH = 50


def _refuse(code: str, message: str, **details: Any) -> AudiaGenticError:
    return AudiaGenticError(code=code, kind="validation", message=message, details=details or None)


@item_store.serialize_planning_collection_write
def move_item(project_root: Path, item_id: str, to_plan: str) -> dict[str, Any]:
    """Move an item and its reviews to ``to_plan`` keeping every ID.

    Refuses when the item is missing, already in ``to_plan``, when the target plan
    already holds a record at any destination path, or when the same ID exists
    elsewhere. The whole move is one journaled transaction.
    """
    validate_item_id(item_id)
    validate_plan_slug(to_plan)
    source = item_store.find_item(project_root, item_id)
    if source is None:
        raise _refuse("VAL-PLN-010", f"item not found: {item_id!r}")
    fm, body = parse_frontmatter(source.read_text(encoding="utf-8"))
    item_store.validate_record_path(source, fm, "item")
    from_plan = fm["plan"]
    if from_plan == to_plan:
        raise _refuse("VAL-PLN-036", f"{item_id} is already in plan {to_plan!r}")

    # The target must hold nothing under this ID in either bucket.
    for directory in (planning_paths.plans_active_dir(project_root), planning_paths.plans_completed_dir(project_root)):
        clash = directory / to_plan / f"{item_id}.md"
        if clash.exists():
            raise _refuse(
                "VAL-PLN-005",
                f"plan {to_plan!r} already holds {item_id}",
                path=str(clash.relative_to(project_root)),
            )

    writes: dict[Path, str] = {}
    deletes: list[Path] = [source]
    new_fm = dict(fm)
    new_fm["plan"] = to_plan
    target = planning_paths.assert_contained(source.parent.parent, source.parent.parent / to_plan / f"{item_id}.md")

    moved_reviews: list[str] = []
    for review_path in item_store.review_paths(project_root, item_id):
        rfm, rbody = parse_frontmatter(review_path.read_text(encoding="utf-8"))
        item_store.validate_record_path(review_path, rfm, "review")
        review_id = validate_review_id(rfm["id"])
        review_bucket = review_path.parent.parent.parent.parent
        dest = review_bucket / to_plan / "reviews" / item_id / f"{review_id}.md"
        if dest.exists():
            raise _refuse(
                "VAL-PLN-005",
                f"plan {to_plan!r} already holds review {review_id} of {item_id}",
                path=str(dest.relative_to(project_root)),
            )
        nfm = dict(rfm)
        nfm["plan"] = to_plan
        writes[planning_paths.assert_contained(review_bucket, dest)] = item_store.render_item(nfm, rbody)
        deletes.append(review_path)
        moved_reviews.append(review_id)

    now = datetime.now(timezone.utc).isoformat()
    writes[target] = item_store.render_item(
        new_fm,
        item_store.append_change_log(body, now, "plan-move", f"Moved from plan {from_plan} to {to_plan}"),
    )
    event_intent = events.build_planning_event(
        events.PLANNING_ITEM_UPDATED,
        {
            "ok": True,
            "id": item_id,
            "item-id": item_id,
            "plan": to_plan,
            "old-plan": from_plan,
            "path": str(target.relative_to(project_root)),
            "old_path": str(source.relative_to(project_root)),
            "updated_keys": ["plan"],
            "created-by": fm.get("created-by", ""),
        },
        subject_kind="planning-item",
        subject_id=item_id,
    )
    durability.commit_mutation(
        project_root, writes, deletes, operation="planning.item.move", planning_event=event_intent
    )
    events.publish_planning_event_intent(project_root, event_intent)
    return {
        "ok": True,
        "id": item_id,
        "from_plan": from_plan,
        "plan": to_plan,
        "state": fm.get("state", "pending"),
        "path": str(target.relative_to(project_root)),
        "moved_reviews": moved_reviews,
    }


def _review_files(project_root: Path, plan: str | None) -> list[Path]:
    paths: list[Path] = []
    for directory in (
        planning_paths.plans_active_dir(project_root),
        planning_paths.plans_completed_dir(project_root),
    ):
        if directory.exists():
            pattern = f"{plan}/reviews/*/*.md" if plan else "*/reviews/*/*.md"
            paths.extend(planning_paths.assert_contained(directory, p) for p in sorted(directory.glob(pattern)))
    return paths


@item_store.serialize_planning_collection_write
def repair_review_plans(
    project_root: Path, plan: str | None = None, apply: bool = False
) -> dict[str, Any]:
    """Set a review's ``plan`` to the plan folder it sits in when they disagree.

    Only reviews whose ID matches their file name and whose ``review-of`` matches
    their parent folder are touched; anything else is reported as ``unrepairable``
    with its path. ``apply=False`` (default) only reports what would change.
    """
    if plan is not None:
        validate_plan_slug(plan)
    fixes: list[dict[str, Any]] = []
    unrepairable: list[dict[str, Any]] = []
    pending: dict[Path, str] = {}
    for path in _review_files(project_root, plan):
        text = path.read_text(encoding="utf-8")
        fm, body = parse_frontmatter(text)
        if not fm:
            continue
        folder_plan = path.parent.parent.parent.name
        declared = fm.get("plan")
        if declared == folder_plan:
            continue
        rel = str(path.relative_to(project_root))
        if fm.get("id") != path.stem or fm.get("review-of") != path.parent.name:
            unrepairable.append({"path": rel, "reason": "review id or review-of does not match its path"})
            continue
        nfm = dict(fm)
        nfm["plan"] = folder_plan
        try:
            item_store.validate_record_path(path, nfm, "review")
        except AudiaGenticError as exc:
            unrepairable.append({"path": rel, "reason": f"still invalid after re-labelling: {exc.message}"})
            continue
        fixes.append({"path": rel, "id": fm["id"], "from_plan": declared, "to_plan": folder_plan})
        pending[path] = item_store.render_item(nfm, body)
    if apply:
        items = list(pending.items())
        for start in range(0, len(items), _BATCH):
            durability.commit_mutation(
                project_root, dict(items[start : start + _BATCH]), (), operation="planning.review.repair_plan"
            )
    return {
        "applied": bool(apply),
        "repaired" if apply else "would_repair": len(fixes),
        "records": fixes,
        "unrepairable": unrepairable,
    }
