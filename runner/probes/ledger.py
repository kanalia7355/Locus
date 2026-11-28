"""Ledger for HBR probe harness results.

The ledger records family results without rounding skips to passes or treating
invalid families as passes/failures.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from runner.probes.models import Family, FamilyResult, FamilyVerdict


@dataclass
class ProbeLedger:
    """In-memory ledger of probe family evaluations."""

    families: dict[Family, FamilyResult] = field(default_factory=dict)

    def record(self, result: FamilyResult) -> None:
        self.families[result.family] = result

    def get(self, family: Family) -> FamilyResult | None:
        return self.families.get(family)

    @property
    def pass_count(self) -> int:
        return sum(r.pass_count for r in self.families.values())

    @property
    def skip_count(self) -> int:
        return sum(r.skip_count for r in self.families.values())

    @property
    def invalid_family_count(self) -> int:
        return sum(1 for r in self.families.values() if r.verdict == FamilyVerdict.INVALID)

    def family_verdicts(self) -> dict[str, str]:
        return {family.value: result.verdict.value for family, result in self.families.items()}

    def to_dict(self) -> dict[str, Any]:
        families: dict[str, Any] = {}
        for family, result in self.families.items():
            families[family.value] = {
                "verdict": result.verdict.value,
                "pass_count": result.pass_count,
                "skip_count": result.skip_count,
                "records": [
                    {
                        "case_id": r.case.case_id,
                        "kind": r.case.kind.value,
                        "description": r.case.description,
                        "raw_outcome": r.result.outcome.value,
                        "effective_outcome": (
                            r.effective_outcome.value
                            if hasattr(r.effective_outcome, "value")
                            else str(r.effective_outcome)
                        ),
                        "counted_as_pass": r.counted_as_pass,
                        "invalidated_by_positive_control": r.invalidated_by_positive_control,
                        "detail": r.result.detail,
                        "notes": r.notes,
                        "observation": (
                            asdict(r.result.observation)
                            if r.result.observation is not None
                            else None
                        ),
                    }
                    for r in result.records
                ],
            }
        return {
            "families": families,
            "pass_count": self.pass_count,
            "skip_count": self.skip_count,
            "invalid_family_count": self.invalid_family_count,
        }
