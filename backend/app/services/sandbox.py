from __future__ import annotations

import ast
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Literal, Optional
from urllib.parse import unquote

from app.schemas.ws import AutonomyMode, RiskLevel

WORKSPACE_ROOT = "/content/workspace"
DRIVE_ROOT = "/content/drive"
MAX_REMOTE_FILE_READ_BYTES = 512 * 1024  # 512 KiB

FileOperation = Literal["read", "write", "modify", "delete"]


class SandboxViolationError(ValueError):
    """Raised when a path escapes the allowed Colab sandbox or uses traversal tricks."""


@dataclass(frozen=True)
class SandboxDecision:
    allowed: bool
    canonical_path: str
    requires_approval: bool
    requires_drive_protection: bool
    risk_level: RiskLevel
    reason: str


def _is_within_root(canonical_path: str, root: str) -> bool:
    return canonical_path == root or canonical_path.startswith(f"{root}/")


def _fully_unquote(value: str, max_rounds: int = 5) -> str:
    current = value
    for _ in range(max_rounds):
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return current


def canonicalize_colab_path(raw_path: str) -> str:
    """
    Canonicalize a Colab POSIX path and reject null bytes, backslashes, URL-encoded
    traversals, and '..' segments that attempt to escape /content/workspace or /content/drive.
    """
    if not raw_path or not isinstance(raw_path, str):
        raise SandboxViolationError("Target path must be a non-empty string.")

    stripped = raw_path.strip()
    if not stripped:
        raise SandboxViolationError("Target path cannot be blank.")

    if "\x00" in stripped or "\r" in stripped or "\n" in stripped:
        raise SandboxViolationError("Target path contains forbidden control or null characters.")

    decoded = _fully_unquote(stripped)
    if "\x00" in decoded or "\r" in decoded or "\n" in decoded:
        raise SandboxViolationError("Encoded target path contains forbidden control characters.")

    if "\\" in stripped or "\\" in decoded:
        raise SandboxViolationError("Backslashes are forbidden in Colab POSIX paths.")

    for candidate in (stripped, decoded):
        segments = [seg for seg in candidate.split("/") if seg != ""]
        if any(seg == ".." for seg in segments):
            raise SandboxViolationError(
                f"Path traversal ('..') is strictly forbidden: {raw_path!r}"
            )

    if decoded.startswith("/"):
        combined = decoded
    else:
        combined = f"{WORKSPACE_ROOT}/{decoded}"

    canonical = posixpath.normpath(combined)
    if not canonical.startswith("/"):
        raise SandboxViolationError(f"Path could not be canonicalized safely: {raw_path!r}")

    if not (_is_within_root(canonical, WORKSPACE_ROOT) or _is_within_root(canonical, DRIVE_ROOT)):
        raise SandboxViolationError(
            f"Access denied outside allowed sandbox roots ({WORKSPACE_ROOT}, {DRIVE_ROOT}): {canonical}"
        )

    return canonical


def evaluate_path_access(
    raw_path: str,
    operation: FileOperation,
    autonomy_mode: AutonomyMode,
) -> SandboxDecision:
    """
    Enforce Colab workspace sandbox and Google Drive write protection:
      - Path traversal or paths outside /content/workspace and /content/drive raise SandboxViolationError.
      - Any write/modify/delete inside /content/drive ALWAYS requires manual approval
        (requires_drive_protection=True, risk_level='critical') even in 'autonomous' mode.
      - Operations inside /content/workspace follow the active autonomy_mode.
    """
    canonical = canonicalize_colab_path(raw_path)

    if _is_within_root(canonical, DRIVE_ROOT):
        if operation in ("write", "modify", "delete"):
            return SandboxDecision(
                allowed=True,
                canonical_path=canonical,
                requires_approval=True,
                requires_drive_protection=True,
                risk_level="critical",
                reason=(
                    f"Google Drive protection active: {operation} on '{canonical}' "
                    "ALWAYS requires manual Approve/Deny even in autonomous mode."
                ),
            )
        return SandboxDecision(
            allowed=True,
            canonical_path=canonical,
            requires_approval=(autonomy_mode == "approved"),
            requires_drive_protection=False,
            risk_level="low",
            reason=f"Read access inside Google Drive: {canonical}",
        )

    # Inside /content/workspace
    if operation == "read":
        return SandboxDecision(
            allowed=True,
            canonical_path=canonical,
            requires_approval=False,
            requires_drive_protection=False,
            risk_level="low",
            reason=f"Read access inside workspace sandbox: {canonical}",
        )

    if operation == "delete":
        return SandboxDecision(
            allowed=True,
            canonical_path=canonical,
            requires_approval=(autonomy_mode == "approved"),
            requires_drive_protection=False,
            risk_level="high",
            reason=f"Delete inside workspace sandbox: {canonical}",
        )

    return SandboxDecision(
        allowed=True,
        canonical_path=canonical,
        requires_approval=(autonomy_mode == "approved"),
        requires_drive_protection=False,
        risk_level="medium",
        reason=f"{operation.capitalize()} inside workspace sandbox: {canonical}",
    )


_DRIVE_LITERAL_RE = re.compile(r"/content/drive(?:[^\s'\"`]*)", re.IGNORECASE)
_SENSITIVE_SYSTEM_PATHS = (
    "/content/runtime_scripts",
    "/tmp/agent_last_activity.ts",
    "/etc/",
    "/root/",
    "/proc/",
)
_WRITE_OR_DELETE_KEYWORDS = (
    "open(",
    "write(",
    "writelines(",
    "write_text(",
    "write_bytes(",
    "unlink(",
    "rmdir(",
    "rmtree(",
    "remove(",
    "rename(",
    "replace(",
    "symlink(",
    "symlink_to(",
    "hardlink_to(",
    "shutil.copy",
    "shutil.move",
    "to_csv(",
    "to_parquet(",
    "to_json(",
    "save(",
    "sqlite3.connect(",
    "%%writefile",
    "%%file",
    "%save",
    "rm ",
    "mv ",
    "cp ",
    "mkdir ",
    "touch ",
    "tee ",
    ">",
)
_RISKY_MODULES = frozenset(
    {
        "subprocess",
        "shutil",
        "pathlib",
        "ctypes",
        "pty",
        "importlib",
        "sys",
        "sqlite3",
        "threading",
        "_thread",
    }
)
_PROCESS_EXEC_MODULES = frozenset({"subprocess", "ctypes", "pty"})
_RISKY_OS_ATTRS = frozenset(
    {
        "open",
        "truncate",
        "mkdir",
        "makedirs",
        "symlink",
        "link",
        "system",
        "popen",
        "chdir",
        "remove",
        "unlink",
        "rename",
        "replace",
        "rmdir",
        "removedirs",
        "chmod",
        "chown",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "spawnl",
        "spawnlp",
        "spawnle",
        "spawnlpe",
        "spawnv",
        "spawnvp",
        "spawnve",
        "spawnvpe",
        "posix_spawn",
        "posix_spawnp",
        "fork",
        "forkpty",
    }
)
_PROCESS_EXEC_ATTRS = frozenset(
    {
        "system",
        "popen",
        "start_new_thread",
        "start_joinable_thread",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "spawnl",
        "spawnlp",
        "spawnle",
        "spawnlpe",
        "spawnv",
        "spawnvp",
        "spawnve",
        "spawnvpe",
        "posix_spawn",
        "posix_spawnp",
        "fork",
        "forkpty",
    }
)
_RISKY_METHOD_NAMES = frozenset(
    {
        "symlink_to",
        "hardlink_to",
        "unlink",
        "rmdir",
        "rename",
        "replace",
        "write_text",
        "write_bytes",
        "rmtree",
    }
)
_DYNAMIC_CALL_NAMES = frozenset(
    {
        "__import__",
        "eval",
        "exec",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "vars",
        "globals",
    }
)
_SHELL_MAGIC_RE = re.compile(r"^\s*(?:!|%%(?:bash|sh|shell|script)\b|%(?:sx|system|cd)\b)", re.MULTILINE)
_RISKY_CELL_MAGIC_RE = re.compile(r"^\s*(?:%%(?:writefile|file)\b|%(?:save|run|pip)\b)", re.MULTILINE)
_PROCESS_MAGIC_RE = re.compile(
    r"^\s*(?:!|%%(?:bash|sh|shell|script)\b|%(?:sx|system|cd|run|pip)\b)",
    re.MULTILINE,
)


def _extract_const_string(
    node: ast.AST,
    env: Optional[dict[str, str]] = None,
) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and env is not None and node.id in env:
        return env[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _extract_const_string(node.left, env)
        right = _extract_const_string(node.right, env)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                inner = _extract_const_string(value.value, env)
                if inner is not None:
                    parts.append(inner)
        return "".join(parts) if parts else None
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
        and len(node.args) == 1
    ):
        sep = _extract_const_string(node.func.value, env)
        arg = node.args[0]
        if sep is not None and isinstance(arg, (ast.List, ast.Tuple)):
            elem_strs = [_extract_const_string(el, env) for el in arg.elts]
            if elem_strs and all(s is not None for s in elem_strs):
                return sep.join(s for s in elem_strs if s is not None)
    return None


def _collect_static_strings(tree: ast.AST) -> list[str]:
    found: list[str] = []
    env: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                val = _extract_const_string(node.value, env)
                if val is not None:
                    env[target.id] = val
                    found.append(val)

    for node in ast.walk(tree):
        extracted = _extract_const_string(node, env)
        if extracted:
            found.append(extracted)
        if isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            elif isinstance(node.func, ast.Name):
                fn_name = node.func.id
            if fn_name in ("join", "Path", "PurePosixPath", "PosixPath"):
                if fn_name == "join" and isinstance(node.func, ast.Attribute) and len(node.args) == 1:
                    sep = _extract_const_string(node.func.value, env)
                    arg = node.args[0]
                    if sep is not None and isinstance(arg, (ast.List, ast.Tuple, ast.Set)):
                        part_strs = [
                            s
                            for el in arg.elts
                            if (s := _extract_const_string(el, env)) is not None
                        ]
                        if part_strs:
                            found.append(sep.join(part_strs))
                        continue
                arg_strs = [s for a in node.args if (s := _extract_const_string(a, env)) is not None]
                if arg_strs:
                    found.append("/".join(arg_strs))
    return found


def _has_drive_reference(code: str, tree: Optional[ast.AST]) -> bool:
    if _DRIVE_LITERAL_RE.search(code):
        return True
    lowered = code.lower()
    if "mydrive" in lowered or "shared drives" in lowered:
        return True
    if tree is not None:
        for s in _collect_static_strings(tree):
            s_low = s.lower()
            if "/content/drive" in s_low or "mydrive" in s_low or ("content" in s_low and "drive" in s_low):
                return True
    return False


def code_mutates_drive(code: str) -> bool:
    """
    Detect whether a Python/shell cell appears to write, modify, delete, or symlink
    files under /content/drive (including string concatenation and path-join obfuscation).
    """
    tree: Optional[ast.AST] = None
    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None

    if not _has_drive_reference(code, tree):
        return False

    lowered = code.lower()
    if any(keyword in lowered for keyword in _WRITE_OR_DELETE_KEYWORDS):
        return True

    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and (
                node.attr in _RISKY_OS_ATTRS or node.attr in _RISKY_METHOD_NAMES
            ):
                return True
    return False


@dataclass(frozen=True)
class CodeRiskAssessment:
    requires_approval: bool
    requires_drive_protection: bool
    risk_level: RiskLevel
    target_path: str
    reason: str
    requires_process_exec: bool = False


def _code_requests_process_exec(code: str, tree: Optional[ast.AST]) -> bool:
    if _PROCESS_MAGIC_RE.search(code):
        return True
    if tree is None:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _PROCESS_EXEC_MODULES:
                    return True
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top in _PROCESS_EXEC_MODULES:
                return True
            if top == "os" and any(
                alias.name in _PROCESS_EXEC_ATTRS or alias.name == "*" for alias in node.names
            ):
                return True
        elif isinstance(node, ast.Attribute) and node.attr in _PROCESS_EXEC_ATTRS:
            return True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _DYNAMIC_CALL_NAMES:
                return True
    return False


def assess_cell_code_risk(code: str, autonomy_mode: AutonomyMode) -> CodeRiskAssessment:
    """
    Layer-1 static & AST risk analysis for execute_python_cell.
    Always pairs with Layer-2 runtime sys.addaudithook enforcement on Colab.
    """
    try:
        tree: Optional[ast.AST] = ast.parse(code)
    except SyntaxError:
        tree = None

    needs_proc_exec = _code_requests_process_exec(code, tree)

    if code_mutates_drive(code):
        return CodeRiskAssessment(
            requires_approval=True,
            requires_drive_protection=True,
            risk_level="critical",
            target_path=DRIVE_ROOT,
            reason="Code modifies or deletes files under /content/drive (mandatory Drive protection).",
            requires_process_exec=needs_proc_exec,
        )

    lowered = code.lower()
    for sensitive in _SENSITIVE_SYSTEM_PATHS:
        if sensitive in lowered:
            return CodeRiskAssessment(
                requires_approval=True,
                requires_drive_protection=False,
                risk_level="high",
                target_path=sensitive,
                reason=f"Code references protected system path '{sensitive}'. Manual approval required.",
                requires_process_exec=needs_proc_exec,
            )

    if _SHELL_MAGIC_RE.search(code):
        return CodeRiskAssessment(
            requires_approval=True,
            requires_drive_protection=False,
            risk_level="high",
            target_path=WORKSPACE_ROOT,
            reason="Cell uses IPython shell escape (! / %%bash / %sx). Manual approval required.",
            requires_process_exec=True,
        )

    if _RISKY_CELL_MAGIC_RE.search(code):
        return CodeRiskAssessment(
            requires_approval=True,
            requires_drive_protection=False,
            risk_level="high",
            target_path=WORKSPACE_ROOT,
            reason="Cell uses privileged IPython magic (%%writefile / %save / %run / %pip). Manual approval required.",
            requires_process_exec=needs_proc_exec,
        )

    if tree is not None:
        for s in _collect_static_strings(tree):
            s_low = s.lower()
            for sensitive in _SENSITIVE_SYSTEM_PATHS:
                if sensitive in s_low:
                    return CodeRiskAssessment(
                        requires_approval=True,
                        requires_drive_protection=False,
                        risk_level="high",
                        target_path=sensitive,
                        reason=f"Code constructs protected path '{sensitive}'. Manual approval required.",
                        requires_process_exec=needs_proc_exec,
                    )

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in _RISKY_MODULES:
                        return CodeRiskAssessment(
                            requires_approval=True,
                            requires_drive_protection=False,
                            risk_level="high",
                            target_path=WORKSPACE_ROOT,
                            reason=f"Cell imports privileged OS/filesystem module '{top}'. Manual approval required.",
                            requires_process_exec=(top in _PROCESS_EXEC_MODULES or needs_proc_exec),
                        )
            elif isinstance(node, ast.ImportFrom):
                top = (node.module or "").split(".")[0]
                if top in _RISKY_MODULES:
                    return CodeRiskAssessment(
                        requires_approval=True,
                        requires_drive_protection=False,
                        risk_level="high",
                        target_path=WORKSPACE_ROOT,
                        reason=f"Cell imports from privileged module '{top}'. Manual approval required.",
                        requires_process_exec=(top in _PROCESS_EXEC_MODULES or needs_proc_exec),
                    )
                if top == "os" and any(
                    alias.name in _RISKY_OS_ATTRS or alias.name == "*" for alias in node.names
                ):
                    return CodeRiskAssessment(
                        requires_approval=True,
                        requires_drive_protection=False,
                        risk_level="high",
                        target_path=WORKSPACE_ROOT,
                        reason="Cell imports privileged OS primitive from 'os'. Manual approval required.",
                        requires_process_exec=(
                            any(
                                alias.name in _PROCESS_EXEC_ATTRS or alias.name == "*"
                                for alias in node.names
                            )
                            or needs_proc_exec
                        ),
                    )
            elif isinstance(node, ast.Attribute):
                if node.attr in _RISKY_OS_ATTRS or node.attr in _RISKY_METHOD_NAMES:
                    return CodeRiskAssessment(
                        requires_approval=True,
                        requires_drive_protection=False,
                        risk_level="high",
                        target_path=WORKSPACE_ROOT,
                        reason=f"Cell invokes filesystem/process operation '.{node.attr}()'. Manual approval required.",
                        requires_process_exec=(node.attr in _PROCESS_EXEC_ATTRS or needs_proc_exec),
                    )
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in _DYNAMIC_CALL_NAMES:
                    return CodeRiskAssessment(
                        requires_approval=True,
                        requires_drive_protection=False,
                        risk_level="high",
                        target_path=WORKSPACE_ROOT,
                        reason=f"Cell uses dynamic execution/introspection primitive '{node.func.id}()'. Manual approval required.",
                        requires_process_exec=True,
                    )
    else:
        for pat, desc in (
            (r"\bos\.open\s*\(", "os.open()"),
            (r"\bsqlite3\.connect\s*\(", "sqlite3.connect()"),
            (r"\b_thread\.start_new_thread\s*\(", "_thread.start_new_thread()"),
        ):
            if re.search(pat, code):
                return CodeRiskAssessment(
                    requires_approval=True,
                    requires_drive_protection=False,
                    risk_level="high",
                    target_path=WORKSPACE_ROOT,
                    reason=f"Cell uses privileged operation '{desc}'. Manual approval required.",
                    requires_process_exec=needs_proc_exec,
                )

    if autonomy_mode == "approved":
        return CodeRiskAssessment(
            requires_approval=True,
            requires_drive_protection=False,
            risk_level="medium",
            target_path=WORKSPACE_ROOT,
            reason="Execute Python cell on active Colab GPU runtime.",
            requires_process_exec=needs_proc_exec,
        )

    return CodeRiskAssessment(
        requires_approval=False,
        requires_drive_protection=False,
        risk_level="low",
        target_path=WORKSPACE_ROOT,
        reason="Autonomous execution inside /content/workspace runtime sandbox.",
        requires_process_exec=False,
    )


def build_safe_remote_file_code(
    *,
    operation: Literal["read", "write", "delete", "preview"],
    canonical_path: str,
    allowed_root: str,
    content: Optional[str] = None,
) -> str:
    """
    Generate remote Colab Python code that verifies os.path.realpath(), os.path.islink(),
    and O_NOFOLLOW on the remote filesystem before reading, writing, deleting, or previewing files.
    """
    helper = (
        "import os\n"
        f"_root = os.path.realpath({allowed_root!r})\n"
        "_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)\n"
        "def _in_root(_cand, _r):\n"
        "    return _cand == _r or _cand.startswith(_r + os.sep)\n"
        "def _assert_no_symlink_escape(_path, _r):\n"
        "    _cur = _path\n"
        "    while True:\n"
        "        if os.path.islink(_cur):\n"
        "            raise PermissionError(f'Symlink access forbidden by sandbox: {_cur}')\n"
        "        _parent = os.path.dirname(_cur)\n"
        "        if _parent == _cur:\n"
        "            break\n"
        "        if _cur == _r:\n"
        "            break\n"
        "        _cur = _parent\n"
    )

    if operation == "preview":
        return (
            helper
            + f"_p = {canonical_path!r}\n"
            + "_assert_no_symlink_escape(_p, _root)\n"
            + "if os.path.exists(_p) and os.path.isfile(_p):\n"
            + "    _real = os.path.realpath(_p)\n"
            + "    if not _in_root(_real, _root):\n"
            + "        raise PermissionError(f'Realpath escaped sandbox root {_root}: {_real}')\n"
            + "    _fd = os.open(_real, os.O_RDONLY | _NOFOLLOW)\n"
            + "    with os.fdopen(_fd, 'rb') as _f:\n"
            + f"        _raw = _f.read({MAX_REMOTE_FILE_READ_BYTES + 1})\n"
            + f"    _trunc = len(_raw) > {MAX_REMOTE_FILE_READ_BYTES}\n"
            + f"    _text = _raw[:{MAX_REMOTE_FILE_READ_BYTES}].decode('utf-8', errors='replace')\n"
            + "    print(_text + ('\\n... [truncated at 512 KiB]' if _trunc else ''))\n"
        )

    if operation == "read":
        return (
            helper
            + f"_target = {canonical_path!r}\n"
            + "_assert_no_symlink_escape(_target, _root)\n"
            + "_real = os.path.realpath(_target)\n"
            + "if not _in_root(_real, _root):\n"
            + "    raise PermissionError(f'Realpath escaped sandbox root {_root}: {_real}')\n"
            + "_fd = os.open(_real, os.O_RDONLY | _NOFOLLOW)\n"
            + "with os.fdopen(_fd, 'rb') as _f:\n"
            + f"    _raw = _f.read({MAX_REMOTE_FILE_READ_BYTES + 1})\n"
            + f"_trunc = len(_raw) > {MAX_REMOTE_FILE_READ_BYTES}\n"
            + f"_text = _raw[:{MAX_REMOTE_FILE_READ_BYTES}].decode('utf-8', errors='replace') if _trunc else _raw.decode('utf-8')\n"
            + "print(_text + ('\\n... [truncated at 512 KiB]' if _trunc else ''))\n"
        )

    if operation == "write":
        text = "" if content is None else content
        byte_count = len(text.encode("utf-8"))
        return (
            helper
            + f"_target = {canonical_path!r}\n"
            + "_assert_no_symlink_escape(_target, _root)\n"
            + "_parent = os.path.dirname(_target)\n"
            + "_real_parent = os.path.realpath(_parent)\n"
            + "if not _in_root(_real_parent, _root):\n"
            + "    raise PermissionError(f'Parent directory escaped sandbox root {_root}: {_real_parent}')\n"
            + "os.makedirs(_parent, exist_ok=True)\n"
            + "_assert_no_symlink_escape(_target, _root)\n"
            + "_real_target = os.path.realpath(_target)\n"
            + "if not _in_root(_real_target, _root):\n"
            + "    raise PermissionError(f'Target realpath escaped sandbox root {_root}: {_real_target}')\n"
            + "_fd = os.open(_real_target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o644)\n"
            + "with os.fdopen(_fd, 'w', encoding='utf-8') as _f:\n"
            + f"    _f.write({text!r})\n"
            + f"print(f'Wrote {byte_count} bytes to {{_real_target}}')\n"
        )

    # delete
    return (
        helper
        + f"_target = {canonical_path!r}\n"
        + "_assert_no_symlink_escape(_target, _root)\n"
        + "_parent = os.path.dirname(_target)\n"
        + "_real_parent = os.path.realpath(_parent)\n"
        + "if not _in_root(_real_parent, _root):\n"
        + "    raise PermissionError(f'Parent directory escaped sandbox root {_root}: {_real_parent}')\n"
        + "_real_target = os.path.realpath(_target)\n"
        + "if not _in_root(_real_target, _root):\n"
        + "    raise PermissionError(f'Delete target realpath escaped sandbox root {_root}: {_real_target}')\n"
        + "os.remove(_real_target)\n"
        + "print(f'Deleted {_real_target}')\n"
    )


def _split_magic_args(raw_args: str) -> list[str]:
    stripped = raw_args.strip()
    if not stripped:
        return []
    try:
        return shlex.split(stripped)
    except ValueError:
        return stripped.split()


def _translate_approved_shell_magics(
    code: str,
    *,
    allow_process_exec: bool = True,
) -> str:
    """
    Translate user-approved IPython cell/line magics (`!cmd`, `%%bash`, `%%sh`, `%%shell`,
    `%%script`, `%sx`, `%system`, `%pip`, `%cd`, `%run`, `%%writefile`, `%%file`, `%save`)
    into sandbox-guarded Python calls so `compile(..., 'exec')` succeeds instead of raising
    `SyntaxError`. Process-spawning magics are only translated when `allow_process_exec=True`.
    """
    try:
        ast.parse(code)
        return code
    except SyntaxError:
        pass

    lines = code.splitlines()
    first_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            first_idx = idx
            break

    if first_idx is not None:
        write_match = re.match(r"^\s*%%(writefile|file)\b(.*)$", lines[first_idx])
        if write_match:
            tokens = _split_magic_args(write_match.group(2))
            append_mode = False
            path_tokens: list[str] = []
            for tok in tokens:
                if tok == "-a":
                    append_mode = True
                else:
                    path_tokens.append(tok)
            if len(path_tokens) == 1:
                target_path = path_tokens[0]
                mode = "a" if append_mode else "w"
                body = "\n".join(lines[first_idx + 1 :]) + ("\n" if code.endswith("\n") else "")
                return (
                    f"with open({target_path!r}, {mode!r}, encoding='utf-8') as _sb_wf:\n"
                    f"    _sb_wf.write({body!r})\n"
                )

        if allow_process_exec:
            magic_match = re.match(r"^\s*%%(bash|sh|shell|script)\b(.*)$", lines[first_idx])
            if magic_match:
                shell_kind = magic_match.group(1)
                magic_args = magic_match.group(2).strip()
                script_body = "\n".join(lines[first_idx + 1 :])
                if shell_kind == "script":
                    script_cmd = magic_args or "sh"
                    return f"_sb_exec_shell({script_cmd!r}, bash=False, stdin_text={script_body!r})\n"
                return f"_sb_exec_shell({script_body!r}, bash={shell_kind == 'bash'!r})\n"

    translated_lines: list[str] = []
    changed = False
    for line in lines:
        save_match = re.match(r"^(\s*)%save\s+(.+)$", line)
        if save_match:
            indent, raw_args = save_match.groups()
            translated_lines.append(f"{indent}_sb_exec_save({raw_args.strip()!r})")
            changed = True
            continue

        if allow_process_exec:
            bang_match = re.match(r"^(\s*)!(.+)$", line)
            if bang_match:
                indent, cmd = bang_match.groups()
                translated_lines.append(f"{indent}_sb_exec_shell({cmd.strip()!r}, bash=False)")
                changed = True
                continue
            sx_match = re.match(r"^(\s*)%(?:sx|system)\s+(.+)$", line)
            if sx_match:
                indent, cmd = sx_match.groups()
                translated_lines.append(f"{indent}_sb_exec_shell({cmd.strip()!r}, bash=False)")
                changed = True
                continue
            pip_match = re.match(r"^(\s*)%pip(?:\s+(.*))?$", line)
            if pip_match:
                indent, raw_args = pip_match.groups()
                translated_lines.append(f"{indent}_sb_exec_pip({(raw_args or '').strip()!r})")
                changed = True
                continue
            cd_match = re.match(r"^(\s*)%cd(?:\s+(.*))?$", line)
            if cd_match:
                indent, raw_args = cd_match.groups()
                translated_lines.append(f"{indent}_sb_cd({(raw_args or '').strip()!r})")
                changed = True
                continue
            run_match = re.match(r"^(\s*)%run\s+(.+)$", line)
            if run_match:
                indent, raw_args = run_match.groups()
                translated_lines.append(f"{indent}_sb_exec_run({raw_args.strip()!r})")
                changed = True
                continue

        translated_lines.append(line)

    if not changed:
        return code

    candidate = "\n".join(translated_lines) + ("\n" if code.endswith("\n") else "")
    try:
        ast.parse(candidate)
        return candidate
    except SyntaxError:
        return code


def build_runtime_audit_wrapped_code(
    code: str,
    *,
    allow_drive_writes: bool = False,
    allow_process_exec: bool = False,
) -> str:
    """
    Layer-2 runtime defense: wrap user Python cell execution inside a private factory
    closure installing at most ONE kernel-lifetime `sys.addaudithook` guard (with all
    active/privilege state stored in the hook's non-inspectable closure and protected
    `sys` module attributes) and executing untrusted code in a fresh isolated namespace.
    """
    extra_roots = [DRIVE_ROOT] if allow_drive_writes else []
    prepared_code = _translate_approved_shell_magics(code, allow_process_exec=allow_process_exec)

    return (
        "def _sb_run_cell():\n"
        "    import os as _sb_os, shlex as _sb_shlex, shutil as _sb_shutil, stat as _sb_stat, subprocess as _sb_sp, sys as _sb_sys, types as _sb_types\n"
        "    from urllib.parse import unquote as _sb_unquote\n"
        "    _probe = []\n"
        "    _sb_sys.audit('_colab_agent_sandbox.ping', _probe)\n"
        "    if not _probe:\n"
        "        _orig_sys = _sb_sys\n"
        "        _orig_os = _sb_os\n"
        "        _orig_os_path = _sb_os.path\n"
        "        _orig_posix_mod = _sb_sys.modules.get('posix')\n"
        "        _orig_realpath = _sb_os.path.realpath\n"
        "        _orig_fsdecode = _sb_os.fsdecode\n"
        "        _orig_fspath = _sb_os.fspath\n"
        "        _orig_lstat = _sb_os.lstat\n"
        "        _orig_readlink = _sb_os.readlink\n"
        "        _orig_getcwd = _sb_os.getcwd\n"
        "        _orig_S_ISLNK = _sb_stat.S_ISLNK\n"
        "        _orig_PathLike = _sb_os.PathLike\n"
        "        _orig_audit = _sb_sys.audit\n"
        "        _orig_addaudithook = _sb_sys.addaudithook\n"
        "        _orig_os_open = _sb_os.open\n"
        "        _orig_posix_open = getattr(_orig_posix_mod, 'open', None) if _orig_posix_mod is not None else None\n"
        "        _orig_sp_run = _sb_sp.run\n"
        "        _orig_CalledProcessError = _sb_sp.CalledProcessError\n"
        "        _orig_which = _sb_shutil.which\n"
        "        _orig_shlex_split = _sb_shlex.split\n"
        "        _orig_unquote = _sb_unquote\n"
        "        _orig_sep = _sb_os.sep\n"
        "        _orig_ModuleType = _sb_types.ModuleType\n"
        "\n"
        "        def _safe_realpath(_raw_p):\n"
        "            _fp = _orig_fspath(_raw_p)\n"
        "            if isinstance(_fp, bytes):\n"
        "                _fp = _orig_fsdecode(_fp)\n"
        "            if _orig_os.name != 'posix':\n"
        "                return _orig_realpath(_fp)\n"
        "            _rest = _fp.rstrip('/').split('/')[::-1]\n"
        "            _path = '/' if _fp.startswith('/') else _orig_getcwd()\n"
        "            _seen = {}\n"
        "            while _rest:\n"
        "                _name = _rest.pop()\n"
        "                if _name is None:\n"
        "                    _seen[_rest.pop()] = _path\n"
        "                    continue\n"
        "                if not _name or _name == '.':\n"
        "                    continue\n"
        "                if _name == '..':\n"
        "                    _idx = _path.rfind('/')\n"
        "                    _path = _path[:_idx] if _idx > 0 else '/'\n"
        "                    continue\n"
        "                _new = ('/' + _name) if _path == '/' else (_path + '/' + _name)\n"
        "                try:\n"
        "                    _st = _orig_lstat(_new)\n"
        "                except OSError:\n"
        "                    _path = _new\n"
        "                    continue\n"
        "                if not _orig_S_ISLNK(_st.st_mode):\n"
        "                    _path = _new\n"
        "                    continue\n"
        "                if _new in _seen:\n"
        "                    _cached = _seen[_new]\n"
        "                    if _cached is not None:\n"
        "                        _path = _cached\n"
        "                        continue\n"
        "                    _path = _new\n"
        "                    continue\n"
        "                try:\n"
        "                    _tgt = _orig_readlink(_new)\n"
        "                except OSError:\n"
        "                    _path = _new\n"
        "                    continue\n"
        "                if _tgt.startswith('/'):\n"
        "                    _path = '/'\n"
        "                _seen[_new] = None\n"
        "                _rest.append(_new)\n"
        "                _rest.append(None)\n"
        "                _rest.extend(_tgt.split('/')[::-1])\n"
        "            return _path\n"
        "\n"
        f"        _ws_root = _safe_realpath({WORKSPACE_ROOT!r})\n"
        "        _forb_paths = (\n"
        "            _safe_realpath('/tmp/agent_last_activity.ts'),\n"
        "            _safe_realpath('/content/runtime_scripts'),\n"
        "        )\n"
        "        _write_flags = (\n"
        "            getattr(_sb_os, 'O_WRONLY', 1)\n"
        "            | getattr(_sb_os, 'O_RDWR', 2)\n"
        "            | getattr(_sb_os, 'O_CREAT', 64)\n"
        "            | getattr(_sb_os, 'O_TRUNC', 512)\n"
        "            | getattr(_sb_os, 'O_APPEND', 1024)\n"
        "        )\n"
        "        _dir_fd_indices = {\n"
        "            'os.remove': (1,),\n"
        "            'os.unlink': (1,),\n"
        "            'os.rmdir': (1,),\n"
        "            'os.mkdir': (2,),\n"
        "            'os.chmod': (2,),\n"
        "            'os.chown': (3,),\n"
        "            'os.symlink': (2,),\n"
        "            'os.rename': (2, 3),\n"
        "            'os.replace': (2, 3),\n"
        "            'os.link': (2, 3),\n"
        "        }\n"
        "        _active = False\n"
        "        _extra_roots = ()\n"
        "        _allow_proc = False\n"
        "\n"
        "        def _in_allowed(_raw_path):\n"
        "            if not isinstance(_raw_path, (str, bytes, _orig_PathLike)):\n"
        "                return True\n"
        "            _p_str = _orig_fsdecode(_raw_path)\n"
        "            _real = _safe_realpath(_p_str)\n"
        "            for _forb in _forb_paths:\n"
        "                if _real == _forb or _real.startswith(_forb + _orig_sep):\n"
        "                    return False\n"
        "            if _real == _ws_root or _real.startswith(_ws_root + _orig_sep):\n"
        "                return True\n"
        "            for _root in _extra_roots:\n"
        "                if _real == _root or _real.startswith(_root + _orig_sep):\n"
        "                    return True\n"
        "            return False\n"
        "\n"
        "        def _check_dir_fds(_event, _args):\n"
        "            for _idx in _dir_fd_indices.get(_event, ()):\n"
        "                if _idx < len(_args):\n"
        "                    _fd = _args[_idx]\n"
        "                    if isinstance(_fd, int) and _fd >= 0:\n"
        "                        raise PermissionError(f'Runtime sandbox blocked dir_fd on {_event}: {_fd}')\n"
        "\n"
        "        def _guarded_os_open(path, flags, mode=0o777, *, dir_fd=None):\n"
        "            if _active and dir_fd is not None:\n"
        "                raise PermissionError(f'Runtime sandbox blocked os.open with dir_fd={dir_fd!r}')\n"
        "            return _orig_os_open(path, flags, mode, dir_fd=dir_fd)\n"
        "\n"
        "        def _guarded_posix_open(path, flags, mode=0o777, *, dir_fd=None):\n"
        "            if _active and dir_fd is not None:\n"
        "                raise PermissionError(f'Runtime sandbox blocked posix.open with dir_fd={dir_fd!r}')\n"
        "            return _orig_posix_open(path, flags, mode, dir_fd=dir_fd)\n"
        "\n"
        "        def _run_sp(_cmd, **_kw):\n"
        "            _proc = _orig_sp_run(_cmd, capture_output=True, text=True, **_kw)\n"
        "            if _proc.stdout: _orig_sys.stdout.write(_proc.stdout)\n"
        "            if _proc.stderr: _orig_sys.stderr.write(_proc.stderr)\n"
        "            if _proc.returncode != 0: raise _orig_CalledProcessError(_proc.returncode, _cmd, _proc.stdout, _proc.stderr)\n"
        "\n"
        "        def _exec_shell(_cmd, bash=False, stdin_text=None):\n"
        "            if not _allow_proc: raise PermissionError('Runtime sandbox blocked unapproved shell magic execution.')\n"
        "            _kw = {'shell': True}\n"
        "            _exe = _orig_which('bash') if bash else None\n"
        "            if _exe: _kw['executable'] = _exe\n"
        "            if stdin_text is not None: _kw['input'] = stdin_text\n"
        "            _run_sp(_cmd, **_kw)\n"
        "\n"
        "        def _exec_pip(_pip_args=''):\n"
        "            if not _allow_proc: raise PermissionError('Runtime sandbox blocked unapproved %pip execution.')\n"
        "            _run_sp([_orig_sys.executable, '-m', 'pip', *_orig_shlex_split(_pip_args)])\n"
        "\n"
        "        def _exec_cd(_dir_arg=''):\n"
        "            if not _allow_proc: raise PermissionError('Runtime sandbox blocked unapproved %cd execution.')\n"
        "            _toks = [t for t in _orig_shlex_split(_dir_arg) if t != '-q'] if _dir_arg.strip() else []\n"
        "            _orig_os.chdir(_orig_os_path.expanduser(_toks[0] if _toks else '~'))\n"
        "            _orig_sys.stdout.write(_orig_getcwd() + '\\n')\n"
        "\n"
        "        _active_cell_ns = None\n"
        "\n"
        "        def _exec_run(_run_args):\n"
        "            if not _allow_proc: raise PermissionError('Runtime sandbox blocked unapproved %run execution.')\n"
        "            _toks = _orig_shlex_split(_run_args)\n"
        "            _iso = False\n"
        "            while _toks and _toks[0] in ('-i', '-e', '-n', '-t', '-d', '-p', '-N', '-G'):\n"
        "                if _toks.pop(0) == '-n': _iso = True\n"
        "            if not _toks: raise ValueError('Missing target script for %run magic.')\n"
        "            if _toks[0] == '-m': return _run_sp([_orig_sys.executable, *_toks])\n"
        "            _script = _toks[0]\n"
        "            with open(_script, 'r', encoding='utf-8') as _rf: _src = _rf.read()\n"
        "            _ns = {'__name__': '__main__', '__builtins__': __builtins__} if _iso or _active_cell_ns is None else _active_cell_ns\n"
        "            _saved = _orig_sys.argv\n"
        "            _orig_sys.argv = list(_toks)\n"
        "            try: exec(compile(_src, _script, 'exec'), _ns, _ns)\n"
        "            except SystemExit as _se:\n"
        "                if _se.code not in (None, 0): raise\n"
        "            finally: _orig_sys.argv = _saved\n"
        "\n"
        "        def _exec_save(_save_args):\n"
        "            _toks = _orig_shlex_split(_save_args)\n"
        "            _mode = 'a' if '-a' in _toks else 'w'\n"
        "            _pos = [t for t in _toks if t not in ('-a', '-f', '-r')]\n"
        "            if not _pos: raise ValueError('Missing target filename for %save magic.')\n"
        "            with open(_pos[0], _mode, encoding='utf-8') as _sf: _sf.write('')\n"
        "\n"
        "        def _audit_hook(_event, _args):\n"
        "            nonlocal _active, _extra_roots, _allow_proc, _active_cell_ns\n"
        "            if _event == '_colab_agent_sandbox.ping':\n"
        "                if _args and isinstance(_args[0], list):\n"
        "                    _args[0].append(True)\n"
        "                return\n"
        "            if _event == '_colab_agent_sandbox.run':\n"
        "                if _active:\n"
        "                    raise PermissionError('Nested sandbox execution is forbidden.')\n"
        "                _cell_code, _roots, _proc = _args[0], _args[1], _args[2]\n"
        "                _extra_roots = tuple(_safe_realpath(_r) for _r in _roots)\n"
        "                _allow_proc = bool(_proc)\n"
        "                _active = True\n"
        "                _cell_ns = {'__name__': '__main__', '__builtins__': __builtins__, '_sb_exec_save': _exec_save}\n"
        "                if _allow_proc:\n"
        "                    _cell_ns['_sb_exec_shell'] = _exec_shell\n"
        "                    _cell_ns['_sb_exec_pip'] = _exec_pip\n"
        "                    _cell_ns['_sb_cd'] = _exec_cd\n"
        "                    _cell_ns['_sb_exec_run'] = _exec_run\n"
        "                _active_cell_ns = _cell_ns\n"
        "                try:\n"
        "                    exec(compile(_cell_code, '<colab_cell>', 'exec'), _cell_ns, _cell_ns)\n"
        "                finally:\n"
        "                    _active_cell_ns = None\n"
        "                    _active = False\n"
        "                    _extra_roots = ()\n"
        "                    _allow_proc = False\n"
        "                    _orig_sys.modules['sys'] = _orig_sys\n"
        "                    _orig_sys.__dict__['audit'] = _orig_audit\n"
        "                    _orig_sys.__dict__['addaudithook'] = _orig_addaudithook\n"
        "                    _orig_sys.__dict__['_colab_agent_sandbox_runner'] = _runner\n"
        "                    _orig_os_path.realpath = _orig_realpath\n"
        "                    _orig_os.fsdecode = _orig_fsdecode\n"
        "                    _orig_os.lstat = _orig_lstat\n"
        "                    _orig_os.open = _guarded_os_open\n"
        "                    if _orig_posix_mod is not None and _orig_posix_open is not None:\n"
        "                        _orig_posix_mod.open = _guarded_posix_open\n"
        "                return\n"
        "            if not _active:\n"
        "                return\n"
        "            if _event == 'open':\n"
        "                if len(_args) >= 3:\n"
        "                    _path, _mode, _flags = _args[0], _args[1], _args[2]\n"
        "                    _is_write = (\n"
        "                        (isinstance(_mode, str) and any(_ch in _mode for _ch in ('w', 'a', 'x', '+')))\n"
        "                        or (isinstance(_flags, int) and bool(_flags & _write_flags))\n"
        "                    )\n"
        "                    if _is_write and not _in_allowed(_path):\n"
        "                        raise PermissionError(f'Runtime sandbox blocked write outside workspace: {_path}')\n"
        "            elif _event == 'sqlite3.connect':\n"
        "                if _args:\n"
        "                    _db_raw = _args[0]\n"
        "                    if isinstance(_db_raw, (str, bytes, _orig_PathLike)):\n"
        "                        _db_str = _orig_fsdecode(_db_raw)\n"
        "                        if _db_str not in (':memory:', ''):\n"
        "                            _chk = _db_str\n"
        "                            _is_file_uri = _chk.lower().startswith('file:')\n"
        "                            if _is_file_uri:\n"
        "                                _body = _chk[5:].split('?', 1)[0].split('#', 1)[0]\n"
        "                                if _body.startswith('///'):\n"
        "                                    _chk = _body[2:]\n"
        "                                elif _body[:12].lower() == '//localhost/':\n"
        "                                    _chk = _body[11:]\n"
        "                                else:\n"
        "                                    _chk = _body\n"
        "                                _decoded = _orig_unquote(_chk)\n"
        "                                if _orig_os.name != 'posix' and len(_decoded) >= 3 and _decoded[0] == '/' and _decoded[2] == ':':\n"
        "                                    _decoded = _decoded[1:]\n"
        "                                _multi = _decoded\n"
        "                                for _ in range(5):\n"
        "                                    _next = _orig_unquote(_multi)\n"
        "                                    if _next == _multi:\n"
        "                                        break\n"
        "                                    _multi = _next\n"
        "                                if '\\x00' in _decoded or '\\x00' in _multi or not _in_allowed(_decoded) or not _in_allowed(_multi):\n"
        "                                    raise PermissionError(f'Runtime sandbox blocked sqlite3.connect outside workspace: {_db_raw}')\n"
        "                            elif '\\x00' in _chk or not _in_allowed(_chk):\n"
        "                                raise PermissionError(f'Runtime sandbox blocked sqlite3.connect outside workspace: {_db_raw}')\n"
        "            elif _event in ('_thread.start_new_thread', '_thread.start_joinable_thread') or _event.startswith('_thread.start_'):\n"
        "                if not _allow_proc:\n"
        "                    raise PermissionError(f'Runtime sandbox blocked unapproved thread execution: {_event}')\n"
        "            elif _event in ('os.remove', 'os.unlink', 'os.rmdir', 'os.mkdir', 'os.chmod', 'os.chown', 'os.truncate'):\n"
        "                _check_dir_fds(_event, _args)\n"
        "                if _args and not _in_allowed(_args[0]):\n"
        "                    raise PermissionError(f'Runtime sandbox blocked {_event} outside workspace: {_args[0]}')\n"
        "            elif _event in ('os.rename', 'os.replace', 'os.symlink', 'os.link'):\n"
        "                _check_dir_fds(_event, _args)\n"
        "                for _p in _args[:2]:\n"
        "                    if not _in_allowed(_p):\n"
        "                        raise PermissionError(f'Runtime sandbox blocked {_event} outside workspace: {_p}')\n"
        "            elif (\n"
        "                _event in ('subprocess.Popen', 'os.system', 'os.popen', 'os.exec', 'os.posix_spawn', 'os.posix_spawnp', 'os.fork', 'os.forkpty')\n"
        "                or _event.startswith(('os.exec', 'os.spawn', 'os.posix_spawn', 'ctypes.'))\n"
        "            ):\n"
        "                if not _allow_proc:\n"
        "                    raise PermissionError(f'Runtime sandbox blocked unapproved process/FFI execution: {_event}')\n"
        "\n"
        "        class _SandboxSentinel:\n"
        "            __slots__ = ()\n"
        "            def __call__(self, _cell_code, _extra_roots=(), _allow_proc=False):\n"
        "                import sys as _s\n"
        "                return _s.audit('_colab_agent_sandbox.run', _cell_code, _extra_roots, _allow_proc)\n"
        "            def __setattr__(self, _k, _v):\n"
        "                raise PermissionError('Sandbox sentinel is immutable.')\n"
        "            def __delattr__(self, _k):\n"
        "                raise PermissionError('Sandbox sentinel is immutable.')\n"
        "\n"
        "        class _ProtectedSysModule(_orig_ModuleType):\n"
        "            def __setattr__(self, _k, _v):\n"
        "                if _k in ('_colab_agent_sandbox_runner', 'audit', 'addaudithook', '__class__'):\n"
        "                    raise PermissionError(f'Protected sys.{_k} cannot be rebound.')\n"
        "                super().__setattr__(_k, _v)\n"
        "            def __delattr__(self, _k):\n"
        "                if _k in ('_colab_agent_sandbox_runner', 'audit', 'addaudithook', '__class__'):\n"
        "                    raise PermissionError(f'Protected sys.{_k} cannot be deleted.')\n"
        "                super().__delattr__(_k)\n"
        "\n"
        "        _runner = _SandboxSentinel()\n"
        "        _sb_os.open = _guarded_os_open\n"
        "        if _orig_posix_mod is not None and _orig_posix_open is not None:\n"
        "            _orig_posix_mod.open = _guarded_posix_open\n"
        "        _sb_sys.addaudithook(_audit_hook)\n"
        "        setattr(_sb_sys, '_colab_agent_sandbox_runner', _runner)\n"
        "        _sb_sys.__class__ = _ProtectedSysModule\n"
        "\n"
        f"    return _sb_sys.audit('_colab_agent_sandbox.run', {prepared_code!r}, {extra_roots!r}, {bool(allow_process_exec)!r})\n"
        "\n"
        "try:\n"
        "    _sb_run_cell()\n"
        "finally:\n"
        "    del _sb_run_cell\n"
    )
