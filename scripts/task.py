#!/usr/bin/env python3
"""Plan a KANATA task from local Git data without creating a worktree."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from contextlib import contextmanager
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys

WORKFLOW = Path(__file__).resolve().parents[1]
WORKFLOW_NAME = "kanata_workflow"
GIT_TIMEOUT_SECONDS = 30
OBJECT_ID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
CHANGE_LABELS = {
    "staged": "ステージ済みの変更",
    "unstaged": "未ステージの変更",
    "untracked": "未追跡ファイル",
}


@dataclass
class Repository:
    name: str
    role: str
    source: Path
    destination: Path
    start_ref: str
    branch: str | None = None
    head_sha: str | None = None
    start_sha: str | None = None
    changes: dict[str, bool | None] | None = None
    checks: list[str] = field(default_factory=list)

    def invalidate(self) -> None:
        self.start_sha = None
        self.changes = None
        self.checks.clear()


@dataclass
class Plan:
    task_id: str
    workspace: Path | None = None
    destination: Path | None = None
    repositories: list[Repository] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)

    def error(self, code: str, message: str, name: str | None = None) -> None:
        self.errors.append({"code": code, "message": message, "repository": name})

    def warn(self, code: str, message: str, name: str) -> None:
        self.warnings.append({"code": code, "message": message, "repository": name})

    @property
    def status(self) -> str:
        if self.errors:
            return "BLOCKED"
        return "WARN" if self.warnings else "OK"

    def report(self) -> dict:
        return dict(
            schema_version=1,
            status=self.status,
            can_create=not self.errors,
            remote_verified=False,
            **asdict(self),
        )


def checked_directory(value: str, *, must_exist: bool = False) -> Path:
    """Check each component before normalizing '..', including dangling links."""
    if not value or "://" in value:
        raise ValueError
    path = Path(value).expanduser().absolute()
    current = Path("/")
    for part in path.parts[1:]:
        if part == "..":
            if must_exist and not os.access(current, os.X_OK):
                raise ValueError
            current = current.parent
            continue
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            if must_exist:
                raise
            continue
        if not stat.S_ISDIR(mode):
            raise ValueError
    return current


def check_layout(plan: Plan, workspace: str, tasks_root: str) -> None:
    try:
        plan.workspace = checked_directory(workspace, must_exist=True)
        if plan.workspace == WORKFLOW:
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        plan.error(
            "invalid_workspace",
            "--workspace にリンクを含まない既存のワークスペースを指定してください。",
        )
        return
    if not plan.task_id:
        plan.error(
            "invalid_task_id",
            "--id は英小文字で始め、英小文字・数字のまとまりをハイフンで区切ってください。",
        )
        return
    try:
        root = checked_directory(tasks_root)
        destination = root / plan.task_id
        if ".git" in root.parts or any(
            destination.is_relative_to(p) for p in (plan.workspace, WORKFLOW)
        ):
            raise ValueError
        # 未作成の親の下では lstat だけで長すぎる名前を検出できない。
        parent = next(p for p in (root, *root.parents) if p.is_dir())
        if not os.access(parent, os.W_OK | os.X_OK):
            raise ValueError
        limit = os.pathconf(parent, "PC_NAME_MAX")
        if limit > 0 and any(
            len(os.fsencode(part)) > limit for part in destination.relative_to(parent).parts
        ):
            raise ValueError
        plan.destination = destination
        try:
            destination.lstat()
        except FileNotFoundError:
            return
    except (OSError, RuntimeError, ValueError):
        plan.error(
            "invalid_destination",
            "--tasks-root の配置先、リンク、親の書き込み・探索権限と各要素の長さを確認してください。",
        )
        return
    plan.error(
        "destination_exists", "配置先に既存の項目があります。別のタスクIDを指定してください。"
    )


def read_config() -> tuple[str, dict[str, str]]:
    """Use the same src/<name> layout as setup.py and the shared GitHub owner."""
    path = checked_directory(str(WORKFLOW / "config")) / "repositories.json"
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError
    config = json.loads(path.read_text(encoding="utf-8"))
    branch = config["development_branch"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]*", branch):
        raise ValueError
    candidates = {}
    owners = set()
    for entry in config["repositories"]:
        name = entry["name"]
        slug = entry["github_repository"]
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]*", name)
            or name in candidates
            or name == WORKFLOW_NAME
            or entry["path"] != f"src/{name}"
            or not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", slug)
        ):
            raise ValueError
        candidates[name] = slug.lower()
        owners.add(slug.split("/")[0].lower())
    if len(owners) != 1:
        raise ValueError
    candidates[WORKFLOW_NAME] = f"{owners.pop()}/{WORKFLOW_NAME}"
    return branch, candidates


def select_repositories(plan: Plan, args: argparse.Namespace, candidates: dict) -> dict[str, str]:
    roles = {WORKFLOW_NAME: "workflow"}
    selected = {candidates[WORKFLOW_NAME]}
    for role, names in (("edit", args.edit), ("dependency", args.depend)):
        for name in names:
            if name not in candidates:
                option = "--edit" if role == "edit" else "--depend"
                plan.error(
                    "unknown_repository", f"{option} に候補一覧のリポジトリ名を指定してください。"
                )
            elif candidates[name] in selected:
                plan.error(
                    "duplicate_repository", "同じリポジトリの指定を一つにまとめてください。", name
                )
            else:
                roles[name] = role
                selected.add(candidates[name])
    return roles


def required_files(plan: Plan, values: list[str], roles: dict) -> dict[str, list[str]]:
    files = {name: [] for name in roles}
    for value in values:
        name, _, path = value.partition(":")
        if (
            name not in roles
            or not path.isprintable()
            or ":" in path
            or "\\" in path
            or any(part in ("", ".", "..", ".git") for part in path.split("/"))
        ):
            plan.error(
                "invalid_required_path",
                "--require-path は選択済みリポジトリ名:相対ファイルパスの形式で指定してください。",
            )
        elif path not in files[name]:
            files[name].append(path)
    return files


class GitError(Exception):
    """Report the failed operation without echoing URLs or Git diagnostics."""


class Blocked(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def git(
    root: Path,
    *args: str,
    index_fd: int | None = None,
    data: bytes | None = None,
    discard: bool = False,
) -> str:
    # Git の設定ファイルの選択は維持し、作業場所・index・トレース先は継承しない。
    allowed = {
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CEILING_DIRECTORIES",
    }
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in allowed}
    env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TRACE2="0",
        GIT_TRACE2_EVENT="0",
        GIT_TRACE2_PERF="0",
        LC_ALL="C",
    )
    if index_fd is not None:
        env["GIT_INDEX_FILE"] = f"/proc/self/fd/{index_fd}"
    command = [
        "git",
        "--no-optional-locks",
        "--literal-pathspecs",
        "-C",
        root,
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        # 設定が検査後に変わっても通常 index を sparse 化させない。
        *(("-c", "index.sparse=false") if index_fd is not None else ()),
        *args,
    ]
    try:
        with subprocess.Popen(
            command,
            env=env,
            start_new_session=True,
            pass_fds=() if index_fd is None else (index_fd,),
            stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if discard else subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                output, error = process.communicate(data, timeout=GIT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise Blocked(
                    "git_timeout",
                    f"git {args[0]} が時間内に終了しませんでした。実行環境を確認してください。",
                ) from None
    except OSError:
        raise GitError(args[0]) from None
    if args[0] == "symbolic-ref" and process.returncode == 1 and not output and not error:
        return ""
    if process.returncode or error:
        raise GitError(args[0])
    return (output or b"").decode("utf-8").removesuffix("\n")


def origin_matches(url: str, expected: str) -> bool:
    prefix = (
        r"(?:https://(?:[^/@?#\\\s]+@)?github\.com(?::443)?/"
        r"|git@github\.com:|ssh://(?:git@)?github\.com(?::22)?/"
        r"|ssh://git@ssh\.github\.com:443/)"
    )
    return bool(re.fullmatch(prefix + re.escape(expected) + r"(?:\.git)?/?", url.lower()))


@dataclass
class GitState:
    origin: str
    config: dict[str, str]
    branch: str | None
    head: str
    refs: dict[str, tuple[str, str]]


def git_config(root: Path) -> dict[str, str]:
    """Read effective values across system, global, local and worktree scopes."""
    output = git(
        root,
        "config",
        "--includes",
        "--null",
        "--get-regexp",
        r"^(core\.(fsmonitor|filemode|symlinks)|index\.sparse|extensions\.partialclone|"
        r"remote\..+\.(promisor|partialclonefilter)|filter\..+\.(clean|process))$",
    )
    config = {}
    for record in output.split("\0"):
        if record:
            key, separator, value = record.partition("\n")
            value = value if separator else "true"
            # Git は一度登録した取得元を後続の promisor=false で取り消さない。
            # この判定だけは同一キーの全出現を、上書き前に確認する。
            if (
                (key == "extensions.partialclone" and value)
                or (key.endswith(".promisor") and enabled(value))
                or key.endswith(".partialclonefilter")
            ):
                raise Blocked(
                    "partial_clone",
                    "自動取得を避けるため、完全なローカルリポジトリを指定してください。",
                )
            config[key] = value
    return config


def enabled(value: str) -> bool:
    if value.lower() in ("", "off", "no", "false"):
        return False
    return not re.fullmatch(r"[+-]?0+", value)


def read_state(repo: Repository, branch: str) -> GitState:
    root = repo.source
    config = git_config(root)
    origin = git(root, "remote", "get-url", "origin")
    symbolic = git(root, "symbolic-ref", "--quiet", "HEAD")
    head = git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if not OBJECT_ID.fullmatch(head) or (symbolic and not symbolic.startswith("refs/heads/")):
        raise GitError("rev-parse (HEAD)")
    # 省略名解決によるタグへの代用を避け、間接参照は対象の参照だけで判定する。
    output = git(
        root,
        "for-each-ref",
        "--format=%(refname) %(objectname) %(symref)",
        f"refs/heads/{branch}",
        repo.start_ref,
    )
    refs = {}
    for line in output.split("\n"):
        if not line:
            continue
        ref, _, fields = line.partition(" ")
        sha, _, target = fields.partition(" ")
        if not OBJECT_ID.fullmatch(sha):
            raise GitError("for-each-ref")
        refs[ref] = (sha, target)
    return GitState(origin, config, symbolic.removeprefix("refs/heads/") or None, head, refs)


def check_start(plan: Plan, repo: Repository, branch: str, state: GitState) -> str | None:
    if repo.start_ref not in state.refs:
        plan.error(
            "missing_start_ref",
            f"{repo.start_ref} がありません。取得状況を確認してください。",
            repo.name,
        )
        return
    sha, target = state.refs[repo.start_ref]
    if target:
        plan.error(
            "indirect_start_ref",
            f"{repo.start_ref} が間接参照です。直接の追跡参照を確認してください。",
            repo.name,
        )
        return
    if git(repo.source, "cat-file", "-t", sha) != "commit":
        raise GitError("cat-file (開始コミット)")
    local = state.refs.get(f"refs/heads/{branch}")
    if not local or local[0] != sha:
        plan.warn(
            "local_differs",
            f"ローカルの {branch} が未作成か origin/{branch} と異なります。差分を確認してください。",
            repo.name,
        )
    return sha


def submodule_changed(path: Path, oid: str) -> bool | None:
    """Compare only the local HEAD. Never resolve a missing .git via the parent."""
    try:
        metadata = (path / ".git").lstat()
        if not (stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode)):
            return None
        if git(path, "rev-parse", "--show-toplevel") != str(path):
            return None
        head = git(path, "rev-parse", "--verify", "HEAD")
        return head != oid if OBJECT_ID.fullmatch(head) else None
    except (OSError, GitError, UnicodeError):
        return None


def compare_entry(
    path: Path, mode: str, oid: str, config: dict[str, str]
) -> tuple[bool | None, bool]:
    """Return the difference and whether it depends on raw regular-file contents."""
    try:
        checked_directory(str(path.parent), must_exist=True)
        info = path.lstat()
        if mode == "160000":
            if not stat.S_ISDIR(info.st_mode):
                return True, False
            return submodule_changed(path, oid), False
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256")
        digest.update(f"blob {info.st_size}\0".encode("ascii"))
        if stat.S_ISLNK(info.st_mode):
            if mode != "120000":
                return True, False
            digest.update(os.readlink(os.fsencode(path)))
        elif stat.S_ISREG(info.st_mode):
            if mode == "120000" and enabled(config.get("core.symlinks", "true")):
                return True, False
            executable = bool(info.st_mode & stat.S_IXUSR)
            if enabled(config.get("core.filemode", "true")) and executable != (mode == "100755"):
                return True, False
            with path.open("rb") as stream:
                while chunk := stream.read(128 * 1024):
                    digest.update(chunk)
        else:
            return True, False
        return digest.hexdigest() != oid, mode != "120000"
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return True, False


def read_attributes(root: Path, paths: bytes, fd: int) -> dict[tuple[str, str], str]:
    if not paths:
        return {}
    # --all は未指定属性を出力しないため、実在する名前 unspecified と区別できる。
    fields = git(root, "check-attr", "-z", "--stdin", "--all", index_fd=fd, data=paths).split("\0")
    if fields[-1] or (len(fields) - 1) % 3:
        raise GitError("check-attr")
    return {
        (name, key): value
        for name, key, value in zip(fields[::3], fields[1::3], fields[2::3])
        if key in ("filter", "working-tree-encoding")
    }


def staged_changes(root: Path, head: str, fd: int) -> tuple[bool, set[str]]:
    """Compare only HEAD and index. Include empty intent-to-add files in unstaged."""

    def diff(option: str) -> str:
        return git(
            root,
            "diff-index",
            "--cached",
            option,
            "--name-only",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            head,
            "--",
            index_fd=fd,
        )

    visible = diff("--ita-visible-in-index")
    if not visible:
        return False, set()
    staged = diff("--ita-invisible-in-index")
    return bool(staged), set(visible.split("\0")) - set(staged.split("\0"))


def check_status(
    plan: Plan, repo: Repository, branch: str, state: GitState, fd: int
) -> tuple[bytes, dict[tuple[str, str], str]]:
    # status や ls-files --modified は比較時に後から追加されたフィルターも起動する。
    # Git には index の列挙と HEAD との比較だけを任せる。
    records = git(
        repo.source,
        "ls-files",
        "-v",
        "--stage",
        "--cached",
        "--others",
        "--exclude-standard",
        "-z",
        index_fd=fd,
    )
    staged, intent = staged_changes(repo.source, state.head, fd)
    changed = False
    contents = {}
    untracked = False
    flags = set()
    for record in records.split("\0"):
        if not record:
            continue
        if record.startswith("? "):
            untracked = True
            continue
        metadata, _, name = record.partition("\t")
        fields = metadata.split()
        if not name or len(fields) != 4 or not OBJECT_ID.fullmatch(fields[2]):
            raise GitError("ls-files")
        tag, mode, oid, stage = fields
        if tag.islower():
            flags.add("assume-unchanged")
        if tag.upper() == "S":
            flags.add("skip-worktree")
        if tag.islower() or tag.upper() == "S":
            continue
        if stage != "0" or name in intent:
            changed = True
            continue
        different, raw = compare_entry(repo.source / name, mode, oid, state.config)
        if raw:
            contents[name] = different
        elif different is None:
            flags.add("submodule-head")
        elif different:
            changed = True
    paths = "".join(f"{name}\0" for name in contents).encode("utf-8")
    attributes = read_attributes(repo.source, paths, fd)
    for name, different in contents.items():
        driver = attributes.get((name, "filter"))
        if (
            different
            and driver
            and any(state.config.get(f"filter.{driver}.{kind}") for kind in ("clean", "process"))
        ):
            raise Blocked(
                "external_filter",
                "変更判定に外部フィルターが必要です。属性と Git 設定を確認してください。",
            )
        if attributes.get((name, "working-tree-encoding")) not in (None, "unset"):
            flags.add("working-tree-encoding")
        elif different:
            changed = True
    repo.branch = state.branch
    repo.head_sha = state.head
    if repo.branch is None:
        plan.warn(
            "detached_head",
            "元の HEAD はブランチに属していません。開始SHAを確認してください。",
            repo.name,
        )
    elif repo.branch != branch:
        plan.warn(
            "other_branch",
            f"元のブランチは {branch} 以外です。開始SHAを確認してください。",
            repo.name,
        )
    for flag in sorted(flags):
        reason = (
            "サブモジュールの HEAD を確認できない" if flag == "submodule-head" else f"{flag} がある"
        )
        plan.warn(
            flag.replace("-", "_"),
            f"{reason}ため一部の未ステージ変更は未確認です。対象を確認してください。",
            repo.name,
        )
    repo.changes = {
        "staged": staged,
        "unstaged": True if changed else (None if flags else False),
        "untracked": untracked,
    }
    for key, label in CHANGE_LABELS.items():
        if repo.changes[key]:
            plan.warn(
                key,
                f"{label}があります。タスクには引き継がれないため、必要な変更を確認してください。",
                repo.name,
            )

    return paths, attributes


def check_required_file(plan: Plan, repo: Repository, start: str, path: str) -> str | None:
    entry = git(repo.source, "ls-tree", "-z", start, "--", path)
    if entry.startswith(("100644 blob ", "100755 blob ")) and entry.endswith(f"\t{path}\0"):
        oid = entry.partition("\t")[0].split()[-1]
        if not OBJECT_ID.fullmatch(oid):
            raise GitError("ls-tree")
        try:
            git(repo.source, "cat-file", "blob", oid, discard=True)
        except GitError:
            plan.error(
                "unreadable_blob",
                f"{path} の内容をローカルで読めません。オブジェクトと権限を確認してください。",
                repo.name,
            )
            return
        repo.checks.append(f"必須ファイル {path}")
        return oid
    # 元の作業場所にしかない場合も、リンクをたどって外部のファイルを調べない。
    original = repo.source / path
    try:
        checked_directory(str(original.parent))
        local = stat.S_ISREG(original.lstat().st_mode)
    except (FileNotFoundError, ValueError):
        local = False
    if local:
        plan.error(
            "local_only_file",
            f"{path} は元の作業場所にだけあります。開始コミットへの反映を確認してください。",
            repo.name,
        )
    else:
        plan.error(
            "missing_required_file",
            f"{path} が通常ファイルとして見つかりません。指定を確認してください。",
            repo.name,
        )


def check_source(
    plan: Plan, repo: Repository, seen: set[tuple[int, int]]
) -> tuple[Path, Path] | None:
    """Check the worktree Git directory and shared repository identity."""
    root = repo.source
    try:
        checked_directory(str(root))
        if (root / ".git").is_symlink():
            raise ValueError
    except ValueError:
        plan.error(
            "invalid_source", "参照元のディレクトリと .git のリンクを確認してください。", repo.name
        )
        return None
    if not root.is_dir():
        plan.error("missing_repository", "指定リポジトリの配置を確認してください。", repo.name)
        return None
    if git(root, "rev-parse", "--show-toplevel") != str(root):
        plan.error(
            "wrong_git_root", "Git ルートが想定と異なります。配置を確認してください。", repo.name
        )
        return None
    common_dir = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    git_dir = Path(git(root, "rev-parse", "--absolute-git-dir"))
    if any(plan.destination.is_relative_to(p) for p in (common_dir, git_dir)):
        plan.error("invalid_destination", "Git 管理領域の外に配置先を指定してください。", repo.name)
        return None
    common = common_dir.stat()
    identity = (common.st_dev, common.st_ino)
    if identity in seen:
        plan.error(
            "duplicate_repository",
            "Git 管理領域を共有する指定があります。対象を確認してください。",
            repo.name,
        )
        return None
    seen.add(identity)
    repo.checks.append("Git ルートと管理領域")
    return git_dir, common_dir


def registered_paths(common: Path) -> set[Path]:
    directory = common / "worktrees"
    try:
        directory.lstat()
    except FileNotFoundError:
        return set()
    if directory.is_symlink():
        raise ValueError
    paths = set()
    for registration in directory.iterdir():
        gitdir = registration / "gitdir"
        if registration.is_symlink() or not stat.S_ISREG(gitdir.lstat().st_mode):
            raise ValueError
        target = Path(gitdir.read_bytes().decode("utf-8").removesuffix("\n"))
        if target.name != ".git":
            raise ValueError
        path = Path(os.path.abspath(registration / target)).parent
        if path in paths:
            raise ValueError
        paths.add(path)
    return paths


def check_worktrees(plan: Plan, repo: Repository, common: Path) -> None:
    """Include missing worktrees whose Git registration still reserves the path."""
    fields = git(repo.source, "worktree", "list", "--porcelain", "-z").split("\0")
    paths = [Path(f.removeprefix("worktree ")) for f in fields if f.startswith("worktree ")]
    if not paths or not all(p.is_absolute() for p in paths):
        raise GitError("worktree list")
    try:
        # 先頭はメインの作業場所。Git が読み飛ばした登録も独立に照合する。
        linked = registered_paths(common)
        if len(paths) != len(linked) + 1 or set(paths[1:]) != linked or repo.source not in paths:
            raise ValueError
    except (OSError, ValueError):
        raise Blocked(
            "unreadable_worktrees",
            "worktree 登録をすべて確認できません。管理領域と権限を確認してください。",
        ) from None
    if any(p.is_relative_to(plan.destination) or plan.destination.is_relative_to(p) for p in paths):
        raise Blocked(
            "worktree_conflict",
            "登録済み worktree と重なります。別の配置先を指定してください。",
        )


def check_sparse_index(data: bytes, state: GitState) -> None:
    """Reject sparse indexes before Git can expand them and write tree objects."""
    reason = "sparse index では Git オブジェクトが更新されるため、通常の index を指定してください。"
    if enabled(state.config.get("index.sparse", "false")):
        raise Blocked("sparse_index", reason)
    version = int.from_bytes(data[4:8], "big")
    if data.startswith(b"DIRC") and version not in (2, 3, 4):
        raise Blocked(
            "invalid_index", "判定できない index 形式です。通常の index を確認してください。"
        )
    if b"sdir" not in data:
        return
    # gitformat-index: v2～4 の必須拡張 sdir とファイル名を区別する。
    # 候補があるときだけ、固定長の stat 情報・OID・フラグとパスの末尾をたどる。
    hash_size = len(state.head) // 2
    offset = 12
    try:
        for _ in range(int.from_bytes(data[8:12], "big")):
            flags = offset + 40 + hash_size
            name = flags + (4 if data[flags] & 0x40 else 2)
            # v4 は圧縮パスの先頭に可変長整数、v2・v3 は末尾に 8 バイト境界のパディングがある。
            if version == 4:
                while data[name] & 0x80:
                    name += 1
                offset = data.index(b"\0", name + 1) + 1
            else:
                offset += ((data.index(b"\0", name) - offset) // 8 + 1) * 8
        while offset < len(data) - hash_size:
            if data[offset : offset + 4] == b"sdir":
                raise Blocked("sparse_index", reason)
            offset += 8 + int.from_bytes(data[offset + 4 : offset + 8], "big")
        if offset != len(data) - hash_size:
            raise ValueError
    except (IndexError, ValueError):
        raise Blocked(
            "invalid_index", "index の拡張を判定できません。形式を確認してください。"
        ) from None


@dataclass
class Inspection:
    repo: Repository
    state: GitState
    common: Path
    index: Path
    fd: int
    before: os.stat_result
    paths: bytes
    attributes: dict[tuple[str, str], str]
    blobs: dict[str, str] = field(default_factory=dict)


def check_repository(
    plan: Plan,
    repo: Repository,
    slug: str,
    branch: str,
    files: list[str],
    seen: set[tuple[int, int]],
    indexes: ExitStack,
) -> Inspection | None:
    directories = check_source(plan, repo, seen)
    if directories is None:
        return None
    git_dir, common = directories
    index = git_dir / "index"
    # Git の通常の index 更新はファイルの置換。検査した inode を固定し、
    # 差し替え後の分割 index を Git に開かせない。
    if not stat.S_ISREG(index.lstat().st_mode):
        raise Blocked("invalid_index", "通常ファイルの Git index を確認してください。")
    stream = indexes.enter_context(index.open("rb"))
    fd = stream.fileno()
    before = os.fstat(fd)
    if any(p.name.startswith("sharedindex.") for p in git_dir.iterdir()):
        raise Blocked(
            "split_index",
            "共有 index があるため検査できません。通常の index の環境を指定してください。",
        )
    if not os.path.samefile(f"/proc/self/fd/{fd}", index):
        raise Blocked("state_changed", "index が変化しました。再検査してください。")
    state = read_state(repo, branch)
    check_sparse_index(stream.read(), state)
    if origin_matches(state.origin, slug):
        repo.checks.append("origin")
    else:
        plan.error(
            "wrong_origin",
            f"origin の取得先が {slug} と一致しません。設定を確認してください。",
            repo.name,
        )
    check_worktrees(plan, repo, common)
    repo.checks.append("worktree 登録との重複なし")
    paths, attributes = check_status(plan, repo, branch, state, fd)
    inspected = Inspection(repo, state, common, index, fd, before, paths, attributes)
    start = check_start(plan, repo, branch, state)
    if start:
        for path in files:
            oid = check_required_file(plan, repo, start, path)
            if oid:
                inspected.blobs[path] = oid
        if len(inspected.blobs) == len(files):
            repo.start_sha = start
            repo.checks.append("開始コミット")
    return inspected


def recheck_repository(plan: Plan, inspected: Inspection, branch: str) -> None:
    repo = inspected.repo
    check_worktrees(plan, repo, inspected.common)
    current = read_state(repo, branch)
    after = inspected.index.lstat()
    if (
        not os.path.samestat(inspected.before, after)
        or inspected.before.st_ctime_ns != after.st_ctime_ns
        or inspected.state != current
        or inspected.attributes != read_attributes(repo.source, inspected.paths, inspected.fd)
    ):
        raise Blocked(
            "state_changed", "検査中に index・設定・参照・属性が変化しました。再検査してください。"
        )
    if repo.start_sha:
        target = "開始コミット"
        try:
            git(repo.source, "cat-file", "commit", repo.start_sha, discard=True)
            for path, oid in inspected.blobs.items():
                target = f"必須ファイル {path}"
                git(repo.source, "cat-file", "blob", oid, discard=True)
        except GitError:
            raise Blocked(
                "state_changed",
                f"{target} を再読込できません。ローカルのオブジェクトを確認してください。",
            ) from None


@contextmanager
def report_errors(plan: Plan, name: str):
    """Keep results from other repositories when one inspection is blocked."""
    try:
        yield
    except Blocked as error:
        plan.error(error.code, str(error), name)
    except UnicodeError:
        plan.error(
            "invalid_encoding",
            "Git の情報を UTF-8 として読めません。参照名とパスを確認してください。",
            name,
        )
    except GitError as error:
        plan.error(
            "git_failed",
            f"git {error} の検査に失敗しました。リポジトリと Git の設定を確認してください。",
            name,
        )
    except OSError:
        plan.error(
            "path_failed", "パスを検査できません。配置と読み取り権限を確認してください。", name
        )


def prepare_plan(args: argparse.Namespace) -> Plan:
    plan = Plan(args.id if re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", args.id) else "")
    try:
        for value in (
            str(WORKFLOW),
            args.id,
            args.workspace,
            args.tasks_root,
            *args.edit,
            *args.depend,
            *args.require_path,
        ):
            value.encode("utf-8")
        check_layout(plan, args.workspace, args.tasks_root)
        # 相対指定の解決時には引数に含まれない作業ディレクトリ名も加わる。
        for path in (plan.workspace, plan.destination):
            if path is not None:
                str(path).encode("utf-8")
    except UnicodeError:
        plan.workspace = plan.destination = None
        plan.error("invalid_encoding", "引数とパスには UTF-8 を使用してください。")
        return plan
    if (
        os.environ.get("GIT_CONFIG_COUNT", "0") not in ("", "0")
        or os.environ.get("GIT_CONFIG_PARAMETERS")
        or os.environ.get("GIT_CONFIG")
    ):
        plan.error(
            "unsupported_git_config",
            "コマンド単位の Git 設定は安全に継承できません。環境変数を確認してください。",
        )
        return plan
    if plan.errors:
        return plan
    try:
        branch, candidates = read_config()
    except (OSError, KeyError, ValueError, TypeError):
        plan.error(
            "invalid_config",
            "config/repositories.json の開発ブランチ、候補、パス、共通の所有者を確認してください。",
        )
        return plan
    roles = select_repositories(plan, args, candidates)
    files = required_files(plan, args.require_path, roles)
    seen = set()
    snapshots = []
    with ExitStack() as indexes:
        for name, role in roles.items():
            if role == "workflow":
                source = WORKFLOW
                destination = plan.destination / name
            else:
                source = plan.workspace / "src" / name
                destination = plan.destination / "kanata_ws/src" / name
            repo = Repository(name, role, source, destination, f"refs/remotes/origin/{branch}")
            plan.repositories.append(repo)
            with report_errors(plan, name):
                inspected = check_repository(
                    plan, repo, candidates[name], branch, files[name], seen, indexes
                )
                if inspected:
                    snapshots.append(inspected)

        # 全対象を調べた後、属性の再照合にも最初に固定した index を使う。
        for inspected in snapshots:
            with report_errors(plan, inspected.repo.name):
                try:
                    recheck_repository(plan, inspected, branch)
                except (OSError, UnicodeError, GitError, Blocked):
                    inspected.repo.invalidate()
                    raise

    try:
        current_branch, current = read_config()
        if current_branch != branch or any(current[name] != candidates[name] for name in roles):
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError):
        for repo in plan.repositories:
            repo.invalidate()
        plan.error(
            "state_changed",
            "候補一覧が変化したか読み取れません。設定を確認し、再検査してください。",
        )
    check_layout(plan, args.workspace, args.tasks_root)
    return plan


def show_plan(plan: Plan) -> None:
    print(f"タスクID  {plan.task_id}")
    print(f"元のワークスペース  {plan.workspace or '未確定'}")
    print(f"作成予定パス  {plan.destination or '未確定'}")
    for repo in plan.repositories:
        print(f"\n{repo.name} [{repo.role}]  {repo.source} → {repo.destination}")
        branch = repo.branch or ("detached HEAD" if repo.head_sha else "未確認")
        print(f"  元のブランチ  {branch}  HEAD {(repo.head_sha or '未確認')[:12]}")
        print(f"  開始予定  {repo.start_ref}  {(repo.start_sha or '未確認')[:12]} (detached HEAD)")
        if repo.changes is None:
            print("  未コミット変更  未確認")
        else:
            for key, label in CHANGE_LABELS.items():
                value = repo.changes[key]
                print(f"  {label}  {'未確認' if value is None else 'あり' if value else 'なし'}")
        if repo.checks:
            print("  [OK] " + "、".join(repo.checks))
    for label, issues in (("WARN", plan.warnings), ("BLOCKED", plan.errors)):
        for issue in issues:
            print(f"[{label}] {issue['repository'] or '計画'} ({issue['code']}) {issue['message']}")
    print("\nリモートの最新状態は未確認です。ファイルや Git の状態は変更していません。")
    print(f"最終判定  {plan.status}")


class TaskParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse 標準の診断には、誤入力された認証情報がそのまま含まれ得る。
        self.print_usage(sys.stderr)
        self.exit(
            2,
            "引数の形式と必須項目を確認してください。--id、--workspace、--tasks-root は各1回までです。\n",
        )


def main() -> int:
    parser = TaskParser(description="KANATA のタスク作成を計画します。")
    commands = parser.add_subparsers(required=True)
    plan = commands.add_parser(
        "plan", allow_abbrev=False, help="ローカルの状態を読み取り専用で検査します。"
    )
    plan.add_argument("--id", action="append", required=True, help="タスクID（例 core-001）")
    plan.add_argument("--edit", action="append", required=True, help="編集対象のリポジトリ名")
    plan.add_argument("--depend", action="append", default=[], help="参照するリポジトリ名")
    plan.add_argument(
        "--require-path",
        action="append",
        default=[],
        metavar="REPO:FILE",
        help="開始コミットに必要なファイル",
    )
    plan.add_argument("--workspace", action="append", help="元のワークスペース")
    plan.add_argument("--tasks-root", action="append", help="タスクの親ディレクトリ")
    plan.add_argument("--json", action="store_true", help="JSON で出力します。")
    args = parser.parse_args()
    if any(values and len(values) > 1 for values in (args.id, args.workspace, args.tasks_root)):
        plan.error("duplicate option")
    args.id = args.id[0]
    args.workspace = args.workspace[0] if args.workspace else str(WORKFLOW.parent / "kanata_ws")
    args.tasks_root = (
        args.tasks_root[0] if args.tasks_root else str(WORKFLOW.parent / "kanata_tasks")
    )
    result = prepare_plan(args)
    if args.json:
        output = json.dumps(result.report(), default=str, ensure_ascii=False, indent=2)
        sys.stdout.buffer.write((output + "\n").encode("utf-8"))
    else:
        show_plan(result)
    return int(bool(result.errors))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
