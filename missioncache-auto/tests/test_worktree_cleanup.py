"""Regression tests for WorktreeManager cleanup preserving dirty worktrees.

Worktree removal uses `git worktree remove --force`, which discards any
uncommitted work. cleanup_with_results must therefore skip worktrees that
still hold real changes (e.g. a worker whose auto-commit failed), while still
removing worktrees whose only leftover is a copied .env* file.
"""

import subprocess
from pathlib import Path

import pytest

from missioncache_auto.worktree import WorktreeManager


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True, text=True)


def _init_repo(path):
    _git(["init"], path)
    _git(["config", "user.email", "t@e.com"], path)
    _git(["config", "user.name", "test"], path)
    (path / "app.py").write_text("v1\n")
    _git(["add", "app.py"], path)
    _git(["commit", "-m", "init"], path)


def test_cleanup_preserves_worktree_with_uncommitted_changes(tmp_path):
    _init_repo(tmp_path)
    mgr = WorktreeManager(tmp_path, "sample", num_workers=1)
    wt = mgr.create_worktrees()[0]

    # Worker left a real, uncommitted change behind (e.g. commit failed).
    (wt / "app.py").write_text("uncommitted work\n")

    results = mgr.merge_all()  # no commits ahead -> nothing merged
    mgr.cleanup_with_results(results)

    assert wt.exists()  # preserved so the work can be recovered
    branches = subprocess.run(
        ["git", "branch"], cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert "missioncache-auto/sample/worker-0" in branches


def test_cleanup_removes_clean_worktree_with_copied_env(tmp_path):
    _init_repo(tmp_path)
    (tmp_path / ".env").write_text("SECRET=1\n")  # copied into each worktree
    mgr = WorktreeManager(tmp_path, "sample", num_workers=1)
    wt = mgr.create_worktrees()[0]

    # Only the copied .env is present (untracked) - not real work to preserve.
    assert (wt / ".env").exists()

    results = mgr.merge_all()
    mgr.cleanup_with_results(results)

    assert not wt.exists()  # .env-only worktree is safe to remove


BRANCH = "missioncache-auto/sample/worker-0"


def _branches(repo):
    return subprocess.run(["git", "branch"], cwd=repo, capture_output=True, text=True).stdout


def test_the_next_run_does_not_delete_a_worktree_kept_for_recovery(tmp_path):
    """Cleanup tells the user the work "can be recovered". Running again, the
    natural next step, must leave that work and its branch where they are."""
    _init_repo(tmp_path)
    mgr = WorktreeManager(tmp_path, "sample", num_workers=1)
    wt = mgr.create_worktrees()[0]
    (wt / "app.py").write_text("uncommitted work\n")
    mgr.cleanup_with_results(mgr.merge_all())

    with pytest.raises(RuntimeError) as refused:
        WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()

    assert str(wt) in str(refused.value)
    assert (wt / "app.py").read_text() == "uncommitted work\n"
    assert BRANCH in _branches(tmp_path)


def test_the_next_run_does_not_delete_commits_that_were_never_merged(tmp_path):
    """A run that stopped after a worker committed and before the merge."""
    _init_repo(tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "feature.py").write_text("done\n")
    _git(["add", "feature.py"], wt)
    _git(["commit", "-m", "worker commit"], wt)

    with pytest.raises(RuntimeError):
        WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()

    log = subprocess.run(
        ["git", "log", "--oneline", BRANCH], cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert "worker commit" in log
    assert (wt / "feature.py").exists()


def test_a_refused_run_changes_nothing(tmp_path):
    """Worker 0 is safe to replace and worker 1 holds work: neither is touched."""
    _init_repo(tmp_path)
    first = WorktreeManager(tmp_path, "sample", num_workers=2).create_worktrees()
    # A root .env file is not work, so worker 0 stays replaceable. A fresh
    # worktree would not have this one: the project has no such file to copy.
    (first[0] / ".env.from-the-first-run").write_text("")
    (first[1] / "app.py").write_text("uncommitted work\n")

    with pytest.raises(RuntimeError):
        WorktreeManager(tmp_path, "sample", num_workers=2).create_worktrees()

    assert (first[0] / ".env.from-the-first-run").exists(), "worker 0 was replaced"
    assert (first[1] / "app.py").read_text() == "uncommitted work\n"


def test_the_next_run_replaces_a_worktree_that_holds_no_work(tmp_path):
    """An interrupted run that left nothing behind does not block the next one."""
    _init_repo(tmp_path)
    (tmp_path / ".env").write_text("SECRET=1\n")
    WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()

    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]

    assert wt.exists() and BRANCH in _branches(tmp_path)


def _refusal(tmp_path, workers=1):
    with pytest.raises(RuntimeError) as refused:
        WorktreeManager(tmp_path, "sample", num_workers=workers).create_worktrees()
    return str(refused.value)


def test_a_worktree_git_cannot_check_is_not_deleted(tmp_path):
    """"Could not check" is not "nothing there". The removal uses --force."""
    _init_repo(tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "notes.txt").write_text("uncommitted work\n")
    # Replaced, not overwritten: git hides this file on Windows, and Python
    # cannot open a hidden file for writing.
    (wt / ".git").unlink()
    (wt / ".git").write_text("gitdir: /nowhere/at/all\n")  # git status now fails here

    assert "could not check" in _refusal(tmp_path)
    assert (wt / "notes.txt").read_text() == "uncommitted work\n"


def test_an_edit_to_a_tracked_env_file_is_work(tmp_path):
    """Only the root .env files that setup copies in are ignored."""
    _init_repo(tmp_path)
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / ".env.example").write_text("PORT=1\n")
    _git(["add", "services/.env.example"], tmp_path)
    _git(["commit", "-m", "env example"], tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "services" / ".env.example").write_text("PORT=2\n")

    assert "uncommitted changes" in _refusal(tmp_path)
    assert (wt / "services" / ".env.example").read_text() == "PORT=2\n"


def test_a_commit_on_a_detached_head_is_not_deleted(tmp_path):
    """The worker branch does not hold it, so the branch check alone misses it."""
    _init_repo(tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    _git(["checkout", "--detach"], wt)
    (wt / "feature.py").write_text("done\n")
    _git(["add", "feature.py"], wt)
    _git(["commit", "-m", "detached commit"], wt)

    assert "on no other branch" in _refusal(tmp_path)
    assert (wt / "feature.py").exists()


def test_a_folder_that_is_no_longer_a_worktree_keeps_its_files(tmp_path):
    _init_repo(tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "notes.txt").write_text("uncommitted work\n")
    (wt / ".git").unlink()

    message = _refusal(tmp_path)

    assert "no longer a git worktree" in message
    assert (wt / "notes.txt").read_text() == "uncommitted work\n"


def test_a_branch_kept_after_a_conflict_is_named_and_kept(tmp_path):
    """Cleanup removes the folder and keeps the branch. The next run must say
    so, and must not delete the branch."""
    _init_repo(tmp_path)
    mgr = WorktreeManager(tmp_path, "sample", num_workers=1)
    wt = mgr.create_worktrees()[0]
    (wt / "feature.py").write_text("done\n")
    _git(["add", "feature.py"], wt)
    _git(["commit", "-m", "worker commit"], wt)
    mgr._remove_worktree(wt)  # what cleanup does after a conflict

    message = _refusal(tmp_path)

    assert BRANCH in message and "git branch -d" in message
    assert BRANCH in _branches(tmp_path)


def test_a_leftover_branch_with_nothing_new_does_not_block(tmp_path):
    """A branch that outlived its folder and holds no new commit is replaced."""
    _init_repo(tmp_path)
    mgr = WorktreeManager(tmp_path, "sample", num_workers=1)
    mgr._remove_worktree(mgr.create_worktrees()[0])
    assert BRANCH in _branches(tmp_path)

    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]

    assert wt.exists()


def test_work_that_another_branch_holds_does_not_block(tmp_path):
    """Merged into a branch the user has since moved away from: nothing is lost."""
    _init_repo(tmp_path)
    _git(["checkout", "-b", "feature"], tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "feature.py").write_text("done\n")
    _git(["add", "feature.py"], wt)
    _git(["commit", "-m", "worker commit"], wt)
    _git(["merge", BRANCH], tmp_path)   # feature now holds the worker commit
    _git(["checkout", "-"], tmp_path)   # back on the first branch, which does not

    WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()

    log = subprocess.run(
        ["git", "log", "--oneline", "feature"], cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert "worker commit" in log


def test_the_message_does_not_tell_the_user_to_force_anything(tmp_path):
    """The user is told to commit the work. A forced delete as the next step
    would remove that commit."""
    _init_repo(tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "app.py").write_text("uncommitted work\n")

    message = _refusal(tmp_path)

    assert f"git worktree remove '{wt}'" in message
    assert f"git branch -d '{BRANCH}'" in message
    assert "remove --force" not in message and "branch -D" not in message


def test_a_worktree_whose_status_git_cannot_read_is_not_deleted(tmp_path):
    """A damaged index: git still knows the branch and its commits, and cannot
    say what is uncommitted. That alone has to stop the run."""
    _init_repo(tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "notes.txt").write_text("uncommitted work\n")
    gitdir = (wt / ".git").read_text().split("gitdir:", 1)[1].strip()
    (Path(gitdir) / "index").write_bytes(b"not an index")
    status = subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True)
    assert status.returncode != 0 and head.returncode == 0, "precondition: only status is broken"

    assert "could not check" in _refusal(tmp_path)
    assert (wt / "notes.txt").read_text() == "uncommitted work\n"


def test_a_new_file_counts_even_when_git_is_set_to_hide_untracked_files(tmp_path):
    """`status.showUntrackedFiles=no` is a setting people do use. A worker's
    new file is then missing from a plain `git status`."""
    _init_repo(tmp_path)
    _git(["config", "status.showUntrackedFiles", "no"], tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / "new_module.py").write_text("the only copy\n")

    assert "uncommitted changes" in _refusal(tmp_path)
    assert (wt / "new_module.py").read_text() == "the only copy\n"


def test_an_env_file_the_worker_made_or_changed_is_work(tmp_path):
    """Only an unchanged copy of the project's own .env file is ignored."""
    _init_repo(tmp_path)
    (tmp_path / ".env").write_text("SECRET=1\n")
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    assert (wt / ".env").read_text() == "SECRET=1\n"

    (wt / ".env.local").write_text("MADE_BY_THE_WORKER=1\n")
    assert ".env.local is not the project's copy" in _refusal(tmp_path)

    (wt / ".env.local").unlink()
    (wt / ".env").write_text("SECRET=changed\n")
    assert ".env is not the project's copy" in _refusal(tmp_path)
    assert (wt / ".env").read_text() == "SECRET=changed\n"


def test_two_workers_holding_the_same_commit_do_not_vouch_for_each_other(tmp_path):
    """The run replaces both branches, so neither keeps the commit."""
    _init_repo(tmp_path)
    wts = WorktreeManager(tmp_path, "sample", num_workers=2).create_worktrees()
    (wts[0] / "feature.py").write_text("done\n")
    _git(["add", "feature.py"], wts[0])
    _git(["commit", "-m", "worker commit"], wts[0])
    _git(["merge", "--ff-only", BRANCH], wts[1])   # worker 1 now sits on the same commit

    assert "on no other branch" in _refusal(tmp_path, workers=2)
    log = subprocess.run(
        ["git", "log", "--oneline", BRANCH], cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert "worker commit" in log


def test_a_worker_branch_outside_this_run_still_keeps_a_commit(tmp_path):
    """A run with fewer workers leaves the higher branches alone, so one of
    them holding the commit means nothing is lost."""
    _init_repo(tmp_path)
    wts = WorktreeManager(tmp_path, "sample", num_workers=2).create_worktrees()
    (wts[0] / "feature.py").write_text("done\n")
    _git(["add", "feature.py"], wts[0])
    _git(["commit", "-m", "worker commit"], wts[0])
    _git(["merge", "--ff-only", BRANCH], wts[1])

    WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()   # replaces worker 0 only

    assert "worker commit" in subprocess.run(
        ["git", "log", "--oneline", "missioncache-auto/sample/worker-1"],
        cwd=tmp_path, capture_output=True, text=True,
    ).stdout


def _repo_that_ignores_env(path):
    """Most projects keep .env out of git, so git never lists it."""
    _init_repo(path)
    (path / ".gitignore").write_text(".env*\n")
    _git(["add", ".gitignore"], path)
    _git(["commit", "-m", "ignore env files"], path)
    (path / ".env").write_text("SECRET=1\n")


def test_an_ignored_env_file_the_worker_changed_stops_the_next_run(tmp_path):
    _repo_that_ignores_env(tmp_path)
    wt = WorktreeManager(tmp_path, "sample", num_workers=1).create_worktrees()[0]
    (wt / ".env").write_text("SECRET=changed by the worker\n")

    # `git status` in that folder is clean, so the message names the file.
    assert ".env is not the project's copy" in _refusal(tmp_path)
    assert (wt / ".env").read_text() == "SECRET=changed by the worker\n"


def test_an_ignored_env_file_the_worker_changed_survives_the_end_of_a_run(tmp_path):
    _repo_that_ignores_env(tmp_path)
    mgr = WorktreeManager(tmp_path, "sample", num_workers=1)
    wt = mgr.create_worktrees()[0]
    (wt / ".env.local").write_text("MADE_BY_THE_WORKER=1\n")

    mgr.cleanup_with_results(mgr.merge_all())

    assert (wt / ".env.local").read_text() == "MADE_BY_THE_WORKER=1\n"


def test_an_ignored_env_copy_nobody_changed_is_not_work(tmp_path):
    _repo_that_ignores_env(tmp_path)
    mgr = WorktreeManager(tmp_path, "sample", num_workers=1)
    wt = mgr.create_worktrees()[0]
    assert (wt / ".env").read_text() == "SECRET=1\n"

    mgr.cleanup_with_results(mgr.merge_all())

    assert not wt.exists()


def test_a_tracked_env_example_one_worker_changed_does_not_keep_the_others(tmp_path):
    """`.env.example` is in git in most projects. After one worker's change to
    it is merged, the other worker's checkout of it is older than the
    project's, and that is not work."""
    _init_repo(tmp_path)
    (tmp_path / ".env.example").write_text("API_URL=\n")
    _git(["add", ".env.example"], tmp_path)
    _git(["commit", "-m", "add the env example"], tmp_path)
    mgr = WorktreeManager(tmp_path, "sample", num_workers=2)
    wts = mgr.create_worktrees()
    (wts[0] / ".env.example").write_text("API_URL=\nNEW_FLAG=\n")
    _git(["commit", "-am", "document the new flag"], wts[0])

    mgr.cleanup_with_results(mgr.merge_all())

    assert (tmp_path / ".env.example").read_text() == "API_URL=\nNEW_FLAG=\n"
    assert not wts[0].exists() and not wts[1].exists()
