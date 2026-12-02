"""
Git worktree management for missioncache-auto parallel execution.

Creates isolated worktrees for each worker and merges changes back
after execution completes.
"""

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class WorktreeInfo:
    """Information about a created worktree."""

    worker_id: int
    path: Path
    branch: str


class WorktreeManager:
    """
    Manages git worktrees for parallel worker isolation.

    Lifecycle:
    1. create_worktrees() - before workers start
    2. Workers use worktree paths as working directories
    3. merge_all() - after all workers finish
    4. cleanup_with_results() - remove worktrees, keep conflict branches
    """

    def __init__(
        self,
        project_root: Path,
        task_name: str,
        num_workers: int,
    ) -> None:
        self.project_root = project_root
        self.task_name = task_name
        self.num_workers = num_workers
        self.worktrees: dict[int, WorktreeInfo] = {}

    def _branch_name(self, worker_id: int) -> str:
        return f"missioncache-auto/{self.task_name}/worker-{worker_id}"

    def _worktree_path(self, worker_id: int) -> Path:
        return (
            self.project_root
            / ".claude"
            / "worktrees"
            / f"missioncache-auto-{self.task_name}-w{worker_id}"
        )

    def create_worktrees(self) -> dict[int, Path]:
        """
        Create a worktree for each worker.

        Returns:
            Mapping of worker_id -> worktree_path

        Raises:
            RuntimeError: an earlier run left work in a worktree. Checked for
                every worker before anything is created or removed.
        """
        result: dict[int, Path] = {}

        leftovers = self.leftover_work()
        if leftovers:
            raise RuntimeError(leftovers)

        for worker_id in range(self.num_workers):
            wt_path = self._worktree_path(worker_id)
            branch = self._branch_name(worker_id)

            # Left by an interrupted run, and leftover_work found nothing in
            # it that would be lost. The branch can outlive its folder.
            if wt_path.exists():
                self._remove_worktree(wt_path)
            self._delete_branch(branch, force=True)

            wt_path.parent.mkdir(parents=True, exist_ok=True)

            subprocess.run(
                ["git", "worktree", "add", "-b", branch, str(wt_path), "HEAD"],
                cwd=self.project_root,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                check=True,
            )

            self._copy_env_files(wt_path)

            self.worktrees[worker_id] = WorktreeInfo(
                worker_id=worker_id,
                path=wt_path,
                branch=branch,
            )
            result[worker_id] = wt_path

        return result

    def leftover_work(self) -> str | None:
        """What an earlier run left that ``create_worktrees`` would delete, as
        a message for the user, or None. Looks at every worker and changes
        nothing, so a caller can refuse before it starts anything."""
        kept = []
        for worker_id in range(self.num_workers):
            wt_path = self._worktree_path(worker_id)
            branch = self._branch_name(worker_id)
            what = self._left_behind(wt_path, branch)
            if what:
                kept.append((wt_path, branch, what))
        if not kept:
            return None
        lines = ["An earlier run left work that this run would delete:"]
        lines += [f"  {path} (branch {branch}): {what}" for path, branch, what in kept]
        lines += [
            "Keep what you need first: commit it in that folder and merge the branch",
            "into yours, or copy the files out. Then remove the leftovers and run again:",
        ]
        for path, branch, _ in kept:
            if (path / ".git").exists():
                lines.append(f"  git worktree remove '{path}'")
            elif path.exists():
                lines.append(f"  delete the folder '{path}' yourself, it is not a git worktree any more")
            if self._tip(f"refs/heads/{branch}", self.project_root):
                lines.append(f"  git branch -d '{branch}'")
        lines.append("Git refuses these while work is unsaved. `--force` and `-D` throw the work away.")
        return "\n".join(lines)

    def _left_behind(self, wt_path: Path, branch: str) -> str | None:
        """What an earlier run left here that removing the folder and the
        branch would destroy, or None when both are safe to replace. Anything
        git cannot check counts as work: the removal uses --force."""
        is_worktree = (wt_path / ".git").exists()
        if is_worktree:
            uncommitted = self._uncommitted(wt_path)
            env_files = self._changed_env_files(wt_path)
            if uncommitted is None or env_files is None:
                return "git could not check it"
            if uncommitted:
                return "uncommitted changes"
            if env_files:
                # `git status` there can be clean, and git can remove the
                # folder without complaint, so the reason names the file.
                return f"{', '.join(env_files)} is not the project's copy, and git does not track it, so copy it out"
        elif wt_path.is_dir() and any(
            not self._is_env_copy(wt_path, entry.name) for entry in wt_path.iterdir()
        ):
            return "files in a folder that is no longer a git worktree"

        refs = [(f"refs/heads/{branch}", self.project_root)]
        if is_worktree:
            refs.append(("HEAD", wt_path))  # a detached HEAD is on no branch
        for ref, cwd in refs:
            tip = self._tip(ref, cwd)
            if tip is None:
                return "git could not check it"
            if tip and (unsaved := self._on_no_other_branch(tip)) is not False:
                return "git could not check it" if unsaved is None else "commits that are on no other branch"
        return None

    def _is_env_copy(self, wt_path: Path, name: str) -> bool:
        """Whether ``name`` in a worktree's root is one of the project's .env*
        files as setup copied it. An .env file the worker made or changed is
        work like any other."""
        if not name.startswith(".env"):
            return False
        try:
            return (wt_path / name).read_bytes() == (self.project_root / name).read_bytes()
        except OSError:
            return False

    def _git(self, *args: str, cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

    def _tip(self, ref: str, cwd: Path) -> str | None:
        """The commit ``ref`` points at, "" when there is no such ref, or None
        when git cannot say."""
        result = self._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=cwd)
        if result.returncode == 0:
            return result.stdout.strip()
        return "" if result.returncode == 1 else None

    def _on_no_other_branch(self, commit: str) -> bool | None:
        """Whether this run would leave ``commit`` on no branch. None when git
        cannot say. The run replaces every worker's branch, so one worker's
        branch does not keep a commit for another's."""
        merged = self._git("merge-base", "--is-ancestor", commit, "HEAD", cwd=self.project_root)
        if merged.returncode == 0:
            return False
        if merged.returncode != 1:
            return None
        holders = self._git(
            "for-each-ref", "--format=%(refname:short)", "--contains", commit, "refs/heads/",
            cwd=self.project_root,
        )
        if holders.returncode != 0:
            return None
        replaced = {self._branch_name(worker_id) for worker_id in range(self.num_workers)}
        return not any(name not in replaced for name in holders.stdout.split())

    def _commits_ahead(self, base: str, branch: str) -> int:
        """How many commits ``branch`` has that ``base`` does not."""
        result = subprocess.run(
            ["git", "log", f"{base}..{branch}", "--oneline"],
            cwd=self.project_root,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
        return len(result.stdout.strip().splitlines())

    def _copy_env_files(self, worktree_path: Path) -> None:
        """Copy .env* files from project root to worktree."""
        for env_file in self.project_root.glob(".env*"):
            if env_file.is_file():
                shutil.copy2(env_file, worktree_path / env_file.name)

    def merge_all(self) -> list[dict]:
        """
        Merge all worktree branches back to the current branch.

        Merges sequentially in worker order. Skips worktrees with
        no new commits. Reports conflicts without failing.

        Returns:
            List of dicts with keys: worker_id, branch, status, message.
            Status is one of: "merged", "no_changes", "conflict".
        """
        probe = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=self.project_root,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
        original_branch = probe.stdout.strip()
        # errors="replace" turns a non-UTF-8 branch name into a ref carrying
        # U+FFFD; `git log target..branch` on it fails with empty output and
        # the worktree gets reported "no_changes" and silently never merged.
        # Refuse loudly instead of merging into a mangled ref.
        if probe.returncode != 0 or not original_branch or "\ufffd" in original_branch:
            raise RuntimeError(
                "could not resolve the current branch for merging "
                f"(rc={probe.returncode}, name={original_branch!r})"
            )

        results = []
        for worker_id in sorted(self.worktrees.keys()):
            info = self.worktrees[worker_id]
            results.append(self._merge_branch(info, original_branch))
        return results

    def _merge_branch(self, info: WorktreeInfo, target_branch: str) -> dict:
        """Merge a single worktree branch into the target branch."""
        commit_count = self._commits_ahead(target_branch, info.branch)
        if not commit_count:
            return {
                "worker_id": info.worker_id,
                "branch": info.branch,
                "status": "no_changes",
                "message": "No commits to merge",
            }

        merge_result = subprocess.run(
            [
                "git",
                "merge",
                info.branch,
                "--no-edit",
                "-m",
                f"Merge missioncache-auto worker {info.worker_id} ({self.task_name})",
            ],
            cwd=self.project_root,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )

        if merge_result.returncode == 0:
            return {
                "worker_id": info.worker_id,
                "branch": info.branch,
                "status": "merged",
                "message": f"Merged {commit_count} commit(s)",
            }

        # Abort the failed merge
        subprocess.run(
            ["git", "merge", "--abort"],
            cwd=self.project_root,
            capture_output=True,
        )
        return {
            "worker_id": info.worker_id,
            "branch": info.branch,
            "status": "conflict",
            "message": f"Merge conflict - branch '{info.branch}' preserved for manual resolution",
        }

    def cleanup_with_results(self, merge_results: list[dict]) -> None:
        """
        Clean up worktrees, keeping branches that had conflicts.

        Args:
            merge_results: Results from merge_all()
        """
        conflict_branches = {r["branch"] for r in merge_results if r["status"] == "conflict"}

        for info in self.worktrees.values():
            # Removing a worktree uses --force, which discards uncommitted work.
            # If a worker left real changes behind (e.g. auto-commit failed),
            # preserve the worktree and its branch so the work can be recovered.
            if self._is_worktree_dirty(info.path):
                print(
                    f"Warning: worktree '{info.path}' has uncommitted changes - "
                    f"skipping removal and preserving branch '{info.branch}' so "
                    f"the work can be recovered.",
                    file=sys.stderr,
                )
                continue
            self._remove_worktree(info.path)
            if info.branch not in conflict_branches:
                self._delete_branch(info.branch)

    def _is_worktree_dirty(self, path: Path) -> bool:
        """Whether a worktree has uncommitted changes, ignoring copied .env* files.

        A worktree git cannot check counts as dirty: the caller removes clean
        ones with --force.
        """
        return self._uncommitted(path) != [] or self._changed_env_files(path) != []

    def _uncommitted(self, path: Path) -> list[str] | None:
        """``git status`` lines for work in a worktree, or None when git
        cannot say.

        Untracked files are asked for by name: a user's
        ``status.showUntrackedFiles=no`` would hide a worker's new files. The
        root .env* files git does not track are ``_changed_env_files``' to
        judge, because setup copies them in and most of them are not work.
        """
        result = self._git("status", "--porcelain", "--untracked-files=all", cwd=path)
        if result.returncode != 0:
            return None
        return [
            line for line in result.stdout.splitlines()
            if line.strip() and not (line.startswith("?? .env") and "/" not in line[3:])
        ]

    def _changed_env_files(self, path: Path) -> list[str] | None:
        """Root .env* files in a worktree that git does not track and that are
        not the project's copy, or None when git cannot say.

        Looked at directly, because a project that ignores .env keeps it out of
        ``git status``, edited or not. A tracked one is git's to report: after
        one worker's change to .env.example is merged, another worker's
        checkout of it is older than the project's, and that is not work.
        """
        names = [
            entry.name for entry in sorted(path.glob(".env*"))
            if entry.is_file() and not self._is_env_copy(path, entry.name)
        ]
        if not names:
            return []
        tracked = self._git("ls-files", "--", *names, cwd=path)
        if tracked.returncode != 0:
            return None
        in_git = set(tracked.stdout.splitlines())
        return [name for name in names if name not in in_git]

    def _remove_worktree(self, path: Path) -> None:
        """Remove a git worktree."""
        subprocess.run(
            ["git", "worktree", "remove", str(path), "--force"],
            cwd=self.project_root,
            capture_output=True,
        )
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=self.project_root,
            capture_output=True,
        )

    def _delete_branch(self, branch: str, force: bool = False) -> None:
        """Delete a local branch. Uses safe -d by default, -D if force=True."""
        flag = "-D" if force else "-d"
        result = subprocess.run(
            ["git", "branch", flag, branch],
            cwd=self.project_root,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
        if result.returncode != 0 and not force:
            # Branch has unmerged commits - warn instead of silently failing
            print(
                f"Warning: branch '{branch}' has unmerged commits. Preserving for manual review.",
                file=sys.stderr,
            )
