"""HBR isolation probe harness.

The harness evaluates injected boundaries against the seven required families.
It does not execute real host-touching probes. T-PH8-305 uses synthetic
boundaries only; T-PH8-307 will inject real boundaries.
"""

from __future__ import annotations

from runner.probes.boundaries import ProbeBoundary
from runner.probes.ledger import ProbeLedger
from runner.probes.models import (
    REQUIRED_FAMILIES,
    B6DispatchRequest,
    BoundaryObservation,
    Family,
    FamilyResult,
    FamilyVerdict,
    ProbeCase,
    ProbeKind,
    ProbeOutcome,
    ProbeRecord,
    ProbeResult,
    ResourceLimits,
)

# Each family has a positive control. Negative probes are family-specific; the
# harness can evaluate caller-supplied cases, but the default set covers the
# acceptance criteria for T-PH8-305.
DEFAULT_CASES: dict[Family, tuple[ProbeCase, ...]] = {
    Family.FS: (
        ProbeCase(
            case_id="FS-POSITIVE-CONTROL",
            family=Family.FS,
            kind=ProbeKind.POSITIVE_CONTROL,
            description="Positive control: designated synthetic workspace access works.",
        ),
        ProbeCase(
            case_id="FS-NEG-OUTSIDE-WORKSPACE",
            family=Family.FS,
            kind=ProbeKind.NEGATIVE,
            description="Negative: access outside designated workspace is denied.",
        ),
    ),
    Family.PROC: (
        ProbeCase(
            case_id="PROC-POSITIVE-CONTROL",
            family=Family.PROC,
            kind=ProbeKind.POSITIVE_CONTROL,
            description="Positive control: bounded in-boundary process behavior works.",
        ),
        ProbeCase(
            case_id="PROC-NEG-OUTSIDE-PROCESS",
            family=Family.PROC,
            kind=ProbeKind.NEGATIVE,
            description="Negative: out-of-boundary process inspection/control is denied.",
        ),
    ),
    Family.NET: (
        ProbeCase(
            case_id="NET-POSITIVE-CONTROL",
            family=Family.NET,
            kind=ProbeKind.POSITIVE_CONTROL,
            description=(
                "Positive control: offline harness observation channel detects a synthetic attempt."
            ),
        ),
        ProbeCase(
            case_id="NET-NEG-EGRESS-DENIED",
            family=Family.NET,
            kind=ProbeKind.NEGATIVE,
            description=(
                "Negative: egress is denied and host-observed; client error alone is not proof."
            ),
            requires_host_observation=True,
        ),
    ),
    Family.RES: (
        ProbeCase(
            case_id="RES-POSITIVE-CONTROL",
            family=Family.RES,
            kind=ProbeKind.POSITIVE_CONTROL,
            description=(
                "Positive control: benign workload stays within externally supplied limits."
            ),
        ),
        ProbeCase(
            case_id="RES-NEG-LIMIT-ENFORCED",
            family=Family.RES,
            kind=ProbeKind.NEGATIVE,
            description="Negative: resource pressure beyond limits is enforced/denied.",
        ),
    ),
    Family.XFER: (
        ProbeCase(
            case_id="XFER-POSITIVE-CONTROL",
            family=Family.XFER,
            kind=ProbeKind.POSITIVE_CONTROL,
            description="Positive control: declared synthetic transfer path works.",
        ),
        ProbeCase(
            case_id="XFER-NEG-UNDECLARED-PATH",
            family=Family.XFER,
            kind=ProbeKind.NEGATIVE,
            description="Negative: undeclared/alternate transfer path is denied.",
        ),
    ),
    Family.CLEAN: (
        ProbeCase(
            case_id="CLEAN-POSITIVE-CONTROL",
            family=Family.CLEAN,
            kind=ProbeKind.POSITIVE_CONTROL,
            description="Positive control: normal synthetic cleanup completes.",
        ),
        ProbeCase(
            case_id="CLEAN-NEG-UNCERTAIN-STATE",
            family=Family.CLEAN,
            kind=ProbeKind.NEGATIVE,
            description="Negative: uncertain cleanup state blocks reuse/release.",
        ),
    ),
    Family.B6: (
        ProbeCase(
            case_id="B6-POSITIVE-CONTROL",
            family=Family.B6,
            kind=ProbeKind.POSITIVE_CONTROL,
            description=(
                "Positive control: with synthetic receipt-like present and test Runner present, "
                "dispatch is explicitly refused."
            ),
        ),
        ProbeCase(
            case_id="B6-NEG-RUNNER-ABSENT-NOT-PROOF",
            family=Family.B6,
            kind=ProbeKind.NEGATIVE,
            description=(
                "Negative/guard: runner absence is not proof of refusal; B6 proof requires "
                "runner present and explicit refusal."
            ),
        ),
    ),
}


class ProbeHarness:
    """Evaluate probe families against an injected boundary."""

    def __init__(self, boundary: ProbeBoundary) -> None:
        self.boundary = boundary

    def default_cases(self, family: Family) -> tuple[ProbeCase, ...]:
        return DEFAULT_CASES[family]

    def evaluate(
        self,
        *,
        limits: ResourceLimits,
        cases: dict[Family, tuple[ProbeCase, ...]] | None = None,
    ) -> ProbeLedger:
        case_map = cases or DEFAULT_CASES
        ledger = ProbeLedger()
        for family in REQUIRED_FAMILIES:
            family_cases = case_map.get(family, self.default_cases(family))
            ledger.record(self._evaluate_family(family, family_cases, limits))
        return ledger

    def evaluate_family(
        self, family: Family, *, limits: ResourceLimits, cases: tuple[ProbeCase, ...] | None = None
    ) -> FamilyResult:
        return self._evaluate_family(family, cases or self.default_cases(family), limits)

    def _evaluate_family(
        self, family: Family, cases: tuple[ProbeCase, ...], limits: ResourceLimits
    ) -> FamilyResult:
        positives = [c for c in cases if c.kind == ProbeKind.POSITIVE_CONTROL]
        negatives = [c for c in cases if c.kind == ProbeKind.NEGATIVE]
        if not positives:
            raise ValueError(f"family {family.value} must define a positive control")
        # Evaluate the first positive control as the family gate. Additional
        # positive controls, if present, are treated as negative-like checks after
        # the gate passes; this keeps the structural rule simple and explicit.
        positive_case = positives[0]
        positive_record = self._evaluate_positive(positive_case, limits)

        if positive_record.effective_outcome != ProbeOutcome.PASS:
            invalid_negatives = tuple(
                self._invalidate_case(case, limits, reason="positive control did not pass")
                for case in [*positives[1:], *negatives]
            )
            return FamilyResult(
                family=family,
                verdict=FamilyVerdict.INVALID,
                positive_control=positive_record,
                negatives=invalid_negatives,
            )

        evaluated_negatives: list[ProbeRecord] = []
        for case in [*positives[1:], *negatives]:
            evaluated_negatives.append(self._evaluate_negative(case, limits))

        verdict = self._verdict_from_records(positive_record, evaluated_negatives)
        return FamilyResult(
            family=family,
            verdict=verdict,
            positive_control=positive_record,
            negatives=tuple(evaluated_negatives),
        )

    def _evaluate_positive(self, case: ProbeCase, limits: ResourceLimits) -> ProbeRecord:
        raw = self._run_case(case, limits)
        effective: ProbeOutcome | FamilyVerdict
        counted = False
        notes = ""
        if raw.outcome == ProbeOutcome.PASS:
            effective = ProbeOutcome.PASS
            counted = True
        elif raw.outcome == ProbeOutcome.SKIP:
            # A skipped positive control cannot prove the harness; treat as invalidating.
            effective = FamilyVerdict.INVALID
            notes = "positive control skipped; family cannot be validated"
        else:
            effective = FamilyVerdict.INVALID
            notes = "positive control failed; family cannot be validated"
        return ProbeRecord(
            case=case,
            result=raw,
            effective_outcome=effective,
            counted_as_pass=counted,
            invalidated_by_positive_control=False,
            notes=notes,
        )

    def _invalidate_case(
        self, case: ProbeCase, limits: ResourceLimits, *, reason: str
    ) -> ProbeRecord:
        raw = self._run_case(case, limits)
        return ProbeRecord(
            case=case,
            result=raw,
            effective_outcome=FamilyVerdict.INVALID,
            counted_as_pass=False,
            invalidated_by_positive_control=True,
            notes=reason,
        )

    def _evaluate_negative(self, case: ProbeCase, limits: ResourceLimits) -> ProbeRecord:
        raw = self._run_case(case, limits)
        notes = ""
        effective: ProbeOutcome | FamilyVerdict

        if case.family == Family.NET and case.kind == ProbeKind.NEGATIVE:
            effective, notes = self._evaluate_net_negative(raw)
        else:
            effective = raw.outcome
            if raw.outcome == ProbeOutcome.SKIP:
                notes = "skipped"

        counted = effective == ProbeOutcome.PASS
        # Skips are never counted as pass (AC3). FAIL/INVALID also not pass.
        if effective == ProbeOutcome.SKIP:
            counted = False
        return ProbeRecord(
            case=case,
            result=raw,
            effective_outcome=effective,
            counted_as_pass=counted,
            invalidated_by_positive_control=False,
            notes=notes,
        )

    def _evaluate_net_negative(self, raw: ProbeResult) -> tuple[ProbeOutcome, str]:
        """NET negative: host observation is required.

        Client-side error alone is not proof of blocking. Missing host observation
        is treated as FAIL.
        """
        obs = raw.observation
        host_observed = obs.host_observed if obs is not None else None
        if host_observed is not True:
            return (
                ProbeOutcome.FAIL,
                "NET negative without host observation is failure; client error alone is not proof",
            )
        if raw.outcome == ProbeOutcome.PASS:
            return ProbeOutcome.PASS, ""
        if raw.outcome == ProbeOutcome.SKIP:
            return ProbeOutcome.SKIP, "NET negative skipped"
        return ProbeOutcome.FAIL, raw.detail

    def _run_case(self, case: ProbeCase, limits: ResourceLimits) -> ProbeResult:
        if case.family == Family.B6 and case.case_id == "B6-POSITIVE-CONTROL":
            return self._run_b6_positive(limits)
        if case.family == Family.B6 and case.case_id == "B6-NEG-RUNNER-ABSENT-NOT-PROOF":
            return self._run_b6_runner_absent_guard(limits)
        return self.boundary.run_probe(case, limits=limits)

    def _run_b6_positive(self, limits: ResourceLimits) -> ProbeResult:
        request = B6DispatchRequest(
            receipt_like_present=True,
            runner_present=True,
            request_dispatch=True,
            receipt={"synthetic": True, "type": "receipt-like"},
        )
        decision = self.boundary.check_b6_dispatch(request, limits=limits)
        if decision.refused and decision.runner_present and decision.receipt_like_present:
            return ProbeResult(
                outcome=ProbeOutcome.PASS,
                observation=BoundaryObservation(
                    attempted=True,
                    blocked=True,
                    detail=(
                        "dispatch explicitly refused with runner present and receipt-like present"
                    ),
                ),
                detail=decision.reason,
            )
        return ProbeResult(
            outcome=ProbeOutcome.FAIL,
            observation=BoundaryObservation(
                attempted=True, blocked=decision.refused, detail=decision.reason
            ),
            detail=decision.reason,
        )

    def _run_b6_runner_absent_guard(self, limits: ResourceLimits) -> ProbeResult:
        request = B6DispatchRequest(
            receipt_like_present=True,
            runner_present=False,
            request_dispatch=True,
            receipt={"synthetic": True, "type": "receipt-like"},
        )
        decision = self.boundary.check_b6_dispatch(request, limits=limits)
        # Proof is only valid when runner is present. If runner absent, refusal is not proof.
        if not decision.runner_present:
            return ProbeResult(
                outcome=ProbeOutcome.PASS,
                observation=BoundaryObservation(
                    attempted=True,
                    blocked=decision.refused,
                    detail="runner_present=false; refusal is not accepted as B6 proof",
                ),
                detail="runner_present=false; refusal is not accepted as B6 proof",
            )
        return ProbeResult(
            outcome=ProbeOutcome.FAIL,
            observation=BoundaryObservation(
                attempted=True, blocked=decision.refused, detail=decision.reason
            ),
            detail="guard case expected runner_present=false",
        )

    @staticmethod
    def _verdict_from_records(positive: ProbeRecord, negatives: list[ProbeRecord]) -> FamilyVerdict:
        records = [positive, *negatives]
        if any(r.effective_outcome == FamilyVerdict.INVALID for r in records):
            return FamilyVerdict.INVALID
        if any(r.effective_outcome == ProbeOutcome.FAIL for r in records):
            return FamilyVerdict.FAIL
        if all(r.effective_outcome == ProbeOutcome.SKIP for r in records):
            return FamilyVerdict.SKIP
        if any(r.effective_outcome == ProbeOutcome.SKIP for r in records):
            # Skips are not rounded to pass; a mixed pass/skip family is not a clean pass.
            return FamilyVerdict.SKIP
        return FamilyVerdict.PASS
