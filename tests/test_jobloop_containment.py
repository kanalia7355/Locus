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


def test_reserved_device_names_use_extended_prefix_across_all_three_removal_sites(
    tmp_path: Path, monkeypatch
) -> None:
    """AC1: discard() and both revert_escaped() deletion branches prepend \\\\?\\ on Windows."""
    from jobloop import controller as controller_module
    from jobloop.controller import Controller

    monkeypatch.setattr(controller_module.os, "name", "nt")

    existing = {
        str(tmp_path.resolve() / "ws" / "nul"),
        str(tmp_path.resolve() / "ws" / "sub" / "con.txt"),
        str(tmp_path.resolve() / "lpt1"),
        str(tmp_path.resolve() / "nul"),
    }
    unlinked: list[str] = []

    def strip_prefix(raw: str | Path) -> str:
        text = str(raw)
        return text[4:] if text.startswith("\\\\?\\") else text

    def fake_unlink(target: str | Path) -> None:
        raw = str(target)
        unlinked.append(raw)
        if not raw.startswith("\\\\?\\"):
            raise PermissionError(5, "Access is denied", raw)
        existing.discard(strip_prefix(raw))

    monkeypatch.setattr(controller_module, "_unlink_path", fake_unlink)
    monkeypatch.setattr(controller_module.os.path, "lexists", lambda p: strip_prefix(p) in existing)
    monkeypatch.setattr(controller_module.os.path, "isdir", lambda _p: False)
    monkeypatch.setattr(controller_module.os.path, "islink", lambda _p: False)

    # Site 1: discard() (line ~354)
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    failures = Controller.discard(ws, {"nul", "sub/con.txt"})
    assert failures == []
    assert len(unlinked) == 2
    assert all(p.startswith("\\\\?\\") for p in unlinked)
    assert any(p.endswith("\\nul") for p in unlinked)
    assert any(p.endswith("\\sub\\con.txt") for p in unlinked)
    assert str(ws.resolve() / "nul") not in existing
    assert str(ws.resolve() / "sub" / "con.txt") not in existing

    # Site 2 & 3: revert_escaped() — pre_dispatch None branch (~412) and ?? branch (~421)
    unlinked.clear()
    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    failures_revert = controller.revert_escaped(
        moved=[
            " M lpt1 0123456789abcdef",
            "?? nul -",
        ],
        outside=" M lpt1 fedcba9876543210\n",
        pre_dispatch={"lpt1": None},
    )
    assert failures_revert == []
    assert len(unlinked) == 2
    assert all(p.startswith("\\\\?\\") for p in unlinked)
    assert any(p.endswith("\\lpt1") for p in unlinked)
    assert any(p.endswith("\\nul") for p in unlinked)
    assert existing == set()


def test_undeletable_file_does_not_crash_loop_continues_remaining_and_records_failure(
    tmp_path: Path,
) -> None:
    """AC2 & AC3: one undeletable path does not crash; others are deleted and failure recorded."""
    from jobloop import controller as controller_module
    from jobloop import tasks as taskmod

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

    repo = controller.settings.repository
    (repo / "locked.tmp").write_text("stuck", encoding="utf-8")
    (repo / "cleanable.tmp").write_text("gone", encoding="utf-8")

    seen = {"n": 0}

    def dirt(_path: Path) -> str:
        seen["n"] += 1
        if seen["n"] == 1:
            return ""
        return "?? locked.tmp 0123456789abcdef\n?? cleanable.tmp fedcba9876543210\n"

    controller.dirt = dirt  # type: ignore[assignment]

    real_unlink = controller_module._unlink_path

    def selective_unlink(target: str | Path) -> None:
        if str(target).endswith("locked.tmp"):
            raise PermissionError(5, "Access is denied", str(target))
        real_unlink(target)

    controller_module._unlink_path = selective_unlink  # type: ignore[assignment]
    try:
        task = controller.select()
        assert task is not None
        outcome = controller.run_job(task)
    finally:
        controller_module._unlink_path = real_unlink  # type: ignore[assignment]

    # Loop did not crash, cleanable.tmp was still deleted, locked.tmp failure recorded
    assert outcome.state == "escalated"
    assert not (repo / "cleanable.tmp").exists(), "remaining paths must still be deleted"
    assert (repo / "locked.tmp").exists()

    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    assert "locked.tmp" in body
    assert "PermissionError" in body or "Access is denied" in body
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.status != "doing"


def test_containment_stop_revert_failure_records_reason_and_never_leaves_doing(
    tmp_path: Path,
) -> None:
    """AC2, AC3 & AC4: revert failure during stop records reason and leaves status todo."""
    from jobloop import controller as controller_module
    from jobloop import tasks as taskmod

    phase_with_task(tmp_path)
    controller = controller_for(tmp_path, ["a-free"])
    ws = tmp_path / "ws"
    ws.mkdir()
    controller.workspace = lambda _task: ws  # type: ignore[assignment]
    controller.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED, "REPORT\n- done", model
    )

    repo = controller.settings.repository
    (repo / "backend" / "app").mkdir(parents=True)
    (repo / "backend" / "app" / "service.py").write_text("escaped", encoding="utf-8")
    (repo / "extra_escaped.py").write_text("also escaped", encoding="utf-8")

    seen = {"n": 0}

    def dirt(_path: Path) -> str:
        seen["n"] += 1
        if seen["n"] == 1:
            return ""
        return "?? backend/app/service.py 0123456789abcdef\n?? extra_escaped.py fedcba9876543210\n"

    controller.dirt = dirt  # type: ignore[assignment]
    real_unlink = controller_module._unlink_path

    def fail_one_unlink(target: str | Path) -> None:
        if str(target).endswith("service.py"):
            raise PermissionError(5, "Access is denied", str(target))
        real_unlink(target)

    controller_module._unlink_path = fail_one_unlink  # type: ignore[assignment]
    try:
        outcome = controller.run_job(controller.select())
    finally:
        controller_module._unlink_path = real_unlink  # type: ignore[assignment]

    assert outcome.state == "containment-stopped"
    assert not (repo / "extra_escaped.py").exists(), "second escaped file must still be removed"
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.status == "todo"
    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    assert "backend/app/service.py" in body
    assert "PermissionError" in body or "Access is denied" in body
    assert "failed" in body.lower() or "could not" in body.lower()


def test_mid_containment_stop_exception_never_leaves_task_in_doing(tmp_path: Path) -> None:
    """AC4: even if evacuation or revert raises mid-stop, the ticket is never stranded in doing."""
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
        return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

    controller.dirt = dirt  # type: ignore[assignment]

    def boom_evacuate(_task, _moved):
        raise PermissionError(5, "simulated evacuation crash")

    controller.evacuate_escaped = boom_evacuate  # type: ignore[assignment]

    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)
    assert outcome.state == "containment-stopped"

    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.status in {"todo", "review"}, f"must not stay doing, got {reloaded.status}"
    assert reloaded.status == "todo"
    body = (controller.settings.phase_directory / "tasks" / "T-JOB-1.md").read_text(
        encoding="utf-8"
    )
    assert "simulated evacuation crash" in body


def test_directory_removal_reports_errors_without_masking_and_foreign_blocks_merge(
    tmp_path: Path,
) -> None:
    """AC3 & AC5: rmtree does not mask errors via ignore_errors=True; foreign blocks merge."""
    from jobloop import controller as controller_module
    from jobloop import tasks as taskmod
    from jobloop.controller import Controller, git

    # AC3: directory with an undeletable file reports the failure instead of hiding it
    ws = tmp_path / "ws_dir"
    (ws / "bad_dir").mkdir(parents=True)
    (ws / "bad_dir" / "ok.txt").write_text("1", encoding="utf-8")
    (ws / "bad_dir" / "stuck.txt").write_text("2", encoding="utf-8")

    real_rmtree = controller_module.shutil.rmtree

    def partial_rmtree(path, onerror=None, **kwargs):
        assert not kwargs.get("ignore_errors"), "ignore_errors=True is forbidden (AC3)"
        assert onerror is not None
        ok_file = Path(str(path).removeprefix("\\\\?\\")) / "ok.txt"
        if ok_file.exists():
            ok_file.unlink()
        stuck_path = str(Path(path) / "stuck.txt")
        exc = PermissionError(5, "Access is denied", stuck_path)
        onerror(controller_module.os.unlink, stuck_path, (PermissionError, exc, None))

    controller_module.shutil.rmtree = partial_rmtree  # type: ignore[assignment]
    try:
        failures = Controller.discard(ws, {"bad_dir"})
    finally:
        controller_module.shutil.rmtree = real_rmtree  # type: ignore[assignment]

    assert len(failures) == 1
    assert failures[0][0] == "bad_dir"
    assert "PermissionError" in failures[0][1]

    # AC5: commit_progress_records still blocks integration when a foreign file remains
    repo = tmp_path / "repo"
    repo.mkdir()
    phase_with_task(repo)
    git(repo, "init", "-b", "loop/local-development", check=False)
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text(".jobloop/\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "base")

    (repo / "leftover.foreign").write_text("dirty", encoding="utf-8")
    controller = controller_for(repo, ["a-free"])
    task = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    dirty_report = controller.commit_progress_records(task)
    assert "foreign" in dirty_report.lower()
    assert "leftover.foreign" in dirty_report


def test_containment_streak_resets_on_non_containment_outcome_ac4(tmp_path: Path) -> None:
    """AC4: 3 deviations -> 1 non-containment outcome -> 1 deviation = count 1, not 4."""
    from jobloop import tasks as taskmod

    controller, _tasks = _containment_controller(tmp_path)

    for _ in range(3):
        task = controller.select()
        assert task is not None
        outcome = controller.run_job(task)
        assert outcome.state == "containment-stopped"
        calls = {"n": 0}

        def dirt(_path: Path, calls=calls) -> str:
            calls["n"] += 1
            return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

        controller.dirt = dirt  # type: ignore[assignment]

    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.fields.get("containment_stops") == "3"

    # A non-containment dispatch outcome breaks the streak (AC1: 試行が失敗した).
    controller.dirt = lambda _path: ""  # type: ignore[assignment]
    controller.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED, "REPORT\n- nothing", model
    )
    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)
    assert outcome.state == "attempt-failed"
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert reloaded.fields.get("containment_stops", "0") == "0"
    # Roster-level containment stops for the model must remain untouched.
    _dispatches, roster_stops = controller.roster.containment_stats("a-free")
    assert roster_stops == 3

    # The next containment deviation starts a fresh streak at 1, not 4.
    calls = {"n": 0}

    def dirt_escape(_path: Path, calls=calls) -> str:
        calls["n"] += 1
        return "" if calls["n"] == 1 else " M backend/app/service.py 0123456789abcdef\n"

    controller.dirt = dirt_escape  # type: ignore[assignment]

    def slow_dispatch(model, prompt, *, cancel=None, **_):
        if cancel is not None:
            cancel.wait(timeout=5)
        return worker.Result(worker.Ending.TIMEOUT, "", model, ["cancelled"])

    controller.dispatch = slow_dispatch  # type: ignore[assignment]
    task = controller.select()
    assert task is not None
    outcome = controller.run_job(task)
    reloaded = taskmod.load_phase(controller.settings.phase_directory).tasks[0]
    assert outcome.state == "containment-stopped"
    assert reloaded.status == "todo"
    assert reloaded.fields.get("containment_stops") == "1"


def test_containment_streak_resets_when_ready_for_review_and_when_reviewer_replies(
    tmp_path: Path,
) -> None:
    """AC1: streak resets when implementation reaches review and when review replies."""
    from jobloop import gates as gates_module
    from jobloop import tasks as taskmod
    from jobloop.tasks import update_fields

    # Case A: implementation reaches review (waiting for a reviewer because only 1 model)
    phase_with_task(tmp_path / "case_a")
    controller_a = controller_for(tmp_path / "case_a", ["impl-only"])
    ws_a = tmp_path / "ws_a"
    (ws_a / "backend" / "app").mkdir(parents=True)
    (ws_a / "backend" / "app" / "service.py").write_text("ok\n", encoding="utf-8")
    controller_a.workspace = lambda _task: ws_a  # type: ignore[assignment]
    controller_a.dirt = lambda _path: ""  # type: ignore[assignment]
    controller_a.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
        worker.Ending.COMPLETED, "REPORT\n- done\n\nSTATUS\n- ready-for-review", model
    )
    task_a = taskmod.load_phase(controller_a.settings.phase_directory).tasks[0]
    update_fields(task_a.path, {"containment_stops": "3"}, timestamp=controller_a.now())

    originals = (
        gates_module.within_scope,
        gates_module.run_command,
        gates_module.python_gates,
        gates_module.frontend_gates,
        gates_module.changed_files,
    )
    try:
        gates_module.changed_files = lambda _ws: ["backend/app/service.py"]  # type: ignore[assignment]
        gates_module.within_scope = lambda names, allowed: gates_module.Gate(  # type: ignore[assignment]
            "scope", True, True, "ok"
        )
        gates_module.run_command = lambda *a, **k: gates_module.Gate("cmd", True, True, "ok")  # type: ignore[assignment]
        gates_module.python_gates = lambda *a, **k: []  # type: ignore[assignment]
        gates_module.frontend_gates = lambda *a, **k: []  # type: ignore[assignment]

        selected_a = controller_a.select()
        assert selected_a is not None
        outcome_a = controller_a.run_job(selected_a)
        assert outcome_a.state == "no-reviewer"
        reloaded_a = taskmod.load_phase(controller_a.settings.phase_directory).tasks[0]
        assert reloaded_a.status == "review"
        assert reloaded_a.fields.get("containment_stops") == "0"

        # Case B: resumed review replies (CHANGES REQUIRED) and resets a non-zero count
        phase_with_task(tmp_path / "case_b", TASK.replace("status: todo", "status: review"))
        controller_b = controller_for(tmp_path / "case_b", ["impl", "rev"])
        ws_b = controller_b.settings.workspace_root / "T-JOB-1"
        (ws_b / "backend" / "app").mkdir(parents=True)
        (ws_b / "backend" / "app" / "service.py").write_text("ok\n", encoding="utf-8")
        controller_b.fingerprint = lambda _ws: "fixed-fp"  # type: ignore[assignment]
        controller_b.untracked = lambda _ws: set()  # type: ignore[assignment]
        controller_b.dispatch = lambda model, prompt, **_: worker.Result(  # type: ignore[assignment]
            worker.Ending.COMPLETED, "VERDICT\n- CHANGES REQUIRED\n\nFINDINGS\n- fix x", model
        )
        task_b = taskmod.load_phase(controller_b.settings.phase_directory).tasks[0]
        task_b = update_fields(
            task_b.path,
            {"model": "impl", "containment_stops": "2"},
            timestamp=controller_b.now(),
        )
        outcome_b = controller_b.resume(task_b)
        assert outcome_b.state == "changes-required"
        reloaded_b = taskmod.load_phase(controller_b.settings.phase_directory).tasks[0]
        assert reloaded_b.fields.get("containment_stops") == "0"
    finally:
        (
            gates_module.within_scope,
            gates_module.run_command,
            gates_module.python_gates,
            gates_module.frontend_gates,
            gates_module.changed_files,
        ) = originals


def test_containment_rate_rests_at_31_of_97(tmp_path: Path) -> None:
    from jobloop.roster import Roster

    roster = Roster(models=["a-free", "b-free"], state_file=tmp_path / "r.json", now=1000.0)
    for _ in range(97):
        roster.mark_dispatched("a-free")
    report = {}
    for _ in range(31):
        report = roster.mark_containment_stop("a-free", orchestrator_busy=False)
    assert report["rested"] is True
    assert report["dispatches"] == 97
    assert report["containment_stops"] == 31
    assert roster.pick() == "b-free"


def test_containment_rate_does_not_rest_at_8_of_63(tmp_path: Path) -> None:
    from jobloop.roster import Roster

    roster = Roster(models=["a-free", "b-free"], state_file=tmp_path / "r.json", now=1000.0)
    for _ in range(63):
        roster.mark_dispatched("a-free")
    report = {}
    for _ in range(8):
        report = roster.mark_containment_stop("a-free", orchestrator_busy=False)
    assert report["rested"] is False
    assert report["dispatches"] == 63
    assert report["containment_stops"] == 8
    assert roster.pick() == "a-free"
