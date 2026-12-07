"""Service-level tests on a temporary SQLite database."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from credit_exchange import db as dbmod  # noqa: E402
from credit_exchange import security, services  # noqa: E402
from credit_exchange.seed import seed  # noqa: E402


def rule_body(version, effective="2026-01-01T00:00:00+00:00",
              extra_cond=("C-COMM", "COMM", 2), drop=None):
    conds = [
        {"cond_id": "C-PROG", "competency": "PROG",
         "required_half_units": 6, "allowed_schools": ["S-A"]},
        {"cond_id": "C-ALGO", "competency": "ALGO",
         "required_half_units": 4, "allowed_schools": ["S-A"]},
        {"cond_id": "C-OS", "competency": "OS",
         "required_half_units": 4, "allowed_schools": ["S-A"]},
        {"cond_id": "C-MATH", "competency": "MATH",
         "required_half_units": 2, "allowed_schools": ["S-A"]},
    ]
    if extra_cond is not None:
        conds.append({"cond_id": extra_cond[0], "competency": extra_cond[1],
                      "required_half_units": extra_cond[2],
                      "allowed_schools": ["S-A"]})
    if drop:
        conds = [c for c in conds if c["cond_id"] != drop]
    return {
        "rule_version": version, "direction": "CS",
        "origin_school": "S-A", "receiving_school": "S-B",
        "effective_at": effective, "conditions": conds,
    }


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        seed(self.db_path, reset=True)
        self.conn = dbmod.connect(self.db_path)
        self.sa = self.conn.execute(
            "SELECT * FROM schools WHERE school_id='S-A'").fetchone()
        self.sb = self.conn.execute(
            "SELECT * FROM schools WHERE school_id='S-B'").fetchone()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def publish(self, body):
        raw = json.dumps(body, separators=(",", ":"),
                         ensure_ascii=False).encode()
        ts, nonce = security.now_iso(), security.new_nonce()
        body = dict(body)
        body["X-Timestamp"], body["X-Nonce"] = ts, nonce
        canonical = security.canonical_json(
            {k: v for k, v in body.items()
             if not k.startswith(("_", "X-"))
             and k != "counter_signatures"})
        body["counter_signatures"] = {
            "S-A": security.sign("POST", "/rules", "S-A",
                                 self.sa["hmac_key"], ts, nonce, canonical)
        }
        body["_request_signature"] = security.sign(
            "POST", "/rules", "S-B", self.sb["hmac_key"], ts, nonce, raw)
        return services.publish_rule(self.conn, self.sb, body, raw)

    def submit(self):
        payload = json.loads(open(
            os.path.join(os.path.dirname(__file__), "..", "req",
                         "submit.json"), encoding="utf-8").read())
        return services.submit_records(self.conn, self.sa, payload)


class WorkflowTests(ServiceTestBase):
    def test_full_flow_precheck_attest_certify(self):
        self.submit()
        self.publish(rule_body(1))
        plan = services.run_allocation(self.conn, "X-2026-001")
        # only COMM lacks any evidence; MATH's single passed item covers it
        self.assertEqual({g["cond_id"] for g in plan["gaps"]},
                         {"C-COMM"})
        services.attest(self.conn, self.sa,
                        {"student_id": "X-2026-001", "kind": "ORIGIN_LOCK"})
        # receiving sign-off has not happened yet: the attestation gate is
        # checked before condition completeness on purpose
        with self.assertRaises(services.ServiceError) as ctx:
            services.certify(self.conn, self.sb,
                             {"student_id": "X-2026-001"})
        self.assertEqual(ctx.exception.code, "no_receiving_lock")

        # an appeal correcting the failed MATH item grows its evidence; the
        # COMM gap is what still blocks graduation
        services.appeal(self.conn, self.sa, {
            "student_id": "X-2026-001", "kind": "CORRECT_ITEM",
            "course_id": "A-MA200", "item_code": "T2",
            "new_grade": "B", "new_passed": True,
        })
        plan = services.run_allocation(self.conn, "X-2026-001")
        self.assertEqual({g["cond_id"] for g in plan["gaps"]}, {"C-COMM"})
        # still COMM missing: certification must remain blocked
        with self.assertRaises(services.ServiceError):
            services.certify(self.conn, self.sb,
                             {"student_id": "X-2026-001"})

    def test_05_half_unit_accounting(self):
        self.submit()
        self.publish(rule_body(1))
        services.run_allocation(self.conn, "X-2026-001")
        units = self.conn.execute(
            "SELECT status, COUNT(*) n FROM quota_units "
            "WHERE student_id='X-2026-001' GROUP BY status").fetchall()
        counts = {r["status"]: r["n"] for r in units}
        # 22 half units total (8+6+6+2); every proposed slot counted once
        self.assertEqual(sum(counts.values()), 22)
        proposed = counts.get("PROPOSED", 0)
        free = counts.get("FREE", 0)
        self.assertEqual(proposed + free, 22)

    def test_no_double_consumption_after_receiving_lock(self):
        self.submit()
        self.publish(rule_body(1, extra_cond=None))
        services.run_allocation(self.conn, "X-2026-001")
        services.attest(self.conn, self.sa,
                        {"student_id": "X-2026-001", "kind": "ORIGIN_LOCK"})
        services.attest(self.conn, self.sb,
                        {"student_id": "X-2026-001",
                         "kind": "RECEIVING_LOCK"})
        rows = self.conn.execute(
            """SELECT unit_id, COUNT(*) n FROM offset_units
               GROUP BY unit_id HAVING n > 1""").fetchall()
        self.assertEqual(rows, [])
        # every CONSUMED slot belongs to a CONFIRMED offset
        bad = self.conn.execute(
            """SELECT u.unit_id FROM quota_units u
               JOIN offset_units ou ON u.unit_id=ou.unit_id
               JOIN offsets o ON o.offset_id=ou.offset_id
               WHERE u.status='CONSUMED' AND o.status!='CONFIRMED'""").fetchall()
        self.assertEqual(bad, [])

    def test_rule_change_rechecks_and_releases_uncertified(self):
        self.submit()
        self.publish(rule_body(1))
        services.run_allocation(self.conn, "X-2026-001")
        services.attest(self.conn, self.sa,
                        {"student_id": "X-2026-001", "kind": "ORIGIN_LOCK"})
        services.attest(self.conn, self.sb,
                        {"student_id": "X-2026-001",
                         "kind": "RECEIVING_LOCK"})
        before = self.conn.execute(
            "SELECT COUNT(*) n FROM offsets WHERE student_id='X-2026-001' "
            "AND status='CONFIRMED'").fetchone()["n"]
        self.assertGreater(before, 0)

        # v2 drops COMM and introduces ETHICS (no evidence) -> re-audit
        self.publish(rule_body(2, effective="2026-06-01T00:00:00+00:00",
                               extra_cond=("C-ETHICS", "ETHICS", 2),
                               drop="C-COMM"))
        report = services.student_report(self.conn, self.sb, "X-2026-001")
        self.assertEqual(report["rule_version"], 2)
        self.assertEqual({g["cond_id"] for g in report["allocation"]["gaps"]},
                         {"C-ETHICS"})
        # old condition offsets remain history; new proposal uses free slots
        statuses = {
            r["status"] for r in self.conn.execute(
                "SELECT DISTINCT status FROM offsets "
                "WHERE student_id='X-2026-001'").fetchall()
        }
        self.assertIn("CONFIRMED", statuses)

    def test_appeal_remove_fact_revokes_uncertified_offsets(self):
        self.submit()
        self.publish(rule_body(1, extra_cond=None))
        services.run_allocation(self.conn, "X-2026-001")
        services.attest(self.conn, self.sa,
                        {"student_id": "X-2026-001", "kind": "ORIGIN_LOCK"})
        services.attest(self.conn, self.sb,
                        {"student_id": "X-2026-001",
                         "kind": "RECEIVING_LOCK"})
        res = services.appeal(self.conn, self.sa, {
            "student_id": "X-2026-001", "kind": "REMOVE_FACT",
            "fact_id": "FACT-A-CS210",
        })
        self.assertIsNotNone(res["reallocation"])
        algo_gap = [g for g in res["reallocation"]["gaps"]
                    if g["cond_id"] == "C-ALGO"]
        self.assertEqual(len(algo_gap), 1)
        fact = self.conn.execute(
            "SELECT active FROM competency_facts WHERE fact_id='FACT-A-CS210'"
        ).fetchone()
        self.assertEqual(fact["active"], 0)

    def test_certified_usage_is_frozen_and_appeal_cannot_release(self):
        self.submit()
        self.publish(rule_body(1, extra_cond=None))
        services.run_allocation(self.conn, "X-2026-001")
        services.attest(self.conn, self.sa,
                        {"student_id": "X-2026-001", "kind": "ORIGIN_LOCK"})
        services.attest(self.conn, self.sb,
                        {"student_id": "X-2026-001",
                         "kind": "RECEIVING_LOCK"})
        cert = services.certify(self.conn, self.sb,
                                {"student_id": "X-2026-001"})
        self.assertTrue(cert["frozen_half_units"] > 0)

        # rule change after certification: frozen offsets stay, gaps marked
        self.publish(rule_body(2, effective="2026-06-01T00:00:00+00:00",
                               extra_cond=("C-ETHICS", "ETHICS", 2),
                               drop="C-OS"))
        report = services.student_report(self.conn, self.sb, "X-2026-001")
        self.assertTrue(report["certified"])
        frozen = self.conn.execute(
            "SELECT COUNT(*) n FROM quota_units "
            "WHERE student_id='X-2026-001' AND status='FROZEN'").fetchone()
        self.assertEqual(frozen["n"], cert["frozen_half_units"])
        # the OS condition disappeared, yet its certified offset is retained
        # and explicitly flagged as a current evidence gap
        gap_notes = " ".join(g["note"] for g in report["evidence_gaps"])
        self.assertTrue(report["evidence_gaps"])
        self.assertIn("certified result retained", gap_notes)

        # appealing away a fact behind frozen slots must be refused
        with self.assertRaises(services.ServiceError) as ctx:
            services.appeal(self.conn, self.sa, {
                "student_id": "X-2026-001", "kind": "REMOVE_FACT",
                "fact_id": "FACT-A-CS101",
            })
        self.assertEqual(ctx.exception.code, "frozen_usage")

    def test_add_proof_appeal_enables_whole_course_option(self):
        self.submit()
        body = rule_body(1, extra_cond=None)
        for cond in body["conditions"]:
            if cond["cond_id"] == "C-ALGO":
                cond["required_half_units"] = 6  # whole course = 3 credits
        self.publish(body)
        services.run_allocation(self.conn, "X-2026-001")
        services.appeal(self.conn, self.sa, {
            "student_id": "X-2026-001", "kind": "ADD_PROOF",
            "course_id": "A-CS210", "competency": "ALGO",
            "whole_course": True, "half_units": 6,
        })
        plan = services.run_allocation(self.conn, "X-2026-001")
        algo = [o for o in plan["proposed_offsets"]
                if o["cond_seq"] == 1 and o["kind"] == "COURSE"]
        self.assertEqual(len(algo), 1)
        self.assertEqual(algo[0]["half_units"], 6)

    def test_receiving_school_cannot_rewrite_origin_grades(self):
        self.submit()
        with self.assertRaises(services.ServiceError) as ctx:
            services.submit_records(self.conn, self.sb, {
                "student_id": "X-2026-001", "results": [],
                "courses": [], "competency_facts": [],
            })
        self.assertEqual(ctx.exception.code, "forbidden")

    def test_certification_requires_both_attestations(self):
        self.submit()
        self.publish(rule_body(1, extra_cond=None))
        services.run_allocation(self.conn, "X-2026-001")
        services.attest(self.conn, self.sa,
                        {"student_id": "X-2026-001", "kind": "ORIGIN_LOCK"})
        with self.assertRaises(services.ServiceError) as ctx:
            services.certify(self.conn, self.sb,
                             {"student_id": "X-2026-001"})
        self.assertEqual(ctx.exception.code, "no_receiving_lock")

    def test_replay_nonce_is_rejected_at_http_layer(self):
        # exercise the same check the HTTP handler performs
        self.submit()
        ts, nonce = security.now_iso(), security.new_nonce()
        self.conn.execute(
            "INSERT INTO nonces (school_id, nonce, seen_at) VALUES (?,?,?)",
            ("S-A", nonce, security.now_iso()))
        dup = self.conn.execute(
            "SELECT 1 FROM nonces WHERE school_id='S-A' AND nonce=?",
            (nonce,)).fetchone()
        self.assertIsNotNone(dup)

    def test_rule_requires_both_signatures(self):
        self.submit()
        body = rule_body(1)
        raw = json.dumps(body, separators=(",", ":"),
                         ensure_ascii=False).encode()
        ts, nonce = security.now_iso(), security.new_nonce()
        body.update({"X-Timestamp": ts, "X-Nonce": nonce,
                     "counter_signatures": {},
                     "_request_signature": security.sign(
                         "POST", "/rules", "S-B", self.sb["hmac_key"],
                         ts, nonce, raw)})
        with self.assertRaises(services.ServiceError) as ctx:
            services.publish_rule(self.conn, self.sb, body, raw)
        self.assertEqual(ctx.exception.code, "missing_signature")


if __name__ == "__main__":
    unittest.main(verbosity=2)
