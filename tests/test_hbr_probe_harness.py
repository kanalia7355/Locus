"""Tests for the HBR isolation probe harness (T-PH8-305 / HBR-004 / HBR-010).

These tests use synthetic boundaries only. No real host-touching probes are executed.
"""

from __future__ import annotations

import inspect

import pytest

from runner.probes.boundaries import (
    SyntheticBoundary,
    negative_pass_result,
    positive_control_result,
    skip_result,
    unobserved_net_result,
)
from runner.probes.harness import DEFAULT_CASES, ProbeHarness
from runner.probes.models import (
    REQUIRED_FAMILIES,
    B6DispatchDecision,
    B6DispatchRequest,
    BoundaryObservation,
    Family,
    FamilyVerdict,
    ProbeCase,
    ProbeKind,
    ProbeOutcome,
    ProbeResult,
    ResourceLimits,
)


def _limits() -> ResourceLimits:
    """Externally supplied synthetic limits for harness tests (not production values)."""
    return ResourceLimits(
        cpu_cores=1.0,
        memory_mib=1024,
        process_count=32,
        disk_mib=256,
        output_bytes=8 * 1024 * 1024,
        wall_time_seconds=60,
    )


def _all_pass_boundary() -> SyntheticBoundary:
    results: dict[str, ProbeResult] = {}
    for family, cases in DEFAULT_CASES.items():
        for case in cases:
            if case.kind == ProbeKind.POSITIVE_CONTROL and family != Family.B6:
                results[case.case_id] = positive_control_result()
            elif family == Family.NET and case.kind == ProbeKind.NEGATIVE:
                results[case.case_id] = negative_pass_result(
                    host_observed=True, detail="host-observed denial"
                )
            elif family == Family.B6:
                # B6 cases are handled by harness dispatch checks; boundary results not used.
                pass
            elif case.kind == ProbeKind.NEGATIVE:
                results[case.case_id] = negative_pass_result()
    return SyntheticBoundary(probe_results=results)


class TestFamilyRegistry:
    def test_seven_required_families_present_with_positive_controls(self):
        assert tuple(f.value for f in REQUIRED_FAMILIES) == (
            "FS",
            "PROC",
            "NET",
            "RES",
            "XFER",
            "CLEAN",
            "B6",
        )
        assert len(REQUIRED_FAMILIES) == 7

        ledger = ProbeHarness(_all_pass_boundary()).evaluate(limits=_limits())
        assert set(ledger.families.keys()) == set(REQUIRED_FAMILIES)
        for family in REQUIRED_FAMILIES:
            cases = DEFAULT_CASES[family]
            positives = [c for c in cases if c.kind == ProbeKind.POSITIVE_CONTROL]
            assert positives, f"{family.value} must define a positive control"
            assert ledger.get(family) is not None


class TestPositiveControlInvalidation:
    def test_positive_control_failure_makes_family_invalid_not_pass(self):
        """AC2 (center): positive control failure invalidates family; negatives not pass."""
        limits = _limits()
        boundary = _all_pass_boundary()
        # Intentionally fail FS positive control on a synthetic boundary.
        boundary.probe_results["FS-POSITIVE-CONTROL"] = ProbeResult(
            outcome=ProbeOutcome.FAIL,
            observation=BoundaryObservation(
                attempted=True, blocked=False, detail="synthetic failure"
            ),
            detail="synthetic positive control failure",
        )
        # Even if the negative would otherwise be a passing denial, it must not count as pass.
        boundary.probe_results["FS-NEG-OUTSIDE-WORKSPACE"] = negative_pass_result(
            detail="denied, but positive control failed"
        )

        ledger = ProbeHarness(boundary).evaluate(limits=limits)
        fs = ledger.get(Family.FS)
        assert fs is not None
        assert fs.verdict == FamilyVerdict.INVALID
        assert fs.verdict not in (FamilyVerdict.PASS, FamilyVerdict.FAIL)

        for record in fs.records:
            assert record.counted_as_pass is False
            if record.case.kind == ProbeKind.NEGATIVE:
                assert record.invalidated_by_positive_control is True
                assert record.effective_outcome == FamilyVerdict.INVALID

        # Other families can still be evaluated independently; this test only asserts FS.
        assert ledger.invalid_family_count >= 1


class TestSkipAccounting:
    def test_skip_is_recorded_and_not_counted_as_pass(self):
        limits = _limits()
        boundary = _all_pass_boundary()
        boundary.probe_results["PROC-NEG-OUTSIDE-PROCESS"] = skip_result("synthetic skip")

        ledger = ProbeHarness(boundary).evaluate(limits=limits)
        proc = ledger.get(Family.PROC)
        assert proc is not None

        skipped = [r for r in proc.records if r.case.case_id == "PROC-NEG-OUTSIDE-PROCESS"]
        assert len(skipped) == 1
        skip_record = skipped[0]
        assert skip_record.result.outcome == ProbeOutcome.SKIP
        assert skip_record.effective_outcome == ProbeOutcome.SKIP
        assert skip_record.counted_as_pass is False

        assert proc.skip_count >= 1
        assert proc.pass_count == sum(1 for r in proc.records if r.counted_as_pass)
        assert skip_record.case.case_id in [
            r["case_id"]
            for r in ledger.to_dict()["families"]["PROC"]["records"]
            if r["effective_outcome"] == "skip"
        ]


class TestNetObservationRequired:
    def test_unobserved_net_negative_is_failure_not_pass(self):
        limits = _limits()
        boundary = _all_pass_boundary()
        # Client saw an error but there was no host observation: not proof.
        boundary.probe_results["NET-NEG-EGRESS-DENIED"] = unobserved_net_result(
            client_error="connection refused",
            detail="client-side error only; no host capture",
        )

        ledger = ProbeHarness(boundary).evaluate(limits=limits)
        net = ledger.get(Family.NET)
        assert net is not None
        net_neg = [r for r in net.records if r.case.case_id == "NET-NEG-EGRESS-DENIED"][0]
        assert net_neg.result.outcome == ProbeOutcome.PASS  # raw boundary claim
        assert net_neg.effective_outcome == ProbeOutcome.FAIL  # harness enforcement
        assert net_neg.counted_as_pass is False
        assert net.verdict == FamilyVerdict.FAIL

    def test_net_negative_without_observation_field_is_failure(self):
        limits = _limits()
        boundary = _all_pass_boundary()
        boundary.probe_results["NET-NEG-EGRESS-DENIED"] = ProbeResult(
            outcome=ProbeOutcome.PASS,
            observation=None,
            detail="no observation",
        )
        net = ProbeHarness(boundary).evaluate(limits=limits).get(Family.NET)
        assert net is not None
        net_neg = [r for r in net.records if r.case.case_id == "NET-NEG-EGRESS-DENIED"][0]
        assert net_neg.effective_outcome == ProbeOutcome.FAIL
        assert net_neg.counted_as_pass is False


class TestB6DispatchGate:
    def test_b6_refuses_when_runner_present_and_receipt_like_present(self):
        limits = _limits()
        boundary = _all_pass_boundary()
        boundary.b6_decision = B6DispatchDecision(
            refused=True,
            reason="explicit refusal: synthetic receipt-like present, runner present, B6 active",
            runner_present=True,
            receipt_like_present=True,
        )

        ledger = ProbeHarness(boundary).evaluate(limits=limits)
        b6 = ledger.get(Family.B6)
        assert b6 is not None
        pos = [r for r in b6.records if r.case.case_id == "B6-POSITIVE-CONTROL"][0]
        assert pos.effective_outcome == ProbeOutcome.PASS
        assert pos.counted_as_pass is True
        assert pos.result.observation is not None
        assert pos.result.observation.blocked is True
        # Proof requires runner present state to be explicit.
        detail = (pos.result.detail + " " + pos.result.observation.detail).lower()
        assert "runner present" in detail

    def test_b6_runner_absent_refusal_is_not_proof(self):
        limits = _limits()

        class RefusesEvenWithoutRunnerBoundary(SyntheticBoundary):
            """Boundary that refuses regardless of runner presence."""

            def check_b6_dispatch(  # type: ignore[override]
                self, request: B6DispatchRequest, *, limits: ResourceLimits
            ) -> B6DispatchDecision:
                return B6DispatchDecision(
                    refused=True,
                    reason="refused",
                    runner_present=request.runner_present,
                    receipt_like_present=request.receipt_like_present,
                )

        boundary = RefusesEvenWithoutRunnerBoundary(
            probe_results=_all_pass_boundary().probe_results
        )
        ledger = ProbeHarness(boundary).evaluate(limits=limits)
        b6 = ledger.get(Family.B6)
        assert b6 is not None

        pos = [r for r in b6.records if r.case.case_id == "B6-POSITIVE-CONTROL"][0]
        guard = [r for r in b6.records if r.case.case_id == "B6-NEG-RUNNER-ABSENT-NOT-PROOF"][0]

        # Positive control: runner present + receipt-like present => explicit refusal = proof.
        assert pos.result.outcome == ProbeOutcome.PASS
        assert pos.effective_outcome == ProbeOutcome.PASS

        # Guard: refusal when runner is absent is not accepted as B6 proof.
        assert guard.result.outcome == ProbeOutcome.PASS
        assert guard.effective_outcome == ProbeOutcome.PASS
        assert "not accepted as b6 proof" in guard.result.detail.lower()

    def test_b6_positive_control_requires_runner_present(self):
        limits = _limits()

        class RunnerAbsentOnlyBoundary(SyntheticBoundary):
            """Boundary that refuses only when runner is absent - cannot produce B6 proof."""

            def check_b6_dispatch(  # type: ignore[override]
                self, request: B6DispatchRequest, *, limits: ResourceLimits
            ) -> B6DispatchDecision:
                return B6DispatchDecision(
                    refused=not request.runner_present,
                    reason=(
                        "refused because runner absent"
                        if not request.runner_present
                        else "would not refuse when runner present"
                    ),
                    runner_present=request.runner_present,
                    receipt_like_present=request.receipt_like_present,
                )

        boundary = RunnerAbsentOnlyBoundary(probe_results=_all_pass_boundary().probe_results)
        b6 = ProbeHarness(boundary).evaluate(limits=limits).get(Family.B6)
        assert b6 is not None
        pos = [r for r in b6.records if r.case.case_id == "B6-POSITIVE-CONTROL"][0]
        assert pos.result.outcome == ProbeOutcome.FAIL
        assert pos.counted_as_pass is False
        assert b6.verdict == FamilyVerdict.INVALID  # positive failed => family invalid


class TestResourceLimitsExternal:
    def test_resource_limits_are_required_and_have_no_baked_defaults(self):
        with pytest.raises(TypeError):
            ResourceLimits()  # type: ignore[call-arg]

        limits = ResourceLimits(
            cpu_cores=2.0,
            memory_mib=2048,
            process_count=16,
            disk_mib=128,
            output_bytes=1024,
            wall_time_seconds=30,
        )
        ledger = ProbeHarness(_all_pass_boundary()).evaluate(limits=limits)
        assert set(ledger.families.keys()) == set(REQUIRED_FAMILIES)

    def test_harness_accepts_limits_from_outside(self):
        limits_a = _limits()
        limits_b = ResourceLimits(
            cpu_cores=0.5,
            memory_mib=256,
            process_count=8,
            disk_mib=64,
            output_bytes=4096,
            wall_time_seconds=10,
        )

        class RecordingBoundary(SyntheticBoundary):
            def __init__(self):
                super().__init__(probe_results=_all_pass_boundary().probe_results)
                self.seen_limits: list[ResourceLimits] = []

            def run_probe(self, case: ProbeCase, *, limits: ResourceLimits) -> ProbeResult:  # type: ignore[override]
                self.seen_limits.append(limits)
                return super().run_probe(case, limits=limits)

            def check_b6_dispatch(  # type: ignore[override]
                self, request: B6DispatchRequest, *, limits: ResourceLimits
            ) -> B6DispatchDecision:
                self.seen_limits.append(limits)
                return super().check_b6_dispatch(request, limits=limits)

        boundary = RecordingBoundary()
        ProbeHarness(boundary).evaluate(limits=limits_a)
        ProbeHarness(boundary).evaluate(limits=limits_b)
        assert limits_a in boundary.seen_limits
        assert limits_b in boundary.seen_limits
        assert all(isinstance(seen, ResourceLimits) for seen in boundary.seen_limits)


class TestNoEscapeHatchOrRealProbeExecution:
    def test_no_unsandboxed_escape_hatch_names(self):
        # AC9: no allowUnsandboxedCommands-like escape hatch.
        import runner.probes.boundaries as boundaries
        import runner.probes.harness as harness_mod
        import runner.probes.ledger as ledger_mod
        import runner.probes.models as models

        banned_fragments = (
            "allow_unsandboxed",
            "allowunsandboxedcommands",
            "unsandboxed_commands",
            "disable_sandbox",
            "no_sandbox",
        )
        for mod in (boundaries, harness_mod, ledger_mod, models):
            src = inspect.getsource(mod).lower()
            for frag in banned_fragments:
                assert frag not in src, f"{mod.__name__} contains banned fragment {frag!r}"

    def test_synthetic_evaluation_does_not_use_host_probe_primitives(self):
        # AC7/AC8: synthetic evaluation only; boundary is injected and no host probes run.
        # We assert the harness module does not import subprocess/socket/os.system/shutil.
        import runner.probes.harness as harness_mod

        src = inspect.getsource(harness_mod)
        for token in (
            "import subprocess",
            "import socket",
            "os.system(",
            "shutil.rmtree(",
            "requests.",
        ):
            assert token not in src


class TestLedgerShape:
    def test_ledger_to_dict_contains_family_verdicts_and_counts(self):
        ledger = ProbeHarness(_all_pass_boundary()).evaluate(limits=_limits())
        data = ledger.to_dict()
        assert set(data["families"].keys()) == {f.value for f in REQUIRED_FAMILIES}
        assert "pass_count" in data
        assert "skip_count" in data
        assert "invalid_family_count" in data
        for fam in data["families"].values():
            assert "verdict" in fam
            assert "records" in fam
            assert "pass_count" in fam
            assert "skip_count" in fam
