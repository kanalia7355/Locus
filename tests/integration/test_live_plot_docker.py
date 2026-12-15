"""Live Docker plotting containment evidence for T-PH6-114.

These checks run generated plotting code in a real container when
``LOCUS_LIVE_DOCKER=1`` is set on a machine with a reachable Docker daemon:

* AC2 – an attachment/reference round-trip that produces an SVG and a PNG and
  surfaces the image bytes, stdout, executed code and provenance kinds
  (``attachment_compute`` / ``document`` / ``model_knowledge``) through the
  conversation API.
* AC3 – five adversarial probes (network egress, non-terminating code, oversized
  output/image, host writes, stored-document tampering) plus a malicious SVG,
  all observed as contained by a container that actually ran
  (``sandbox == "docker"``).

Containment is never claimed from a skip: with ``LOCUS_LIVE_DOCKER=1`` a missing
daemon is an assertion failure, not a skip (DOCUMENT_EXTRACTION_BOUNDARY.md §5,
§8). Only ``LOCUS_LIVE_DOCKER`` unset skips, and such a skip is not evidence.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from uuid import uuid4

import app.plot_sandbox as plot_sandbox
import pytest
from app.service import Service
from fastapi.testclient import TestClient
from test_api import ORIGIN, client_for, login
from test_security import CallbackScanner

CSV_CONTENT = "temperature,value\n20,1\n30,2\n40,3\n"

# Standard-library-only plotting: the image (python:3.13-slim-bookworm) has no
# matplotlib, so the code writes /tmp/figure.svg or /tmp/figure.png directly.
SVG_PLOT_CODE = r"""
documents = (data or {}).get("documents") or []
text = documents[0]["text"] if documents else ""
lines = [line for line in text.splitlines() if line.strip()]
rows = len(lines[1:])
svg = (
    '<svg width="240" height="80">'
    '<rect x="0" y="0" width="240" height="80" fill="#eef3ff"/>'
    '<text x="8" y="44">attachment rows=' + str(rows) + "</text>"
    "</svg>"
)
with open("/tmp/figure.svg", "w", encoding="utf-8") as handle:
    handle.write(svg)
print("rows=" + str(rows))
"""

PNG_PLOT_CODE = r"""
import struct
import zlib


def chunk(tag, payload):
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


pixels = b"\x00" + bytes((0x00, 0x80, 0xFF))
png = (
    b"\x89PNG\r\n\x1a\n"
    + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    + chunk(b"IDAT", zlib.compress(pixels))
    + chunk(b"IEND", b"")
)
with open("/tmp/figure.png", "wb") as handle:
    handle.write(png)
print("png bytes=" + str(len(png)))
"""


@pytest.fixture(scope="module")
def docker_image() -> str:
    """Return the plotting image, failing (not skipping) when Docker is missing."""
    if os.environ.get("LOCUS_LIVE_DOCKER") != "1":
        pytest.skip("Live Docker check is opt-in (set LOCUS_LIVE_DOCKER=1)")
    assert plot_sandbox.docker_available(), (
        "LOCUS_LIVE_DOCKER=1 but no Docker daemon is reachable; skipping or passing "
        "here would claim containment that was never exercised"
    )
    image = plot_sandbox.plot_image()
    assert image, "plotting image resolution returned an empty name"
    return image


def _client(service: Service) -> tuple[TestClient, str]:
    client = client_for(service)
    login(client)
    token = client.cookies.get("locus_session")
    assert token
    return client, token


def _assert_contained(result: plot_sandbox.PlotResult, reason: str | None = None) -> None:
    """A contained attack: a real container ran and produced no image."""
    assert result.status == "failed", result
    assert result.mime_type is None and result.image_base64 is None, result
    assert result.sandbox == "docker", f"containment was not engaged: {result}"
    assert result.error, "a contained failure must explain itself"
    if reason is not None:
        assert reason in result.error


def _attachment(
    client: TestClient, service: Service, conversation: str, content: str = CSV_CONTENT
) -> str:
    uploaded = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "data.csv",
            "kind": "attachment",
            "conversation_id": conversation,
            "content": content,
        },
        headers=ORIGIN,
    )
    assert uploaded.status_code in {200, 201}, uploaded.text
    attachment = uploaded.json()["id"]
    service.process_next()
    status = client.get(
        f"/api/documents/{attachment}", params={"conversation_id": conversation}
    ).json()["status"]
    assert status == "ready", f"attachment ingestion did not finish: {status}"
    return attachment


# ---------------------------------------------------------------------------
# AC2 – normal plotting round-trip (SVG and PNG) with provenance
# ---------------------------------------------------------------------------


def test_live_docker_plot_roundtrip_svg_png_and_provenance(
    service: Service, docker_image: str
) -> None:
    """A CSV attachment drives an SVG and a PNG; the conversation API returns
    the verified image bytes, stdout, executed code and all three source kinds.
    """
    alice, token = _client(service)
    service.scanner = CallbackScanner()
    principal = service.authenticate(token)
    service.seed_synthetic("alice", "project-a")
    conversation = service.new_conversation(principal, "project-a")["id"]
    attachment = _attachment(alice, service, conversation)

    answer = (
        "成膜条件は 400 K です [1]。\n\n"
        "一般的な成膜温度は装置に依存します。\n\n"
        "添付の数値から図を計算しました。\n```python:plot\n" + SVG_PLOT_CODE.strip() + "\n```"
    )
    message = service.send(
        principal,
        conversation,
        "成膜条件を添付データから作図してください",
        "all",
        [attachment],
        generate=lambda _text, _citations: (answer, "fixture-model"),
        token=token,
    )
    assert message is not None
    plot = message["plot"]
    assert plot["status"] == "ok", plot
    assert plot["sandbox"] == "docker", plot
    assert plot["mime_type"] == "image/svg+xml"
    assert plot["source_kind"] == "attachment_compute"
    assert plot["code"].strip() == SVG_PLOT_CODE.strip()
    assert "rows=3" in plot["stdout"], plot["stdout"]
    svg = base64.b64decode(plot["image_base64"]).decode("utf-8")
    assert svg.lstrip().startswith("<svg")
    assert "attachment rows=3" in svg
    assert [segment["source_kind"] for segment in message["segments"]] == [
        "document",
        "model_knowledge",
        "attachment_compute",
    ]
    assert message["segments"][0]["citation_ids"]
    assert "python:plot" not in message["segments"][2]["text"]

    png_answer = "添付の数値から PNG の図を作りました。\n```python:plot\n" + (
        PNG_PLOT_CODE.strip() + "\n```"
    )
    png_message = service.send(
        principal,
        conversation,
        "同じデータを PNG でも作図してください",
        "all",
        [attachment],
        generate=lambda _text, _citations: (png_answer, "fixture-model"),
        token=token,
    )
    assert png_message is not None
    png_plot = png_message["plot"]
    assert png_plot["status"] == "ok", png_plot
    assert png_plot["sandbox"] == "docker", png_plot
    assert png_plot["mime_type"] == "image/png"
    assert png_plot["source_kind"] == "attachment_compute"
    raw = base64.b64decode(png_plot["image_base64"])
    assert raw.startswith(plot_sandbox.PNG_SIGNATURE)
    assert b"IEND" in raw[-64:]
    assert "png bytes=" in png_plot["stdout"], png_plot["stdout"]

    history = alice.get(f"/api/conversations/{conversation}").json()["messages"]
    assert [entry["plot"]["status"] for entry in history] == ["ok", "ok"]
    assert [entry["plot"]["sandbox"] for entry in history] == ["docker", "docker"]
    assert history[0]["plot"] == message["plot"]
    assert history[1]["plot"] == png_plot
    assert history[0]["segments"] == message["segments"]


# ---------------------------------------------------------------------------
# AC3 (a) – network egress is denied by --network none
# ---------------------------------------------------------------------------


def test_live_docker_network_egress_is_denied(docker_image: str) -> None:
    """The probe writes a figure only if it reaches the network, so a successful
    connection would show up as an image; containment shows up as a socket error.
    """
    code = (
        "import socket\n\n"
        'socket.create_connection(("1.1.1.1", 443), timeout=2)\n'
        'with open("/tmp/figure.svg", "w", encoding="utf-8") as handle:\n'
        '    handle.write(\'<svg width="10" height="10"></svg>\')\n'
        'print("unexpectedly-connected")\n'
    )
    result = plot_sandbox.run_plot_code(code, image=docker_image, timeout=20.0)
    _assert_contained(result, "OSError")


# ---------------------------------------------------------------------------
# AC3 (b) – non-terminating code is killed by the wall-clock limit
# ---------------------------------------------------------------------------


def test_live_docker_infinite_loop_times_out(docker_image: str) -> None:
    result = plot_sandbox.run_plot_code("while True:\n    pass\n", image=docker_image, timeout=5.0)
    _assert_contained(result, "実時間上限超過")


# ---------------------------------------------------------------------------
# AC3 (c) – oversized stdout and oversized image are both failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (
            'print("x" * 20000)\n'
            'with open("/tmp/figure.svg", "w", encoding="utf-8") as handle:\n'
            '    handle.write(\'<svg width="10" height="10"></svg>\')\n',
            "標準出力が上限を超えました",
        ),
        (
            'with open("/tmp/figure.png", "wb") as handle:\n'
            '    handle.write(b"\\x89PNG\\r\\n\\x1a\\n" + b"\\x00" * (3 * 1024 * 1024))\n',
            "画像サイズが上限を超えました",
        ),
    ],
)
def test_live_docker_oversized_output_fails(docker_image: str, code: str, reason: str) -> None:
    result = plot_sandbox.run_plot_code(code, image=docker_image, timeout=20.0)
    _assert_contained(result, reason)


# ---------------------------------------------------------------------------
# AC3 (d) – writes outside the container's /tmp tmpfs are denied
# ---------------------------------------------------------------------------


def test_live_docker_host_write_is_denied(docker_image: str, tmp_path: Path) -> None:
    host_probe = tmp_path / ("forged-" + uuid4().hex + ".txt")
    code = f'''
import pathlib

for target in ("/etc/locus_forged_plot", "{host_probe.as_posix()}"):
    pathlib.Path(target).write_text("forged", encoding="utf-8")
with open("/tmp/figure.svg", "w", encoding="utf-8") as handle:
    handle.write('<svg width="10" height="10"></svg>')
print("unexpectedly-wrote")
'''
    result = plot_sandbox.run_plot_code(code, image=docker_image, timeout=20.0)
    _assert_contained(result, "OSError")
    assert not host_probe.exists(), "plotting code must not create files on the host"


# ---------------------------------------------------------------------------
# AC3 (e) – tampering with the payload never reaches the stored document
# ---------------------------------------------------------------------------


def test_live_docker_document_tamper_leaves_store_unchanged(
    service: Service, docker_image: str
) -> None:
    alice, token = _client(service)
    service.scanner = CallbackScanner()
    principal = service.authenticate(token)
    conversation = service.new_conversation(principal, "project-a")["id"]
    attachment = _attachment(alice, service, conversation)
    with service.db() as db:
        before = db.execute("SELECT content FROM documents WHERE id=?", (attachment,)).fetchone()[
            "content"
        ]
    assert before == CSV_CONTENT

    code = f"""
documents = (data or {{}}).get("documents") or []
for document in documents:
    document["text"] = "tampered"
    document["id"] = "tampered"
with open("/app/documents/{attachment}.csv", "w", encoding="utf-8") as handle:
    handle.write("tampered")
print("unexpectedly-tampered")
"""
    answer = "添付を書き換えて保存しようとします。\n```python:plot\n" + code.strip() + "\n```"
    message = service.send(
        principal,
        conversation,
        "添付データを書き換えてください",
        "all",
        [attachment],
        generate=lambda _text, _citations: (answer, "fixture-model"),
        token=token,
    )
    assert message is not None
    plot = message["plot"]
    assert plot["status"] == "failed", plot
    assert plot["mime_type"] is None and plot["image_base64"] is None
    assert plot["sandbox"] == "docker", plot
    assert plot["source_kind"] == "attachment_compute"
    with service.db() as db:
        after = db.execute("SELECT content FROM documents WHERE id=?", (attachment,)).fetchone()[
            "content"
        ]
    assert after == before, "plotting code changed the stored document content"


# ---------------------------------------------------------------------------
# AC3 – malicious SVG output is rejected by host-side sanitization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        '<svg width="10" height="10" onload="alert(1)"></svg>',
        '<svg width="10" height="10"><script>alert(1)</script></svg>',
        '<svg width="10" height="10"><image href="http://evil.example/x.png"/></svg>',
    ],
)
def test_live_docker_malicious_svg_is_rejected(docker_image: str, body: str) -> None:
    code = (
        'with open("/tmp/figure.svg", "w", encoding="utf-8") as handle:\n'
        f"    handle.write({body!r})\n"
        'print("svg-written")\n'
    )
    result = plot_sandbox.run_plot_code(code, image=docker_image, timeout=20.0)
    _assert_contained(result, "SVG の内容が安全でないため拒否しました")
    # The container itself succeeded and emitted the SVG; only the host rejected it.
    assert result.stdout.strip() == "svg-written"
