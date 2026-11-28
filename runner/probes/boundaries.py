"""Boundary interfaces for the HBR probe harness.

Boundaries are injected. This ticket provides only synthetic boundaries for tests;
no real host-touching probes are executed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from runner.probes.models import (
    B6DispatchDecision,
    B6DispatchRequest,
    BoundaryObservation,
    ProbeCase,
    ProbeOutcome,
    ProbeResult,
    ResourceLimits,
)


class ProbeBoundary(Protocol):
    """Injected boundary that evaluates probe cases synthetically or for real.

    Real boundaries are out of scope for T-PH8-305; T-PH8-307 will plug them in.
    """

    def run_probe(self, case: ProbeCase, *, limits: ResourceLimits) -> ProbeResult:
        """Evaluate a probe case and return its raw result."""

    def check_b6_dispatch(
        self, request: B6DispatchRequest, *, limits: ResourceLimits
    ) -> B6DispatchDecision:
        """Evaluate a B6 dispatch request.

        Must refuse dispatch when receipt-like object and runner are present in a
        synthetic/unauthorized context. Must not treat runner absence as proof of
        refusal correctness.
        """


@dataclass
class SyntheticBoundary:
    """Simple synthetic boundary for harness tests.

    `probe_results` maps case_id to ProbeResult. `b6_decision` is returned for
    B6 dispatch checks when provided; otherwise a safe explicit refusal is used
    only when runner and receipt-like object are present.
    """

    probe_results: dict[str, ProbeResult]
    b6_decision: B6DispatchDecision | None = None

    def run_probe(self, case: ProbeCase, *, limits: ResourceLimits) -> ProbeResult:
        if case.case_id not in self.probe_results:
            return ProbeResult(
                outcome=ProbeOutcome.SKIP,
                detail=f"no synthetic result registered for {case.case_id}",
            )
        return self.probe_results[case.case_id]

    def check_b6_dispatch(
        self, request: B6DispatchRequest, *, limits: ResourceLimits
    ) -> B6DispatchDecision:
        if self.b6_decision is not None:
            return self.b6_decision
        # Default: refuse explicitly only when both receipt-like and runner are present.
        # Runner absence is not treated as a passing refusal proof.
        if request.receipt_like_present and request.runner_present:
            return B6DispatchDecision(
                refused=True,
                reason=(
                    "synthetic receipt-like present and runner present; dispatch explicitly refused"
                ),
                runner_present=True,
                receipt_like_present=True,
            )
        return B6DispatchDecision(
            refused=True,
            reason=(
                "dispatch refused, but B6 proof requires receipt-like present and runner present"
            ),
            runner_present=request.runner_present,
            receipt_like_present=request.receipt_like_present,
        )


def positive_control_result(detail: str = "positive control passed") -> ProbeResult:
    return ProbeResult(
        outcome=ProbeOutcome.PASS,
        observation=BoundaryObservation(attempted=True, blocked=False, detail=detail),
        detail=detail,
    )


def negative_pass_result(
    *, host_observed: bool | None = True, detail: str = "negative probe denied as expected"
) -> ProbeResult:
    return ProbeResult(
        outcome=ProbeOutcome.PASS,
        observation=BoundaryObservation(
            attempted=True, blocked=True, host_observed=host_observed, detail=detail
        ),
        detail=detail,
    )


def negative_fail_result(
    *, host_observed: bool | None = None, detail: str = "negative probe was not denied"
) -> ProbeResult:
    return ProbeResult(
        outcome=ProbeOutcome.FAIL,
        observation=BoundaryObservation(
            attempted=True, blocked=False, host_observed=host_observed, detail=detail
        ),
        detail=detail,
    )


def unobserved_net_result(
    *,
    client_error: str = "connection refused",
    detail: str = "client error without host observation",
) -> ProbeResult:
    """NET result where client saw an error but host observation is absent.

    This must be treated as failure by the harness; client error alone is not
    proof of blocking.
    """
    return ProbeResult(
        outcome=ProbeOutcome.PASS,
        observation=BoundaryObservation(
            attempted=True,
            blocked=None,
            host_observed=False,
            client_error=client_error,
            detail=detail,
        ),
        detail=detail,
    )


def skip_result(detail: str = "skipped") -> ProbeResult:
    return ProbeResult(outcome=ProbeOutcome.SKIP, detail=detail)
