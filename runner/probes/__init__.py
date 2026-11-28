"""HBR isolation probe harness (design/test-harness only, no real probes executed).

This package provides the ledger and evaluation harness for HBR-004/HBR-010.
It does not execute host-touching probes; boundaries are injected and synthetic
boundaries are used in tests.
"""

from runner.probes.harness import ProbeHarness
from runner.probes.ledger import ProbeLedger
from runner.probes.models import (
    REQUIRED_FAMILIES,
    B6DispatchDecision,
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

__all__ = [
    "B6DispatchDecision",
    "B6DispatchRequest",
    "BoundaryObservation",
    "Family",
    "FamilyResult",
    "FamilyVerdict",
    "ProbeCase",
    "ProbeHarness",
    "ProbeKind",
    "ProbeLedger",
    "ProbeOutcome",
    "ProbeRecord",
    "ProbeResult",
    "REQUIRED_FAMILIES",
    "ResourceLimits",
]
