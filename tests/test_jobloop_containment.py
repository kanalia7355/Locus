"""Tests for main-checkout containment classification in jobloop.controller."""

import threading
import time
from pathlib import Path

from jobloop import worker
from tests.test_jobloop import TASK, controller_for, phase_with_task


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
        return (
            " M backend/app/service.py 0123456789abcdef\n"
            " M tests/test_jobloop.py fedcba9876543210\n"
        )

    discarded: list[tuple[Path, set[str]]] = []
    controller.dirt = dirt  # type: ignore[assignment]
    controller.discard = lambda tree, names: discarded.append((tree, set(names)))  # type: ignore[assignment]

    outcome = controller.run_job(controller.select())
    assert outcome.state == "containment-stopped"
    assert "worker wrote outside its workspace" in outcome.detail
    assert discarded == []
    reloaded = controller.jobs()[0]
    assert reloaded.status == "todo"
    assert reloaded.fields.get("containment_stops") == "1"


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
        return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: tmp_path / "escaped" / task.id  # type: ignore[assignment]
    controller.revert_escaped = lambda moved, outside, pre: None  # type: ignore[assignment]

    started = time.monotonic()
    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)
    elapsed = time.monotonic() - started

    assert outcome.state == "containment-stopped"
    assert "worker wrote outside its workspace" in outcome.detail
    assert cancel_seen.is_set(), "session must be terminated on detection"
    assert elapsed < 2.0, f"must not wait for rotation timeout, took {elapsed:.2f}s"
    reloaded = controller.reread(task)
    assert reloaded.attempts == 0, "containment stop must not consume an attempt"
    assert reloaded.status == "todo"
    assert reloaded.fields.get("containment_stops") == "1"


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
        return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

    controller.dirt = dirt  # type: ignore[assignment]

    outcome = controller.run_job(controller.select())
    assert outcome.state == "containment-stopped"
    assert order == ["evacuate", "revert"]
    reloaded = controller.jobs()[0]
    assert reloaded.status == "todo"
    assert reloaded.fields.get("containment_stops") == "1"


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
        return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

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


def _containment_controller(tmp_path: Path):
    from jobloop import tasks

    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]
    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: tmp_path / "escaped" / task.id  # type: ignore[assignment]
    controller.revert_escaped = lambda moved, outside, pre: None  # type: ignore[assignment]
    return controller, tasks


def test_containment_deviation_count_is_recorded_on_task(tmp_path: Path) -> None:
    controller, tasks = _containment_controller(tmp_path)
    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)
    reloaded = controller.reread(task)
    assert outcome.state != "escalated" or reloaded.status != "blocked"
    assert reloaded.fields.get("containment_stops") == "1"


def test_first_three_containment_deviations_return_todo_not_blocked(tmp_path: Path) -> None:
    controller, tasks = _containment_controller(tmp_path)
    for count in range(1, 4):
        task = controller.select()
        assert task is not None, f"deviation {count} should still be dispatchable"
        outcome = controller.run_job(task)
        reloaded = tasks.load_phase(controller.settings.phase_directory).tasks[0]
        assert reloaded.status == "todo", f"deviation {count} must return to todo"
        assert reloaded.attempts == 0, "containment deviation must not consume attempts"
        assert reloaded.fields.get("containment_stops") == str(count)
        assert outcome.state != "escalated" or reloaded.status != "blocked"
        # reset workspace dirt mock for next dispatch
        calls = {"n": 0}

        def dirt(_path: Path, calls=calls) -> str:
            calls["n"] += 1
            return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

        controller.dirt = dirt  # type: ignore[assignment]


def test_fourth_containment_deviation_blocks_and_records_owner_decision(tmp_path: Path) -> None:
    controller, tasks = _containment_controller(tmp_path)
    for _count in range(1, 4):
        task = controller.select()
        assert task is not None
        controller.run_job(task)
        calls = {"n": 0}

        def dirt(_path: Path, calls=calls) -> str:
            calls["n"] += 1
            return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

        controller.dirt = dirt  # type: ignore[assignment]

    task = controller.select()
    assert task is not None, "third deviation still returns todo"
    outcome = controller.run_job(task)
    reloaded = tasks.load_phase(controller.settings.phase_directory).tasks[0]
    assert outcome.state == "escalated"
    assert reloaded.status == "blocked"
    assert reloaded.fields.get("containment_stops") == "4"
    assert controller.select() is None, "blocked task must not be dispatched next cycle"

    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    decisions = (controller.settings.phase_directory / "OWNER_DECISIONS.md").read_text(
        encoding="utf-8"
    )
    for text in (body, decisions):
        assert "4" in text
        assert "backend/app/service.py" in text
        assert "escaped" in text.lower()


def test_other_tasks_still_dispatchable_when_one_task_blocked_by_containment(
    tmp_path: Path,
) -> None:
    from jobloop import tasks as taskmod

    phase_with_task(tmp_path)
    second = """---
id: T-JOB-2
phase: phase-test
status: todo
attempts: 0
weight: light
test_cmd: python -c "print('ok')"
allowed_paths: backend/app/other.py
---

# Task `T-JOB-2`: Other
"""
    (tmp_path / "progress" / "phase-test" / "tasks" / "T-JOB-2.md").write_text(
        second, encoding="utf-8"
    )
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    controller.workspace = lambda task: ws1  # type: ignore[assignment]

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: tmp_path / "escaped" / task.id  # type: ignore[assignment]
    controller.revert_escaped = lambda moved, outside, pre: None  # type: ignore[assignment]

    for _count in range(4):
        calls = {"n": 0}

        def dirt(_path: Path, calls=calls) -> str:
            calls["n"] += 1
            return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

        controller.dirt = dirt  # type: ignore[assignment]
        task = controller.select()
        assert task is not None
        controller.run_job(task)

    phase = taskmod.load_phase(controller.settings.phase_directory)
    by_id = {t.id: t for t in phase.tasks}
    assert by_id["T-JOB-1"].status == "blocked"
    assert by_id["T-JOB-1"].fields.get("containment_stops") == "4"
    assert by_id["T-JOB-2"].status == "todo"
    selected = controller.select()
    assert selected is not None and selected.id == "T-JOB-2"


def test_non_containment_stops_do_not_increment_containment_count(tmp_path: Path) -> None:
    from jobloop import tasks as taskmod

    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free", "b-free"])
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]
    # attempt-failed: worker changes nothing
    controller.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED, "REPORT\n- nothing", model
    )
    controller.dirt = lambda _path: ""  # type: ignore[assignment]
    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)
    assert outcome.state == "attempt-failed"
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.fields.get("containment_stops", "0") in {"0", "", None}

    # escalated (non-containment) - worker asks for decision
    phase_with_task(tmp_path / "d2")
    controller2 = controller_for(tmp_path / "d2", ["a-free", "b-free"])
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    controller2.workspace = lambda _task: ws2  # type: ignore[assignment]
    controller2.dirt = lambda _path: ""  # type: ignore[assignment]
    controller2.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED,
        "REPORT\n- unclear\n\nSTATUS\n- needs-owner-decision: which format wins?",
        model,
    )
    task2 = controller2.select()
    assert task2 is not None
    outcome2 = controller2.run_job(task2)
    assert outcome2.state == "escalated"
    reloaded2 = taskmod.load_phase(controller2.settings.phase_directory).tasks[0]
    assert reloaded2.fields.get("containment_stops", "0") in {"0", "", None}

    # review rejection (changes-required) - not a containment deviation
    from jobloop import gates as gates_module

    phase_with_task(tmp_path / "d3")
    controller3 = controller_for(tmp_path / "d3", ["impl", "rev"])
    ws3 = tmp_path / "ws3"
    ws3.mkdir()
    (ws3 / "backend" / "app").mkdir(parents=True)
    (ws3 / "backend" / "app" / "service.py").write_text("ok\n", encoding="utf-8")
    controller3.workspace = lambda _task: ws3  # type: ignore[assignment]
    controller3.dirt = lambda _path: ""  # type: ignore[assignment]

    calls = {"n": 0}

    def dispatch(model, prompt, **_):
        calls["n"] += 1
        if calls["n"] == 1:
            return worker.Result(
                worker.Ending.COMPLETED, "REPORT\n- done\n\nSTATUS\n- ready-for-review", model
            )
        return worker.Result(
            worker.Ending.COMPLETED, "VERDICT\n- CHANGES REQUIRED\n\nFINDINGS\n- x", model
        )

    controller3.dispatch = dispatch  # type: ignore[assignment]
    originals = (
        gates_module.within_scope,
        gates_module.run_command,
        gates_module.python_gates,
        gates_module.frontend_gates,
        gates_module.changed_files,
    )
    try:
        gates_module.changed_files = lambda _ws: ["backend/app/service.py"]  # type: ignore[assignment]
        gates_module.within_scope = lambda names, allowed: gates_module.Gate(
            "scope", True, True, "ok"
        )  # type: ignore[assignment]
        gates_module.run_command = lambda *a, **k: gates_module.Gate("cmd", True, True, "ok")  # type: ignore[assignment]
        gates_module.python_gates = lambda *a, **k: []  # type: ignore[assignment]
        gates_module.frontend_gates = lambda *a, **k: []  # type: ignore[assignment]
        task3 = controller3.select()
        assert task3 is not None
        outcome3 = controller3.run_job(task3)
    finally:
        (
            gates_module.within_scope,
            gates_module.run_command,
            gates_module.python_gates,
            gates_module.frontend_gates,
            gates_module.changed_files,
        ) = originals
    assert outcome3.state == "changes-required"
    reloaded3 = taskmod.load_phase(controller3.settings.phase_directory).tasks[0]
    assert reloaded3.fields.get("containment_stops", "0") in {"0", "", None}


def test_containment_count_resets_on_successful_merge(tmp_path: Path) -> None:
    from jobloop import gates as gates_module
    from jobloop import tasks as taskmod

    phase_with_task(tmp_path, TASK.replace("backend/app/service.py", "shared.txt"))
    repository = tmp_path
    # init git repo for deliver
    from jobloop.controller import git

    git(repository, "init", "-b", "loop/local-development", check=False)
    git(repository, "config", "user.email", "t@example.invalid")
    git(repository, "config", "user.name", "t")
    (repository / ".gitignore").write_text(".jobloop/\n.venv/\n", encoding="utf-8")
    (repository / "shared.txt").write_text("base\n", encoding="utf-8")
    git(repository, "add", "-A")
    git(repository, "commit", "-m", "base")

    controller = controller_for(tmp_path, ["a-free", "b-free"])
    controller.settings.push = False
    task = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    # set containment_stops to 2
    from jobloop.tasks import update_fields

    task = update_fields(task.path, {"containment_stops": "2"}, timestamp=controller.now())

    tree = controller.workspace(task)
    git(tree, "config", "user.email", "w@example.invalid")
    git(tree, "config", "user.name", "w")
    (tree / "shared.txt").write_text("job change\n", encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-m", "job work")

    original_within = gates_module.within_scope
    original_run = gates_module.run_command
    original_py = gates_module.python_gates
    original_fe = gates_module.frontend_gates
    try:
        gates_module.within_scope = lambda names, allowed: gates_module.Gate(  # type: ignore[assignment]
            "scope", True, True, "ok"
        )
        gates_module.run_command = lambda *a, **k: gates_module.Gate("cmd", True, True, "ok")  # type: ignore[assignment]
        gates_module.python_gates = lambda *a, **k: []  # type: ignore[assignment]
        gates_module.frontend_gates = lambda *a, **k: []  # type: ignore[assignment]
        controller.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
            worker.Ending.COMPLETED, "VERDICT\n- APPROVED\n\nFINDINGS\n- none", model
        )
        controller.set_fields(task, status="review", model="a-free")
        outcome = controller.resume(
            taskmod.load_phase(controller.settings.phase_directory).tasks[0]
        )
    finally:
        gates_module.within_scope = original_within
        gates_module.run_command = original_run
        gates_module.python_gates = original_py
        gates_module.frontend_gates = original_fe

    assert outcome.state == "delivered", outcome.detail
    done = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert done.fields.get("containment_stops", "0") == "0"


def test_no_overlap_paths_do_not_increment_containment_stops(tmp_path: Path) -> None:
    """AC1/AC2/AC3: appeared paths outside all allowed_paths stop the job but
    do not count as that ticket's containment deviation."""
    from jobloop import tasks as taskmod

    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    evacuated: list[list[str]] = []
    reverted: list[list[str]] = []

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]
    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        return (
            ""
            if calls["n"] == 1
            else (
                "A  docs/report/PROGRESS_2026-11-29.html -\n"
                "A  docs/report/PROGRESS_2026-11-29.pdf -\n"
            )
        )

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: (  # type: ignore[assignment]
        evacuated.append([controller.changed_path(line) for line in moved])
        or tmp_path / "escaped" / task.id
    )
    controller.revert_escaped = lambda moved, outside, pre: reverted.append(  # type: ignore[assignment]
        [controller.changed_path(line) for line in moved]
    )

    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)

    # AC2: still stopped, evacuated, reverted
    assert outcome.state == "containment-stopped"
    assert evacuated == [
        ["docs/report/PROGRESS_2026-11-29.html", "docs/report/PROGRESS_2026-11-29.pdf"]
    ]
    assert reverted == [
        ["docs/report/PROGRESS_2026-11-29.html", "docs/report/PROGRESS_2026-11-29.pdf"]
    ]

    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    # AC1: ticket containment_stops not incremented
    assert reloaded.fields.get("containment_stops", "0") == "0"
    assert reloaded.status == "todo"
    assert reloaded.attempts == 0
    # High finding guard: roster-level containment stop is still marked.
    _dispatches, roster_stops = controller.roster.containment_stats("a-free")
    assert roster_stops == 1

    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    # AC3: reason recorded, appeared paths listed
    assert "not increased" in body or "not counted" in body.lower()
    assert "allowed_paths" in body
    assert "docs/report/PROGRESS_2026-11-29.html" in body
    assert "docs/report/PROGRESS_2026-11-29.pdf" in body


def test_no_overlap_post_dispatch_does_not_increment_containment_stops(tmp_path: Path) -> None:
    """AC1/AC2/AC3 on the post-dispatch containment path."""
    from jobloop import tasks as taskmod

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
        return "" if seen["n"] == 1 else "A  docs/report/PROGRESS_2026-11-29.html -\n"

    evacuated: list[list[str]] = []
    reverted: list[list[str]] = []
    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: (  # type: ignore[assignment]
        evacuated.append([controller.changed_path(line) for line in moved])
        or tmp_path / "escaped" / task.id
    )
    controller.revert_escaped = lambda moved, outside, pre: reverted.append(  # type: ignore[assignment]
        [controller.changed_path(line) for line in moved]
    )

    outcome = controller.run_job(controller.select())
    assert outcome.state == "containment-stopped"
    assert evacuated == [["docs/report/PROGRESS_2026-11-29.html"]]
    assert reverted == [["docs/report/PROGRESS_2026-11-29.html"]]

    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.fields.get("containment_stops", "0") == "0"
    assert reloaded.status == "todo"
    # High finding guard: roster-level containment stop is still marked.
    _dispatches, roster_stops = controller.roster.containment_stats("a-free")
    assert roster_stops == 1
    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    assert "not increased" in body or "not counted" in body.lower()
    assert "allowed_paths" in body
    assert "docs/report/PROGRESS_2026-11-29.html" in body


def test_mixed_overlap_is_counted_as_before(tmp_path: Path) -> None:
    """AC4: one allowed-path hit plus one outside path is still counted."""
    from jobloop import tasks as taskmod

    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]
    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return ""
        return " M backend/app/service.py 0123456789abcdef\nA  docs/report/PROGRESS.html -\n"

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: tmp_path / "escaped" / task.id  # type: ignore[assignment]
    controller.revert_escaped = lambda moved, outside, pre: None  # type: ignore[assignment]

    outcome = controller.run_job(controller.select())
    assert outcome.state == "containment-stopped"
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.fields.get("containment_stops") == "1"
    assert reloaded.status == "todo"


def test_empty_allowed_paths_counts_as_before(tmp_path: Path) -> None:
    """AC5: no allowed_paths means there is no exoneration; count as before."""
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]
    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        return "" if calls["n"] == 1 else " M docs/report/PROGRESS.html 0123456789abcdef\n"

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: tmp_path / "escaped" / task.id  # type: ignore[assignment]
    controller.revert_escaped = lambda moved, outside, pre: None  # type: ignore[assignment]

    task = controller.select()
    assert task is not None
    from jobloop import tasks as taskmod

    task = taskmod.update_fields(task.path, {"allowed_paths": ""}, timestamp=controller.now())
    outcome = controller.run_job(task)
    assert outcome.state == "containment-stopped"
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.fields.get("containment_stops") == "1"


def test_directory_allowed_path_overlap_counts_as_before(tmp_path: Path) -> None:
    """AC6: a directory-style allowed path matches files under it."""
    from jobloop import tasks as taskmod

    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    controller.settings.containment_interval = 0.01
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]
    calls = {"n": 0}

    def dirt(_path: Path) -> str:
        calls["n"] += 1
        return "" if calls["n"] == 1 else " M tests/test_foo.py 0123456789abcdef\n"

    controller.dirt = dirt  # type: ignore[assignment]
    controller.evacuate_escaped = lambda task, moved: tmp_path / "escaped" / task.id  # type: ignore[assignment]
    controller.revert_escaped = lambda moved, outside, pre: None  # type: ignore[assignment]

    task = controller.select()
    assert task is not None
    task = taskmod.update_fields(task.path, {"allowed_paths": "tests/"}, timestamp=controller.now())
    outcome = controller.run_job(task)
    assert outcome.state == "containment-stopped"
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.fields.get("containment_stops") == "1"
