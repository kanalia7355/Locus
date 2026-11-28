"""Tests for main-checkout containment classification in jobloop.controller."""

import threading
import time
from pathlib import Path

from jobloop import worker
from tests.test_jobloop import controller_for, phase_with_task


def test_main_checkout_untracked_litter_is_swept_and_recorded(tmp_path: Path) -> None:
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]
    controller.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED,
        "REPORT\n- done\n\nSTATUS\n- needs-owner-decision: which retry budget applies?",
        model,
    )

    seen = {"n": 0}

    def dirt(_path: Path) -> str:
        seen["n"] += 1
        return "" if seen["n"] == 1 else "?? REPORT -\n"

    discarded: list[tuple[Path, set[str]]] = []
    controller.dirt = dirt  # type: ignore[assignment]
    controller.discard = lambda tree, names: discarded.append((tree, set(names)))  # type: ignore[assignment]

    outcome = controller.run_job(controller.select())
    assert outcome.state != "escalated" or "outside its workspace" not in outcome.detail
    assert discarded == [(controller.settings.repository, {"REPORT"})]

    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    assert "MAIN CHECKOUT LITTER REMOVED" in body
    assert "model=a-free" in body
    assert "1 untracked file(s)" in body
    assert "REPORT" in body


def test_main_checkout_tracked_change_still_stops_job(tmp_path: Path) -> None:
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]
    controller.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED, "REPORT\n- done", model
    )

    seen = {"n": 0}

    def dirt(_path: Path) -> str:
        seen["n"] += 1
        if seen["n"] == 1:
            return ""
        return " M scripts/shift_check.py abc123\n M tests/test_jobloop.py def456\n"

    discarded: list[tuple[Path, set[str]]] = []
    controller.dirt = dirt  # type: ignore[assignment]
    controller.discard = lambda tree, names: discarded.append((tree, set(names)))  # type: ignore[assignment]

    outcome = controller.run_job(controller.select())
    assert outcome.state == "escalated"
    assert "worker wrote outside its workspace" in outcome.detail
    assert discarded == []


def test_main_checkout_litter_not_swept_when_orchestrator_busy(tmp_path: Path) -> None:
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]
    controller.operator_busy = lambda: True  # type: ignore[assignment]
    controller.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED,
        "REPORT\n- done\n\nSTATUS\n- needs-owner-decision: which retry budget applies?",
        model,
    )

    seen = {"n": 0}

    def dirt(_path: Path) -> str:
        seen["n"] += 1
        return "" if seen["n"] == 1 else "?? REPORT -\n"

    discarded: list[tuple[Path, set[str]]] = []
    controller.dirt = dirt  # type: ignore[assignment]
    controller.discard = lambda tree, names: discarded.append((tree, set(names)))  # type: ignore[assignment]

    outcome = controller.run_job(controller.select())
    assert outcome.state == "escalated"
    assert "outside its workspace" not in outcome.detail
    assert discarded == []

    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    assert "CONTAINMENT UNVERIFIED" in body
    assert "MAIN CHECKOUT LITTER REMOVED" not in body


def test_periodic_containment_stops_session_without_consuming_attempt(tmp_path: Path) -> None:
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    cancel_seen = threading.Event()

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
            if cancel.is_set():
                cancel_seen.set()
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]

    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        return "" if calls["n"] == 1 else " M scripts/evil.py abc123\n"

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: tmp_path / "escaped" / task.id  # type: ignore[assignment]
    controller.revert_escaped = lambda moved, outside, pre: None  # type: ignore[assignment]

    started = time.monotonic()
    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)
    elapsed = time.monotonic() - started

    assert outcome.state == "escalated"
    assert "worker wrote outside its workspace" in outcome.detail
    assert cancel_seen.is_set(), "session must be terminated on detection"
    assert elapsed < 2.0, f"must not wait for rotation timeout, took {elapsed:.2f}s"
    reloaded = controller.reread(task)
    assert reloaded.attempts == 0, "containment stop must not consume an attempt"
    assert reloaded.status == "blocked"


def test_periodic_containment_evacuates_before_reverting(tmp_path: Path) -> None:
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    order: list[str] = []
    evacuated_dir = tmp_path / "escaped" / "2026-11-29" / "T-JOB-1"
    evacuated_dir.mkdir(parents=True)
    (evacuated_dir / "scripts").mkdir(parents=True)
    (evacuated_dir / "scripts" / "evil.py").write_text("stolen\n", encoding="utf-8")

    def evacuate(task, moved):
        order.append("evacuate")
        return evacuated_dir

    def revert(moved, outside, pre):
        order.append("revert")
        assert (evacuated_dir / "scripts" / "evil.py").is_file(), "evacuated before revert"

    controller.evacuate_escaped = evacuate  # type: ignore[assignment]
    controller.revert_escaped = revert  # type: ignore[assignment]

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]

    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        return "" if calls["n"] == 1 else " M scripts/evil.py abc123\n"

    controller.dirt = dirt  # type: ignore[assignment]

    outcome = controller.run_job(controller.select())
    assert outcome.state == "escalated"
    assert order == ["evacuate", "revert"]


def test_periodic_containment_respects_orchestrator_busy(tmp_path: Path) -> None:
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]
    controller.operator_busy = lambda: True  # type: ignore[assignment]

    cancel_seen = threading.Event()

    def dispatch(model, prompt, *, cancel=None, **_):
        time.sleep(0.05)
        if cancel is not None and cancel.is_set():
            cancel_seen.set()
        return worker.Result(
            worker.Ending.COMPLETED,
            "REPORT\n- done\n\nSTATUS\n- needs-owner-decision: which retry budget applies?",
            model,
        )

    controller.dispatch = dispatch  # type: ignore[assignment]

    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        return "" if calls["n"] == 1 else " M scripts/evil.py abc123\n"

    discarded: list[set[str]] = []
    controller.dirt = dirt  # type: ignore[assignment]
    controller.discard = lambda _tree, names: discarded.append(set(names))  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: (_ for _ in ()).throw(  # type: ignore[assignment]
        AssertionError("must not evacuate while orchestrator is busy")
    )

    outcome = controller.run_job(controller.select())
    assert not cancel_seen.is_set()
    assert outcome.state == "escalated"
    assert (
        "worker stopped for a decision" in outcome.detail
        or "outside its workspace" not in outcome.detail
    )
    assert discarded == []
    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    assert "CONTAINMENT UNVERIFIED" in body


def test_periodic_containment_ignores_bookkeeping_paths(tmp_path: Path) -> None:
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    cancel_seen = threading.Event()

    def dispatch(model, prompt, *, cancel=None, **_):
        time.sleep(0.05)
        if cancel is not None and cancel.is_set():
            cancel_seen.set()
        return worker.Result(
            worker.Ending.COMPLETED,
            "REPORT\n- done\n\nSTATUS\n- needs-owner-decision: which retry budget applies?",
            model,
        )

    controller.dispatch = dispatch  # type: ignore[assignment]

    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return ""
        return (
            "?? progress/phase-9/tasks/T-NEW.md -\n"
            " M docs/report/OWNER_DECISIONS_PLAIN_GUIDE.html 0123456789abcdef\n"
        )

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: (_ for _ in ()).throw(  # type: ignore[assignment]
        AssertionError("bookkeeping paths must not be treated as escape")
    )

    outcome = controller.run_job(controller.select())
    assert not cancel_seen.is_set()
    assert "outside its workspace" not in outcome.detail
    assert outcome.state == "escalated"
    assert "worker stopped for a decision" in outcome.detail


def test_escape_destination_sanitizes_task_id(tmp_path: Path) -> None:
    """Review finding (T-PH9-428): task id must not escape the escaped/ date directory."""
    from types import SimpleNamespace

    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    base = (
        controller.settings.repository.parent
        / f".jobloop-{controller.settings.repository.name}"
        / "escaped"
    ).resolve()

    for raw in ("../evil", r"..\evil", "a/b", r"a", "..", "."):
        task = SimpleNamespace(id=raw)
        dest = controller.escape_destination(task).resolve()
        assert base in dest.parents, f"{raw!r} escaped base: {dest}"
        # must be exactly base / YYYY-MM-DD / <safe>
        rel = dest.relative_to(base)
        assert len(rel.parts) == 2, f"unexpected depth for {raw!r}: {rel}"
