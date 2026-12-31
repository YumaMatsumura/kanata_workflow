"""Exercise parallel KANATA workspaces with real Git and a local-only origin."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]


def snapshot(root: Path) -> dict[Path, bytes | Path | None]:
    """Record task files and link destinations without following directory links."""
    entries = {}
    for path in root.rglob("*"):
        name = path.relative_to(root)
        if path.is_symlink():
            entries[name] = path.readlink()
        else:
            entries[name] = path.read_bytes() if path.is_file() else None
    return entries


class ParallelWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="kanata parallel ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # 継承した GIT_DIR や GIT_INDEX_FILE が実リポジトリを指す可能性がある。
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TEMPLATE_DIR": "",
            "GIT_CEILING_DIRECTORIES": str(self.root.parent),
            "GIT_ALLOW_PROTOCOL": "file",
        }
        self.publisher = self.root / "publisher"
        self.origin = self.root / "core.git"
        self.core = self.root / "kanata_ws/src/kanata_core"
        self.git(self.root, "init", "--initial-branch=main", self.publisher)
        self.commit_version(self.publisher, "base")
        self.git(self.root, "clone", "--bare", self.publisher, self.origin)
        self.git(self.root, "clone", self.origin, self.core)
        self.base = self.git(self.core, "rev-parse", "origin/main")

        # 人のブランチは origin/main と異なり、同じファイルに二段階の変更がある。
        self.git(self.core, "switch", "-c", "developer")
        self.commit_version(self.core, "local")
        (self.core / "version.txt").write_text("staged\n")
        self.git(self.core, "add", "--", "version.txt")
        (self.core / "version.txt").write_text("unstaged\n")
        (self.core / "notes.txt").write_text("private notes\n")
        self.assertEqual(self.status(self.core), "MM version.txt\n?? notes.txt")
        self.original = self.state(self.core)

        tasks = self.root / "kanata_tasks"
        self.workspaces = (tasks / "core-001/kanata_ws", tasks / "core-002/kanata_ws")
        self.core_a, self.core_b = (ws / "src/kanata_core" for ws in self.workspaces)
        self.core_c = tasks / "core-003/kanata_ws/src/kanata_core"
        for core in (self.core_a, self.core_b):
            self.add_detached(self.core, core, self.base)

    def tearDown(self) -> None:
        self.assertEqual(self.state(self.core), self.original)

    def git(self, repo: Path, *args: str | Path, expected_error: str | None = None) -> str:
        result = subprocess.run(
            [
                "git",
                "-C",
                repo,
                "-c",
                "user.name=KANATA Test",
                "-c",
                "user.email=kanata-test@example.invalid",
                "-c",
                f"core.hooksPath={os.devnull}",
                *args,
            ],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        message = f"{repo}: git {args}\n{result.stderr}"
        if expected_error is None:
            self.assertEqual(result.returncode, 0, message)
        else:
            # 存在しないパスや参照でも同じ終了コードになるため、拒否理由も照合する。
            self.assertEqual(result.returncode, 128, message)
            self.assertRegex(result.stderr, expected_error, message)
        return result.stdout.removesuffix("\n")

    def commit_version(self, repo: Path, version: str) -> str:
        (repo / "version.txt").write_text(f"{version}\n")
        self.git(repo, "add", "--", "version.txt")
        self.git(repo, "commit", "-m", f"test(fixture): record {version}")
        return self.git(repo, "rev-parse", "HEAD")

    def status(self, repo: Path) -> str:
        return self.git(repo, "status", "--porcelain=v1", "--untracked-files=all")

    def state(self, repo: Path) -> dict:
        """Capture content as well as status, including files omitted by git diff."""
        untracked = self.git(repo, "ls-files", "--others", "--exclude-standard", "-z")
        return {
            "branch": self.git(repo, "branch", "--show-current"),
            "head": self.git(repo, "rev-parse", "HEAD"),
            "staged": self.git(repo, "diff", "--cached", "--binary"),
            "unstaged": self.git(repo, "diff", "--binary"),
            "untracked": {p: (repo / p).read_bytes() for p in untracked.split("\0") if p},
        }

    def assert_states_unchanged(self, states: dict[Path, dict]) -> None:
        for repo, expected in states.items():
            self.assertEqual(self.state(repo), expected, str(repo))

    def add_detached(self, repo: Path, path: Path, commit: str) -> None:
        self.git(repo, "worktree", "add", "--detach", path, commit)
        self.assertEqual(self.git(path, "rev-parse", "--show-toplevel"), str(path))
        common_dir = self.git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.assertEqual(Path(common_dir), repo / ".git")
        self.assertEqual(self.git(path, "rev-parse", "HEAD"), commit)
        self.assertEqual(self.git(path, "branch", "--show-current"), "")
        self.assertEqual(self.status(path), "")

    def core_worktrees(self) -> set[Path]:
        fields = self.git(self.core, "worktree", "list", "--porcelain", "-z").split("\0")
        return {Path(f.removeprefix("worktree ")) for f in fields if f.startswith("worktree ")}

    def test_parallel_edits(self) -> None:
        self.assertEqual(self.core_worktrees(), {self.core, self.core_a, self.core_b})
        self.assertEqual(self.state(self.core), self.original)
        for core in (self.core_a, self.core_b):
            self.assertFalse((core / "notes.txt").exists())

        (self.core_a / "version.txt").write_text("task A\n")
        (self.core_a / "notes.txt").write_text("only A\n")
        changes_a = self.state(self.core_a)
        self.assertEqual((self.core_b / "version.txt").read_text(), "base\n")
        self.assertFalse((self.core_b / "notes.txt").exists())
        self.assertEqual(self.status(self.core_b), "")

        (self.core_b / "version.txt").write_text("task B\n")
        self.assertEqual(self.state(self.core_a), changes_a)
        self.assertEqual((self.core_a / "version.txt").read_text(), "task A\n")
        self.assertEqual((self.core_b / "version.txt").read_text(), "task B\n")
        self.assertIn("+task A", self.git(self.core_a, "diff"))
        self.assertIn("+task B", self.git(self.core_b, "diff"))

    def add_common_worktrees(self) -> dict[Path, str]:
        common = self.core.with_name("kanata_common")
        self.git(self.root, "init", "--initial-branch=main", common)
        first = self.commit_version(common, "first")
        second = self.commit_version(common, "second")
        revisions = {}
        for ws, revision in zip(self.workspaces, (first, second), strict=True):
            path = ws / "src/kanata_common"
            self.add_detached(common, path, revision)
            revisions[path] = revision
        return revisions

    def test_pinned_dependencies(self) -> None:
        revisions = self.add_common_worktrees()
        self.assertEqual(len(set(revisions.values())), 2)
        for ws in self.workspaces:
            self.assertTrue(ws.is_dir(), ws)
            self.git(ws, "rev-parse", "--show-toplevel", expected_error="not a git repository")
            self.assertFalse((ws / ".git").exists())
        (self.core_a / "version.txt").write_text("edited\n")
        self.git(self.core_a, "add", "--", "version.txt")
        self.assertEqual(self.status(self.core_a), "M  version.txt")
        self.assertEqual(self.status(self.core_b), "")
        for common, revision in revisions.items():
            self.assertEqual(self.git(common, "rev-parse", "HEAD"), revision)
            self.assertEqual(self.status(common), "")

    def test_workspace_outputs(self) -> None:
        self.add_common_worktrees()
        for directory in ("build", "install", "log"):
            for ws in self.workspaces:
                output = ws / directory
                output.mkdir()
                (output / "marker").write_text(ws.parent.name)
            for ws in self.workspaces:
                self.assertEqual((ws / directory / "marker").read_text(), ws.parent.name)
        for ws in self.workspaces:
            for repo in (ws / "src").iterdir():
                self.assertEqual(self.status(repo), "")

    def run_setup(self, ws: Path, *args: str) -> str:
        script = ws.parent / "kanata_workflow/scripts/setup.py"
        result = subprocess.run(
            [sys.executable, "-B", script, "--workspace", ws, *args],
            cwd=ws,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def add_workflow_worktrees(self) -> set[str]:
        workflow = self.root / "kanata_workflow"
        self.git(self.root, "init", "--initial-branch=main", workflow)
        skills = {p.parent.name for p in (SOURCE / "skills").glob("kanata-*/SKILL.md")}
        self.assertEqual(len(skills), 8)
        files = ["AGENTS.md", "scripts/setup.py", "config/repositories.json", "rules/common.md"]
        for name in skills:
            files.extend([f"skills/{name}/SKILL.md", f"skills/{name}/agents/openai.yaml"])
        for name in files:
            target = workflow / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / name, target)
        self.git(workflow, "add", "--", *files)
        self.git(workflow, "commit", "-m", "test(fixture): record setup inputs")
        revision = self.git(workflow, "rev-parse", "HEAD")
        for ws in self.workspaces:
            self.add_detached(workflow, ws.parent / "kanata_workflow", revision)
        (workflow / "rules/common.md").write_text("local rule edit\n")
        return skills

    def test_setup_pinned_workflows(self) -> None:
        self.add_common_worktrees()
        skills = self.add_workflow_worktrees()
        states = {}
        for ws in self.workspaces:
            core = ws / "src/kanata_core"
            (core / "version.txt").write_text(ws.parent.name)
            for repo in (ws.parent / "kanata_workflow", core, ws / "src/kanata_common"):
                states[repo] = self.state(repo)
        before_src = {ws: snapshot(ws / "src") for ws in self.workspaces}
        expected = {ws: snapshot(ws) for ws in self.workspaces}
        self.maxDiff = None

        def assert_unchanged() -> None:
            # 後続の --apply が破損を修復する前に、操作対象外のタスクも確認する。
            for workspace, entries in expected.items():
                self.assertEqual(snapshot(workspace), entries, str(workspace))
            self.assert_states_unchanged(states)

        for ws in self.workspaces:
            plan = self.run_setup(ws)
            self.assertIn("PLAN (no writes)", plan)
            for repo in (ws / "src/kanata_core", ws / "src/kanata_common"):
                self.assertIn(f"[PRESENT] {repo}", plan)
            assert_unchanged()

            self.run_setup(ws, "--apply")
            self.assertEqual(snapshot(ws / "src"), before_src[ws])
            expected[ws] = snapshot(ws)
            assert_unchanged()
            self.run_setup(ws, "--check")
            assert_unchanged()
            self.run_setup(ws, "--apply")
            assert_unchanged()

        for ws in self.workspaces:
            with self.subTest(installed=ws.parent.name):
                pinned = ws.parent / "kanata_workflow"
                self.assertEqual(snapshot(ws / "src"), before_src[ws])
                agents = ws / "AGENTS.md"
                self.assertTrue(agents.is_symlink())
                self.assertEqual(agents.resolve(strict=True), pinned / "AGENTS.md")
                rules = agents.resolve().parent / "rules/common.md"
                self.assertEqual(rules.read_bytes(), (SOURCE / "rules/common.md").read_bytes())
                links = ws / ".agents/skills"
                self.assertEqual({p.name for p in links.iterdir()}, skills)
                for link in links.iterdir():
                    self.assertTrue(link.is_symlink())
                    self.assertEqual(link.resolve(strict=True), pinned / "skills" / link.name)
                    self.assertTrue((link / "SKILL.md").is_file())
                    self.assertTrue((link / "agents/openai.yaml").is_file())

    def test_finalize_one_task(self) -> None:
        (self.core_b / "version.txt").write_text("in progress\n")
        other = self.state(self.core_b)
        task = self.core_a
        (task / "version.txt").write_text("ready\n")
        notes = task / "notes.txt"
        notes.write_text("exclude from commit\n")
        changes = self.state(task)
        branch = "codex/test-parallel-task-a"
        self.git(task, "switch", "-c", branch)
        self.assertEqual(self.state(task), {**changes, "branch": branch})
        self.git(task, "add", "--", "version.txt")
        self.assertEqual(self.git(task, "diff", "--cached", "--name-only"), "version.txt")
        # 対象外のメモはステージされていないことを確認した後、ワークスペースに残す。
        notes.rename(self.workspaces[0] / "notes.txt")
        self.git(task, "commit", "-m", "test(core): finish task A")
        self.assertEqual(self.git(task, "branch", "--show-current"), branch)
        self.assertEqual(self.git(task, "show", "-s", "--format=%P", "HEAD"), self.base)
        self.assertEqual(self.git(task, "rev-list", "--count", f"{self.base}..HEAD"), "1")
        self.assertEqual(self.git(task, "diff", "--name-only", self.base, "HEAD"), "version.txt")
        self.assertEqual(self.git(task, "show", "HEAD:version.txt"), "ready")
        self.assertEqual(self.status(task), "")
        committed = self.git(task, "rev-parse", "HEAD")
        self.assertEqual(self.git(self.core_b, "rev-parse", branch), committed)
        self.assertEqual(self.state(self.core_b), other)

    def test_safe_removal(self) -> None:
        (self.core_a / "version.txt").write_text("edited\n")
        (self.core_b / "notes.txt").write_text("untracked\n")
        self.assertEqual(self.status(self.core_a), " M version.txt")
        self.assertEqual(self.status(self.core_b), "?? notes.txt")
        states = {core: self.state(core) for core in (self.core_a, self.core_b)}
        for core in states:
            self.assertIn(core, self.core_worktrees())
            self.git(
                self.core,
                "worktree",
                "remove",
                core,
                expected_error=rf"{re.escape(str(core))}.*modified or untracked",
            )
            self.assertEqual(self.state(core), states[core])
        self.add_detached(self.core, self.core_c, self.base)
        self.assertIn(self.core_c, self.core_worktrees())
        self.git(self.core, "worktree", "remove", self.core_c)
        self.assertFalse(self.core_c.exists())
        self.assertEqual(self.core_worktrees(), {self.core, self.core_a, self.core_b})
        self.assert_states_unchanged(states)

    def test_worktree_conflicts(self) -> None:
        branch = "codex/test-parallel-task-a"
        self.git(self.core_a, "switch", "-c", branch)
        (self.core_a / "version.txt").write_text("keep this\n")
        before = self.state(self.core_a)
        self.assertIn(self.core_a, self.core_worktrees())
        self.assertEqual(before["head"], self.base)
        self.assertEqual(before["branch"], branch)
        self.git(
            self.core,
            "worktree",
            "add",
            "--detach",
            self.core_a,
            self.base,
            expected_error=rf"{re.escape(str(self.core_a))}.*already exists",
        )
        self.assertEqual(self.state(self.core_a), before)
        duplicate = self.core_b.with_name("duplicate")
        self.assertFalse(duplicate.exists())
        self.git(
            self.core,
            "worktree",
            "add",
            duplicate,
            branch,
            expected_error=rf"{re.escape(branch)}.*already (?:used by worktree|checked out)",
        )
        self.assertFalse(duplicate.exists())
        self.assertEqual(self.core_worktrees(), {self.core, self.core_a, self.core_b})
        self.assertEqual(self.state(self.core_a), before)

    def test_fetch_preserves_task_bases(self) -> None:
        (self.core_a / "version.txt").write_text("in progress\n")
        states = {core: self.state(core) for core in (self.core_a, self.core_b)}
        updated = self.commit_version(self.publisher, "upstream")
        self.git(self.publisher, "push", self.origin, "main")
        self.assertEqual(self.git(self.core_a, "rev-parse", "origin/main"), self.base)
        self.git(self.core_a, "fetch", "origin", "main")
        self.assert_states_unchanged(states)
        for repo in (self.core, self.core_a, self.core_b):
            self.assertEqual(self.git(repo, "rev-parse", "origin/main"), updated)
        new_base = self.git(self.core, "rev-parse", "origin/main")
        self.add_detached(self.core, self.core_c, new_base)
        self.assert_states_unchanged(states)
        self.assertEqual((self.core_c / "version.txt").read_text(), "upstream\n")


if __name__ == "__main__":
    unittest.main()
