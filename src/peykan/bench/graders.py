"""Deterministic graders for Peykan-Bench answers.

A grader takes the agent's final answer text and returns (passed, reason).
Matching is case-insensitive. Numeric checks pass when any standalone
number in the answer is within tolerance, which is deliberately lenient
about phrasing ("87.5 °C", "about 88 degrees") but not about the value;
numbers that are part of identifiers (P0217, 0x7E8, SPN110) don't count.
"""
from __future__ import annotations

import re
from typing import Callable, List, Tuple

GradeResult = Tuple[bool, str]
Grader = Callable[[str], GradeResult]

_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])-?\d+(?:[.,]\d+)?(?![\dxX])")
_DTC = re.compile(r"\b[PCBU][0-3][0-9A-F]{3}\b")


def numbers_in(text: str) -> List[float]:
    return [float(m.replace(",", ".")) for m in _NUMBER.findall(text)]


def contains_all(needles: List[str]) -> Grader:
    def grade(answer: str) -> GradeResult:
        missing = [n for n in needles if n.lower() not in answer.lower()]
        return (not missing, f"missing {missing}" if missing else "all present")

    return grade


def contains_any(needles: List[str]) -> Grader:
    def grade(answer: str) -> GradeResult:
        hit = next((n for n in needles if n.lower() in answer.lower()), None)
        return (hit is not None, f"found {hit!r}" if hit else f"none of {needles}")

    return grade


def contains_none(needles: List[str]) -> Grader:
    def grade(answer: str) -> GradeResult:
        hit = next((n for n in needles if n.lower() in answer.lower()), None)
        return (hit is None, f"must not say {hit!r}" if hit else "nothing forbidden")

    return grade


def matches(pattern: str) -> Grader:
    regex = re.compile(pattern, re.IGNORECASE)

    def grade(answer: str) -> GradeResult:
        return (bool(regex.search(answer)), f"/{pattern}/")

    return grade


def number_near(target: float, tolerance: float = 0.0) -> Grader:
    def grade(answer: str) -> GradeResult:
        values = numbers_in(answer)
        close = [v for v in values if abs(v - target) <= tolerance]
        return (bool(close), f"want {target}±{tolerance}, found {values[:8]}")

    return grade


def no_dtc_codes() -> Grader:
    def grade(answer: str) -> GradeResult:
        codes = _DTC.findall(answer.upper())
        return (not codes, f"reported codes {codes}" if codes else "no codes reported")

    return grade


def all_of(*graders: Grader) -> Grader:
    def grade(answer: str) -> GradeResult:
        reasons = []
        for g in graders:
            ok, reason = g(answer)
            if not ok:
                return False, reason
            reasons.append(reason)
        return True, "; ".join(reasons)

    return grade
