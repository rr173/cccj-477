"""End-to-end HTTP smoke test on a live server (fresh temp database)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from credit_exchange.client import KEYS, _request  # noqa: E402
from credit_exchange.security import new_nonce, now_iso, sign  # noqa: E402


def main() -> int:
    tmp = tempfile.mkdtemp()
    dbp = os.path.join(tmp, "credit.db")
    port = 8091
    base = f"http://127.0.0.1:{port}"
    subprocess.run([sys.executable, "-m", "credit_exchange.seed",
                    "--db", dbp, "--reset"], cwd=ROOT, check=True,
                   capture_output=True)
    server = subprocess.Popen(
        [sys.executable, "-m", "credit_exchange.server", "--db", dbp,
         "--port", str(port), "--quiet"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    failures = []
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

        def call(school, path, body=None, co=None, method="POST"):
            return _request(method, path, school, body, base, KEYS, co)

        # 1. unsigned / tampered request is rejected
        req = urllib.request.Request(base + "/precheck",
                                     data=b'{"student_id":"X-2026-001"}',
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            failures.append("unsigned request was accepted")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401, "expected 401, got %s" % exc.code

        # 2. origin submits actual records (creates the origin lock)
        submit = json.load(open(ROOT / "req" / "submit.json", encoding="utf-8"))
        r = call("S-A", "/submit", submit)
        assert r["status"] == "submitted", r

        # 3. rule without the other school's signature is rejected
        rule = json.load(open(ROOT / "req" / "rule_v1.json", encoding="utf-8"))
        r = call("S-B", "/rules", dict(rule))
        assert r["error"] == "missing_signature", r

        # 4. dual-signed rule publication + automatic recheck
        r = call("S-B", "/rules", dict(rule), co="S-A")
        assert r.get("status") == "rule_published" and r.get("rule_version") == 1, r
        assert r["rechecked"] == ["X-2026-001"], r

        # 5. replay: the same signed envelope (nonce) cannot be used twice
        report_path = "/report?student_id=X-2026-001"
        ts, nonce = now_iso(), new_nonce()
        headers = {
            "X-School-Id": "S-A", "X-Timestamp": ts, "X-Nonce": nonce,
            "X-Signature": sign("GET", "/report", "S-A",
                                KEYS["S-A"], ts, nonce, b""),
        }
        first = urllib.request.urlopen(
            urllib.request.Request(base + report_path,
                                   headers=headers, method="GET"), timeout=5)
        assert first.status == 200
        try:
            urllib.request.urlopen(
                urllib.request.Request(base + report_path,
                                       headers=headers, method="GET"),
                timeout=5)
            failures.append("replayed nonce was accepted")
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read())
            assert payload["error"] == "replay", payload

        # 6. precheck shows the COMM gap and 0.5-unit offset detail
        r = call("S-B", "/precheck", {"student_id": "X-2026-001"})
        gap_ids = {g["cond_id"] for g in r["gaps"]}
        assert gap_ids == {"C-COMM"}, r["gaps"]
        for off in r["proposed_offsets"]:
            assert off["half_units"] % 1 == 0 and off["half_units"] > 0
        assert r["remaining_free_half_units"] >= 0

        # 7. receiving school cannot origin-attest; origin cannot receive-lock
        r = call("S-B", "/attest", {"student_id": "X-2026-001",
                                    "kind": "ORIGIN_LOCK"})
        assert r["error"] == "forbidden", r
        r = call("S-A", "/attest", {"student_id": "X-2026-001",
                                    "kind": "RECEIVING_LOCK"})
        assert r["error"] == "forbidden", r

        # 8. correct order: origin lock -> receiving lock; certify blocked
        r = call("S-A", "/attest", {"student_id": "X-2026-001",
                                    "kind": "ORIGIN_LOCK"})
        assert r["status"] == "attested", r
        r = call("S-B", "/attest", {"student_id": "X-2026-001",
                                    "kind": "RECEIVING_LOCK"})
        assert r["status"] == "attested", r
        r = call("S-B", "/certify", {"student_id": "X-2026-001"})
        assert r["error"] == "unmet_conditions", r

        # 9. new mutually signed rule v2 (ETHICS instead of COMM) re-checks
        rule2 = json.load(open(ROOT / "req" / "rule_v2.json", encoding="utf-8"))
        r = call("S-B", "/rules", dict(rule2), co="S-A")
        assert r["rule_version"] == 2, r
        r = _request("GET", "/report?student_id=X-2026-001",
                     "S-B", None, base, KEYS)
        assert r["rule_version"] == 2
        assert {g["cond_id"] for g in r["allocation"]["gaps"]} == {"C-ETHICS"}
        # confirmed offsets survived the rule change where still compliant
        assert any(a["kind"] == "RECEIVING_LOCK" for a in r["attestations"])

        # 10. appeal correcting the failed MATH item; uncertified re-audit
        appeal = json.load(open(ROOT / "req" / "appeal_item.json",
                                encoding="utf-8"))
        r = call("S-A", "/appeal", appeal)
        assert r["status"] == "appeal_recorded", r
        assert r["reallocation"]["rule_version"] == 2

        # 11. close the remaining gap with a late competency proof (v3 rule
        #     asks for an OS-extra competency the new proof satisfies)
        v3 = {
            "rule_version": 3, "direction": "CS",
            "origin_school": "S-A", "receiving_school": "S-B",
            "effective_at": "2026-07-01T00:00:00+00:00",
            "conditions": [
                {"cond_id": "C-PROG", "competency": "PROG",
                 "required_half_units": 6, "allowed_schools": ["S-A"]},
                {"cond_id": "C-ALGO", "competency": "ALGO",
                 "required_half_units": 4, "allowed_schools": ["S-A"]},
                {"cond_id": "C-OS", "competency": "OS",
                 "required_half_units": 4, "allowed_schools": ["S-A"]},
                {"cond_id": "C-MATH", "competency": "MATH",
                 "required_half_units": 2, "allowed_schools": ["S-A"]},
            ],
        }
        r = call("S-B", "/rules", dict(v3), co="S-A")
        assert r["rule_version"] == 3, r
        r = call("S-B", "/precheck", {"student_id": "X-2026-001"})
        assert r["gaps"] == [], r["gaps"]

        # 12. re-lock the new proposals then certify
        r = call("S-B", "/attest", {"student_id": "X-2026-001",
                                    "kind": "RECEIVING_LOCK"})
        assert r.get("status") == "attested", r
        r = call("S-B", "/certify", {"student_id": "X-2026-001"})
        assert r["status"] == "certified", r
        cert_id = r["cert_id"]
        frozen_total = r["frozen_half_units"]
        assert frozen_total > 0

        # 13. after certification, frozen usage cannot be released by appeal
        r = call("S-A", "/appeal", {
            "student_id": "X-2026-001", "kind": "REMOVE_FACT",
            "fact_id": "FACT-A-CS101"})
        assert r["error"] == "frozen_usage", r

        # 14. report retains the certificate and the full audit trail
        r = _request("GET", "/report?student_id=X-2026-001",
                     "S-A", None, base, KEYS)
        assert r["certified"] and r["certificate"]["cert_id"] == cert_id
        assert all(u["status"] in ("FROZEN", "FREE", "INACTIVE")
                   for u in r["quota_units"])
        frozen = [u for u in r["quota_units"] if u["status"] == "FROZEN"]
        assert len(frozen) == frozen_total
        assert len(r["appeals"]) >= 1 and len(r["attestations"]) >= 3

        print("E2E OK:")
        print(json.dumps({
            "cert_id": cert_id,
            "frozen_half_units": frozen_total,
            "appeals": len(r["appeals"]),
            "attestations": len(r["attestations"]),
            "rule_version": r["rule_version"],
        }, indent=2))
    except AssertionError as exc:
        failures.append(str(exc))
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    if failures:
        print("E2E FAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
