"""Repair duplicate IDs, which appear when branches allocate the same number.

IDs are allocated from what one worktree can see, so two agents working apart can
both create ``RV50`` (under different parents) or ``AA07`` (in different plans).
After a merge the ID is ambiguous. ``repair_duplicate_ids`` keeps one record and
renumbers the others. The choice depends only on the records' content and paths,
so two agents repairing the same merge get the same result.

Kept: a completed/closed record before an active one, then the earliest
timestamp, then the first path. Two items with one ID inside a single plan are
reported, not changed: their reviews cannot be told apart.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from audiagentic.components.planning import durability, item_store, planning_paths
from audiagentic.foundation.contracts.errors import AudiaGenticError
from audiagentic.foundation.workflow.frontmatter import parse_frontmatter

_ITEM_ID = re.compile(r"^([A-Z]+)([0-9]+)$")
_REVIEW_ID = re.compile(r"^RV([0-9]+)$")


def _buckets(project_root: Path) -> list[Path]:
    return [
        directory
        for directory in (
            planning_paths.plans_completed_dir(project_root),
            planning_paths.plans_active_dir(project_root),
        )
        if directory.exists()
    ]


def _files(project_root: Path, pattern: str, id_re: re.Pattern[str]) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    for directory in _buckets(project_root):
        for path in sorted(directory.glob(pattern)):
            if id_re.match(path.stem):
                found.setdefault(path.stem, []).append(path)
    return found


def _duplicates(project_root: Path) -> tuple[dict[str, list[Path]], dict[str, list[Path]]]:
    items = _files(project_root, "*/*.md", _ITEM_ID)
    reviews = _files(project_root, "*/reviews/*/*.md", _REVIEW_ID)
    return (
        {key: value for key, value in items.items() if len(value) > 1},
        {key: value for key, value in reviews.items() if len(value) > 1},
    )


def _records(paths: list[Path], kind: str, project_root: Path) -> list[tuple[Path, dict[str, Any], str]]:
    """The valid records among ``paths``, the one to keep first."""
    completed = planning_paths.plans_completed_dir(project_root).resolve(strict=False)
    valid = []
    for path in paths:
        try:
            planning_paths.assert_contained(planning_paths.plans_root(project_root), path)
            fm, body = parse_frontmatter(path.read_text(encoding="utf-8"))
            if kind == "review" and fm:
                # A review under a mislabelled plan slug still holds its ID: read it
                # with the folder's slug, which a renumbered copy is then written with.
                fm = {**fm, "plan": path.parents[2].name}
            item_store.validate_record_path(path, fm, kind)
        except (AudiaGenticError, ValueError):
            continue
        valid.append((path, fm, body))

    def rank(record: tuple[Path, dict[str, Any], str]) -> tuple[int, str, str]:
        path, fm, _ = record
        stamp = str(fm.get("created-at") or fm.get("reviewed-at") or "9999")
        return (0 if completed in path.parents else 1, stamp, path.as_posix())

    return sorted(valid, key=rank)


def _note(body: str, old: str, new: str) -> str:
    return item_store.append_change_log(
        body,
        datetime.now(timezone.utc).isoformat(),
        "identity-repair",
        f"Renumbered {old} to {new}: {old} was also in use by another record",
    )


def _repair_items(project_root: Path, duplicates: dict[str, list[Path]], report: dict[str, list]) -> None:
    taken = set(_files(project_root, "*/*.md", _ITEM_ID))
    for item_id in sorted(duplicates):
        records = _records(duplicates[item_id], "item", project_root)
        if len(records) < 2:
            continue
        if len({fm["plan"] for _, fm, _ in records}) != len(records):
            report["unresolved"].append(
                {
                    "id": item_id,
                    "paths": [str(p.relative_to(project_root.resolve())) for p, _, _ in records],
                    "reason": "two copies in one plan; use plan_rekey_duplicate_active_item",
                }
            )
            continue
        prefix, digits = _ITEM_ID.match(item_id).groups()
        for path, fm, body in records[1:]:
            number = 1 + max(
                int(m.group(2)) for m in map(_ITEM_ID.match, taken) if m and m.group(1) == prefix
            )
            new_id = f"{prefix}{number:0{len(digits)}d}"
            taken.add(new_id)
            plan = fm["plan"]
            target = path.with_name(f"{new_id}.md")
            writes = {target: item_store.render_item({**fm, "id": new_id}, _note(body, item_id, new_id))}
            deletes = [path]
            for bucket in _buckets(project_root):
                for review in sorted(bucket.glob(f"{plan}/reviews/{item_id}/*.md")):
                    rfm, rbody = parse_frontmatter(review.read_text(encoding="utf-8"))
                    if not rfm:
                        continue
                    dest = review.parent.parent / new_id / review.name
                    writes[dest] = item_store.render_item({**rfm, "review-of": new_id}, rbody)
                    deletes.append(review)
            durability.commit_mutation(
                project_root, writes, deletes, operation="planning.item.repair_duplicate_id"
            )
            report["renamed"].append(
                {"old_id": item_id, "new_id": new_id, "path": str(target.relative_to(project_root.resolve()))}
            )


def _repair_reviews(project_root: Path, duplicates: dict[str, list[Path]], report: dict[str, list]) -> None:
    numbers = [int(_REVIEW_ID.match(k).group(1)) for k in _files(project_root, "*/reviews/*/*.md", _REVIEW_ID)]
    highest = max(numbers, default=0)
    for review_id in sorted(duplicates, key=lambda value: int(value[2:])):
        records = _records(duplicates[review_id], "review", project_root)
        if len(records) < 2:
            continue
        kept = (records[0][1]["plan"], records[0][1]["review-of"])
        for path, fm, body in records[1:]:
            highest += 1
            new_id = f"RV{highest:02d}"
            target = path.with_name(f"{new_id}.md")
            writes = {target: item_store.render_item({**fm, "id": new_id}, _note(body, review_id, new_id))}
            for bucket in _buckets(project_root):
                parent = bucket / fm["plan"] / f"{fm['review-of']}.md"
                if not parent.is_file():
                    continue
                pfm, pbody = parse_frontmatter(parent.read_text(encoding="utf-8"))
                if (fm["plan"], fm["review-of"]) == kept:
                    pbody, _ = item_store.append_review_link(pbody, new_id)
                else:
                    pbody, replaced = re.subn(
                        rf"(?m)^(\s*[-+*]\s+){review_id}(\s*)$", rf"\g<1>{new_id}\g<2>", pbody
                    )
                    if not replaced:
                        pbody, _ = item_store.append_review_link(pbody, new_id)
                writes[parent] = item_store.render_item(pfm, pbody)
            durability.commit_mutation(
                project_root, writes, [path], operation="planning.review.repair_duplicate_id"
            )
            report["renamed"].append(
                {"old_id": review_id, "new_id": new_id, "path": str(target.relative_to(project_root.resolve()))}
            )


@item_store.serialize_planning_collection_write
def _repair_locked(project_root: Path) -> dict[str, list]:
    report: dict[str, list] = {"renamed": [], "unresolved": []}
    items, _ = _duplicates(project_root)
    _repair_items(project_root, items, report)
    _, reviews = _duplicates(project_root)
    _repair_reviews(project_root, reviews, report)
    return report


def repair_duplicate_ids(project_root: Path) -> dict[str, list]:
    """Renumber duplicate IDs; cheap and lock-free when there are none."""
    project_root = Path(project_root).resolve()
    if not project_root.is_dir():
        return {"renamed": [], "unresolved": []}
    items, reviews = _duplicates(project_root)
    if not items and not reviews:
        return {"renamed": [], "unresolved": []}
    return _repair_locked(project_root)
