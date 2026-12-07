from __future__ import annotations

import ast
import posixpath
import re
from dataclasses import dataclass
from typing import Literal, Optional
from urllib.parse import unquote

from app.schemas.ws import AutonomyMode, RiskLevel

WORKSPACE_ROOT = "/content/workspace"
DRIVE_ROOT = "/content/drive"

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
    "rm ",
    "mv ",
    "cp ",
    "mkdir ",
    "touch ",
    "tee ",
    ">",
)
_RISKY_MODULES = frozenset({"subprocess", "shutil", "pathlib", "ctypes", "pty", "importlib"})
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
_SHELL_MAGIC_RE = re.compile(r"^\s*(?:!|%%(?:bash|sh|shell|script)|%(?:sx|system|cd)\b)", re.MULTILINE)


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
    if _SHELL_MAGIC_RE.search(code):
        return True
    if tree is None:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _PROCESS_EXEC_MODULES:
                    return True
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in _PROCESS_EXEC_MODULES:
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
        "    return _cand == _r or _cand.startswith(_r + '/')\n"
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
            + "    with os.fdopen(_fd, 'r', encoding='utf-8', errors='replace') as _f:\n"
            + "        print(_f.read())\n"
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
            + "with os.fdopen(_fd, 'r', encoding='utf-8') as _f:\n"
            + "    print(_f.read())\n"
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


def build_runtime_audit_wrapped_code(
    code: str,
    *,
    allow_drive_writes: bool = False,
    allow_process_exec: bool = False,
) -> str:
    """
    Layer-2 runtime defense: wrap user Python cell execution inside a private factory
    closure installing at most ONE kernel-lifetime `sys.addaudithook` guard (keyed via
    a non-modifiable sentinel) and executing untrusted code in a fresh isolated namespace.
    """
    extra_roots = [DRIVE_ROOT] if allow_drive_writes else []

    return (
        "def _sb_run_cell():\n"
        "    import os as _sb_os, sys as _sb_sys\n"
        "    _SENTINEL_NAME = '_colab_agent_sandbox_runner'\n"
        "    _runner = getattr(_sb_sys, _SENTINEL_NAME, None)\n"
        "    if _runner is None:\n"
        f"        _ws_root = _sb_os.path.realpath({WORKSPACE_ROOT!r})\n"
        "        _forb_paths = (\n"
        "            _sb_os.path.realpath('/tmp/agent_last_activity.ts'),\n"
        "            _sb_os.path.realpath('/content/runtime_scripts'),\n"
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
        "        _state = {'active': False, 'extra_roots': (), 'allow_proc': False}\n"
        "\n"
        "        def _in_allowed(_raw_path):\n"
        "            if not isinstance(_raw_path, (str, bytes, _sb_os.PathLike)):\n"
        "                return True\n"
        "            _p_str = _sb_os.fsdecode(_raw_path)\n"
        "            _real = _sb_os.path.realpath(_p_str)\n"
        "            for _forb in _forb_paths:\n"
        "                if _real == _forb or _real.startswith(_forb + '/'):\n"
        "                    return False\n"
        "            if _real == _ws_root or _real.startswith(_ws_root + '/'):\n"
        "                return True\n"
        "            for _root in _state['extra_roots']:\n"
        "                if _real == _root or _real.startswith(_root + '/'):\n"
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
        "        def _audit_hook(_event, _args):\n"
        "            if not _state['active']:\n"
        "                return\n"
        "            if _event == 'open':\n"
        "                _path, _mode, _flags = _args[0], _args[1], _args[2]\n"
        "                _is_write = (\n"
        "                    (isinstance(_mode, str) and any(_ch in _mode for _ch in ('w', 'a', 'x', '+')))\n"
        "                    or (isinstance(_flags, int) and bool(_flags & _write_flags))\n"
        "                )\n"
        "                if _is_write and not _in_allowed(_path):\n"
        "                    raise PermissionError(f'Runtime sandbox blocked write outside workspace: {_path}')\n"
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
        "                if not _state['allow_proc']:\n"
        "                    raise PermissionError(f'Runtime sandbox blocked unapproved process/FFI execution: {_event}')\n"
        "\n"
        "        class _SandboxSentinel:\n"
        "            __slots__ = ()\n"
        "            def __call__(self, _cell_code, _extra_roots, _allow_proc):\n"
        "                if _state['active']:\n"
        "                    raise PermissionError('Nested sandbox execution is forbidden.')\n"
        "                _state['extra_roots'] = tuple(_sb_os.path.realpath(_r) for _r in _extra_roots)\n"
        "                _state['allow_proc'] = bool(_allow_proc)\n"
        "                _state['active'] = True\n"
        "                _cell_ns = {'__name__': '__main__', '__builtins__': __builtins__}\n"
        "                try:\n"
        "                    exec(compile(_cell_code, '<colab_cell>', 'exec'), _cell_ns, _cell_ns)\n"
        "                finally:\n"
        "                    _state['active'] = False\n"
        "                    _state['extra_roots'] = ()\n"
        "                    _state['allow_proc'] = False\n"
        "            def __setattr__(self, _k, _v):\n"
        "                raise PermissionError('Sandbox sentinel is immutable.')\n"
        "            def __delattr__(self, _k):\n"
        "                raise PermissionError('Sandbox sentinel is immutable.')\n"
        "\n"
        "        _runner = _SandboxSentinel()\n"
        "        _sb_sys.addaudithook(_audit_hook)\n"
        "        setattr(_sb_sys, _SENTINEL_NAME, _runner)\n"
        "\n"
        f"    return _runner({code!r}, {extra_roots!r}, {bool(allow_process_exec)!r})\n"
        "\n"
        "try:\n"
        "    _sb_run_cell()\n"
        "finally:\n"
        "    del _sb_run_cell\n"
    )
