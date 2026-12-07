"""Recomputable credit-offset allocation engine.

The engine is a *pure* function over snapshots read from SQLite: it never
writes.  The service layer persists the returned plan.

Rules implemented
-----------------
* Quota is consumed in 0.5-credit slots ("half units", always integers).
* A condition is satisfied either by
    - CREDITS: partial credits of several courses added together, each slot
      carrying one attested competency, or
    - COURSE : one whole course with an attested competency proof.
* Credits may only count when the source school is in the condition's
  mutual-recognition allow-list.
* One earned slot can never be consumed twice (the ``used`` set).
* Objective, in strict order:
    1. for every priority level (high -> low) maximise the number of
       required conditions satisfied; a lower level may never trade off a
       higher level's count;
    2. on equal counts, maximise remaining quota (minimise consumption);
    3. on a still-equal result, pick the lexicographically smallest tuple of
       fixed offset IDs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

# Safety valve: maximum option subsets considered for one condition.
MAX_OPTIONS_PER_CONDITION = 128


@dataclass(frozen=True)
class Unit:
    unit_id: str
    course_id: str
    school_id: str
    seq_in_course: int
    competency: str


@dataclass(frozen=True)
class Option:
    offset_id: str
    cond_seq: int
    kind: str                 # 'CREDITS' | 'COURSE'
    course_id: str
    school_id: str
    competency: str
    half_units: int
    units: tuple[str, ...]


@dataclass
class ConditionSpec:
    cond_seq: int
    cond_id: str
    competency: str
    required_half_units: int
    allowed_schools: frozenset[str]
    credit_options: list[Option] = field(default_factory=list)
    course_options: list[Option] = field(default_factory=list)


@dataclass
class PinnedOffset:
    """A CONFIRMED offset kept across a re-check (its units are not FREE)."""

    offset_id: str
    cond_seq: int
    kind: str
    half_units: int


@dataclass
class AllocationPlan:
    rule_version: int
    conditions: list[ConditionSpec]
    pinned: list[PinnedOffset]
    chosen: list[Option]
    gaps: list[dict]
    remaining_free_half_units: int
    total_free_half_units: int

    def as_dict(self) -> dict:
        satisfied: dict[int, dict] = {}
        for p in self.pinned:
            entry = satisfied.setdefault(
                p.cond_seq, {"pinned_half_units": 0, "offset_ids": []}
            )
            entry["pinned_half_units"] += p.half_units
            entry["offset_ids"].append(p.offset_id)
        for o in self.chosen:
            entry = satisfied.setdefault(
                o.cond_seq, {"pinned_half_units": 0, "offset_ids": []}
            )
            entry["offset_ids"].append(o.offset_id)

        return {
            "rule_version": self.rule_version,
            "satisfied_conditions": [
                {"cond_seq": seq, **info} for seq, info in sorted(satisfied.items())
            ],
            "pinned_offsets": [
                {
                    "offset_id": p.offset_id,
                    "cond_seq": p.cond_seq,
                    "kind": p.kind,
                    "half_units": p.half_units,
                }
                for p in sorted(self.pinned, key=lambda p: p.offset_id)
            ],
            "proposed_offsets": [
                {
                    "offset_id": o.offset_id,
                    "cond_seq": o.cond_seq,
                    "kind": o.kind,
                    "source_course_id": o.course_id,
                    "source_school_id": o.school_id,
                    "competency": o.competency,
                    "half_units": o.half_units,
                    "unit_ids": list(o.units),
                }
                for o in sorted(self.chosen, key=lambda o: o.offset_id)
            ],
            "gaps": self.gaps,
            "total_free_half_units": self.total_free_half_units,
            "remaining_free_half_units": self.remaining_free_half_units,
            "newly_consumed_half_units": self.total_free_half_units
            - self.remaining_free_half_units,
        }


def _credit_offset_id(cond_seq: int, course_id: str) -> str:
    return f"O{cond_seq:03d}-CR-{course_id}"


def _course_offset_id(cond_seq: int, course_id: str) -> str:
    return f"O{cond_seq:03d}-CO-{course_id}"


def build_conditions(
    rule_version: int,
    condition_rows: Iterable[dict],
    allowed_rows: Iterable[dict],
    free_units: Iterable[dict],
    whole_course_proofs: Iterable[dict],
    pinned: Iterable[PinnedOffset],
) -> list[ConditionSpec]:
    """Assemble per-condition candidate options from DB row snapshots."""
    allowed: dict[int, set[str]] = {}
    for row in allowed_rows:
        allowed.setdefault(row["cond_seq"], set()).add(row["school_id"])

    specs: dict[int, ConditionSpec] = {}
    for row in condition_rows:
        specs[row["cond_seq"]] = ConditionSpec(
            cond_seq=row["cond_seq"],
            cond_id=row["cond_id"],
            competency=row["competency"],
            required_half_units=row["required_half_units"],
            allowed_schools=frozenset(allowed.get(row["cond_seq"], set())),
        )

    # CREDITS options: group FREE slots by (condition, course).
    grouped: dict[tuple[int, str], list[Unit]] = {}
    for u in free_units:
        unit = Unit(
            unit_id=u["unit_id"],
            course_id=u["course_id"],
            school_id=u["school_id"],
            seq_in_course=u["seq_in_course"],
            competency=u["competency"],
        )
        for seq, spec in specs.items():
            if u["competency"] != spec.competency:
                continue
            if u["school_id"] not in spec.allowed_schools:
                continue
            grouped.setdefault((seq, u["course_id"]), []).append(unit)

    for (seq, course_id), units in sorted(grouped.items()):
        spec = specs[seq]
        units.sort(key=lambda x: (x.course_id, x.seq_in_course, x.unit_id))
        spec.credit_options.append(
            Option(
                offset_id=_credit_offset_id(seq, course_id),
                cond_seq=seq,
                kind="CREDITS",
                course_id=course_id,
                school_id=units[0].school_id,
                competency=spec.competency,
                half_units=len(units),
                units=tuple(u.unit_id for u in units),
            )
        )

    # COURSE options: a whole-course proof, all of the course's slots FREE.
    free_seq: dict[str, int] = {u["unit_id"]: u["seq_in_course"]
                                for u in free_units}
    free_by_course: dict[str, set[str]] = {}
    for u in free_units:
        free_by_course.setdefault(u["course_id"], set()).add(u["unit_id"])
    # Proofs include total slot counts supplied by the service layer.
    for proof in whole_course_proofs:
        seq = proof["cond_seq"]
        spec = specs.get(seq)
        if spec is None:
            continue
        if proof["school_id"] not in spec.allowed_schools:
            continue
        if proof["competency"] != spec.competency:
            continue
        free_ids = free_by_course.get(proof["course_id"], set())
        if len(free_ids) != proof["course_total_half_units"]:
            # Part of the course is already consumed/frozen: it cannot stand
            # in again as a whole-course substitution.
            continue
        ordered = sorted(free_ids, key=lambda uid: (free_seq[uid], uid))
        spec.course_options.append(
            Option(
                offset_id=_course_offset_id(seq, proof["course_id"]),
                cond_seq=seq,
                kind="COURSE",
                course_id=proof["course_id"],
                school_id=proof["school_id"],
                competency=spec.competency,
                half_units=proof["course_total_half_units"],
                units=tuple(ordered),
            )
        )

    for spec in specs.values():
        spec.credit_options.sort(key=lambda o: o.offset_id)
        spec.course_options.sort(key=lambda o: o.offset_id)
    return [specs[s] for s in sorted(specs)]


def _candidate_subsets(options: list[Option]) -> list[tuple[Option, ...]]:
    """All non-conflicting subsets of one condition's credit options."""
    results: list[tuple[Option, ...]] = []
    seen: set[tuple[str, ...]] = set()

    def walk(start: int, picked: list[Option], used: frozenset[str]) -> None:
        if len(results) >= MAX_OPTIONS_PER_CONDITION:
            return
        key = tuple(sorted(o.offset_id for o in picked))
        if key not in seen:
            seen.add(key)
            results.append(tuple(picked))
        for i in range(start, len(options)):
            opt = options[i]
            if used.intersection(opt.units):
                continue  # a slot cannot be consumed twice
            walk(i + 1, picked + [opt], used.union(opt.units))

    walk(0, [], frozenset())
    results.sort(key=lambda combo: tuple(o.offset_id for o in combo))
    return results


@dataclass(frozen=True)
class Candidate:
    """One concrete way of satisfying a condition: fixed slots and IDs."""

    units: frozenset[str]
    half_units: int
    offset_ids: tuple[str, ...]
    options: tuple[Option, ...]


def _truncate(option: Option, take: int) -> Option:
    """Use only the first ``take`` 0.5 slots of a course (lowest seq)."""
    return Option(
        offset_id=option.offset_id,
        cond_seq=option.cond_seq,
        kind=option.kind,
        course_id=option.course_id,
        school_id=option.school_id,
        competency=option.competency,
        half_units=take,
        units=option.units[:take],
    )


def condition_candidates(spec: ConditionSpec,
                         need: int) -> list[Candidate]:
    """Deterministic candidate list for one condition.

    CREDITS candidates combine whole per-course options and truncate the
    combination to *exactly* ``need`` slots.  COURSE candidates substitute a
    whole course and only exist when the course covers the requirement.
    """
    candidates: list[Candidate] = []
    seen_ids: set[tuple[str, ...]] = set()

    for combo in _candidate_subsets(spec.credit_options):
        if not combo or sum(o.half_units for o in combo) < need:
            continue
        remaining, chosen_opts, used = need, [], []
        for opt in combo:  # options are already sorted by fixed offset ID
            take = min(opt.half_units, remaining)
            if take:
                truncated = _truncate(opt, take)
                chosen_opts.append(truncated)
                used.extend(truncated.units)
                remaining -= take
            if remaining == 0:
                break
        ids = tuple(o.offset_id for o in chosen_opts)
        if ids in seen_ids:
            continue
        seen_ids.add(ids)
        candidates.append(Candidate(
            frozenset(used), need, ids, tuple(chosen_opts)))

    for opt in spec.course_options:
        if opt.half_units < need:
            continue
        ids = (opt.offset_id,)
        if ids in seen_ids:
            continue
        seen_ids.add(ids)
        candidates.append(Candidate(
            frozenset(opt.units), opt.half_units, ids, (opt,)))

    # cheaper (fewer consumed slots) first, then lexicographic offset IDs
    candidates.sort(key=lambda c: (c.half_units, c.offset_ids))
    return candidates


def allocate(
    rule_version: int,
    conditions: list[ConditionSpec],
    pinned: Iterable[PinnedOffset],
    total_free_half_units: int,
) -> AllocationPlan:
    pinned_list = list(pinned)
    pinned_units_by_cond: dict[int, int] = {}
    for p in pinned_list:
        pinned_units_by_cond[p.cond_seq] = (
            pinned_units_by_cond.get(p.cond_seq, 0) + p.half_units
        )

    # Effective requirement after pinned contribution; pre-satisfied seqs.
    remaining_req: dict[int, int] = {}
    pre_satisfied: set[int] = set()
    for spec in conditions:
        pinned_hu = pinned_units_by_cond.get(spec.cond_seq, 0)
        if pinned_hu >= spec.required_half_units:
            pre_satisfied.add(spec.cond_seq)
        else:
            remaining_req[spec.cond_seq] = spec.required_half_units - pinned_hu

    ordered = [c for c in conditions if c.cond_seq not in pre_satisfied]
    candidates_by_cond: dict[int, list[Candidate]] = {
        c.cond_seq: condition_candidates(c, remaining_req[c.cond_seq])
        for c in ordered
    }

    def better(candidate: tuple, best: tuple | None) -> bool:
        if best is None:
            return True
        cand_counts, cand_used, cand_ids, _ = candidate
        best_counts, best_used, best_ids, _ = best
        # 1. lexicographic count vector over priority levels
        if cand_counts != best_counts:
            return cand_counts > best_counts
        # 2. maximise remaining quota -> fewer consumed slots
        if len(cand_used) != len(best_used):
            return len(cand_used) < len(best_used)
        # 3. lexicographically smallest fixed offset-ID tuple
        return cand_ids < best_ids

    memo: dict[tuple[int, frozenset[str]], tuple] = {}

    def solve(idx: int, used: frozenset[str]):
        key = (idx, used)
        if key in memo:
            return memo[key]
        if idx == len(ordered):
            result = ((), used, (), ())
            memo[key] = result
            return result

        spec = ordered[idx]
        # Skip branch; every branch is compared under the full ordering.
        best = solve(idx + 1, used)
        for cand in candidates_by_cond[spec.cond_seq]:
            if cand.units & used:
                continue
            suffix = solve(idx + 1, used | cand.units)
            suffix_counts, suffix_used, suffix_ids, suffix_opts = suffix
            counts = ((1,),) + suffix_counts
            cand_tuple = (
                counts,
                suffix_used,
                cand.offset_ids + suffix_ids,
                cand.options + suffix_opts,
            )
            if better(cand_tuple, best):
                best = cand_tuple
        memo[key] = best
        return best

    counts, used_ids, _ids, chosen = solve(0, frozenset())
    chosen = list(chosen)
    satisfied_seqs = set(pre_satisfied)
    gained_by_cond: dict[int, int] = {}
    for o in chosen:
        gained_by_cond[o.cond_seq] = gained_by_cond.get(o.cond_seq, 0) + o.half_units
    for spec in ordered:
        if gained_by_cond.get(spec.cond_seq, 0) >= remaining_req[spec.cond_seq]:
            satisfied_seqs.add(spec.cond_seq)

    # Recomputable gaps, including what *is* still available as evidence.
    gaps: list[dict] = []
    for spec in conditions:
        if spec.cond_seq in satisfied_seqs:
            continue
        available = {}
        for opt in spec.credit_options:
            entry = available.setdefault(
                opt.course_id,
                {
                    "source_course_id": opt.course_id,
                    "source_school_id": opt.school_id,
                    "competency": opt.competency,
                    "free_half_units": 0,
                    "whole_course_proof": False,
                },
            )
            entry["free_half_units"] += opt.half_units
        for opt in spec.course_options:
            available.setdefault(
                opt.course_id,
                {
                    "source_course_id": opt.course_id,
                    "source_school_id": opt.school_id,
                    "competency": opt.competency,
                    "free_half_units": opt.half_units,
                    "whole_course_proof": True,
                },
            )
        gaps.append(
            {
                "cond_seq": spec.cond_seq,
                "cond_id": spec.cond_id,
                "competency": spec.competency,
                "required_half_units": spec.required_half_units,
                "pinned_half_units": pinned_units_by_cond.get(spec.cond_seq, 0),
                "shortfall_half_units": max(
                    0,
                    remaining_req.get(spec.cond_seq, spec.required_half_units)
                    - gained_by_cond.get(spec.cond_seq, 0),
                ),
                "eligible_sources": sorted(available.values(),
                                           key=lambda d: d["source_course_id"]),
                "allowed_schools": sorted(spec.allowed_schools),
            }
        )

    return AllocationPlan(
        rule_version=rule_version,
        conditions=conditions,
        pinned=pinned_list,
        chosen=chosen,
        gaps=gaps,
        remaining_free_half_units=total_free_half_units - len(used_ids),
        total_free_half_units=total_free_half_units,
    )
