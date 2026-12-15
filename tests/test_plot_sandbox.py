"""Fail-closed plotting sandbox and provenance contract (T-PH6-114).

No Docker daemon is contacted here: every container interaction is replaced by a
synthetic outcome, so these checks prove the refusal and the wiring without
claiming that containment itself was exercised. Real containment evidence lives
in `tests/integration/test_live_plot_docker.py` (`LOCUS_LIVE_DOCKER=1`).
"""

import base64
import json
import struct
import subprocess
import zlib
from types import SimpleNamespace
from typing import Any

import app.plot_sandbox as plot_sandbox
import app.sandbox as sandbox
import pytest
from app.service import Json, Service
from fastapi.testclient import TestClient
from test_api import ORIGIN, client_for, login
from test_security import CallbackScanner


def _png() -> bytes:
    """Return a minimal, well-formed 1x1 PNG (signature, IHDR, IDAT, IEND)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        plot_sandbox.PNG_SIGNATURE
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
        + chunk(b"IEND", b"")
    )


def _ok_result(code: str) -> plot_sandbox.PlotResult:
    return plot_sandbox.PlotResult(
        status="ok",
        mime_type="image/png",
        image_base64=base64.b64encode(_png()).decode("ascii"),
        code=code,
        stdout="synthetic stdout",
        error=None,
        docker=True,
    )


# ---------------------------------------------------------------------------
# 1. Docker unavailable ⇒ fail closed, no host child process (AC1)
# ---------------------------------------------------------------------------


def test_docker_unavailable_fails_closed_without_host_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[Any] = []

    def record(*args: Any, **kwargs: Any) -> None:
        started.append((args, kwargs))
        raise AssertionError("plotting must never start a host child process")

    monkeypatch.setattr(plot_sandbox, "_docker_daemon_available", lambda *_a, **_k: False)
    monkeypatch.setattr(subprocess, "Popen", record)

    result = plot_sandbox.run_plot_code("print('no figure')")

    assert started == [], "a host subprocess was started for plotting"
    assert result.status == "failed"
    assert result.mime_type is None and result.image_base64 is None
    assert result.sandbox is None and result.docker is False
    assert "Docker 隔離環境利用不可" in (result.error or "")


@pytest.mark.parametrize(
    "outcome",
    [
        SimpleNamespace(
            exit_code=None, stdout="", spawn_failed=True, timed_out=False, exceeded=False
        ),
        SimpleNamespace(
            exit_code=125, stdout="", spawn_failed=False, timed_out=False, exceeded=False
        ),
        SimpleNamespace(
            exit_code=None, stdout="", spawn_failed=False, timed_out=True, exceeded=False
        ),
        SimpleNamespace(
            exit_code=-1, stdout="", spawn_failed=False, timed_out=False, exceeded=True
        ),
    ],
)
def test_container_failure_never_falls_back_to_host(
    monkeypatch: pytest.MonkeyPatch, outcome: SimpleNamespace
) -> None:
    commands: list[list[str]] = []

    def fake_run(command: list[str], stdin_data: bytes, **_: Any) -> SimpleNamespace:
        commands.append(command)
        return outcome

    monkeypatch.setattr(plot_sandbox, "_docker_daemon_available", lambda *_a, **_k: True)
    monkeypatch.setattr(sandbox, "_run_process", fake_run)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_k: pytest.fail("no host subprocess may be used as a fallback"),
    )

    result = plot_sandbox.run_plot_code("print('x')")

    assert result.status == "failed" and result.image_base64 is None
    assert commands, "the Docker client must be attempted before failing"
    assert {command[0] for command in commands} == {"docker"}


def test_started_container_that_crashes_still_reports_docker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero exit that is not a Docker client failure means a container ran."""
    monkeypatch.setattr(plot_sandbox, "_docker_daemon_available", lambda *_a, **_k: True)
    monkeypatch.setattr(
        sandbox,
        "_run_process",
        lambda *_a, **_k: SimpleNamespace(
            exit_code=137, stdout="", spawn_failed=False, timed_out=False, exceeded=False
        ),
    )

    result = plot_sandbox.run_plot_code("print('x')")

    assert result.status == "failed" and result.image_base64 is None
    assert result.sandbox == "docker"


def test_container_argv_keeps_the_strict_flags() -> None:
    argv = plot_sandbox._docker_argv(plot_sandbox.PLOT_DEFAULT_IMAGE, "locus-plot-test")
    joined = " ".join(argv)
    for flag in (
        "--rm",
        "-i",
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pids-limit 256",
        "--memory=512m",
        "--cpus=1",
        "--tmpfs /tmp:exec",
        "--user 1000:1000",
        "--entrypoint python",
    ):
        assert flag in joined, f"missing containment flag: {flag}"
    assert argv[-1] == plot_sandbox.plot_wrapper_source()
    assert argv.index(plot_sandbox.PLOT_DEFAULT_IMAGE) < len(argv) - 2


def test_plot_image_resolution_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    receipt = tmp_path / "qa-image.json"
    receipt.write_text(json.dumps({"image_id": "receipt-image:1"}), encoding="utf-8")
    monkeypatch.setattr(plot_sandbox, "PLOT_QA_RECEIPT", receipt)

    monkeypatch.delenv(plot_sandbox.PLOT_IMAGE_ENV, raising=False)
    assert plot_sandbox.plot_image() == "receipt-image:1"

    monkeypatch.setenv(plot_sandbox.PLOT_IMAGE_ENV, "override-image:2")
    assert plot_sandbox.plot_image() == "override-image:2"

    monkeypatch.delenv(plot_sandbox.PLOT_IMAGE_ENV, raising=False)
    receipt.unlink()
    assert plot_sandbox.plot_image() == plot_sandbox.PLOT_DEFAULT_IMAGE


# ---------------------------------------------------------------------------
# 2. Plot block extraction and image verification
# ---------------------------------------------------------------------------


def test_plot_code_block_is_extracted_and_removed_from_prose() -> None:
    answer = "前書きです。\n\n```python:plot\nprint('figure')\n```\n\n後書きです [1]。"
    code = plot_sandbox.extract_plot_code(answer)
    assert code is not None and "print('figure')" in code
    stripped = plot_sandbox.strip_plot_fences(answer)
    assert "python:plot" not in stripped and "後書き" in stripped
    assert plot_sandbox.extract_plot_code("図はありません") is None
    assert plot_sandbox.extract_plot_code("```python:plot\n\n```") is None


def test_png_signature_is_verified() -> None:
    mime, error = plot_sandbox.verify_image(_png(), "image/png")
    assert (mime, error) == ("image/png", None)
    wrong, reason = plot_sandbox.verify_image(b"not a png", "image/png")
    assert wrong is None and reason == "PNG 画像の形式が不正です"
    truncated, reason = plot_sandbox.verify_image(plot_sandbox.PNG_SIGNATURE + b"x", "image/png")
    assert truncated is None and reason == "PNG 画像の形式が不正です"
    oversized, reason = plot_sandbox.verify_image(
        _png() + b"\x00" * plot_sandbox.PLOT_MAX_IMAGE_BYTES, "image/png"
    )
    assert oversized is None and reason == "画像サイズが上限を超えました"


def test_plain_svg_with_namespace_is_accepted() -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        '<rect x="1" y="1" width="5" height="5" fill="#3366cc"/></svg>'
    )
    mime, error = plot_sandbox.verify_image(svg.encode(), "image/svg+xml")
    assert (mime, error) == ("image/svg+xml", None)


@pytest.mark.parametrize(
    "body",
    [
        '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><image href="http://evil.example/x.png"/></svg>',
    ],
)
def test_malicious_svg_is_rejected(body: str) -> None:
    mime, error = plot_sandbox.verify_image(body.encode(), "image/svg+xml")
    assert mime is None
    assert error == "SVG の内容が安全でないため拒否しました"


def test_svg_without_svg_root_is_rejected() -> None:
    mime, error = plot_sandbox.verify_image(b"<html><body/></html>", "image/svg+xml")
    assert mime is None and error == "SVG のルート要素が <svg> ではありません"


# ---------------------------------------------------------------------------
# 3. Provenance across the conversation API
# ---------------------------------------------------------------------------


def _client(service: Service) -> tuple[TestClient, str]:
    client = client_for(service)
    login(client)
    token = client.cookies.get("locus_session")
    assert token
    return client, token


def test_explicit_plot_request_persists_plot_and_cascades(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(code: str, **_: Any) -> plot_sandbox.PlotResult:
        return _ok_result(code)

    monkeypatch.setattr(plot_sandbox, "run_plot_code", fake_run)
    service.scanner = CallbackScanner()
    alice, _ = _client(service)
    conversation = alice.post(
        "/api/conversations", json={"project_id": "project-a"}, headers=ORIGIN
    ).json()["id"]
    attachment = alice.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "data.csv",
            "kind": "attachment",
            "conversation_id": conversation,
            "content": "temperature,value\n20,1\n30,2\n",
        },
        headers=ORIGIN,
    ).json()["id"]
    service.process_next()
    assert (
        alice.get(f"/api/documents/{attachment}", params={"conversation_id": conversation}).json()[
            "status"
        ]
        == "ready"
    )
    question = "temperature から作図してください。\n```python:plot\nprint('figure')\n```"
    sent = alice.post(
        f"/api/conversations/{conversation}/messages",
        json={"text": question, "scope": "all", "attachment_ids": [attachment]},
        headers=ORIGIN,
    )
    assert sent.status_code == 200, sent.text
    body = sent.json()
    assert body["plot"]["status"] == "ok"
    assert body["plot"]["sandbox"] == "docker"
    assert body["plot"]["source_kind"] == "attachment_compute"
    assert body["plot"]["code"].strip() == "print('figure')"
    assert body["plot"]["mime_type"] == "image/png"
    assert base64.b64decode(body["plot"]["image_base64"]) == _png()

    history = alice.get(f"/api/conversations/{conversation}").json()["messages"][0]
    assert history["plot"] == body["plot"]
    with service.db() as db:
        stored = db.execute(
            "SELECT source_document_ids FROM message_plots WHERE message_id=?", (body["id"],)
        ).fetchone()
    assert json.loads(stored["source_document_ids"]) == [attachment]

    alice.delete(f"/api/conversations/{conversation}", headers=ORIGIN)
    assert service.conn.execute("SELECT COUNT(*) FROM message_plots").fetchone()[0] == 0
    assert service.conn.execute("SELECT COUNT(*) FROM message_segments").fetchone()[0] == 0


def test_answer_segments_classify_document_compute_and_model_knowledge(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Json] = []

    def fake_run(code: str, **kwargs: Any) -> plot_sandbox.PlotResult:
        seen.append({"code": code, "data": kwargs.get("data")})
        return _ok_result(code)

    monkeypatch.setattr(plot_sandbox, "run_plot_code", fake_run)
    alice, token = _client(service)
    principal = service.authenticate(token)
    conversation = service.new_conversation(principal, "project-a")["id"]
    service.seed_synthetic("alice", "project-a")
    answer = (
        "成膜条件は 400K です [1]。\n\n"
        "一般的な成膜温度は装置に依存します。\n\n"
        "添付データから図を計算しました。\n```python:plot\nprint('figure')\n```"
    )

    message = service.send(
        principal,
        conversation,
        "成膜条件",
        "all",
        [],
        generate=lambda _text, _citations: (answer, "fixture-model"),
        token=token,
    )
    assert message is not None
    assert message["answer"] == answer
    kinds = [segment["source_kind"] for segment in message["segments"]]
    assert kinds == ["document", "model_knowledge", "attachment_compute"]
    document_segment = message["segments"][0]
    assert document_segment["citation_ids"] == [message["citations"][0]["id"]]
    assert message["segments"][1]["citation_ids"] == []
    assert "print" not in message["segments"][2]["text"]
    assert message["plot"]["status"] == "ok"
    assert message["plot"]["source_kind"] == "document"

    stored = alice.get(f"/api/conversations/{conversation}").json()["messages"][0]
    assert stored["segments"] == message["segments"]
    assert stored["plot"] == message["plot"]


def test_answer_without_any_source_stays_visible(service: Service) -> None:
    alice, token = _client(service)
    principal = service.authenticate(token)
    conversation = service.new_conversation(principal, "project-a")["id"]
    answer = "資料に一致はありませんでした。一般的な説明をします。"

    message = service.send(
        principal,
        conversation,
        "一般的な質問です",
        "all",
        [],
        generate=lambda _text, _citations: (answer, "fixture-model"),
        token=token,
    )
    assert message is not None
    assert message["citations"] == []
    assert message["answer"] == answer
    assert message["plot"] is None
    assert [segment["source_kind"] for segment in message["segments"]] == ["model_knowledge"]

    history = alice.get(f"/api/conversations/{conversation}").json()["messages"][0]
    assert history["answer"] == answer
    assert history.get("answer_hidden") is not True
    assert history["plot"] is None


def test_plot_source_deletion_hides_the_answer(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        plot_sandbox,
        "run_plot_code",
        lambda code, **_: _ok_result(code),
    )
    alice, token = _client(service)
    service.scanner = CallbackScanner()
    principal = service.authenticate(token)
    conversation = service.new_conversation(principal, "project-a")["id"]
    attachment = alice.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "data.csv",
            "kind": "attachment",
            "conversation_id": conversation,
            "content": "temperature,value\n20,1\n",
        },
        headers=ORIGIN,
    ).json()["id"]
    service.process_next()
    assert (
        alice.get(f"/api/documents/{attachment}", params={"conversation_id": conversation}).json()[
            "status"
        ]
        == "ready"
    )
    answer = "添付から計算しました。\n```python:plot\nprint('figure')\n```"
    message = service.send(
        principal,
        conversation,
        "temperature で作図",
        "all",
        [attachment],
        generate=lambda _text, _citations: (answer, "fixture-model"),
        token=token,
    )
    assert message is not None and message["plot"]["status"] == "ok"
    assert alice.get(f"/api/conversations/{conversation}").json()["messages"][0]["answer"] == answer

    alice.delete(f"/api/documents/{attachment}", headers=ORIGIN)
    hidden = alice.get(f"/api/conversations/{conversation}").json()["messages"][0]
    assert hidden["answer"] is None and hidden["model"] is None
    assert hidden["plot"] is None and hidden["segments"] == []
    assert hidden["answer_hidden"] is True
