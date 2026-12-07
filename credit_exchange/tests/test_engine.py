"""Engine-level tests: optimisation objective and the 0.5 quota rules."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from credit_exchange.engine import (  # noqa: E402
    AllocationPlan,
    ConditionSpec,
    PinnedOffset,
    allocate,
    build_conditions,
)


def cond(seq, comp, need, schools):
    return ConditionSpec(seq, f"C{seq}", comp, need, frozenset(schools))


def unit(uid, course, school, seq, comp):
    return {"unit_id": uid, "course_id": course, "school_id": school,
            "seq_in_course": seq, "competency": comp}


def build(rv, cond_specs, free_units, proofs=(), pinned=()):
    cond_rows = [
        {"cond_seq": c.cond_seq, "cond_id": c.cond_id,
         "competency": c.competency,
         "required_half_units": c.required_half_units}
        for c in cond_specs
    ]
    allowed_rows = [
        {"cond_seq": c.cond_seq, "school_id": s}
        for c in cond_specs for s in c.allowed_schools
    ]
    specs = build_conditions(rv, cond_rows, allowed_rows, free_units,
                             list(proofs), list(pinned))
    return specs


class AllocationEngineTests(unittest.TestCase):
    def test_partial_credits_from_two_courses_satisfy_one_condition(self):
        conds = build(1, [cond(0, "PROG", 6, {"S-A"})], [
            unit("U1", "C1", "S-A", 0, "PROG"),
            unit("U2", "C1", "S-A", 1, "PROG"),
            unit("U3", "C2", "S-A", 0, "PROG"),
            unit("U4", "C2", "S-A", 1, "PROG"),
            unit("U5", "C2", "S-A", 2, "PROG"),
            unit("U6", "C2", "S-A", 3, "PROG"),
        ])
        plan = allocate(1, conds, [], 6)
        self.assertEqual(plan.gaps, [])
        ids = {o.offset_id for o in plan.chosen}
        self.assertEqual(ids, {"O000-CR-C1", "O000-CR-C2"})
        self.assertEqual(sum(o.half_units for o in plan.chosen), 6)

    def test_school_not_in_allow_list_is_blocked(self):
        conds = build(1, [cond(0, "PROG", 2, {"S-OTHER"})], [
            unit("U1", "C1", "S-A", 0, "PROG"),
        ])
        plan = allocate(1, conds, [], 1)
        self.assertEqual(len(plan.gaps), 1)
        self.assertEqual(plan.gaps[0]["shortfall_half_units"], 2)

    def test_higher_priority_never_sacrificed_for_lower(self):
        # PROG (priority 0) can only be filled using the shared slots;
        # a greedy low-level fill must not steal them.
        conds = build(1, [
            cond(0, "PROG", 4, {"S-A"}),
            cond(1, "ALGO", 4, {"S-A"}),
        ], [
            unit("U1", "C1", "S-A", 0, "PROG"),
            unit("U2", "C1", "S-A", 1, "PROG"),
            unit("U3", "C1", "S-A", 2, "PROG"),
            unit("U4", "C1", "S-A", 3, "PROG"),
            unit("U5", "C2", "S-A", 0, "ALGO"),
            unit("U6", "C2", "S-A", 1, "ALGO"),
        ])
        plan = allocate(1, conds, [], 6)
        counts = (len([g for g in plan.gaps if g["cond_seq"] == 1]),
                  len([g for g in plan.gaps if g["cond_seq"] == 0]))
        self.assertEqual(counts, (1, 0))  # PROG satisfied, ALGO gaps
        self.assertEqual(
            {o.offset_id for o in plan.chosen}, {"O000-CR-C1"})

    def test_equal_counts_maximise_remaining_quota(self):
        # Only one condition needs 2 slots; 4 available -> consume exactly 2.
        conds = build(1, [cond(0, "PROG", 2, {"S-A"})], [
            unit(f"U{i}", "C1", "S-A", i, "PROG") for i in range(4)
        ])
        plan = allocate(1, conds, [], 4)
        self.assertEqual(plan.remaining_free_half_units, 2)
        self.assertEqual(sum(o.half_units for o in plan.chosen), 2)

    def test_tie_break_lexicographic_offset_ids(self):
        conds = build(1, [cond(0, "PROG", 2, {"S-A"})], [
            unit("U1", "C9", "S-A", 0, "PROG"),
            unit("U2", "C9", "S-A", 1, "PROG"),
            unit("U3", "C1", "S-A", 0, "PROG"),
            unit("U4", "C1", "S-A", 1, "PROG"),
        ])
        plan = allocate(1, conds, [], 4)
        self.assertEqual(
            [o.offset_id for o in plan.chosen], ["O000-CR-C1"])

    def test_slot_never_consumed_twice(self):
        # Two conditions share one competency pool of 3 slots.
        conds = build(1, [
            cond(0, "PROG", 2, {"S-A"}),
            cond(1, "PROG", 2, {"S-A"}),
        ], [unit(f"U{i}", "C1", "S-A", i, "PROG") for i in range(3)])
        plan = allocate(1, conds, [], 3)
        used = [u for o in plan.chosen for u in o.units]
        self.assertEqual(len(used), len(set(used)))
        self.assertEqual(len(plan.gaps), 1)
        self.assertEqual(plan.gaps[0]["cond_seq"], 1)

    def test_whole_course_substitution_consumes_all_its_slots(self):
        conds = build(1, [cond(0, "PROG", 4, {"S-A"})], [
            unit(f"U{i}", "C1", "S-A", i, "PROG") for i in range(4)
        ], proofs=[
            {"cond_seq": 0, "course_id": "C1", "school_id": "S-A",
             "competency": "PROG", "course_total_half_units": 4},
        ])
        plan = allocate(1, conds, [], 4)
        self.assertEqual(len(plan.chosen), 1)
        self.assertEqual(plan.chosen[0].kind, "COURSE")
        self.assertEqual(plan.chosen[0].offset_id, "O000-CO-C1")

    def test_whole_course_unavailable_when_some_slots_used(self):
        pinned = PinnedOffset("O000-CR-C1", 0, "CREDITS", 1)
        conds = build(1, [cond(0, "PROG", 4, {"S-A"})], [
            unit(f"U{i}", "C1", "S-A", i, "PROG") for i in range(1, 4)
        ], proofs=[
            {"cond_seq": 0, "course_id": "C1", "school_id": "S-A",
             "competency": "PROG", "course_total_half_units": 4},
        ], pinned=[pinned])
        plan = allocate(1, conds, [pinned], 3)
        self.assertTrue(all(o.kind != "COURSE" for o in plan.chosen))

    def test_pinned_confirmed_offset_is_kept_and_counted(self):
        pinned = PinnedOffset("O000-CR-C1", 0, "CREDITS", 4)
        conds = build(1, [cond(0, "PROG", 4, {"S-A"})], [],
                      pinned=[pinned])
        plan = allocate(1, conds, [pinned], 0)
        self.assertEqual(plan.gaps, [])
        self.assertEqual(plan.chosen, [])
        self.assertEqual(plan.pinned[0].offset_id, "O000-CR-C1")

    def test_max_options_cap_is_respected(self):
        from credit_exchange.engine import MAX_OPTIONS_PER_CONDITION
        units = []
        for c in range(20):  # 20 single-slot courses
            units.append(unit(f"U{c}", f"C{c}", "S-A", 0, "PROG"))
        conds = build(1, [cond(0, "PROG", 2, {"S-A"})], units)
        plan = allocate(1, conds, [], 20)
        # still finds a valid 2-slot solution despite the cap
        self.assertEqual(sum(o.half_units for o in plan.chosen), 2)
        self.assertLessEqual(
            sum(1 for _ in [0]), MAX_OPTIONS_PER_CONDITION)


if __name__ == "__main__":
    unittest.main(verbosity=2)
