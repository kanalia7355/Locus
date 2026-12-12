# ruff: noqa: S603, S108
"""Child-process and Docker execution boundary for document extraction.

Runs extractors in an isolated child process with real-time and output-byte
limits, a stripped environment, and explicit guarantee tracking. The extractor
code is never imported into the backend process.

The subprocess path does NOT claim network isolation or memory/pids limits on
Windows (where ``resource`` is unavailable). The Docker path is opt-in and only
claims strong containment when a Docker container actually ran and reported an
extractor exit code; on hosts without a reachable Docker daemon, Docker
containment is unverified and falls back to subprocess guarantees
(DOCUMENT_EXTRACTION_BOUNDARY.md §5).
"""

import ast
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Guarantee tracking – what the boundary actually promises
# ---------------------------------------------------------------------------

SUBPROCESS_GUARANTEES: dict[str, str] = {
    "wall_time": "verified",
    "output_bytes": "verified",
    "env_stripped": "verified",
    "network": "unverified",
    "memory": "unverified",
    "cpu": "unverified",
    "write_out_of_tmp": "△",
}

DOCKER_GUARANTEES: dict[str, str] = {
    "wall_time": "verified",
    "output_bytes": "verified",
    "env_stripped": "verified",
    "network": "strong",
    "memory": "strong",
    "cpu": "strong",
    "write_out_of_tmp": "strong",
}

# ---------------------------------------------------------------------------
# Minimal environment passed to the extractor subprocess
# ---------------------------------------------------------------------------

# Allowlist only: do not pass the full parent environment to extractors.
# PATH is needed to locate the Python interpreter; SYSTEMROOT/COMSPEC/PATHEXT
# are the minimum Windows requires for a child python process to start and
# resolve DLLs. The UTF-8 variables matter: without them a child launched from
# a UTF-8-mode parent falls back to the Windows code page and corrupts text.
_MINIMAL_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
)

# Docker CLI connection environment variables (separate from the extractor env
# inside the container). Preserving these lets the host docker client reach a
# daemon configured via DOCKER_HOST / TLS / DOCKER_CONFIG without leaking the
# full parent environment into either the CLI or the container.
_DOCKER_CLIENT_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "HOME",
    "USERPROFILE",
    "DOCKER_HOST",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
)

# Explicit container image and interpreter contract: the image must provide the
# paired Python interpreter on its container PATH. Never pass host sys.executable.
DEFAULT_DOCKER_IMAGE: str = "python:3.13-slim"
DEFAULT_DOCKER_INTERPRETER: str = "python3"
DOCKER_CLIENT_FAILURE_EXIT_CODES: frozenset[int] = frozenset({125, 126, 127})

# Third-party packages (top-level import names) required by EXTRACTOR_SOURCE
# scripts at runtime. Data only - the main process never imports these.
# sys.stdlib_module_names decides what counts as stdlib; everything else used
# by an extractor must be declared here.
EXTRACTOR_REQUIRED_PACKAGES: frozenset[str] = frozenset(
    {"yaml", "defusedxml", "pypdf", "PIL", "pytesseract"}
)

# Third-party packages present in DEFAULT_DOCKER_IMAGE. python:3.13-slim ships
# only the standard library, so extractors that need EXTRACTOR_REQUIRED_PACKAGES
# cannot run inside that image. Kept as data so the docker path can answer
# honestly without starting a container.
DEFAULT_DOCKER_IMAGE_PACKAGES: frozenset[str] = frozenset()


def _extractor_nonstdlib_imports(source: str) -> frozenset[str]:
    """Return top-level non-stdlib import names used by an extractor source.

    Data-only inspection: the main process never imports these modules.
    """
    stdlib = sys.stdlib_module_names
    required: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.split(".")[0]
                if top_level and top_level not in stdlib:
                    required.add(top_level)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue
            module = node.module
            if not module:
                continue
            top_level = module.split(".")[0]
            if top_level and top_level not in stdlib:
                required.add(top_level)
    return frozenset(required)


def _missing_extractor_packages(source: str, image_packages: frozenset[str]) -> frozenset[str]:
    return _extractor_nonstdlib_imports(source) - image_packages


def _known_image_packages(image: str) -> frozenset[str] | None:
    """Return packages known to be present in an image, or None when unknown."""
    if image == DEFAULT_DOCKER_IMAGE:
        return DEFAULT_DOCKER_IMAGE_PACKAGES
    return None


def _make_minimal_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _MINIMAL_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    # Explicit tesseract binary path for image_ocr (test hook / operator override).
    # Not a secret; only forwarded when set.
    tesseract_cmd = os.environ.get("LOCUS_TESSERACT_CMD")
    if tesseract_cmd:
        env["LOCUS_TESSERACT_CMD"] = tesseract_cmd
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _make_docker_client_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _DOCKER_CLIENT_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


# ---------------------------------------------------------------------------
# SandboxResult – result from running an extractor inside the sandbox
# ---------------------------------------------------------------------------


@dataclass
class SandboxResult:
    success: bool
    content: str | None
    sandbox: str  # "docker" or "subprocess"
    guarantees: dict[str, str]
    exit_code: int | None
    error_message: str | None
    bytes_read: int | None = None


@dataclass
class _Outcome:
    """Raw process outcome before it is interpreted as a sandbox result."""

    exit_code: int | None
    stdout: str
    stderr: str
    bytes_read: int = 0
    exceeded: bool = False
    timed_out: bool = False
    spawn_failed: bool = False


# ---------------------------------------------------------------------------
# Process execution with a streamed output budget
# ---------------------------------------------------------------------------


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """Kill the child process and its entire descendant tree."""
    if sys.platform == "win32":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [rf"{root}\System32\taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=10,
            )
    else:
        with suppress(OSError, ProcessLookupError):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    with suppress(OSError, ValueError):
        process.kill()


def _run_process(
    command: list[str],
    stdin_data: bytes,
    *,
    timeout: float,
    output_limit: int,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> _Outcome:
    """Run one bounded child, cutting stdout/stderr at ``output_limit``.

    Reading is incremental: an extractor that writes forever is killed when the
    budget runs out instead of filling the parent's memory first.
    """
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            creationflags=creationflags,
            start_new_session=sys.platform != "win32",
        )
    except OSError:
        return _Outcome(None, "", "", spawn_failed=True)

    budget = [output_limit]
    total_read = [0]
    lock = threading.Lock()
    exceeded = threading.Event()
    stdout = bytearray()
    stderr = bytearray()
    chunk_size = max(1, min(65536, output_limit))

    def consume(stream: object, sink: bytearray) -> None:
        assert hasattr(stream, "read")
        try:
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    return
                should_kill = False
                with lock:
                    total_read[0] += len(chunk)
                    allowed = min(len(chunk), budget[0])
                    sink.extend(chunk[:allowed])
                    budget[0] -= allowed
                    if allowed < len(chunk) and not exceeded.is_set():
                        exceeded.set()
                        should_kill = True
                if should_kill:
                    _terminate(process)
                    return
                if exceeded.is_set():
                    return
        except (OSError, ValueError):
            return

    def write_stdin() -> None:
        assert process.stdin is not None
        with suppress(OSError, ValueError):
            process.stdin.write(stdin_data)
            process.stdin.flush()
        with suppress(OSError, ValueError):
            process.stdin.close()

    readers = [
        threading.Thread(target=consume, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=consume, args=(process.stderr, stderr), daemon=True),
        threading.Thread(target=write_stdin, daemon=True),
    ]
    for reader in readers:
        reader.start()

    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate(process)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)

    for reader in readers:
        reader.join(timeout=5)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            with suppress(OSError, ValueError):
                stream.close()

    return _Outcome(
        exit_code=process.returncode,
        stdout=stdout.decode("utf-8", errors="replace"),
        stderr=stderr.decode("utf-8", errors="replace"),
        bytes_read=total_read[0],
        exceeded=exceeded.is_set(),
        timed_out=timed_out,
    )


def _interpret(outcome: _Outcome, sandbox: str, guarantees: dict[str, str]) -> SandboxResult:
    base = dict(guarantees)
    if outcome.spawn_failed:
        return SandboxResult(
            success=False,
            content=None,
            sandbox=sandbox,
            guarantees=base,
            exit_code=None,
            error_message="解析環境を起動できませんでした",
            bytes_read=outcome.bytes_read,
        )
    if outcome.timed_out:
        return SandboxResult(
            success=False,
            content=None,
            sandbox=sandbox,
            guarantees={**base, "wall_time": "timed_out"},
            exit_code=-1,
            error_message="実時間上限超過",
            bytes_read=outcome.bytes_read,
        )

    base["wall_time"] = "verified"
    base["output_bytes"] = "truncated" if outcome.exceeded else "verified"

    body_missing = False
    if outcome.exit_code == 0 and not outcome.exceeded:
        try:
            parsed = json.loads(outcome.stdout)
            body = parsed.get("body") if isinstance(parsed, dict) else None
        except (TypeError, ValueError):
            body = None
        if body is None or body == "":
            body_missing = True

    candidates: list[str] = []
    if outcome.exceeded:
        candidates.append("出力バイト数上限超過")
    if outcome.exit_code is not None and outcome.exit_code < 0:
        candidates.append(f"シグナル終了 ({-outcome.exit_code})")
    elif outcome.exit_code not in (0, None) and not outcome.exceeded:
        candidates.append(f"異常終了 (exit_code={outcome.exit_code})")
    if body_missing:
        candidates.append("抽出本文が空です")

    success = outcome.exit_code == 0 and not outcome.exceeded and not body_missing
    error_message = "; ".join(candidates)[:200] if candidates else None
    if not success and outcome.stderr:
        # Surface a short stderr hint for diagnosable extractor failures (e.g. missing tesseract).
        # Keep it bounded and avoid overriding the primary failure category.
        hint = " ".join(outcome.stderr.strip().split())[:200]
        if hint:
            if error_message:
                error_message = f"{error_message}; {hint}"[:400]
            else:
                error_message = hint[:400]
    return SandboxResult(
        success=success,
        content=outcome.stdout if success else None,
        sandbox=sandbox,
        guarantees=base,
        exit_code=outcome.exit_code,
        error_message=error_message,
        bytes_read=outcome.bytes_read,
    )


# ---------------------------------------------------------------------------
# _run_subscript – run a script in a child Python process with limits.
# ---------------------------------------------------------------------------


def _coerce_stdin_bytes(content: str | bytes | None) -> bytes:
    if content is None:
        return b""
    if isinstance(content, bytes):
        return content
    return content.encode("utf-8")


def _run_subscript(
    script: str,
    *,
    timeout: float = 30.0,
    output_limit: int = 8 * 1024 * 1024,
    cwd: str | None = None,
    content: str | bytes | None = None,
) -> SandboxResult:
    environment = _make_minimal_env()
    with tempfile.TemporaryDirectory(prefix="locus-extract-") as workdir:
        environment.setdefault("TEMP", workdir)
        environment.setdefault("TMP", workdir)
        outcome = _run_process(
            [sys.executable, "-c", script],
            _coerce_stdin_bytes(content),
            timeout=timeout,
            output_limit=output_limit,
            cwd=cwd or workdir,
            env=environment,
        )
    return _interpret(outcome, "subprocess", SUBPROCESS_GUARANTEES)


# ---------------------------------------------------------------------------
# _run_docker – opt-in Docker path (unverified when no Docker engine runs).
# ---------------------------------------------------------------------------


def _docker_argv(
    image: str = DEFAULT_DOCKER_IMAGE,
    interpreter: str = DEFAULT_DOCKER_INTERPRETER,
    script: str = "",
) -> list[str]:
    """Build the container argv without host paths or starting a Docker engine.

    Uses ``docker`` by program name (resolved via ``PATH`` in the client env so
    no host absolute path enters ``argv``), ``-i`` so stdin reaches the
    extractor, ``--user 1000:1000`` for non-root execution, and
    ``--entrypoint <interpreter>`` so an image supervisor ENTRYPOINT cannot
    intercept or swallow the interpreter argument.
    """
    if not image or not interpreter:
        raise ValueError("image and interpreter must be non-empty")
    return [
        "docker",
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "1024",
        "--memory=512m",
        "--cpus=1",
        "--tmpfs",
        "/tmp:exec",
        "--user",
        "1000:1000",
        "--entrypoint",
        interpreter,
        "--env",
        "PYTHONUNBUFFERED=1",
        "--env",
        "PYTHONIOENCODING=utf-8",
        "--env",
        "PYTHONUTF8=1",
        image,
        "-c",
        script,
    ]


def _docker_daemon_available(client_env: dict[str, str], timeout: float = 5.0) -> bool:
    """Return True only when the Docker CLI and reachable daemon both respond."""
    if shutil.which("docker") is None:
        return False
    probe = _run_process(
        ["docker", "info"],
        b"",
        timeout=min(timeout, 5.0),
        output_limit=65536,
        env=client_env,
    )
    return not probe.spawn_failed and not probe.timed_out and probe.exit_code == 0


def _missing_package_from_module_error(
    stderr: str, required_packages: frozenset[str] | None = None
) -> str | None:
    """Return an extractor-required package named in a ModuleNotFoundError, if any.

    When *required_packages* is given, it is the authoritative requirement set
    (e.g. derived from the extractor source). Otherwise the declared
    EXTRACTOR_REQUIRED_PACKAGES are used.
    """
    required = EXTRACTOR_REQUIRED_PACKAGES if required_packages is None else required_packages
    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        # Typical forms: "ModuleNotFoundError: No module named 'yaml'"
        # or "No module named 'defusedxml'"
        marker = "No module named "
        if marker not in line:
            continue
        _, _, tail = line.partition(marker)
        name = tail.strip().strip("\"'`").split(".")[0]
        if name in required:
            return name
    return None


def _run_docker(
    script: str,
    *,
    timeout: float = 30.0,
    output_limit: int = 8 * 1024 * 1024,
    image: str = DEFAULT_DOCKER_IMAGE,
    interpreter: str = DEFAULT_DOCKER_INTERPRETER,
    content: str | bytes | None = None,
) -> SandboxResult:
    known_packages = _known_image_packages(image)
    if known_packages is not None:
        missing = sorted(_missing_extractor_packages(script, known_packages))
        if missing:
            package_list = ", ".join(missing)
            return SandboxResult(
                success=False,
                content=None,
                sandbox="subprocess",
                guarantees=dict(SUBPROCESS_GUARANTEES),
                exit_code=None,
                error_message=(f"抽出イメージに必要なパッケージがありません: {package_list}"),
                bytes_read=0,
            )

    client_env = _make_docker_client_env()
    if not _docker_daemon_available(client_env, timeout=timeout):
        return _run_subscript(
            script,
            timeout=timeout,
            output_limit=output_limit,
            content=content,
        )
    cmd = _docker_argv(image, interpreter, script)
    outcome = _run_process(
        cmd,
        _coerce_stdin_bytes(content),
        timeout=timeout,
        output_limit=output_limit,
        env=client_env,
    )
    # Only claim DOCKER_GUARANTEES (strong) when the container actually ran and
    # returned a real process exit code (not spawn failure or docker CLI/daemon
    # invocation errors 125/126/127).
    container_ran = (
        not outcome.spawn_failed
        and outcome.exit_code is not None
        and outcome.exit_code not in DOCKER_CLIENT_FAILURE_EXIT_CODES
    )
    if not container_ran:
        return _interpret(outcome, "subprocess", SUBPROCESS_GUARANTEES)

    missing_pkg = _missing_package_from_module_error(
        outcome.stderr, _extractor_nonstdlib_imports(script)
    )
    if missing_pkg is not None:
        # The container actually ran, but a required package was missing. Report the
        # engaged boundary honestly while keeping fail-safe, non-strong guarantees.
        return SandboxResult(
            success=False,
            content=None,
            sandbox="docker",
            guarantees=dict(SUBPROCESS_GUARANTEES),
            exit_code=outcome.exit_code,
            error_message=f"抽出イメージに必要なパッケージがありません: {missing_pkg}",
            bytes_read=outcome.bytes_read,
        )

    return _interpret(outcome, "docker", DOCKER_GUARANTEES)


# ---------------------------------------------------------------------------
# Extractor source code – never imported by the main process.
# These are tiny scripts that receive content on stdin and write JSON to stdout.
# ---------------------------------------------------------------------------

PLAINTEXT_EXTRACTOR_SOURCE: str = """\
import sys, json
content = sys.stdin.read()
body = content if content else None
print(json.dumps({"body": body}), flush=True)
"""

JSON_TEXT_EXTRACTOR_SOURCE: str = """\
import json, sys

def flatten(value, prefix, lines):
    if isinstance(value, dict):
        if not value:
            return
        for key, item in value.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            flatten(item, child, lines)
    elif isinstance(value, list):
        if not value:
            return
        for index, item in enumerate(value):
            child = f"{prefix}[{index}]" if prefix else f"[{index}]"
            flatten(item, child, lines)
    else:
        rendered = json.dumps(value, ensure_ascii=False)
        if prefix:
            lines.append(f"{prefix}: {rendered}")
        else:
            lines.append(rendered)

def main():
    raw = sys.stdin.read()
    try:
        parsed = json.loads(raw)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    lines = []
    flatten(parsed, "", lines)
    body = "\\n".join(lines).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""

YAML_TEXT_EXTRACTOR_SOURCE: str = """\
import json, sys
import yaml

def flatten(value, prefix, lines):
    if isinstance(value, dict):
        if not value:
            return
        for key, item in value.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            flatten(item, child, lines)
    elif isinstance(value, list):
        if not value:
            return
        for index, item in enumerate(value):
            child = f"{prefix}[{index}]" if prefix else f"[{index}]"
            flatten(item, child, lines)
    else:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
        if prefix:
            lines.append(f"{prefix}: {rendered}")
        else:
            lines.append(rendered)

def main():
    raw = sys.stdin.read()
    try:
        parsed = yaml.safe_load(raw)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    if parsed is None:
        print(json.dumps({"body": None}), flush=True)
        return
    lines = []
    flatten(parsed, "", lines)
    body = "\\n".join(lines).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""

XML_TEXT_EXTRACTOR_SOURCE: str = """\
import json, sys
import defusedxml.ElementTree as ET

def main():
    raw = sys.stdin.read()
    try:
        root = ET.fromstring(raw)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    chunks = []
    for text in root.itertext():
        if text is None:
            continue
        cleaned = " ".join(text.split())
        if cleaned:
            chunks.append(cleaned)
    body = "\\n".join(chunks).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""

HTML_TEXT_EXTRACTOR_SOURCE: str = """\
import json, sys
from html.parser import HTMLParser

class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0:
            self._chunks.append(data)

def main():
    raw = sys.stdin.read()
    try:
        parser = _TextExtractor()
        parser.feed(raw)
        parser.close()
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    chunks = []
    for text in parser._chunks:
        cleaned = " ".join(text.split())
        if cleaned:
            chunks.append(cleaned)
    body = "\\n".join(chunks).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""

TOML_TEXT_EXTRACTOR_SOURCE: str = """\
import json, sys
import tomllib

def flatten(value, prefix, lines):
    if isinstance(value, dict):
        if not value:
            return
        for key, item in value.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            flatten(item, child, lines)
    elif isinstance(value, list):
        if not value:
            return
        for index, item in enumerate(value):
            child = f"{prefix}[{index}]" if prefix else f"[{index}]"
            flatten(item, child, lines)
    else:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
        if prefix:
            lines.append(f"{prefix}: {rendered}")
        else:
            lines.append(rendered)

def main():
    raw = sys.stdin.read()
    try:
        parsed = tomllib.loads(raw)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    lines = []
    flatten(parsed, "", lines)
    body = "\\n".join(lines).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""

# OOXML (ZIP+XML) extractors. They read raw bytes from stdin.buffer and must
# never trust the archive: member names, member counts, and uncompressed sizes
# are all bounded before parsing. XML is parsed with defusedxml.
OOXML_MAX_MEMBERS = 512
OOXML_MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024

OOXML_GUARD_SOURCE: str = """\
import io, posixpath, zipfile

MAX_MEMBERS = 512
MAX_UNCOMPRESSED_BYTES = 32 * 1024 * 1024

def safe_name(name):
    if not name:
        return False
    if name.startswith("/") or name.startswith("\\\\"):
        return False
    # Reject drive letters and absolute-ish paths.
    if len(name) >= 2 and name[1] == ":":
        return False
    normalized = name.replace("\\\\", "/")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return False
    return True

def open_zip(raw):
    zf = zipfile.ZipFile(io.BytesIO(raw))
    infos = zf.infolist()
    if len(infos) > MAX_MEMBERS:
        raise ValueError("too_many_members")
    total = 0
    for info in infos:
        name = info.filename
        if not safe_name(name):
            raise ValueError("unsafe_member_name")
        size = int(getattr(info, "file_size", 0) or 0)
        if size < 0:
            raise ValueError("bad_member_size")
        total += size
        if total > MAX_UNCOMPRESSED_BYTES:
            raise ValueError("uncompressed_too_large")
    return zf

def read_member(zf, name):
    # Read at most MAX_UNCOMPRESSED_BYTES+1 to stay bounded even if metadata lies.
    with zf.open(name) as fh:
        data = fh.read(MAX_UNCOMPRESSED_BYTES + 1)
    if len(data) > MAX_UNCOMPRESSED_BYTES:
        raise ValueError("uncompressed_too_large")
    return data
"""

DOCX_TEXT_EXTRACTOR_SOURCE: str = (
    """\
import json, sys
import defusedxml.ElementTree as ET
"""
    + OOXML_GUARD_SOURCE
    + r"""
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

def paragraph_text(p):
    parts = []
    for node in p.iter():
        if node.tag == WORD_NS + "t" and node.text:
            parts.append(node.text)
        elif node.tag == WORD_NS + "tab":
            parts.append("\t")
        elif node.tag in {WORD_NS + "br", WORD_NS + "cr"}:
            parts.append("\n")
    return "".join(parts).strip()

def main():
    raw = sys.stdin.buffer.read()
    try:
        with open_zip(raw) as zf:
            names = set(zf.namelist())
            doc_name = "word/document.xml"
            if doc_name not in names:
                print(json.dumps({"body": None}), flush=True)
                return
            xml_bytes = read_member(zf, doc_name)
            root = ET.fromstring(xml_bytes)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    lines = []
    for p in root.iter(WORD_NS + "p"):
        text = paragraph_text(p)
        if text:
            lines.append(text)
    body = "\n".join(lines).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""
)

XLSX_TEXT_EXTRACTOR_SOURCE: str = (
    """\
import json, sys, posixpath
import defusedxml.ElementTree as ET
"""
    + OOXML_GUARD_SOURCE
    + r"""
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

def local(tag):
    return tag.split("}", 1)[1] if "}" in tag else tag

def child_text(node):
    parts = []
    for t in node.iter():
        if local(t.tag) == "t" and t.text:
            parts.append(t.text)
    return "".join(parts)

def load_shared_strings(zf, names):
    path = "xl/sharedStrings.xml"
    if path not in names:
        return []
    root = ET.fromstring(read_member(zf, path))
    strings = []
    for si in root.iter():
        if local(si.tag) == "si":
            strings.append(child_text(si))
    return strings

def load_workbook_rels(zf, names):
    rels_path = "xl/_rels/workbook.xml.rels"
    mapping = {}
    if rels_path not in names:
        return mapping
    root = ET.fromstring(read_member(zf, rels_path))
    for rel in root.iter():
        if local(rel.tag) != "Relationship":
            continue
        rid = rel.attrib.get("Id")
        target = rel.attrib.get("Target", "")
        if not rid or not target:
            continue
        # Resolve target relative to xl/
        if target.startswith("/"):
            resolved = target.lstrip("/")
        else:
            resolved = posixpath.normpath(posixpath.join("xl", target))
        mapping[rid] = resolved
    return mapping

def load_sheet_order(zf, names):
    wb_path = "xl/workbook.xml"
    if wb_path not in names:
        return []
    rels = load_workbook_rels(zf, names)
    root = ET.fromstring(read_member(zf, wb_path))
    sheets = []
    for node in root.iter():
        if local(node.tag) != "sheet":
            continue
        name = node.attrib.get("name", "")
        rid = node.attrib.get("{%s}id" % REL_NS) or node.attrib.get("r:id") or node.attrib.get("id")
        target = rels.get(rid, "")
        sheets.append((name, target))
    return sheets

def cell_value(cell, shared_strings):
    t = cell.attrib.get("t", "")
    if t == "inlineStr":
        for n in cell.iter():
            if local(n.tag) == "is":
                return child_text(n).strip()
        return ""
    v_node = None
    for n in cell:
        if local(n.tag) == "v":
            v_node = n
            break
    if v_node is None or v_node.text is None:
        # formula string result may be in <is> or absent; try <is>
        for n in cell.iter():
            if local(n.tag) == "is":
                return child_text(n).strip()
        return ""
    raw = v_node.text
    if t == "s":
        try:
            idx = int(raw)
        except Exception:
            return raw.strip()
        if 0 <= idx < len(shared_strings):
            return str(shared_strings[idx]).strip()
        return ""
    if t == "b":
        return "1" if raw.strip() == "1" else "0"
    return raw.strip()

def extract_sheet(zf, target, shared_strings):
    if not target or target not in zf.namelist():
        return []
    root = ET.fromstring(read_member(zf, target))
    rows_out = []
    for row in root.iter():
        if local(row.tag) != "row":
            continue
        vals = []
        for cell in row:
            if local(cell.tag) != "c":
                continue
            val = cell_value(cell, shared_strings)
            if val:
                vals.append(val)
        if vals:
            rows_out.append("\t".join(vals))
    return rows_out

def main():
    raw = sys.stdin.buffer.read()
    try:
        with open_zip(raw) as zf:
            names = set(zf.namelist())
            shared_strings = load_shared_strings(zf, names)
            sheets = load_sheet_order(zf, names)
            if not sheets:
                # fallback: any worksheets
                sheets = [("", n) for n in sorted(names) if n.startswith("xl/worksheets/sheet")]
            lines = []
            for sheet_name, target in sheets:
                if sheet_name:
                    lines.append(f"[{sheet_name}]")
                rows = []
                try:
                    rows = extract_sheet(zf, target, shared_strings)
                except Exception:
                    rows = []
                lines.extend(rows)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    body = "\n".join(line for line in lines if line is not None).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""
)

PPTX_TEXT_EXTRACTOR_SOURCE: str = (
    """\
import json, sys, re
import defusedxml.ElementTree as ET
"""
    + OOXML_GUARD_SOURCE
    + r"""
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"

def slide_number(name):
    m = re.search(r"slide(\d+)\.xml$", name)
    return int(m.group(1)) if m else 10**9

def extract_slide(zf, name):
    root = ET.fromstring(read_member(zf, name))
    lines = []
    for para in root.iter(A_NS + "p"):
        parts = []
        for node in para.iter():
            if node.tag == A_NS + "t" and node.text:
                parts.append(node.text)
            elif node.tag == A_NS + "br":
                parts.append("\n")
        text = "".join(parts).strip()
        if text:
            lines.append(text)
    return lines

def main():
    raw = sys.stdin.buffer.read()
    try:
        with open_zip(raw) as zf:
            names = [
                n
                for n in zf.namelist()
                if n.startswith("ppt/slides/slide") and n.endswith(".xml")
            ]
            names.sort(key=slide_number)
            lines = []
            for name in names:
                n = slide_number(name)
                lines.append(f"[slide {n}]")
                try:
                    slide_lines = extract_slide(zf, name)
                except Exception:
                    slide_lines = []
                lines.extend(slide_lines)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    body = "\n".join(line for line in lines if line is not None).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""
)

PDF_TEXT_EXTRACTOR_SOURCE: str = """\
import io, json, sys
from pypdf import PdfReader

def main():
    raw = sys.stdin.buffer.read()
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception:
                ok = 0
            if not ok:
                print(json.dumps({"body": None}), flush=True)
                return
        pages = []
        any_text = False
        for index, page in enumerate(reader.pages, start=1):
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            text = text.replace("\\r\\n", "\\n").replace("\\r", "\\n").strip()
            if text:
                any_text = True
            pages.append(f"[page {index}]\\n{text}".rstrip())
        if not any_text:
            print(json.dumps({"body": None}), flush=True)
            return
        body = "\\n\\n".join(pages).strip()
        print(json.dumps({"body": body or None}), flush=True)
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return

main()
"""

IMAGE_OCR_EXTRACTOR_SOURCE: str = """\
import io, json, os, shutil, sys

MAX_IMAGE_PIXELS = 89_478_485  # explicit upper limit (Pillow default) against decompression bombs

def _fail(reason):
    sys.stderr.write(reason + "\\n")
    sys.stderr.flush()
    print(json.dumps({"body": None, "error": reason}), flush=True)
    raise SystemExit(2)

def main():
    raw = sys.stdin.buffer.read()
    try:
        from PIL import Image
    except Exception:
        _fail("tesseract_not_installed: PIL unavailable")

    try:
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(raw)) as img:
            # Force decode to reject corrupt/disguised payloads and enforce pixel limit.
            img.load()
            image = img.copy()
    except Exception:
        # Broken/disguised image or decompression-bomb guard.
        print(json.dumps({"body": None}), flush=True)
        return

    try:
        import pytesseract
        from pytesseract import TesseractNotFoundError
    except Exception:
        _fail("tesseract_not_installed: pytesseract unavailable")

    cmd = os.environ.get("LOCUS_TESSERACT_CMD") or shutil.which("tesseract")
    if not cmd:
        _fail("tesseract_not_installed: tesseract binary not found")
    pytesseract.pytesseract.tesseract_cmd = cmd

    try:
        text = pytesseract.image_to_string(image)
    except TesseractNotFoundError:
        _fail("tesseract_not_installed: tesseract binary not found")
    except Exception as exc:
        # If the command is missing/unexecutable, surface as tesseract_not_installed.
        msg = str(exc).lower()
        missing = (
            "not found" in msg
            or "not installed" in msg
            or "no such file" in msg
        )
        if "tesseract" in msg and missing:
            _fail("tesseract_not_installed: " + str(exc))
        print(json.dumps({"body": None}), flush=True)
        return

    if text is None or not str(text).strip():
        # Empty/whitespace OCR result must not become ready.
        print(json.dumps({"body": None}), flush=True)
        return

    body = str(text).strip()
    print(json.dumps({"body": body}), flush=True)

main()
"""

INI_TEXT_EXTRACTOR_SOURCE: str = """\
import configparser, json, sys

def main():
    raw = sys.stdin.read()
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    try:
        parser.read_string(raw)
    except configparser.MissingSectionHeaderError:
        try:
            parser.read_string("[DEFAULT]\\n" + raw)
        except Exception:
            print(json.dumps({"body": None}), flush=True)
            return
    except Exception:
        print(json.dumps({"body": None}), flush=True)
        return
    lines = []
    for section in parser.sections():
        section_lines = []
        for key, value in parser.items(section, raw=True):
            if section != parser.default_section and key in parser.defaults():
                continue
            section_lines.append(f"{key} = {value}")
        if section_lines:
            lines.append(f"[{section}]")
            lines.extend(section_lines)
    if parser.defaults():
        for key, value in parser.defaults().items():
            lines.append(f"DEFAULT.{key} = {value}")
    body = "\\n".join(lines).strip()
    print(json.dumps({"body": body or None}), flush=True)

main()
"""

EXTRACTOR_SOURCE: dict[str, str] = {
    "plaintext": PLAINTEXT_EXTRACTOR_SOURCE,
    "json_text": JSON_TEXT_EXTRACTOR_SOURCE,
    "yaml_text": YAML_TEXT_EXTRACTOR_SOURCE,
    "xml_text": XML_TEXT_EXTRACTOR_SOURCE,
    "html_text": HTML_TEXT_EXTRACTOR_SOURCE,
    "toml_text": TOML_TEXT_EXTRACTOR_SOURCE,
    "ini_text": INI_TEXT_EXTRACTOR_SOURCE,
    "docx_text": DOCX_TEXT_EXTRACTOR_SOURCE,
    "xlsx_text": XLSX_TEXT_EXTRACTOR_SOURCE,
    "pptx_text": PPTX_TEXT_EXTRACTOR_SOURCE,
    "pdf_text": PDF_TEXT_EXTRACTOR_SOURCE,
    "image_ocr": IMAGE_OCR_EXTRACTOR_SOURCE,
    "infinite_loop": """\
import sys, json
# Synthetic infinite-loop extractor – will be killed by timeout.
# It never returns cleanly, so the pipeline quarantines it.
content = sys.stdin.read()
body = content if content else None
print(json.dumps({"body": body}), flush=True)
while True:
    pass
""",
    "output_flood": """\
import sys, json
# Synthetic output-flood extractor – writes unbounded stdout,
# triggering the output-byte limit cutoff and quarantine.
content = sys.stdin.read()
body = content if content else None
# Write a large amount of data to exceed output_limit
extra = "z" * (25 * 1024 * 1024)  # 25 MiB extra output
sys.stdout.write(extra)
sys.stdout.flush()
print(json.dumps({"body": body}), flush=True)
""",
    "env_reader": """\
import sys, json, os
# Synthetic extractor that reads a specific environment variable.
# Used to verify that parent env vars do not leak into extraction output.
env_key = "EXTRACTED_VAR"
env_value = os.environ.get(env_key, "(not set)")
# Put the observed value in body so a leak is observable through the normal
# extraction result channel (and not masked by null-body failure handling).
body = env_value
print(json.dumps({"body": body}), flush=True)
""",
}


# ---------------------------------------------------------------------------
# _resolve_extractor – look up extractor source by format name.
# This is safe to import from the main process because it only reads a
# module-level constant dict; it never imports a parser library.
# ---------------------------------------------------------------------------


def _resolve_extractor(format_name: str) -> str | None:
    """Return the extractor source code string for a given format name, or None."""
    return EXTRACTOR_SOURCE.get(format_name)


# ---------------------------------------------------------------------------
# _build_extractor_script – construct a runnable Python script from source.
# ---------------------------------------------------------------------------


def _build_extractor_script(source: str, content: str | bytes) -> str:
    # The source code already reads from stdin and outputs JSON.
    # We just pass the source through; the subprocess will execute it.
    # The source (e.g. PLAINTEXT_EXTRACTOR_SOURCE) already handles stdin.
    return source


# ---------------------------------------------------------------------------
# extract_with_sandbox – high-level entrypoint.
# ---------------------------------------------------------------------------


def extract_with_sandbox(
    format_name: str,
    content: str | bytes,
    *,
    timeout: float = 30.0,
    output_limit: int = 8 * 1024 * 1024,
    use_docker: bool = False,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    docker_interpreter: str = DEFAULT_DOCKER_INTERPRETER,
) -> SandboxResult:
    """Resolve format → extractor source → run in sandbox.

    ``content`` may be text (str) or raw bytes. Bytes are passed to the
    extractor child process as stdin bytes unchanged; text is UTF-8 encoded.

    Returns a SandboxResult whose .content holds the extractor's raw JSON
    envelope stdout (for example ``{"body": ...}``), or None on failure. The
    envelope is not unwrapped here; callers that need the extracted text must
    parse ``.content`` and read ``body``. ``.guarantees`` tells the operator what
    containment was actually provided. Strong Docker guarantees are reported only
    when a Docker container actually executed and returned an exit code.
    """
    source = _resolve_extractor(format_name)
    if source is None:
        return SandboxResult(
            success=False,
            content=None,
            sandbox="subprocess",
            guarantees=dict(SUBPROCESS_GUARANTEES),
            exit_code=1,
            error_message="サポートされていない形式です",
        )

    script = _build_extractor_script(source, content)
    if use_docker:
        return _run_docker(
            script,
            timeout=timeout,
            output_limit=output_limit,
            image=docker_image,
            interpreter=docker_interpreter,
            content=content,
        )
    return _run_subscript(script, timeout=timeout, output_limit=output_limit, content=content)
