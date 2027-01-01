"""Test read-only task plans against isolated local Git repositories."""

from __future__ import annotations

from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
CORE = "kanata_core"
COMMON = "kanata_common"
OPERATION = "kanata_operation"
WORKFLOW = "kanata_workflow"
PACKAGE = "control/kanata_motion_manager/package.xml"
BASE = "refs/remotes/origin/main"


def snapshot(root: Path) -> dict:
    """Include Git objects, refs, logs, index, directory timestamps and link targets."""
    entries = {}
    for path in root.rglob("*"):
        info = path.lstat()
        if not path.is_symlink() and not os.access(path, os.R_OK):
            data = "unreadable"
        elif path.is_symlink():
            data = path.readlink()
        else:
            data = path.read_bytes() if path.is_file() else None
        entries[path.relative_to(root)] = (info.st_mode, info.st_mtime_ns, info.st_ctime_ns, data)
    return entries


class TaskPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="kanata plan ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TEMPLATE_DIR": "",
            "GIT_CEILING_DIRECTORIES": str(self.root.parent),
            "GIT_ALLOW_PROTOCOL": "",
        }
        self.workflow = self.root / WORKFLOW
        self.workspace = self.root / "kanata_ws"
        self.tasks = self.root / "kanata_tasks"
        self.destination = self.tasks / "core-001"
        self.script = self.workflow / "scripts/task.py"
        self.config = self.workflow / "config/repositories.json"
        for target in (self.config, self.script):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / target.relative_to(self.workflow), target)
        self.settings = json.loads(self.config.read_text())
        self.owner = self.settings["repositories"][0]["github_repository"].split("/")[0]
        self.init_repo(self.workflow)
        self.core = self.workspace / "src" / CORE
        package = self.core / PACKAGE
        package.parent.mkdir(parents=True)
        package.write_text("base\n")
        self.init_repo(self.core)
        self.base = self.git(self.core, "rev-parse", BASE)

    def git(self, repo: Path, *args: str | Path) -> str:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo,
                "-c",
                "user.name=KANATA Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                f"core.hooksPath={os.devnull}",
                *args,
            ],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"{repo}: git {args}\n{result.stderr}")
        return result.stdout.removesuffix("\n")

    def init_repo(self, repo: Path) -> None:
        self.git(self.root, "init", "--initial-branch=main", repo)
        (repo / "README.md").write_text(repo.name)
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-m", "test: record base")
        # 取得先は照合用の文字列だけで、ネットワークを使わず追跡参照を用意する。
        self.git(
            repo, "remote", "add", "origin", f"https://github.com/{self.owner}/{repo.name}.git"
        )
        self.git(repo, "update-ref", BASE, "HEAD")

    def invoke(self, *args: str | Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", self.script, "plan", *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def plan(self, *args: str | Path, task_id: str = "core-001", status: str = "OK") -> dict:
        before = snapshot(self.root)
        result = self.invoke("--id", task_id, "--edit", CORE, *args, "--json")
        self.assertEqual(snapshot(self.root), before, "plan changed the temporary environment")
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.returncode, int(status == "BLOCKED"), result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], status, report)
        self.assertIs(report["can_create"], status != "BLOCKED")
        self.assertIs(report["remote_verified"], False)
        self.assertEqual(bool(report["errors"]), status == "BLOCKED")
        if status != "BLOCKED":
            self.assertEqual(bool(report["warnings"]), status == "WARN")
        for issue in report["warnings"] + report["errors"]:
            self.assertRegex(issue["code"], r"^[a-z][a-z0-9_]+$")
            self.assertTrue(issue["message"])
        return report

    def blocked(self, code: str, *args: str | Path, **kwargs) -> dict:
        report = self.plan(*args, status="BLOCKED", **kwargs)
        self.assertIn(code, [issue["code"] for issue in report["errors"]], report)
        return report

    def repositories(self, report: dict) -> dict:
        repos = {repo["name"]: repo for repo in report["repositories"]}
        self.assertEqual(len(repos), len(report["repositories"]))
        return repos

    def test_single_edit_defaults_and_json(self) -> None:
        link = self.root / "plan.py"
        link.symlink_to(self.script)
        self.script = link
        report = self.plan()
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["task_id"], "core-001")
        self.assertEqual(report["workspace"], str(self.workspace))
        self.assertEqual(report["destination"], str(self.destination))
        repos = self.repositories(report)
        self.assertEqual(set(repos), {CORE, WORKFLOW})
        for name, role, path, relative in (
            (CORE, "edit", self.core, "kanata_ws/src/kanata_core"),
            (WORKFLOW, "workflow", self.workflow, WORKFLOW),
        ):
            repo = repos[name]
            self.assertEqual(repo["role"], role)
            self.assertEqual(repo["source"], str(path))
            self.assertEqual(repo["destination"], str(self.destination / relative))
            self.assertEqual(repo["branch"], "main")
            self.assertEqual(repo["head_sha"], self.git(path, "rev-parse", "HEAD"))
            self.assertEqual(repo["start_ref"], BASE)
            self.assertEqual(repo["start_sha"], self.git(path, "rev-parse", BASE))
            self.assertEqual(
                repo["changes"], {"staged": False, "unstaged": False, "untracked": False}
            )
        self.assertFalse(self.tasks.exists())

    def test_multiple_edits_and_dependencies(self) -> None:
        for name in (COMMON, OPERATION):
            self.init_repo(self.core.with_name(name))
        for flag, role in (("--edit", "edit"), ("--depend", "dependency")):
            with self.subTest(flag=flag):
                report = self.plan(flag, COMMON, flag, OPERATION, task_id="add-posture-command")
                repos = self.repositories(report)
                self.assertEqual(
                    {name: repo["role"] for name, repo in repos.items()},
                    {CORE: "edit", COMMON: role, OPERATION: role, WORKFLOW: "workflow"},
                )

    def test_explicit_roots_and_branch_from_config(self) -> None:
        workspace = self.root / "other workspace"
        self.workspace.rename(workspace)
        tasks = self.root / "other tasks"
        tasks.mkdir()
        self.settings["development_branch"] = "stable"
        self.config.write_text(json.dumps(self.settings))
        for repo in (workspace / "src" / CORE, self.workflow):
            self.git(repo, "branch", "-m", "stable")
            self.git(repo, "update-ref", "refs/remotes/origin/stable", "HEAD")
            self.git(repo, "update-ref", "-d", BASE)
        report = self.plan("--workspace", workspace.name, "--tasks-root", tasks, status="WARN")
        self.assertEqual(report["workspace"], str(workspace))
        self.assertEqual(report["destination"], str(tasks / "core-001"))
        for repo in report["repositories"]:
            self.assertEqual(repo["start_ref"], "refs/remotes/origin/stable")
        self.assertEqual([issue["code"] for issue in report["warnings"]], ["unstaged"])

    def test_invalid_task_ids(self) -> None:
        for task_id in ("", "/tmp/x", "..", "../x", "x/y", "A", "1a", "a_b", "a--b", "a-", "x\n"):
            with self.subTest(task_id=task_id):
                self.blocked("invalid_task_id", task_id=task_id)
        self.blocked(
            "invalid_destination", task_id="x" * (os.pathconf(self.root, "PC_NAME_MAX") + 1)
        )

    def test_task_collisions_including_dangling_link(self) -> None:
        self.tasks.mkdir()
        (self.tasks / "existing").mkdir()
        (self.tasks / "file").touch()
        (self.tasks / "link").symlink_to(self.root)
        (self.tasks / "dangling").symlink_to(self.root / "missing")
        for task_id in ("existing", "file", "link", "dangling"):
            with self.subTest(task_id=task_id):
                self.blocked("destination_exists", task_id=task_id)

    def test_stale_registered_worktree_without_directory(self) -> None:
        path = self.destination / "kanata_ws/src" / CORE
        self.git(self.core, "worktree", "add", "--detach", path, self.base)
        self.destination.rename(self.root / "moved")
        self.assertFalse(self.destination.exists())
        self.assertIn(str(path), self.git(self.core, "worktree", "list", "--porcelain"))
        self.blocked("worktree_conflict")
        self.plan(task_id="core-001-more")

    def test_unknown_missing_and_duplicate_selections(self) -> None:
        self.blocked("unknown_repository", "--edit", "other")
        self.blocked("missing_repository", "--depend", COMMON)
        self.blocked("missing_repository", "--edit", OPERATION)
        for args in (
            ("--edit", CORE),
            ("--depend", CORE),
            ("--edit", WORKFLOW),
            ("--depend", COMMON, "--depend", COMMON),
        ):
            with self.subTest(args=args):
                self.blocked("duplicate_repository", *args)

    def test_same_git_repository_through_two_worktrees(self) -> None:
        self.git(self.core, "worktree", "add", "--detach", self.core.with_name(COMMON), self.base)
        self.blocked("duplicate_repository", "--depend", COMMON)

    def test_invalid_config_and_duplicate_origin(self) -> None:
        self.config.write_text("{")
        self.blocked("invalid_config")
        common, core, _ = self.settings["repositories"]
        common["github_repository"] = core["github_repository"].lower()
        self.config.write_text(json.dumps(self.settings))
        self.blocked("duplicate_repository", "--depend", COMMON)
        core["path"] = "src/../../outside"
        self.config.write_text(json.dumps(self.settings))
        self.blocked("invalid_config")

    def test_non_repository_and_parent_git_root(self) -> None:
        other = self.core.with_name(COMMON)
        other.mkdir()
        self.blocked("git_failed", "--depend", COMMON)
        self.git(self.root, "init", "--initial-branch=main", self.workspace)
        self.blocked("wrong_git_root", "--depend", COMMON)

    def test_https_ssh_and_redacted_origin_errors(self) -> None:
        slug = f"{self.owner}/{CORE}"
        for url in (
            f"git@github.com:{slug}.git",
            f"ssh://git@github.com:22/{slug}",
            f"https://user:SECRET@github.com/{slug.lower()}.git",
        ):
            self.git(self.core, "remote", "set-url", "origin", url)
            self.assertNotIn("SECRET", str(self.plan()))
        for url in (
            f"https://user:SECRET@github.com/other/{CORE}",
            f"https://github.com.evil/{slug}",
            f"https://github.com@evil.invalid/{slug}",
            f"https://evil.invalid?@github.com/{slug}",
            f"git@github.com:{slug}-copy.git",
        ):
            self.git(self.core, "remote", "set-url", "origin", url)
            self.assertNotIn("SECRET", str(self.blocked("wrong_origin")))
        self.git(self.workflow, "remote", "set-url", "origin", f"https://github.com/{slug}")
        self.assertIn(WORKFLOW, {e["repository"] for e in self.blocked("wrong_origin")["errors"]})

    def test_effective_origin_and_missing_remote(self) -> None:
        self.git(
            self.core,
            "config",
            "url.https://SECRET@other.invalid/.insteadOf",
            "https://github.com/",
        )
        result = self.invoke("--id", "core-issue-12", "--edit", CORE)
        self.assertEqual(result.returncode, 1)
        self.assertIn("wrong_origin", result.stdout)
        self.assertNotIn("SECRET", result.stdout + result.stderr)
        self.git(self.core, "remote", "remove", "origin")
        self.blocked("git_failed")

    def test_start_sha_is_independent_of_local_branch_and_head(self) -> None:
        self.git(self.core, "commit", "--allow-empty", "-m", "test: advance main")
        self.git(self.core, "switch", "-c", "developer")
        self.git(self.core, "commit", "--allow-empty", "-m", "test: advance developer")
        report = self.plan(status="WARN")
        repo = self.repositories(report)[CORE]
        self.assertEqual(repo["branch"], "developer")
        self.assertEqual(repo["head_sha"], self.git(self.core, "rev-parse", "HEAD"))
        self.assertNotEqual(repo["head_sha"], self.base)
        self.assertEqual(repo["start_sha"], self.base)
        self.assertEqual({w["code"] for w in report["warnings"]}, {"other_branch", "local_differs"})
        self.git(self.core, "switch", "--detach", self.base)
        report = self.plan(status="WARN")
        self.assertIsNone(self.repositories(report)[CORE]["branch"])
        self.assertIn("detached_head", {w["code"] for w in report["warnings"]})

    def test_missing_exact_remote_ref_never_falls_back(self) -> None:
        for repo in (self.core, self.workflow):
            self.git(repo, "update-ref", "-d", BASE)
            self.git(repo, "tag", BASE, "HEAD")
        report = self.blocked("missing_start_ref")
        self.assertEqual({e["repository"] for e in report["errors"]}, {CORE, WORKFLOW})
        for repo in report["repositories"]:
            self.assertIsNone(repo["start_sha"])

    def test_dirty_changes_preserved_and_repeatable(self) -> None:
        self.init_repo(self.core.with_name(COMMON))
        package = self.core / PACKAGE
        package.write_text("staged\n")
        self.git(self.core, "add", PACKAGE)
        package.write_text("unstaged\n")
        (self.core / "notes\nprivate").write_bytes(b"\xff")
        # 内容が同じでも時刻が変わると通常の status は index を更新し得る。
        os.utime(self.workflow / "README.md", (1, 1))
        report = self.plan("--depend", COMMON, status="WARN")
        self.assertEqual(report, self.plan("--depend", COMMON, status="WARN"))
        self.assertEqual(
            {(w["repository"], w["code"]) for w in report["warnings"]},
            {(CORE, "staged"), (CORE, "unstaged"), (CORE, "untracked")},
        )
        self.assertEqual(
            self.repositories(report)[CORE]["changes"],
            {"staged": True, "unstaged": True, "untracked": True},
        )

    def test_required_paths_are_literal_files_at_start(self) -> None:
        (self.core / PACKAGE).unlink()
        report = self.blocked(
            "missing_required_file",
            "--require-path",
            f"{CORE}:{PACKAGE}",
            "--require-path",
            f"{WORKFLOW}:AGENTS-missing",
        )
        self.assertEqual([e["repository"] for e in report["errors"]], [WORKFLOW])
        self.assertIn("AGENTS-missing", report["errors"][0]["message"])
        self.plan(
            "--require-path",
            f"{CORE}:{PACKAGE}",
            "--require-path",
            f"{WORKFLOW}:README.md",
            status="WARN",
        )
        for path in ("missing", "control", "*.md", "control/*/package.xml"):
            with self.subTest(path=path):
                self.blocked("missing_required_file", "--require-path", f"{CORE}:{path}")

    def test_required_file_only_in_original_checkout(self) -> None:
        (self.core / "local").write_text("private")
        for state in ("untracked", "staged", "committed"):
            with self.subTest(state=state):
                if state == "staged":
                    self.git(self.core, "add", "local")
                if state == "committed":
                    self.git(self.core, "commit", "-m", "test: local file")
                self.blocked("local_only_file", "--require-path", f"{CORE}:local")

    def test_invalid_required_paths(self) -> None:
        for value in ("", "file", ":p", "other:p", f"{COMMON}:README.md"):
            self.blocked("invalid_required_path", "--require-path", value)
        for path in ("", "/file", "../file", "a/../b", "./a", "a//b", "x/", "C:/file", "..\\file"):
            with self.subTest(path=path):
                self.blocked("invalid_required_path", "--require-path", f"{CORE}:{path}")

    def test_invalid_roots_and_symlink_ancestors(self) -> None:
        link = self.root / "alias"
        link.symlink_to(self.root)
        self.tasks.symlink_to(self.root / "absent")
        for path in (
            "",
            self.tasks,
            link / "parent" / "tasks",
            self.root / "absent/../alias",
            "/" + str(self.core),
            self.core,
            self.workflow,
            self.workspace / "src",
            self.config / "tasks",
        ):
            with self.subTest(path=path):
                self.blocked("invalid_destination", "--tasks-root", path)
        self.tasks.unlink()
        self.blocked("invalid_workspace", "--workspace", link / "kanata_ws")
        self.core.with_name(COMMON).symlink_to(self.core)
        self.blocked("invalid_source", "--depend", COMMON)

    def test_split_index_is_not_refreshed(self) -> None:
        self.git(self.core, "update-index", "--split-index")
        shared = next((self.core / ".git").glob("sharedindex.*"))
        os.utime(shared, (1, 1))
        self.blocked("split_index")

    def sparse_checkout(self, *, sparse_index: bool = True) -> Path:
        visible = self.core / "visible/file"
        visible.parent.mkdir()
        visible.write_text("base")
        self.git(self.core, "add", "visible")
        self.git(self.core, "commit", "-m", "test: add visible directory")
        self.git(self.core, "update-ref", BASE, "HEAD")
        option = "--sparse-index" if sparse_index else "--no-sparse-index"
        self.git(self.core, "sparse-checkout", "init", "--cone", option)
        self.git(self.core, "sparse-checkout", "set", "visible")
        self.assertFalse((self.core / PACKAGE).exists())
        self.assertEqual(b"sdir" in (self.core / ".git/index").read_bytes(), sparse_index)
        # 既存 tree の時刻だけを更新する書き込みも snapshot で検出する。
        for obj in (self.core / ".git/objects").glob("??/*"):
            os.utime(obj, (1, 1))
        return visible

    def test_sparse_index_clean(self) -> None:
        self.sparse_checkout()
        self.blocked("sparse_index")

    def test_sparse_index_staged(self) -> None:
        self.sparse_checkout().write_text("changed")
        self.git(self.core, "add", "visible/file")
        self.blocked("sparse_index")

    def test_sparse_index_parallel(self) -> None:
        self.sparse_checkout()
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: self.blocked("sparse_index"), range(3)))

    def test_sparse_index_with_settings_disabled(self) -> None:
        self.sparse_checkout()
        for key in ("index.sparse", "core.sparseCheckout", "core.sparseCheckoutCone"):
            self.git(self.core, "config", "--worktree", key, "false")
        self.assertIn(b"sdir", (self.core / ".git/index").read_bytes())
        self.blocked("sparse_index")

    def test_sparse_index_v4_with_settings_disabled(self) -> None:
        self.git(self.core, "update-index", "--index-version=4")
        self.git(self.core, "config", "index.version", "4")
        self.sparse_checkout()
        self.git(self.core, "config", "--worktree", "index.sparse", "false")
        version = (self.core / ".git/index").read_bytes()[4:8]
        self.assertEqual(int.from_bytes(version, "big"), 4)
        self.blocked("sparse_index")

    def test_sparse_checkout_with_full_index(self) -> None:
        self.sparse_checkout(sparse_index=False)
        report = self.plan(status="WARN")
        self.assertEqual([w["code"] for w in report["warnings"]], ["skip_worktree"])
        self.assertIsNone(self.repositories(report)[CORE]["changes"]["unstaged"])

    def test_sparse_index_enabled_before_conversion(self) -> None:
        self.sparse_checkout(sparse_index=False)
        self.git(self.core, "config", "--worktree", "index.sparse", "true")
        self.blocked("sparse_index")

    def test_full_index_with_sparse_signature_in_names(self) -> None:
        for name in ("sdir", "mysdir", "sdir.txt", "日本語.txt"):
            (self.core / name).write_text("ordinary file")
        self.git(self.core, "add", ".")
        self.git(self.core, "commit", "-m", "test: track ordinary names")
        self.git(self.core, "update-ref", BASE, "HEAD")
        self.plan()
        self.git(self.core, "update-index", "--index-version=4")
        self.plan()

    def test_external_filters_and_partial_clones(self) -> None:
        (self.core / ".gitattributes").write_text("README.md filter=custom\n")
        self.git(self.core, "config", "filter.custom.clean", "touch filter-ran && cat")
        # サイズだけで変更を判定できないよう、元と同じ長さにする。
        (self.core / "README.md").write_text("same length")
        os.utime(self.core / "README.md", (1, 1))
        self.blocked("external_filter")
        self.assertFalse((self.core / "filter-ran").exists())
        self.git(self.core, "config", "remote.origin.promisor", "true")
        self.blocked("partial_clone")

    def test_isolate_git_environment_and_allow_linked_checkout(self) -> None:
        original = self.root / "primary"
        self.core.rename(original)
        self.git(original, "worktree", "add", "--detach", self.core, self.base)
        self.env.update(
            GIT_DIR=str(original / ".git"),
            GIT_WORK_TREE=str(original),
            GIT_INDEX_FILE=str(self.root / "index"),
            GIT_TRACE=str(self.root / "trace"),
        )
        report = self.plan(status="WARN")
        self.assertEqual([w["code"] for w in report["warnings"]], ["detached_head"])
        self.assertEqual(self.repositories(report)[CORE]["start_sha"], self.base)

    def test_reject_tree_symlinks_and_respect_literal_paths(self) -> None:
        (self.core / "linked").symlink_to("README.md")
        (self.core / "name [1]").write_text("literal")
        self.git(self.core, "add", ".")
        self.git(self.core, "commit", "-m", "test: add file and link")
        self.git(self.core, "update-ref", BASE, "HEAD")
        self.blocked("missing_required_file", "--require-path", f"{CORE}:linked")
        self.plan("--require-path", f"{CORE}:name [1]")

    def test_unexpected_git_failure_is_not_a_clean_result(self) -> None:
        (self.core / ".git/index").write_bytes(b"invalid index")
        report = self.blocked("git_failed")
        self.assertIsNone(self.repositories(report)[CORE]["changes"])
        self.assertIn("ls-files", report["errors"][0]["message"])

    def test_missing_git_reports_errors_for_each_repository(self) -> None:
        self.env["PATH"] = str(self.root / "empty")
        report = self.blocked("git_failed")
        self.assertEqual({issue["repository"] for issue in report["errors"]}, {CORE, WORKFLOW})

    def test_special_filters_never_run(self) -> None:
        marker = self.core / "filter-ran"
        readme = self.core / "README.md"
        for driver, kind in (("custom=v1", "clean"), ("transcode=v2", "process")):
            with self.subTest(kind=kind):
                marker.unlink(missing_ok=True)
                (self.core / ".gitattributes").unlink(missing_ok=True)
                readme.write_text(CORE)
                self.git(self.core, "config", f"filter.{driver}.{kind}", "touch filter-ran && cat")
                self.plan()
                (self.core / ".gitattributes").write_text(f"README.md filter={driver}\n")
                readme.write_text("same length")
                os.utime(readme, (1, 1))
                try:
                    self.blocked("external_filter")
                finally:
                    self.assertFalse(marker.exists(), "external filter ran")

    def test_unneeded_filter_on_clean_checkout(self) -> None:
        self.git(self.core, "config", "filter.a=b.process", "touch filter-ran && cat")
        (self.core / ".gitattributes").write_text("README.md filter=a=b\n")
        self.plan(status="WARN")
        self.assertFalse((self.core / "filter-ran").exists())

    def test_filter_deletion_and_type_change(self) -> None:
        self.git(self.core, "config", "filter.test.clean", "touch filter-ran && cat")
        (self.core / ".gitattributes").write_text("README.md filter=test\n")
        readme = self.core / "README.md"
        readme.unlink()
        for kind in ("missing", "link"):
            with self.subTest(kind=kind):
                if kind == "link":
                    readme.symlink_to(PACKAGE)
                report = self.plan(status="WARN")
                self.assertTrue(self.repositories(report)[CORE]["changes"]["unstaged"])
                self.assertFalse((self.core / "filter-ran").exists())

    def test_filter_named_unspecified(self) -> None:
        self.git(self.core, "config", "filter.unspecified.clean", "touch filter-ran && cat")
        (self.core / "README.md").write_text("changed")
        report = self.plan(status="WARN")
        self.assertTrue(self.repositories(report)[CORE]["changes"]["unstaged"])
        (self.core / ".gitattributes").write_text("README.md filter=unspecified\n")
        self.blocked("external_filter")
        self.assertFalse((self.core / "filter-ran").exists())

    def test_working_tree_encoding(self) -> None:
        for encoding in ("ISO-8859-1", "UTF-16LE"):
            with self.subTest(encoding=encoding):
                name = "日本語.txt"
                (self.core / ".gitattributes").write_text(
                    f"*.txt working-tree-encoding={encoding}\n"
                )
                path = self.core / name
                path.write_bytes("café\n".encode(encoding))
                (self.core / "README.md").write_text(CORE)
                self.git(self.core, "add", ".")
                self.git(self.core, "commit", "-m", "test: store encoded text")
                self.git(self.core, "update-ref", BASE, "HEAD")
                path.write_bytes("café\n".encode("utf-8"))
                self.assertEqual(self.git(self.core, "show", f":{name}"), "café")
                self.assertTrue(self.git(self.core, "diff", "--name-only", "--", name))
                report = self.plan(status="WARN")
                self.assertIn("working_tree_encoding", [w["code"] for w in report["warnings"]])
                self.assertIsNone(self.repositories(report)[CORE]["changes"]["unstaged"])
                (self.core / "README.md").write_text("changed")
                report = self.plan(status="WARN")
                self.assertTrue(self.repositories(report)[CORE]["changes"]["unstaged"])

    def add_gitlink(self) -> Path:
        sub = self.core / "child"
        self.init_repo(sub)
        oid = self.git(sub, "rev-parse", "HEAD")
        self.git(self.core, "update-index", "--add", "--cacheinfo", "160000", oid, sub.name)
        self.git(self.core, "commit", "-m", "test: track gitlink")
        self.git(self.core, "update-ref", BASE, "HEAD")
        return sub

    def test_gitlink_deletion_and_type_change(self) -> None:
        sub = self.add_gitlink()
        sub.rename(self.root / "moved")
        for kind in ("missing", "file", "link"):
            with self.subTest(kind=kind):
                if kind == "file":
                    sub.write_text("replacement")
                if kind == "link":
                    sub.unlink()
                    sub.symlink_to(self.root / "moved")
                report = self.plan(status="WARN")
                self.assertTrue(self.repositories(report)[CORE]["changes"]["unstaged"])

    def test_gitlink_head_and_uninitialized(self) -> None:
        sub = self.add_gitlink()
        (sub / "README.md").write_text("out of scope")
        self.plan()
        self.git(sub, "commit", "--allow-empty", "-m", "test: advance submodule")
        with self.subTest(state="different"):
            report = self.plan(status="WARN")
            self.assertTrue(self.repositories(report)[CORE]["changes"]["unstaged"])
        sub.rename(self.root / "moved")
        sub.mkdir()
        with self.subTest(state="uninitialized"):
            report = self.plan(status="WARN")
            self.assertIn("submodule_head", [w["code"] for w in report["warnings"]])
            self.assertIsNone(self.repositories(report)[CORE]["changes"]["unstaged"])

    def test_intent_to_add(self) -> None:
        path = self.core / "intent"
        path.touch()
        self.git(self.core, "add", "-N", path)
        for content, staged in (("", False), ("content", False), ("", True)):
            with self.subTest(content=content, staged=staged):
                path.write_text(content)
                if staged:
                    (self.core / "real").touch()
                    self.git(self.core, "add", "real")
                report = self.plan(status="WARN")
                self.assertEqual(
                    self.repositories(report)[CORE]["changes"],
                    {"staged": staged, "unstaged": True, "untracked": False},
                )
        self.git(self.core, "add", "intent")
        report = self.plan(status="WARN")
        self.assertEqual(
            self.repositories(report)[CORE]["changes"],
            {"staged": True, "unstaged": False, "untracked": False},
        )

    def test_simultaneous_plans(self) -> None:
        before = snapshot(self.root)
        args = ("--id", "core-001", "--edit", CORE, "--json")
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.invoke(*args), range(3)))
        self.assertEqual(snapshot(self.root), before)
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "OK")
            self.assertEqual(result.stdout, results[0].stdout)

    def test_changes_during_inspection(self) -> None:
        # 対象の Git 呼び出しの直前・直後に、別の書き手の操作を挿入する。
        # ラッパー内の Git はすべて一時リポジトリを対象とする。
        driver = r"""
import os
from pathlib import Path
import runpy
import subprocess
import sys

script, event = sys.argv[1:3]
sys.argv = [script, *sys.argv[3:]]
module = runpy.run_path(script)
original = module["git"]
fired = False

def intercept(root, *args, **kwargs):
    global fired
    if fired or root.name != "kanata_core" or args[0] not in ("status", "ls-files"):
        return original(root, *args, **kwargs)
    fired = True
    def change(*cmd):
        subprocess.run(["git", "-C", root, "-c", "core.hooksPath=/dev/null", *cmd], check=True)
    if event == "split":
        change("update-index", "--split-index")
        for shared in (root / ".git").glob("sharedindex.*"):
            os.utime(shared, (1, 1))
    if event == "filter":
        change("config", "filter.late.clean", "touch filter-ran && cat")
        (root / ".gitattributes").write_text("README.md filter=late\n")
    output = original(root, *args, **kwargs)
    if event == "previous":
        workflow = root.parents[2] / "kanata_workflow"
        subprocess.run(["git", "-C", workflow, "update-ref", "refs/remotes/origin/main", "next"],
                       check=True)
    if event == "refs":
        change("update-ref", "refs/heads/main", "next")
        change("update-ref", "refs/remotes/origin/main", "next")
    return output

module["prepare_plan"].__globals__["git"] = intercept
code = module["main"]()
assert fired
sys.exit(code)
"""
        for event in ("split", "filter", "refs", "previous"):
            with self.subTest(event=event):
                if event == "previous":
                    self.git(self.workflow, "commit", "--allow-empty", "-m", "test: next")
                    self.git(self.workflow, "branch", "next")
                    self.git(self.workflow, "update-ref", "refs/heads/main", BASE)
                if event == "refs":
                    self.git(self.core, "commit", "--allow-empty", "-m", "test: next")
                    self.git(self.core, "branch", "next")
                    self.git(self.core, "update-ref", "refs/heads/main", self.base)
                if event == "filter":
                    (self.core / "README.md").write_text("same length")
                    os.utime(self.core / "README.md", (1, 1))
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        driver,
                        self.script,
                        event,
                        "plan",
                        "--id",
                        "race",
                        "--edit",
                        CORE,
                        "--require-path",
                        f"{CORE}:{PACKAGE}",
                        "--json",
                    ],
                    cwd=self.root,
                    env=self.env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                if event == "split":
                    shared = next((self.core / ".git").glob("sharedindex.*"))
                    modified = shared.stat().st_mtime
                    self.git(self.core, "update-index", "--no-split-index")
                    for path in (self.core / ".git").glob("sharedindex.*"):
                        path.unlink()
                    self.assertEqual(modified, 1, "plan touched the replacement index")
                if event == "filter":
                    ran = (self.core / "filter-ran").exists()
                    self.git(self.core, "config", "--unset", "filter.late.clean")
                    (self.core / ".gitattributes").unlink()
                    self.assertFalse(ran, "late filter executed")
                self.assertEqual(result.returncode, 1, result.stderr or result.stdout)
                doc = json.loads(result.stdout)
                self.assertEqual(doc["status"], "BLOCKED")
                self.assertFalse(doc["can_create"])
                self.assertIn("state_changed", [e["code"] for e in doc["errors"]])
                affected = WORKFLOW if event == "previous" else CORE
                self.assertIsNone(self.repositories(doc)[affected]["start_sha"])

    def during_dependency(self, change, code="state_changed") -> dict:
        """Change a previously inspected input while the last repository is checked."""
        common = self.core.with_name(COMMON)
        if not common.exists():
            self.init_repo(common)
        module = runpy.run_path(str(self.script))
        prepare = module["prepare_plan"]
        calls = []

        def intercept(root, *args, **kwargs):
            if root == common and args[0] == "ls-files" and not calls:
                change()
                calls.append(root)
            return module["git"](root, *args, **kwargs)

        args = Namespace(
            id=self.destination.name,
            workspace=str(self.workspace),
            tasks_root=str(self.tasks),
            edit=[CORE],
            depend=[COMMON],
            require_path=[f"{CORE}:{PACKAGE}"],
        )
        with patch.dict(os.environ, self.env, clear=True), patch.dict(
            prepare.__globals__, git=intercept
        ):
            report = prepare(args).report()
        self.assertEqual(calls, [common])
        self.assertEqual(report["status"], "BLOCKED")
        self.assertFalse(report["can_create"])
        self.assertIn(code, [e["code"] for e in report["errors"]], report["errors"])
        if code == "state_changed":
            self.assertIsNone(self.repositories(report)[CORE]["start_sha"])
        return report

    def test_late_destination(self) -> None:
        self.during_dependency(lambda: self.destination.mkdir(parents=True), "destination_exists")
        self.assertTrue(self.destination.is_dir())

    def test_late_worktree_conflict(self) -> None:
        def register():
            self.git(self.core, "worktree", "add", "--detach", self.destination, self.base)

        self.during_dependency(register, "worktree_conflict")
        self.assertTrue((self.destination / ".git").is_file())

    def test_late_worktree_registration_without_directory(self) -> None:
        def move():
            self.git(self.core, "worktree", "add", "--detach", self.destination, self.base)
            self.destination.rename(self.root / "moved")

        self.during_dependency(move, "worktree_conflict")
        self.assertFalse(self.destination.exists())
        self.assertIn(str(self.destination), self.git(self.core, "worktree", "list", "--porcelain"))

    def test_late_incomplete_registration(self) -> None:
        self.git(self.core, "worktree", "add", "--detach", self.root / "other", self.base)
        entry = self.core / ".git/worktrees/other/gitdir"
        self.during_dependency(entry.unlink, "unreadable_worktrees")

    def test_late_candidate_changes(self) -> None:
        original = self.config.read_bytes()
        for event in ("branch", "slug", "invalid", "missing"):
            with self.subTest(event=event):
                self.config.write_bytes(original)
                updated = json.loads(self.config.read_text())
                if event == "branch":
                    updated["development_branch"] = "next"
                if event == "slug":
                    entry = next(e for e in updated["repositories"] if e["name"] == CORE)
                    entry["github_repository"] += "-new"
                data = "{" if event == "invalid" else json.dumps(updated)
                change = (
                    self.config.unlink
                    if event == "missing"
                    else lambda: self.config.write_text(data)
                )
                report = self.during_dependency(change)
                self.assertTrue(all(r["start_sha"] is None for r in report["repositories"]))

    def test_late_filter_attributes(self) -> None:
        info = self.core / ".git/info"
        info.mkdir(exist_ok=True)
        self.git(self.core, "config", "filter.late.clean", "touch filter-ran && cat")
        (self.core / "README.md").write_text("modified")
        self.during_dependency(lambda: (info / "attributes").write_text("README.md filter=late\n"))
        self.assertFalse((self.core / "filter-ran").exists())

    def test_late_unreadable_attributes(self) -> None:
        attributes = self.core / ".git/info/attributes"
        attributes.parent.mkdir(exist_ok=True)
        report = self.during_dependency(
            lambda: attributes.symlink_to(attributes.name), "git_failed"
        )
        self.assertIn("check-attr", report["errors"][0]["message"])
        self.assertIsNone(self.repositories(report)[CORE]["start_sha"])

    def test_late_unreadable_start_objects(self) -> None:
        blob = self.git(self.core, "rev-parse", f"{BASE}:{PACKAGE}")
        self.git(self.core, "rm", PACKAGE)
        self.git(self.core, "commit", "-m", "test: separate HEAD from start")
        for kind, oid in (("commit", self.base), ("blob", blob)):
            with self.subTest(kind=kind):
                path = self.core / ".git/objects" / oid[:2] / oid[2:]
                moved = self.root / kind
                try:
                    self.during_dependency(lambda: path.rename(moved))
                finally:
                    moved.rename(path)

    def test_required_blob_readability(self) -> None:
        blob = self.git(self.core, "rev-parse", f"{BASE}:{PACKAGE}")
        path = self.core / ".git/objects" / blob[:2] / blob[2:]
        self.git(self.core, "rm", PACKAGE)
        self.git(self.core, "commit", "-m", "test: remove local copy")
        self.plan("--require-path", f"{CORE}:{PACKAGE}", status="WARN")
        path.chmod(0)
        try:
            if not os.access(path, os.R_OK):
                with self.subTest(blob="permission"):
                    self.blocked("unreadable_blob", "--require-path", f"{CORE}:{PACKAGE}")
        finally:
            path.chmod(0o444)
        path.unlink()
        report = self.blocked("unreadable_blob", "--require-path", f"{CORE}:{PACKAGE}")
        self.assertIn(PACKAGE, report["errors"][0]["message"])
        self.assertEqual(report["errors"][0]["repository"], CORE)
        self.assertIsNone(self.repositories(report)[CORE]["start_sha"])
        self.assertEqual(
            self.repositories(report)[WORKFLOW]["start_sha"],
            self.git(self.workflow, "rev-parse", BASE),
        )

    def test_start_must_be_a_direct_commit(self) -> None:
        self.git(self.core, "symbolic-ref", "refs/remotes/origin/HEAD", BASE)
        self.git(
            self.core,
            "config",
            "remote.origin.fetch",
            "+refs/heads/elsewhere:refs/remotes/origin/main",
        )
        self.plan()
        self.git(self.core, "symbolic-ref", BASE, "refs/heads/main")
        report = self.blocked("indirect_start_ref")
        self.assertIsNone(self.repositories(report)[CORE]["start_sha"])

    def test_system_config_rewrites_origin(self) -> None:
        system = self.root / "system config"
        system.write_text(
            '[url "https://DUMMY_SECRET@other.invalid/"]\n insteadOf = https://github.com/\n'
        )
        self.env.pop("GIT_CONFIG_NOSYSTEM")
        self.env["GIT_CONFIG_SYSTEM"] = str(system)
        self.assertIn("other.invalid", self.git(self.core, "remote", "get-url", "origin"))
        self.assertNotIn("DUMMY_SECRET", str(self.blocked("wrong_origin")))

    def test_command_scope_configuration_is_not_silently_ignored(self) -> None:
        self.env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="url.https://other.invalid/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
        )
        self.blocked("unsupported_git_config")

    def test_effective_partial_clone_settings(self) -> None:
        key = "remote.origin.promisor"
        self.git(self.core, "config", key, "true")
        self.blocked("partial_clone")
        self.git(self.core, "config", "--add", key, "false")
        self.blocked("partial_clone")
        self.git(self.core, "config", "--unset-all", key)
        self.git(self.core, "config", "remote.origin.partialclonefilter", "blob:none")
        self.blocked("partial_clone")
        self.git(self.core, "config", "--unset", "remote.origin.partialclonefilter")
        self.git(self.core, "config", "extensions.partialClone", "origin")
        self.blocked("partial_clone")

    def test_partial_clone_filter_only(self) -> None:
        self.git(self.core, "config", "remote.other.partialclonefilter", "blob:none")
        self.blocked("partial_clone")

    def test_partial_clone_repeated_promisor(self) -> None:
        key = "remote.origin.promisor"
        self.plan()
        self.git(self.core, "config", key, "false")
        self.plan()
        self.git(self.core, "config", "--add", key, "true")
        self.git(self.core, "config", "--add", key, "false")
        self.blocked("partial_clone")

    def test_partial_clone_empty_filter(self) -> None:
        self.git(self.core, "config", "remote.other.partialclonefilter", "")
        self.blocked("partial_clone")

    def test_unreadable_worktree_registrations(self) -> None:
        linked = self.root / "other"
        self.git(self.core, "worktree", "add", "--detach", linked, self.base)
        directory = self.core / ".git/worktrees"
        gitdir = next(directory.glob("*/gitdir"))
        for path in (directory, gitdir):
            with self.subTest(path=path.name):
                mode = path.stat().st_mode
                path.chmod(0)
                try:
                    if not os.access(path, os.R_OK):
                        self.blocked("unreadable_worktrees")
                finally:
                    path.chmod(mode)
        gitdir.unlink()
        self.blocked("unreadable_worktrees")

    def test_linked_source_checks_common_worktrees(self) -> None:
        primary = self.root / "primary"
        self.core.rename(primary)
        self.git(primary, "worktree", "add", "--detach", self.core, self.base)
        self.git(primary, "worktree", "add", "--detach", self.root / "another", self.base)
        (primary / ".git/worktrees/another/gitdir").write_text("")
        self.blocked("unreadable_worktrees")

    def test_destination_permissions_and_byte_limits(self) -> None:
        self.tasks.mkdir()
        for mode in (0o555, 0o666):
            self.tasks.chmod(mode)
            try:
                if not os.access(self.tasks, os.W_OK | os.X_OK):
                    with self.subTest(mode=mode):
                        self.blocked("invalid_destination")
            finally:
                self.tasks.chmod(0o755)
        limit = os.pathconf(self.tasks, "PC_NAME_MAX")
        for name in ("a" * (limit + 1), "あ" * (limit // 3 + 1)):
            with self.subTest(length=len(os.fsencode(name))):
                self.blocked("invalid_destination", "--tasks-root", self.tasks / "absent" / name)
        self.plan("--tasks-root", self.tasks / "日本語 タスク" / "未作成")

    def test_hidden_index_flags(self) -> None:
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.git(self.core, "update-index", f"--{flag}", "README.md")
                (self.core / "README.md").write_text("invisible")
                report = self.plan(status="WARN")
                self.assertIn(flag.replace("-", "_"), {w["code"] for w in report["warnings"]})
                self.assertIsNone(self.repositories(report)[CORE]["changes"]["unstaged"])
                result = self.invoke("--id", "check", "--edit", CORE)
                self.assertIn("未ステージの変更  未確認", result.stdout)
                self.git(self.core, "update-index", f"--no-{flag}", "README.md")
                (self.core / "README.md").write_text(CORE)

    def test_utf8_output_and_invalid_branch_bytes(self) -> None:
        self.env["PYTHONIOENCODING"] = "ascii"
        for branch, expected in (("main", "OK"), ("開発", "WARN"), ("bad-\udcff", "BLOCKED")):
            with self.subTest(branch=repr(branch)):
                if branch != "main":
                    self.git(self.core, "branch", "-m", branch)
                if expected == "BLOCKED":
                    self.env.pop("PYTHONIOENCODING")
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        self.script,
                        "plan",
                        "--id",
                        "check",
                        "--edit",
                        CORE,
                        "--tasks-root",
                        "テスト 先",
                        "--json",
                    ],
                    cwd=self.root,
                    env=self.env,
                    capture_output=True,
                    check=False,
                )
                doc = json.loads(result.stdout.decode("utf-8", errors="strict"))
                self.assertEqual(result.returncode, int(expected == "BLOCKED"), result.stderr)
                self.assertEqual(doc["status"], expected)
                self.assertEqual(doc["can_create"], expected != "BLOCKED")
                self.assertIn("テスト 先", doc["destination"])
                if expected == "BLOCKED":
                    self.assertIn("invalid_encoding", {e["code"] for e in doc["errors"]})
                else:
                    self.assertEqual(self.repositories(doc)[CORE]["branch"], branch)

    def test_invalid_arguments_are_redacted(self) -> None:
        url = "https://dummy:DUMMY_SECRET@other.invalid/abc"
        for flag in (
            "--id",
            "--workspace",
            "--tasks-root",
            "--edit",
            "--depend",
            "--require-path",
            "--bogus",
        ):
            for mode in ((), ("--json",)):
                with self.subTest(flag=flag, mode=mode):
                    args = [] if flag == "--id" else ["--id", "check"]
                    result = self.invoke(*args, "--edit", CORE, flag, url, *mode)
                    self.assertNotIn("DUMMY_SECRET", result.stdout + result.stderr)
                    self.assertEqual(result.returncode, 2 if flag == "--bogus" else 1)
                    if mode and flag != "--bogus":
                        self.assertFalse(json.loads(result.stdout)["can_create"])

    def test_detached_named_branch_and_detached_head(self) -> None:
        self.git(self.core, "switch", "-c", "(detached)")
        report = self.plan(status="WARN")
        self.assertEqual(self.repositories(report)[CORE]["branch"], "(detached)")
        self.assertEqual([w["code"] for w in report["warnings"]], ["other_branch"])
        self.git(self.core, "switch", "--detach")
        report = self.plan(status="WARN")
        self.assertIsNone(self.repositories(report)[CORE]["branch"])
        self.assertEqual([w["code"] for w in report["warnings"]], ["detached_head"])

    def test_symbolic_ref_failure_is_not_detached(self) -> None:
        runner = self.root / "git"
        runner.write_text(
            "#!/usr/bin/env bash\n"
            'for arg do if [ "$arg" = symbolic-ref ]; then echo DUMMY_SECRET >&2; exit 128; fi; done\n'
            'exec "$REAL_GIT" "$@"\n'
        )
        runner.chmod(0o755)
        self.env["REAL_GIT"] = shutil.which("git")
        self.env["PATH"] = os.pathsep.join((str(self.root), self.env["PATH"]))
        report = self.blocked("git_failed")
        self.assertEqual({e["repository"] for e in report["errors"]}, {WORKFLOW, CORE})
        for error in report["errors"]:
            self.assertIn("git symbolic-ref ", error["message"])
        self.assertNotIn("DUMMY_SECRET", str(report))
        self.assertNotIn("detached_head", str(report))

    def test_timeout_reaps_git(self) -> None:
        runner = self.root / "git"
        runner.write_text("#!/bin/sh\necho $$ >> git-pids\nexec /bin/sleep 0.6\n")
        runner.chmod(0o755)
        self.env["PATH"] = str(self.root)
        driver = """
import runpy, sys
module = runpy.run_path(sys.argv.pop(1))
module['prepare_plan'].__globals__['GIT_TIMEOUT_SECONDS'] = 0.1
sys.exit(module['main']())
"""
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                driver,
                self.script,
                "plan",
                "--id",
                "check",
                "--edit",
                CORE,
                "--json",
            ],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        doc = json.loads(result.stdout)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(doc["status"], "BLOCKED")
        self.assertFalse(doc["can_create"])
        self.assertEqual({e["code"] for e in doc["errors"]}, {"git_timeout"})
        pids = (self.root / "git-pids").read_text().splitlines()
        self.assertEqual(len(pids), 2)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid), 0)

    def test_repeated_options(self) -> None:
        for flag, value in (
            ("--id", "check"),
            ("--workspace", self.workspace),
            ("--tasks-root", self.tasks),
        ):
            with self.subTest(flag=flag):
                args = [] if flag == "--id" else ["--id", "check"]
                result = self.invoke(
                    *args, "--edit", CORE, flag, value, f"{flag}={value}", "--json"
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
        report = self.plan(
            "--require-path",
            f"{CORE}:{PACKAGE}",
            "--require-path",
            f"{CORE}:{PACKAGE}",
            "--require-path",
            f"{CORE}:README.md",
        )
        checks = self.repositories(report)[CORE]["checks"]
        self.assertEqual(checks.count(f"必須ファイル {PACKAGE}"), 1)
        self.assertIn("必須ファイル README.md", checks)

    def test_workspace_must_be_reachable_as_entered(self) -> None:
        self.blocked("invalid_workspace", "--workspace", "missing/../kanata_ws")
        self.plan("--workspace", "kanata_workflow/../kanata_ws")
        inaccessible = self.root / "no-search"
        inaccessible.mkdir(mode=0o600)
        try:
            if not os.access(inaccessible, os.X_OK):
                self.blocked("invalid_workspace", "--workspace", "no-search/../kanata_ws")
        finally:
            inaccessible.chmod(0o700)

    def test_invalid_bytes_in_resolved_destination(self) -> None:
        cwd = self.root / "bad-\udcff"
        cwd.mkdir()
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                self.script,
                "plan",
                "--id",
                "core-001",
                "--edit",
                CORE,
                "--tasks-root",
                "tasks",
                "--json",
            ],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout.decode("utf-8", errors="strict"))
        self.assertEqual(report["status"], "BLOCKED")
        self.assertFalse(report["can_create"])
        self.assertIn("invalid_encoding", {e["code"] for e in report["errors"]})

    def test_cli_syntax_and_japanese_output(self) -> None:
        for args in ((), ("--id", "x"), ("--edit", CORE), ("--id", "x", "--edit", CORE, "--bad")):
            result = self.invoke(*args, "--json")
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
        result = self.invoke("--id", "fix-screen-overlay", "--edit", CORE)
        self.assertEqual(result.returncode, 0, result.stderr)
        for value in (
            "fix-screen-overlay",
            str(self.workspace),
            str(self.tasks),
            CORE,
            WORKFLOW,
            "edit",
            "workflow",
            "HEAD",
            "origin/main",
            self.base[:8],
            "未確認",
            "変更していません",
            "OK",
        ):
            self.assertIn(value, result.stdout)


if __name__ == "__main__":
    unittest.main()
