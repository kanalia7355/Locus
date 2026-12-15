# ruff: noqa: S603, S108
"""Docker-only execution boundary for model-generated plotting code.

Unlike document extraction (:mod:`app.sandbox`), plotting has **no** host
interpreter path. :func:`run_plot_code` never starts a host ``subprocess``: when
the Docker client or the daemon is unavailable it fails closed, because a
plausible-looking figure that was not contained is worse than no figure at all
(owner ruling 2026-12-09, T-PH6-114).

Only one verified image (PNG signature, or an SVG that passes sanitization) and
a bounded stdout string ever leave the container. Reference data is handed to
the container as JSON on stdin only; no host volume is mounted, so generated
code cannot modify the original document on the host.

The container image must run with ``--network none`` and ship only the Python
standard library (``python:3.13-slim-bookworm`` does). Generated code therefore
writes ``/tmp/figure.svg`` or ``/tmp/figure.svg``-style output with the standard
library, or defines ``plot(data)`` and returns the bytes/str itself.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from app import sandbox

Json = dict[str, Any]

# ---------------------------------------------------------------------------
# Plot-specific limits (separate from extraction limits on purpose)
# ---------------------------------------------------------------------------

PLOT_TIMEOUT_SECONDS: float = 25.0
PLOT_MAX_IMAGE_BYTES: int = 2 * 1024 * 1024
PLOT_MAX_STDOUT_CHARS: int = 4000
PLOT_OUTPUT_LIMIT_BYTES: int = 8 * 1024 * 1024
PLOT_MAX_CODE_CHARS: int = 20_000
PLOT_MAX_DATA_CHARS: int = 200_000

# Image resolution order: environment override -> local QA receipt -> default.
PLOT_IMAGE_ENV: str = "LOCUS_PLOT_DOCKER_IMAGE"
PLOT_DEFAULT_IMAGE: str = "python:3.13-slim-bookworm"
PLOT_DOCKER_INTERPRETER: str = "python"
PLOT_PIDS_LIMIT: str = "256"
PLOT_MEMORY_LIMIT: str = "512m"
PLOT_CPU_LIMIT: str = "1"
PLOT_TMPFS: str = "/tmp:exec"
PLOT_CONTAINER_USER: str = "1000:1000"
PLOT_QA_RECEIPT: Path = Path(__file__).resolve().parents[2] / ".loop/runtime/qa-image.json"

PNG_SIGNATURE: bytes = b"\x89PNG\r\n\x1a\n"
_SVG_NAMESPACES: tuple[str, ...] = (
    "http://www.w3.org/2000/svg",
    "http://www.w3.org/1999/xlink",
)
_UNSAFE_SVG = re.compile(
    r"<script|<\s*foreignObject|on[a-zA-Z]+\s*=|javascript:|https?://",
    re.IGNORECASE,
)
_PLOT_FENCE = re.compile(
    r"```[ \t]*python:plot[ \t]*\r?\n(.*?)(?:```|\Z)",
    re.DOTALL | re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Container payload – the exact script that runs inside the container
# ---------------------------------------------------------------------------

# The body never references host paths and always emits one JSON envelope on
# stdout. Limits are injected by plot_wrapper_source() so this module stays the
# single source of truth for the numbers.
PLOT_WRAPPER_BODY: str = r'''
import base64, json, os, sys, traceback

FIGURES = ("/tmp/figure.png", "/tmp/figure.svg")
PNG = b"\x89PNG\r\n\x1a\n"


class Capture:
    """Bounded stdout capture: overflowing output is a failure, not a truncation."""

    def __init__(self, limit):
        self.parts = []
        self.size = 0
        self.limit = limit
        self.overflow = False

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        room = self.limit - self.size
        if len(text) > room:
            self.overflow = True
            if room > 0:
                self.parts.append(text[:room])
                self.size += room
            return len(text)
        self.parts.append(text)
        self.size += len(text)
        return len(text)

    def flush(self):
        return None

    def value(self):
        return "".join(self.parts)


def cleanup():
    for path in FIGURES:
        try:
            os.remove(path)
        except OSError:
            pass


def store(value):
    raw = value.encode("utf-8") if isinstance(value, str) else value
    if not isinstance(raw, bytes):
        return
    target = "/tmp/figure.png" if raw.startswith(PNG) else "/tmp/figure.svg"
    with open(target, "wb") as handle:
        handle.write(raw)


def figure():
    for path in FIGURES:
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_IMAGE_BYTES + 1)
        except OSError:
            continue
        if raw:
            return path, raw
    return None, b""


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    code = payload.get("code") or ""
    data = payload.get("data")
    capture = Capture(MAX_STDOUT_CHARS)
    real_stdout = sys.stdout
    namespace = {"__name__": "__plot__", "data": data, "DATA": data}
    status, error = "ok", None
    cleanup()
    try:
        sys.stdout = capture
        exec(compile(code, "<plot>", "exec"), namespace)
        plot = namespace.get("plot")
        if callable(plot):
            returned = plot(data)
            if returned is not None:
                store(returned)
    except BaseException as exc:
        status = "failed"
        error = "".join(traceback.format_exception_only(type(exc), exc)).strip()[:400]
    finally:
        sys.stdout = real_stdout
    encoded, mime = None, None
    if status == "ok":
        path, raw = figure()
        if not raw:
            status = "failed"
            error = "図が生成されませんでした (/tmp/figure.svg または /tmp/figure.png)"
        elif len(raw) > MAX_IMAGE_BYTES:
            status = "failed"
            error = "画像サイズが上限を超えました"
        else:
            mime = "image/png" if path.endswith(".png") else "image/svg+xml"
            encoded = base64.b64encode(raw).decode("ascii")
    if capture.overflow and status == "ok":
        status, error, encoded, mime = "failed", "標準出力が上限を超えました", None, None
    envelope = {
        "status": status,
        "mime_type": mime,
        "image_base64": encoded,
        "stdout": capture.value(),
        "error": error,
    }
    real_stdout.write(json.dumps(envelope))
    real_stdout.flush()


main()
'''


def plot_wrapper_source() -> str:
    """Return the container script with this module's limits injected."""
    header = (
        f"MAX_IMAGE_BYTES = {PLOT_MAX_IMAGE_BYTES}\nMAX_STDOUT_CHARS = {PLOT_MAX_STDOUT_CHARS}\n"
    )
    return header + PLOT_WRAPPER_BODY


# ---------------------------------------------------------------------------
# Result value
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlotResult:
    """Outcome of one plotting attempt.

    ``docker`` records whether a container actually ran; it is never True on a
    refusal, so a caller cannot report containment that was not engaged.
    """

    status: str
    mime_type: str | None
    image_base64: str | None
    code: str
    stdout: str
    error: str | None
    docker: bool = False

    @property
    def sandbox(self) -> str | None:
        return "docker" if self.docker else None

    def message_plot(self, source_kind: str) -> Json:
        """Project the result into the message ``plot`` shape (backend contract)."""
        return {
            "status": self.status,
            "mime_type": self.mime_type,
            "image_base64": self.image_base64,
            "code": self.code,
            "stdout": self.stdout,
            "error": self.error,
            "source_kind": source_kind,
            "sandbox": self.sandbox,
        }


def _failed(code: str, error: str, *, docker: bool = False) -> PlotResult:
    return PlotResult(
        status="failed",
        mime_type=None,
        image_base64=None,
        code=code,
        stdout="",
        error=error,
        docker=docker,
    )


# ---------------------------------------------------------------------------
# Image resolution and container argv
# ---------------------------------------------------------------------------


def plot_image() -> str:
    """Resolve the plotting image: env override, QA receipt, then the default."""
    override = os.environ.get(PLOT_IMAGE_ENV, "").strip()
    if override:
        return override
    try:
        receipt = json.loads(PLOT_QA_RECEIPT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        receipt = None
    if isinstance(receipt, dict):
        image_id = receipt.get("image_id")
        if isinstance(image_id, str) and image_id.strip():
            return image_id.strip()
    return PLOT_DEFAULT_IMAGE


def _docker_argv(image: str, name: str) -> list[str]:
    """Build the container argv; no host path ever enters it.

    Mirrors :func:`app.sandbox._docker_argv` with the plot-specific pids limit
    and image. ``-i`` carries the JSON payload on stdin, ``--entrypoint`` keeps
    an image supervisor from intercepting the interpreter, and ``--user`` runs
    the generated code as an unprivileged uid.
    """
    if not image or not name:
        raise ValueError("image and name must be non-empty")
    return [
        "docker",
        "run",
        "--rm",
        "-i",
        "--name",
        name,
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        PLOT_PIDS_LIMIT,
        f"--memory={PLOT_MEMORY_LIMIT}",
        f"--cpus={PLOT_CPU_LIMIT}",
        "--tmpfs",
        PLOT_TMPFS,
        "--user",
        PLOT_CONTAINER_USER,
        "--entrypoint",
        PLOT_DOCKER_INTERPRETER,
        "--env",
        "PYTHONUNBUFFERED=1",
        "--env",
        "PYTHONIOENCODING=utf-8",
        "--env",
        "PYTHONUTF8=1",
        image,
        "-c",
        plot_wrapper_source(),
    ]


def _docker_daemon_available(client_env: dict[str, str], timeout: float = 5.0) -> bool:
    """True only when the Docker CLI and a reachable daemon both respond."""
    return sandbox._docker_daemon_available(client_env, timeout=timeout)


def docker_available() -> bool:
    """Public probe: can the plotting container runtime be reached right now?"""
    return _docker_daemon_available(sandbox._make_docker_client_env())


def _discard_container(name: str, client_env: dict[str, str]) -> None:
    """Remove a container left behind by a timeout or output cutoff (bounded)."""
    sandbox._run_process(
        ["docker", "rm", "-f", name],
        b"",
        timeout=10.0,
        output_limit=65536,
        env=client_env,
    )


# ---------------------------------------------------------------------------
# Image verification – the only bytes allowed out of the container
# ---------------------------------------------------------------------------


def _svg_root_ok(text: str) -> bool:
    """True when the document's root element is ``<svg>``."""
    body = text.lstrip()
    body = re.sub(r"^<\?xml[^>]*\?>", "", body).lstrip()
    body = re.sub(r"^<!--.*?-->", "", body, flags=re.DOTALL).lstrip()
    if not re.match(r"<svg[\s>/]", body, re.IGNORECASE):
        return False
    return body.rstrip().lower().endswith("</svg>")


def _svg_is_safe(text: str) -> bool:
    """Reject scripts, event handlers, javascript: URLs and external references.

    The two SVG namespace URIs are structural identifiers rather than fetches, so
    they are removed before the ``http(s)://`` check; every other absolute URL is
    treated as an external reference and rejected.
    """
    body = text
    for namespace in _SVG_NAMESPACES:
        body = body.replace(namespace, "")
    return _UNSAFE_SVG.search(body) is None


def verify_image(raw: bytes, mime_type: str | None) -> tuple[str | None, str | None]:
    """Return ``(verified_mime_type, error)``; exactly one side is None."""
    if not raw:
        return None, "画像が返されませんでした"
    if len(raw) > PLOT_MAX_IMAGE_BYTES:
        return None, "画像サイズが上限を超えました"
    declared = (mime_type or "").strip().lower()
    if declared == "image/png" or raw.startswith(PNG_SIGNATURE):
        if not raw.startswith(PNG_SIGNATURE) or b"IEND" not in raw[-64:]:
            return None, "PNG 画像の形式が不正です"
        return "image/png", None
    if declared in {"image/svg+xml", "image/svg"} or raw.lstrip().startswith(b"<"):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, "SVG を UTF-8 として解釈できませんでした"
        if not _svg_root_ok(text):
            return None, "SVG のルート要素が <svg> ではありません"
        if not _svg_is_safe(text):
            return None, "SVG の内容が安全でないため拒否しました"
        return "image/svg+xml", None
    return None, "対応していない画像形式です"


# ---------------------------------------------------------------------------
# Plot code extraction from an answer
# ---------------------------------------------------------------------------


def extract_plot_code(text: str) -> str | None:
    """Return the first ```` ```python:plot ```` block body, or None."""
    if not text:
        return None
    match = _PLOT_FENCE.search(text)
    if match is None:
        return None
    code = match.group(1)
    return code if code.strip() else None


def strip_plot_fences(text: str) -> str:
    """Remove plot code blocks, keeping the surrounding prose."""
    if not text:
        return ""
    return _PLOT_FENCE.sub(" ", text)


# ---------------------------------------------------------------------------
# run_plot_code – the only entrypoint, and it never falls back to the host
# ---------------------------------------------------------------------------


def _interpret(code: str, stdout: str) -> PlotResult:
    try:
        envelope = json.loads(stdout)
    except ValueError:
        envelope = None
    if not isinstance(envelope, dict):
        return _failed(code, "作図の応答を解釈できませんでした", docker=True)
    captured = envelope.get("stdout")
    text = captured[:PLOT_MAX_STDOUT_CHARS] if isinstance(captured, str) else ""
    if envelope.get("status") != "ok":
        reason = envelope.get("error")
        message = reason if isinstance(reason, str) and reason else "作図に失敗しました"
        return PlotResult(
            status="failed",
            mime_type=None,
            image_base64=None,
            code=code,
            stdout=text,
            error=message,
            docker=True,
        )
    encoded = envelope.get("image_base64")
    declared = envelope.get("mime_type")
    if not isinstance(encoded, str) or not encoded:
        return PlotResult(
            status="failed",
            mime_type=None,
            image_base64=None,
            code=code,
            stdout=text,
            error="画像が返されませんでした",
            docker=True,
        )
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return PlotResult(
            status="failed",
            mime_type=None,
            image_base64=None,
            code=code,
            stdout=text,
            error="画像データを復号できませんでした",
            docker=True,
        )
    mime, error = verify_image(raw, declared if isinstance(declared, str) else None)
    if error is not None or mime is None:
        return PlotResult(
            status="failed",
            mime_type=None,
            image_base64=None,
            code=code,
            stdout=text,
            error=error or "画像を検証できませんでした",
            docker=True,
        )
    return PlotResult(
        status="ok",
        mime_type=mime,
        image_base64=base64.b64encode(raw).decode("ascii"),
        code=code,
        stdout=text,
        error=None,
        docker=True,
    )


def run_plot_code(
    code: str,
    *,
    data: Json | None = None,
    image: str | None = None,
    timeout: float = PLOT_TIMEOUT_SECONDS,
) -> PlotResult:
    """Run plotting *code* in a Docker container, or fail closed.

    There is deliberately no host-execution branch: when the daemon is
    unreachable, the container cannot start, the run times out, an output or
    image limit is exceeded, or the image fails verification, the result is a
    failure without any image. ``data`` is serialized to JSON and written to the
    container's stdin; no host directory is mounted.
    """
    if not isinstance(code, str) or not code.strip():
        return _failed("", "実行する作図コードがありません")
    if len(code) > PLOT_MAX_CODE_CHARS:
        return _failed(code[:PLOT_MAX_CODE_CHARS], "作図コードが長すぎます")
    payload = json.dumps({"code": code, "data": data}, ensure_ascii=False).encode("utf-8")
    if len(payload) > PLOT_MAX_CODE_CHARS + PLOT_MAX_DATA_CHARS:
        return _failed(code, "作図に渡すデータが大きすぎます")
    client_env = sandbox._make_docker_client_env()
    if not _docker_daemon_available(client_env, timeout=min(timeout, 5.0)):
        return _failed(code, "Docker 隔離環境利用不可: Docker デーモンに接続できません")
    name = "locus-plot-" + uuid4().hex
    outcome = sandbox._run_process(
        _docker_argv(image or plot_image(), name),
        payload,
        timeout=timeout,
        output_limit=PLOT_OUTPUT_LIMIT_BYTES,
        env=client_env,
    )
    if outcome.spawn_failed:
        return _failed(code, "Docker 隔離環境利用不可: コンテナを起動できませんでした")
    if outcome.timed_out:
        _discard_container(name, client_env)
        return _failed(code, f"実時間上限超過 ({timeout:g} 秒)", docker=True)
    if outcome.exceeded:
        _discard_container(name, client_env)
        return _failed(code, "出力バイト数上限超過", docker=True)
    if outcome.exit_code in sandbox.DOCKER_CLIENT_FAILURE_EXIT_CODES:
        return _failed(code, "Docker 隔離環境利用不可: コンテナを起動できませんでした")
    if outcome.exit_code != 0:
        # The client succeeded, so a container did start and run: report the
        # boundary as engaged even though the run failed.
        return _failed(
            code, f"コンテナが異常終了しました (exit_code={outcome.exit_code})", docker=True
        )
    return _interpret(code, outcome.stdout)
