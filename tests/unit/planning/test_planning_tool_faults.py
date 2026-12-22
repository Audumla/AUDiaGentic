"""deferred over MCP, skip-and-report listings, review plan repair, and item move."""

from __future__ import annotations

import typing
from pathlib import Path

import pytest

from audiagentic.components.planning import contracts, planning_api, planning_mcp
from audiagentic.foundation.contracts.errors import AudiaGenticError


def _item(root: Path, item_id: str, plan: str, **extra) -> dict:
    return planning_api.create_item(root, {"id": item_id, "plan": plan, "title": f"t {item_id}", **extra})


def _review(root: Path, item_id: str) -> str:
    return planning_api.create_review(
        root, {"review-of": item_id, "reviewed-by": "tester", "title": "r"}
    )["id"]


def test_deferred_in_contract_and_usable(tmp_path: Path):
    assert "deferred" in typing.get_args(contracts.ItemState)
    assert "deferred" in typing.get_args(contracts.ItemStateFilter)
    _item(tmp_path, "AA01", "alpha")
    planning_api.set_state(tmp_path, "AA01", "deferred")
    page = planning_api.list_items_page(tmp_path, "deferred", "alpha")
    assert [i["id"] for i in page["items"]] == ["AA01"]


def test_non_record_note_is_skipped_and_reported(tmp_path: Path):
    _item(tmp_path, "AA01", "alpha")
    note = tmp_path / "docs/planning/active/alpha/GENERIC-CONFIG-AUDIT.md"
    note.write_text("---\ntitle: audit note\n---\n\n# notes\n", encoding="utf-8")
    with pytest.raises(AudiaGenticError, match="VAL-PLN-035"):
        planning_api.list_items(tmp_path, "all", "alpha")
    skipped: list = []
    groups = planning_api.list_items_grouped(tmp_path, "all", None, skipped)
    assert [g["plan"] for g in groups] == ["alpha"] and groups[0]["item_count"] == 1
    assert [s["path"] for s in skipped] == ["docs/planning/active/alpha/GENERIC-CONFIG-AUDIT.md"]
    assert skipped[0]["code"] == "VAL-PLN-035"
    page = planning_api.list_items_page(tmp_path, "all", "alpha")
    assert page["total"] == 1 and len(page["skipped_records"]) == 1


def _mislabel(root: Path, review_id: str, item_id: str, plan: str, wrong: str) -> Path:
    path = next((root / "docs/planning").rglob(f"{review_id}.md"))
    path.write_text(path.read_text(encoding="utf-8").replace(f"plan: {plan}", f"plan: {wrong}"), encoding="utf-8")
    return path


def test_review_plan_mismatch_named_reported_and_repaired(tmp_path: Path):
    _item(tmp_path, "AA01", "build-alpha")
    rid = _review(tmp_path, "AA01")
    path = _mislabel(tmp_path, rid, "AA01", "build-alpha", "alpha")
    with pytest.raises(AudiaGenticError) as exc:
        planning_api.list_reviews(tmp_path, "all")
    assert exc.value.code == "VAL-PLN-040"
    assert str(path.name) in exc.value.message and "build-alpha" in exc.value.message
    page = planning_api.list_reviews_page(tmp_path, "all")
    assert page["total"] == 0
    assert page["skipped_records"][0]["path"].endswith(f"{rid}.md")
    assert page["skipped_records"][0]["repair"]["tool"] == "plan_repair_review_plans"

    dry = planning_api.repair_review_plans(tmp_path)
    assert dry["applied"] is False and dry["would_repair"] == 1
    assert "plan: alpha" in path.read_text(encoding="utf-8")
    done = planning_api.repair_review_plans(tmp_path, apply=True)
    assert done["repaired"] == 1 and not done["unrepairable"]
    assert planning_api.list_reviews_page(tmp_path, "all")["total"] == 1
    assert planning_api.repair_review_plans(tmp_path, apply=True)["repaired"] == 0


def test_move_item_with_reviews_keeps_ids(tmp_path: Path):
    _item(tmp_path, "AA01", "alpha")
    _item(tmp_path, "BB01", "beta")
    rid = _review(tmp_path, "AA01")
    result = planning_api.move_item(tmp_path, "AA01", "beta")
    assert result["moved_reviews"] == [rid] and result["plan"] == "beta"
    assert planning_api.get_item(tmp_path, "AA01")["plan"] == "beta"
    assert not (tmp_path / "docs/planning/active/alpha/AA01.md").exists()
    reviews = planning_api.list_reviews(tmp_path, "all", "beta", "AA01")
    assert [r["id"] for r in reviews] == [rid]
    assert planning_api.list_reviews(tmp_path, "all", "alpha") == []


def test_move_item_refuses_collisions_and_same_plan(tmp_path: Path):
    _item(tmp_path, "AA01", "alpha")
    with pytest.raises(AudiaGenticError, match="VAL-PLN-036"):
        planning_api.move_item(tmp_path, "AA01", "alpha")
    with pytest.raises(AudiaGenticError, match="VAL-PLN-010"):
        planning_api.move_item(tmp_path, "ZZ99", "alpha")
    _item(tmp_path, "BB01", "beta")
    clash = tmp_path / "docs/planning/active/beta/AA01.md"
    clash.write_text("a plain note that happens to use the name\n", encoding="utf-8")
    before = (tmp_path / "docs/planning/active/alpha/AA01.md").read_bytes()
    with pytest.raises(AudiaGenticError, match="VAL-PLN-005"):
        planning_api.move_item(tmp_path, "AA01", "beta")
    assert (tmp_path / "docs/planning/active/alpha/AA01.md").read_bytes() == before


def _copy_review_under(root: Path, review_id: str, item_id: str, other: str) -> Path:
    """Write a second review with the same ID under another item, as a merge would."""
    source = next((root / "docs/planning").rglob(f"{review_id}.md"))
    plan = planning_api.get_item(root, other)["plan"]
    target = root / "docs/planning/active" / plan / "reviews" / other / f"{review_id}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    text = source.read_text(encoding="utf-8").replace(f"review-of: {item_id}", f"review-of: {other}")
    text = text.replace(f"plan: {source.parents[2].name}", f"plan: {plan}")
    target.write_text(text, encoding="utf-8")
    parent = root / "docs/planning/active" / plan / f"{other}.md"
    parent.write_text(parent.read_text(encoding="utf-8") + f"\n## Reviews\n\n- {review_id}\n", encoding="utf-8")
    return target


def test_duplicate_review_id_is_renumbered(tmp_path: Path):
    _item(tmp_path, "AA01", "alpha")
    _item(tmp_path, "BB01", "beta")
    rid = _review(tmp_path, "AA01")
    _copy_review_under(tmp_path, rid, "AA01", "BB01")
    report = planning_api.repair_duplicate_ids(tmp_path)
    assert [r["old_id"] for r in report["renamed"]] == [rid] and not report["unresolved"]
    new_id = report["renamed"][0]["new_id"]
    reviews = {r["id"]: r["review-of"] for r in planning_api.list_reviews(tmp_path, "all")}
    assert reviews == {rid: "AA01", new_id: "BB01"}
    parent = (tmp_path / "docs/planning/active/beta/BB01.md").read_text(encoding="utf-8")
    assert f"- {new_id}" in parent and f"- {rid}\n" not in parent
    assert planning_api.repair_duplicate_ids(tmp_path)["renamed"] == []


def test_duplicate_item_id_across_plans_is_renumbered_with_its_reviews(tmp_path: Path):
    _item(tmp_path, "AA01", "alpha")
    rid = _review(tmp_path, "AA01")
    original = tmp_path / "docs/planning/active/alpha/AA01.md"
    other = tmp_path / "docs/planning/active/zeta/AA01.md"
    other.parent.mkdir(parents=True)
    other.write_text(original.read_text(encoding="utf-8").replace("plan: alpha", "plan: zeta"), encoding="utf-8")
    review = next(original.parent.rglob(f"{rid}.md"))
    moved = other.parent / "reviews/AA01/RV90.md"
    moved.parent.mkdir(parents=True)
    moved.write_text(
        review.read_text(encoding="utf-8").replace("plan: alpha", "plan: zeta").replace(f"id: {rid}", "id: RV90"),
        encoding="utf-8",
    )
    report = planning_api.repair_duplicate_ids(tmp_path)
    assert [(r["old_id"], r["new_id"]) for r in report["renamed"]] == [("AA01", "AA02")]
    assert planning_api.get_item(tmp_path, "AA01")["plan"] == "alpha"
    assert planning_api.get_item(tmp_path, "AA02")["plan"] == "zeta"
    assert [r["id"] for r in planning_api.list_reviews(tmp_path, "all", "zeta", "AA02")] == ["RV90"]


def test_call_naming_a_renumbered_id_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _item(tmp_path, "AA01", "alpha")
    _item(tmp_path, "BB01", "beta")
    rid = _review(tmp_path, "AA01")
    _copy_review_under(tmp_path, rid, "AA01", "BB01")
    monkeypatch.setattr(planning_mcp, "project_root_from_env", lambda: tmp_path)
    with pytest.raises(AudiaGenticError, match="VAL-PLN-042"):
        planning_mcp._repaired(rid)


def test_open_review_sharing_an_id_with_two_closed_ones(tmp_path: Path):
    for item_id, plan in (("AA01", "alpha"), ("BB01", "beta")):
        _item(tmp_path, item_id, plan)
    rid = _review(tmp_path, "AA01")
    planning_api.set_review_state(tmp_path, rid, "considered")
    planning_api.set_review_state(tmp_path, rid, "closed")
    closed = next((tmp_path / "docs/planning/completed").rglob(f"{rid}.md"))
    text = closed.read_text(encoding="utf-8")
    other = tmp_path / "docs/planning/completed/beta/reviews/BB01" / f"{rid}.md"
    other.parent.mkdir(parents=True)
    other.write_text(text.replace("review-of: AA01", "review-of: BB01").replace("plan: alpha", "plan: wrong"), encoding="utf-8")
    opened = tmp_path / "docs/planning/active/alpha/reviews/AA01" / f"{rid}.md"
    opened.parent.mkdir(parents=True, exist_ok=True)
    opened.write_text(text.replace("state: closed", "state: created"), encoding="utf-8")
    report = planning_api.repair_duplicate_ids(tmp_path)
    assert len(report["renamed"]) == 2 and not opened.exists()
    assert closed.exists()
    records = planning_api.list_reviews(tmp_path, "all")
    assert len({r["id"] for r in records}) == 3
    for record in records:
        parent = planning_api.get_item(tmp_path, record["review-of"])
        body = (tmp_path / parent["path"]).read_text(encoding="utf-8")
        assert record["id"] in body


def test_review_id_quoted_in_prose_is_not_a_backlink(tmp_path: Path):
    _item(tmp_path, "AA01", "alpha")
    _item(tmp_path, "BB01", "beta")
    rid = _review(tmp_path, "AA01")
    other = tmp_path / "docs/planning/active/beta/BB01.md"
    other.write_text(other.read_text(encoding="utf-8") + f"\n## Notes\n\nSee {rid} for context.\n", encoding="utf-8")
    planning_api.set_review_state(tmp_path, rid, "considered")
    assert planning_api.get_review(tmp_path, rid)["state"] == "considered"
