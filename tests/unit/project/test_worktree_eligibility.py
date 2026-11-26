"""DW01 slice 3b: the read-only verdict on whether a worktree may be finished."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from audiagentic.components.project.worktrees import eligibility
from audiagentic.components.source_control import forge_access, forge_api as forge
from audiagentic.components.source_control import git_api as git


def _git(cwd: Path, *args: str) -> str:
    environment = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=environment).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    remote = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    main = tmp_path / "main"
    _git(tmp_path, "clone", "-q", str(remote), str(main))
    _git(main, "checkout", "-q", "-b", "main")
    (main / ".gitignore").write_text("*.log\n__pycache__/\n")
    (main / "a.txt").write_text("one\n")
    _git(main, "add", ".")
    _git(main, "commit", "-q", "-m", "one")
    _git(main, "push", "-q", "-u", "origin", "main")
    _git(main, "remote", "set-head", "origin", "main")
    return main.resolve()


@pytest.fixture
def merged(repo: Path) -> tuple[Path, str, str]:
    """A feature worktree whose work was squash-merged onto origin/main: (path, tip, squash commit)."""
    feature = (repo.parent / "feature").resolve()
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(feature), "origin/main")
    (feature / "f.txt").write_text("f\n")
    _git(feature, "add", "f.txt")
    _git(feature, "commit", "-q", "-m", "feature")
    tip = _git(feature, "rev-parse", "HEAD")
    (repo / "f.txt").write_text("f\n")  # the squash: same content, different commit
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "squash")
    _git(repo, "push", "-q", "origin", "main")
    return feature, tip, _git(repo, "rev-parse", "HEAD")


def _pr(tip: str, merge: str | None, *, number: int = 7, state: str = "MERGED", base: str = "main",
        branch: str = "feature", cross: bool = False) -> forge.PullRequest:
    return forge.PullRequest(number, state, base, branch, tip, merge, cross, f"https://example.invalid/{number}")


def _unship(feature: Path) -> str:
    """Commit a line main does not have, so the branch holds work not on main; returns the new tip."""
    (feature / "g.txt").write_text("only on the branch\n")
    _git(feature, "add", "g.txt")
    _git(feature, "commit", "-q", "-m", "unshipped")
    return _git(feature, "rev-parse", "HEAD")


def _verdict(repo: Path, feature: Path, prs, *, active=None) -> dict:
    result = eligibility.assess_all(
        repo, active_work=active or (lambda _path: {"requests": [], "sessions": []}),
        pull_requests=lambda _repo, _branch: tuple(prs) if not isinstance(prs, Exception) else (_ for _ in ()).throw(prs))
    return next(row for row in result["worktrees"] if row["path"] == str(feature))


def _codes(row: dict) -> set[str]:
    return {blocker["code"] for blocker in row["blockers"]}


def test_squash_merged_clean_worktree_is_eligible(repo, merged) -> None:
    feature, tip, squash = merged
    row = _verdict(repo, feature, [_pr(tip, squash)])
    assert row["verdict"] == "eligible" and row["blockers"] == [] and row["pr"] == 7


@pytest.mark.parametrize("prs, code, unknown", [
    ([], "unmerged", False),
    ([_pr("0" * 40, None)], "pr-head-not-fetched", True),
    ([_pr("TIP", "SQUASH", state="OPEN")], "pr-open", False),
    ([_pr("TIP", "SQUASH", state="CLOSED")], "pr-closed", False),
    ([_pr("TIP", "SQUASH", base="release")], "pr-wrong-base", False),
    ([_pr("TIP", "SQUASH", number=1), _pr("TIP", "SQUASH", number=2)], "pr-ambiguous", True),
    ([_pr("TIP", None)], "merge-commit-unknown", True),
    ([_pr("TIP", "1" * 40)], "merge-commit-not-fetched", True),
    ([_pr("TIP", "TIP")], "merge-commit-not-on-default", False),
])
def test_merge_proof_refuses_unless_unambiguous(repo, merged, prs, code, unknown) -> None:
    feature, _tip, squash = merged
    tip = _unship(feature)
    prs = [forge.PullRequest(p.number, p.state, p.base, p.head_branch, tip if p.head_sha == "TIP" else p.head_sha,
                             {"SQUASH": squash, "TIP": tip}.get(p.merge_commit or "", p.merge_commit),
                             p.cross_repository, p.url) for p in prs]
    row = _verdict(repo, feature, prs)
    assert code in _codes(row)
    assert row["verdict"] == ("unknown" if unknown else "blocked")


def test_pull_request_from_a_fork_is_not_proof(repo, merged) -> None:
    feature, _tip, squash = merged
    tip = _unship(feature)
    assert "unmerged" in _codes(_verdict(repo, feature, [_pr(tip, squash, cross=True)]))


def test_forge_failure_is_unknown_not_merged(repo, merged) -> None:
    feature, _tip, _squash = merged
    row = _verdict(repo, feature, forge_access.forge_error(2, "gh failed"))
    assert row["verdict"] == "unknown" and "forge-unavailable" in _codes(row)


def test_dirty_untracked_and_unknown_ignored_files_block(repo, merged) -> None:
    feature, tip, squash = merged
    (feature / "a.txt").write_text("changed\n")
    (feature / "new.txt").write_text("x\n")
    (feature / "secrets.log").write_text("x\n")
    codes = _codes(_verdict(repo, feature, [_pr(tip, squash)]))
    assert {"uncommitted-changes", "untracked-files", "ignored-files"} <= codes


def test_disposable_caches_are_allowed_and_noted(repo, merged) -> None:
    feature, tip, squash = merged
    (feature / "__pycache__").mkdir()
    (feature / "__pycache__" / "x.pyc").write_text("x")
    row = _verdict(repo, feature, [_pr(tip, squash)])
    assert row["verdict"] == "eligible" and any("disposable" in note for note in row["notes"])


def test_gateway_work_blocks_and_an_unreadable_store_is_unknown(repo, merged) -> None:
    feature, tip, squash = merged
    busy = _verdict(repo, feature, [_pr(tip, squash)], active=lambda _p: {"requests": ["req_1"], "sessions": []})
    assert busy["verdict"] == "blocked" and "gateway-active-work" in _codes(busy)

    def unreadable(_path):
        raise RuntimeError("store unreadable")

    unknown = _verdict(repo, feature, [_pr(tip, squash)], active=unreadable)
    assert unknown["verdict"] == "unknown" and "active-work-unreadable" in _codes(unknown)


def test_primary_protected_detached_and_locked_are_refused(repo, merged, monkeypatch) -> None:
    feature, tip, squash = merged
    rows = {row["path"]: row for row in eligibility.assess_all(
        repo, active_work=lambda _p: {"requests": [], "sessions": []},
        pull_requests=lambda _r, _b: (_pr(tip, squash),))["worktrees"]}
    assert "primary" in _codes(rows[str(repo)])

    _git(repo, "worktree", "lock", str(feature))
    assert "git-locked" in _codes(_verdict(repo, feature, [_pr(tip, squash)]))
    _git(repo, "worktree", "unlock", str(feature))

    _git(feature, "checkout", "-q", "--detach")
    assert "detached-head" in _codes(_verdict(repo, feature, [_pr(tip, squash)]))
    _git(feature, "checkout", "-q", "feature")

    monkeypatch.setattr(eligibility.service, "protected_paths", lambda _repo: {feature: "shared runtime"})
    assert "protected" in _codes(_verdict(repo, feature, [_pr(tip, squash)]))


def test_process_using_the_path_blocks_and_unknown_platform_is_unknown(repo, merged, monkeypatch) -> None:
    feature, tip, squash = merged
    monkeypatch.setattr(eligibility, "pids_referencing_path", lambda _path: [os.getpid() + 1])
    assert "in-use" in _codes(_verdict(repo, feature, [_pr(tip, squash)]))
    monkeypatch.setattr(eligibility, "pids_referencing_path", lambda _path: None)
    row = _verdict(repo, feature, [_pr(tip, squash)])
    assert row["verdict"] == "unknown" and "processes-unknown" in _codes(row)


def test_worktree_that_a_running_environment_imports_from_is_blocked(repo, merged, monkeypatch) -> None:
    feature, tip, squash = merged
    monkeypatch.setattr(eligibility, "editable_sources_of_running_processes", lambda: [feature / "src"])
    assert "runtime-source" in _codes(_verdict(repo, feature, [_pr(tip, squash)]))
    monkeypatch.setattr(eligibility, "editable_sources_of_running_processes", lambda: [repo / "src"])
    assert "runtime-source" not in _codes(_verdict(repo, feature, [_pr(tip, squash)]))


def test_editable_sources_are_found_from_a_running_venv_process(tmp_path) -> None:
    import shutil
    import subprocess as sp
    import sys

    from audiagentic.foundation.system.process import editable_sources_of_running_processes

    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr\n")
    site = venv / "lib" / "python3" / "site-packages"
    site.mkdir(parents=True)
    source = tmp_path / "wt" / "src"
    source.mkdir(parents=True)
    (site / "__editable__.demo-1.pth").write_text(f"{source}\n")
    interpreter = venv / "bin" / "python"
    interpreter.symlink_to(shutil.which("sleep"))
    child = sp.Popen([str(interpreter), "30"])
    try:
        assert source.resolve() in (editable_sources_of_running_processes() or [])
    finally:
        child.kill()
        child.wait()


def test_assessment_never_modifies_the_repository(repo, merged) -> None:
    feature, tip, squash = merged
    before = (_git(repo, "worktree", "list", "--porcelain"), _git(repo, "branch", "--list"), _git(feature, "status", "--porcelain"))
    _verdict(repo, feature, [_pr(tip, squash)])
    assert before == (_git(repo, "worktree", "list", "--porcelain"), _git(repo, "branch", "--list"), _git(feature, "status", "--porcelain"))
    assert git.branch_exists(repo, "feature") and feature.is_dir()


def test_malformed_active_work_reply_is_unknown(repo, merged) -> None:
    feature, tip, squash = merged
    row = _verdict(repo, feature, [_pr(tip, squash)], active=lambda _p: {"requests": None})
    assert row["verdict"] == "unknown" and "active-work-unreadable" in _codes(row)


def test_a_full_page_of_pull_requests_is_incomplete_not_proof(monkeypatch, tmp_path) -> None:
    import json
    import subprocess

    rows = [{"number": n, "state": "closed", "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": "b" * 40,
             "head": {"ref": "f", "sha": "a" * 40, "repo": {"full_name": "o/r"}},
             "base": {"ref": "main", "repo": {"full_name": "o/r"}}} for n in range(forge_access._LIMIT)]
    monkeypatch.setattr(forge_access.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(forge_access.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(rows), ""))
    with pytest.raises(Exception) as raised:
        forge.pull_requests_for_branch(tmp_path, "f")
    assert getattr(raised.value, "code", "") == "EXT-FORGE-005"
    monkeypatch.setattr(forge_access.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(rows[:2]), ""))
    assert [pr.number for pr in forge.pull_requests_for_branch(tmp_path, "f")] == [0, 1]


def test_ancestry_distinguishes_no_from_cannot_tell(repo, merged) -> None:
    feature, tip, squash = merged
    assert git.is_ancestor(repo, squash, "origin/main") is True
    assert git.is_ancestor(repo, tip, "origin/main") is False
    assert git.is_ancestor(repo, "1" * 40, "origin/main") is None
    assert git.is_ancestor(repo, tip, "origin/nope") is None


def _child(feature: Path, parent: str) -> str:
    """A commit object on top of ``parent`` that no branch points at (the pull request's later head)."""
    return _git(feature, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "pushed later")


def test_tip_contained_in_the_merged_pull_request_head_is_proof(repo, merged) -> None:
    feature, tip, squash = merged
    row = _verdict(repo, feature, [_pr(_child(feature, tip), squash)])
    assert row["verdict"] == "eligible" and row["pr"] == 7


def test_local_commits_beyond_the_merged_head_still_block(repo, merged) -> None:
    feature, tip, squash = merged
    (feature / "more.txt").write_text("local only\n")
    _git(feature, "add", "more.txt")
    _git(feature, "commit", "-q", "-m", "never pushed")
    row = _verdict(repo, feature, [_pr(tip, squash)])
    assert row["verdict"] == "blocked" and "tip-differs-from-pr" in _codes(row)


def test_an_unmerged_pull_request_head_never_proves_containment(repo, merged) -> None:
    feature, _tip, squash = merged
    tip = _unship(feature)
    row = _verdict(repo, feature, [_pr(_child(feature, tip), None, state="OPEN")])
    assert row["verdict"] == "blocked" and "tip-differs-from-pr" in _codes(row)


def test_squash_merged_branch_without_a_pull_request_is_eligible_by_content(repo, merged) -> None:
    feature, _tip, _squash = merged
    for prs in ([], [_pr("0" * 39 + "1", None, state="CLOSED")]):
        row = _verdict(repo, feature, prs)
        assert row["verdict"] == "eligible", row
        assert any("content check" in note for note in row["notes"])


def test_open_pull_request_is_not_settled_by_content(repo, merged) -> None:
    feature, tip, squash = merged
    row = _verdict(repo, feature, [_pr(tip, squash, state="OPEN")])
    assert row["verdict"] == "blocked" and "pr-open" in _codes(row)


def test_content_on_base_reports_uncovered_paths(repo, merged) -> None:
    feature, tip, _squash = merged
    assert git.content_on_base(repo, tip, "origin/main") == (True, [])
    tip = _unship(feature)
    assert git.content_on_base(repo, tip, "origin/main") == (False, ["g.txt"])


def test_content_on_base_counts_a_changed_line_as_uncovered(repo, merged) -> None:
    feature, _tip, _squash = merged
    (feature / "f.txt").write_text("f\nextra line\n")
    _git(feature, "commit", "-qam", "edit")
    covered, paths = git.content_on_base(repo, _git(feature, "rev-parse", "HEAD"), "origin/main")
    assert covered is False and paths == ["f.txt"]


def test_content_on_base_accepts_a_file_main_deleted_later(repo, merged) -> None:
    feature, tip, _squash = merged
    _git(repo, "rm", "-q", "f.txt")
    _git(repo, "commit", "-q", "-m", "drop f")
    _git(repo, "push", "-q", "origin", "main")
    assert git.content_on_base(repo, tip, "origin/main") == (True, [])


def test_content_on_base_branch_deletion_must_be_on_main(repo, merged) -> None:
    feature, _tip, _squash = merged
    _git(feature, "rm", "-q", "a.txt")
    _git(feature, "commit", "-q", "-m", "drop a")
    covered, paths = git.content_on_base(repo, _git(feature, "rev-parse", "HEAD"), "origin/main")
    assert covered is False and "a.txt" in paths
