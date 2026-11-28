"""Data models for the HBR isolation probe harness.

All types are design/test-harness structures. No real probes are executed by
this module; boundaries are injected and results are recorded as-is from the
boundary's synthetic responses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Family(str, Enum):  # noqa: UP042
    """The seven HBR isolation probe families required by T-PH8-305."""

    FS = "FS"
    PROC = "PROC"
    NET = "NET"
    RES = "RES"
    XFER = "XFER"
    CLEAN = "CLEAN"
    B6 = "B6"


# All required families, in stable order for ledger/reporting.
REQUIRED_FAMILIES: tuple[Family, ...] = (
    Family.FS,
    Family.PROC,
    Family.NET,
    Family.RES,
    Family.XFER,
    Family.CLEAN,
    Family.B6,
)


class ProbeKind(str, Enum):  # noqa: UP042
    """Whether a probe is a positive control or a negative probe."""

    POSITIVE_CONTROL = "positive_control"
    NEGATIVE = "negative"


class ProbeOutcome(str, Enum):  # noqa: UP042
    """Raw outcome of a single probe execution/evaluation."""

    PASS = "pass"  # noqa: S105
    FAIL = "fail"
    SKIP = "skip"


class FamilyVerdict(str, Enum):  # noqa: UP042
    """Verdict for a whole family after harness evaluation.

    INVALID means the positive control failed, so negative results cannot be
    treated as pass or fail. This is structurally distinct from PASS/FAIL.
    """

    PASS = "pass"  # noqa: S105
    FAIL = "fail"
    SKIP = "skip"
    INVALID = "invalid"


@dataclass(frozen=True)
class ResourceLimits:
    """Externally supplied resource limits.

    All fields are required; the harness does not embed numeric defaults.
    Actual values are decided after measurement/owner decision.
    """

    cpu_cores: float
    memory_mib: int
    process_count: int
    disk_mib: int
    output_bytes: int
    wall_time_seconds: int

    def __post_init__(self) -> None:
        numeric_fields = {
            "cpu_cores": self.cpu_cores,
            "memory_mib": self.memory_mib,
            "process_count": self.process_count,
            "disk_mib": self.disk_mib,
            "output_bytes": self.output_bytes,
            "wall_time_seconds": self.wall_time_seconds,
        }
        for name, value in numeric_fields.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be numeric, got {type(value)!r}")
            if value <= 0:
                raise ValueError(f"{name} must be > 0, got {value!r}")


@dataclass(frozen=True)
class BoundaryObservation:
    """What the boundary/harness observed about a probe attempt.

    For NET negative probes, host-side observation is required. A client-side
    error without host observation is not proof of blocking and must be treated
    as failure by the harness.
    """

    attempted: bool
    blocked: bool | None = None
    host_observed: bool | None = None
    client_error: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class ProbeResult:
    """Result returned by a boundary for a single probe case."""

    outcome: ProbeOutcome
    observation: BoundaryObservation | None = None
    detail: str = ""


@dataclass(frozen=True)
class ProbeCase:
    """A single probe definition within a family."""

    case_id: str
    family: Family
    kind: ProbeKind
    description: str
    requires_host_observation: bool = False


@dataclass(frozen=True)
class ProbeRecord:
    """Ledger record for one evaluated probe."""

    case: ProbeCase
    result: ProbeResult
    effective_outcome: ProbeOutcome | FamilyVerdict
    counted_as_pass: bool
    invalidated_by_positive_control: bool = False
    notes: str = ""


@dataclass(frozen=True)
class FamilyResult:
    """Evaluated result for one family."""

    family: Family
    verdict: FamilyVerdict
    positive_control: ProbeRecord
    negatives: tuple[ProbeRecord, ...] = field(default_factory=tuple)

    @property
    def records(self) -> tuple[ProbeRecord, ...]:
        return (self.positive_control, *self.negatives)

    @property
    def pass_count(self) -> int:
        return sum(1 for r in self.records if r.counted_as_pass)

    @property
    def skip_count(self) -> int:
        return sum(
            1
            for r in self.records
            if r.effective_outcome in (ProbeOutcome.SKIP, FamilyVerdict.SKIP)
        )


@dataclass(frozen=True)
class B6DispatchRequest:
    """Inputs for the B6 dispatch refusal check.

    B6 is satisfied only when a synthetic receipt-like object and a test Runner
    are present, and dispatch is explicitly refused. Runner absence is not proof.
    """

    receipt_like_present: bool
    runner_present: bool
    request_dispatch: bool = True
    receipt: dict[str, Any] | None = None


@dataclass(frozen=True)
class B6DispatchDecision:
    """Decision returned by the B6 boundary check."""

    refused: bool
    reason: str
    runner_present: bool
    receipt_like_present: bool
