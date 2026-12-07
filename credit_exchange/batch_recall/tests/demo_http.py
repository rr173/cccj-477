"""本地 HTTP 端到端例子：盘点让另一包放行，原盘点撤销后在新持有校重新停发。

直接运行（stdlib，自动起停真实 HTTP 服务，使用临时数据库）::

    python3 -I batch_recall/tests/demo_http.py

演示主线
--------
型号 ADP-9 由 S-A 负责，原批次 B-26-1（召回，10 件，包 P-RECALLED）与
B-26-2（10 件，包 P-CLEAN）在召回前被拆开重装成 Q-ALPHA(8) 与 Q-BETA(12)，
进出各 20 件。随后 S-A 发布对 B-26-1 的召回：

* 无盘点时 Q-ALPHA 召回范围 [0,8]、Q-BETA [2,10]，两者最大都 >0，立即停发，
  转交/重装都被拒。
* S-A 盘点 Q-ALPHA 实际召回件为 0：Q-ALPHA 最大降到 0 而**放行**，守恒把 10
  件召回量全部钉到 Q-BETA（[10,10]）。Q-ALPHA 随即成功转交给 S-B。
* S-A 撤销自己当年的盘点（包已在 S-B 手里）：证据消失，Q-ALPHA 在**新持有校
  S-B 手里**重新停发 [0,8]，S-B 想再转交 S-C 被拒。
* S-B 作为当前持有校重新盘点 Q-ALPHA=0，再次放行后转交成功。
另覆盖：不可行盘点拒绝、越权、操作号幂等、负责校/持有校可见性与办理顺序。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from batch_recall.client import KEYS, _request  # noqa: E402
from batch_recall.security import new_nonce, now_iso, sign  # noqa: E402

PORT = 8099
BASE = f"http://127.0.0.1:{PORT}"
MODEL = "ADP-9"


def call(school, path, body=None, method="POST"):
    return _request(method, path, school, body, BASE, KEYS)


def wait_health():
    for _ in range(60):
        try:
            urllib.request.urlopen(BASE + "/health", timeout=1)
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("server did not become healthy")


def check(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"FAILED: {name} {detail}")
    print(f"  ✓ {name}", flush=True)


def recall_of(resp, package_id):
    pkg = next(p for p in resp["packages"] if p["package_id"] == package_id)
    return pkg["recall"], pkg["current_holder_school"]


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="br-demo-")
    dbp = os.path.join(tmp, "batch_recall.db")
    proc = subprocess.run(
        [sys.executable, "-m", "batch_recall.seed", "--db", dbp, "--reset"],
        cwd=ROOT, capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stdout, proc.stderr)
        return 2
    server = subprocess.Popen(
        [sys.executable, "-m", "batch_recall.server", "--db", dbp,
         "--port", str(PORT), "--quiet"], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    failures = 0
    try:
        wait_health()

        print("== 0. 鉴权：无签名请求 401 ==")
        req = urllib.request.Request(
            BASE + "/models", data=b'{"op_id":"x"}',
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("unsigned request was accepted")
        except urllib.error.HTTPError as exc:
            check("无签名请求被拒 401", exc.code == 401)

        print("== 1. 负责校 S-A 登记型号与两个原批次（各为一包）==")
        check("登记型号",
              call("S-A", "/models", {"op_id": "op-model",
                   "model_id": MODEL, "name": "备用转接头"})["status"]
              == "model_registered")
        check("非负责校 S-B 不能登记同型号批次",
              call("S-B", "/batches", {"op_id": "op-bad-batch",
                   "model_id": MODEL, "batch_id": "BX", "quantity": 1,
                   "package_id": "PX"}).get("error") == "forbidden")
        for op, batch, qty, pkg in [
            ("op-batch-1", "B-26-1", 10, "P-RECALLED"),
            ("op-batch-2", "B-26-2", 10, "P-CLEAN")]:
            r = call("S-A", "/batches", {"op_id": op, "model_id": MODEL,
                     "batch_id": batch, "quantity": qty, "package_id": pkg})
            check(f"登记原批次 {batch} -> 包 {pkg}（{qty} 件）",
                  r["status"] == "batch_registered", r)

        print("== 2. 召回前拆开重装：两包(20) -> Q-ALPHA(8)+Q-BETA(12) ==")
        rep = call("S-A", "/repack", {
            "op_id": "op-repack-1", "model_id": MODEL, "event_id": "RP-1",
            "input_package_ids": ["P-RECALLED", "P-CLEAN"],
            "outputs": [{"package_id": "Q-ALPHA", "quantity": 8},
                        {"package_id": "Q-BETA", "quantity": 12}]})
        check("进出总数相等的重装受理，旧包退出库存",
              rep["status"] == "repacked" and rep["input_total"] == 20
              and rep["output_total"] == 20, rep)
        check("件数不等的重装拒绝 quantity_mismatch",
              call("S-A", "/repack", {
                  "op_id": "op-repack-bad", "model_id": MODEL,
                  "event_id": "RP-BAD", "input_package_ids": ["Q-ALPHA"],
                  "outputs": [{"package_id": "Z", "quantity": 7}]}
              ).get("error") == "quantity_mismatch")

        print("== 3. S-A 发布召回批次 B-26-1，两包立即停发 ==")
        rc = call("S-A", "/recalls", {"op_id": "op-recall",
                  "model_id": MODEL, "batch_id": "B-26-1"})
        check("召回发布，返回停发包清单",
              rc["status"] == "recall_published"
              and set(rc["held_package_ids"]) == {"Q-ALPHA", "Q-BETA"}, rc)
        listing = call("S-A", f"/packages?model_id={MODEL}", method="GET")
        ra, _ = recall_of(listing, "Q-ALPHA")
        rb, _ = recall_of(listing, "Q-BETA")
        check("Q-ALPHA 召回范围 [0,8] 停发",
              ra["min_recalled"] == 0 and ra["max_recalled"] == 8
              and ra["stopped"] is True, ra)
        check("Q-BETA 召回范围 [2,10] 停发",
              rb["min_recalled"] == 2 and rb["max_recalled"] == 10
              and rb["stopped"] is True, rb)
        check("停发包禁止转交 package_held",
              call("S-A", "/transfers", {"op_id": "op-tx-blocked",
                   "package_id": "Q-ALPHA", "to_school": "S-B"}
                   ).get("error") == "package_held")
        check("停发包禁止作为重装输入 package_held",
              call("S-A", "/repack", {
                  "op_id": "op-rp-blocked", "model_id": MODEL,
                  "event_id": "RP-2", "input_package_ids": ["Q-ALPHA"],
                  "outputs": [{"package_id": "R1", "quantity": 8}]}
              ).get("error") == "package_held")
        check("每型号只处理一个召回批次 recall_exists",
              call("S-A", "/recalls", {"op_id": "op-recall-2",
                   "model_id": MODEL, "batch_id": "B-26-2"}
                   ).get("error") == "recall_exists")

        print("== 4. 盘点 Q-ALPHA=0：本包放行，并把另一包 Q-BETA 钉死 ==")
        inv = call("S-A", "/inventories", {"op_id": "op-count-alpha-0",
                   "package_id": "Q-ALPHA", "recalled_qty": 0})
        check("盘点受理，Q-ALPHA 最大降到 0 而放行",
              inv["status"] == "inventory_recorded" and inv["stopped"] is False
              and inv["package_range"] == [0, 0], inv)
        listing = call("S-A", f"/packages?model_id={MODEL}", method="GET")
        ra, _ = recall_of(listing, "Q-ALPHA")
        rb, _ = recall_of(listing, "Q-BETA")
        check("Q-ALPHA 放行（max=0）", ra["max_recalled"] == 0
              and ra["stopped"] is False, ra)
        check("守恒把 10 件召回量钉到 Q-BETA [10,10]，仍停发",
              rb["min_recalled"] == 10 and rb["max_recalled"] == 10
              and rb["stopped"] is True, rb)
        check("盘点不改变包内容与件数",
              next(p for p in listing["packages"]
                   if p["package_id"] == "Q-ALPHA")["quantity"] == 8)
        check("不可行盘点拒绝（Q-BETA 再盘 3 会使总量 3≠10）",
              call("S-A", "/inventories", {"op_id": "op-count-bad",
                   "package_id": "Q-BETA", "recalled_qty": 3}
                   ).get("error") == "inventory_infeasible")
        check("盘点值超过包件数拒绝",
              call("S-A", "/inventories", {"op_id": "op-count-over",
                   "package_id": "Q-ALPHA", "recalled_qty": 99}
                   ).get("error") == "inventory_exceeds_quantity")

        print("== 5. 放行的 Q-ALPHA 成功转交给 S-B ==")
        tx = call("S-A", "/transfers", {"op_id": "op-tx-alpha",
                  "package_id": "Q-ALPHA", "to_school": "S-B"})
        check("转交只改保管学校，包号/内容不变",
              tx["status"] == "package_transferred"
              and tx["to_school"] == "S-B"
              and tx["package"]["quantity"] == 8, tx)
        check("S-B 现在只看得到自己持有的 Q-ALPHA",
              [p["package_id"] for p in call(
                  "S-B", f"/packages?model_id={MODEL}", method="GET"
              )["packages"]] == ["Q-ALPHA"])
        check("S-B 看不到 S-A 手里的 Q-BETA（越权 403）",
              call("S-B", "/package?package_id=Q-BETA",
                   method="GET").get("error") == "forbidden")
        check("负责校 S-A 总览能看到各校持有与停发状态",
              {p["package_id"]: p["current_holder_school"]
               for p in call("S-A", f"/recall-overview?model_id={MODEL}",
                             method="GET")["packages"]}
              == {"Q-ALPHA": "S-B", "Q-BETA": "S-A"})

        print("== 6. S-A 撤销原盘点：Q-ALPHA 在新持有校 S-B 手里重新停发 ==")
        check("新持有校 S-B 不能撤销 S-A 的盘点",
              call("S-B", "/inventory-revoke", {"op_id": "op-revoke-denied",
                   "package_id": "Q-ALPHA"}).get("error") == "forbidden")
        rev = call("S-A", "/inventory-revoke", {"op_id": "op-revoke-alpha",
                   "package_id": "Q-ALPHA"})
        check("原盘点校 S-A 撤销成功（包已不在手也允许）",
              rev["status"] == "inventory_revoked", rev)
        detail = call("S-B", "/package?package_id=Q-ALPHA", method="GET")
        check("证据消失后 Q-ALPHA 重新停发 [0,8]，持有校仍是 S-B",
              detail["recall"]["min_recalled"] == 0
              and detail["recall"]["max_recalled"] == 8
              and detail["recall"]["stopped"] is True
              and detail["current_holder_school"] == "S-B", detail["recall"])
        check("盘点历史保留 REVOKED 留痕",
              [h["status"] for h in detail["inventory_history"]] == ["REVOKED"])
        check("重新停发后 S-B 转交 S-C 被拒 package_held",
              call("S-B", "/transfers", {"op_id": "op-tx-reblock",
                   "package_id": "Q-ALPHA", "to_school": "S-C"}
                   ).get("error") == "package_held")

        print("== 7. S-B 作为当前持有校重新盘点，再次放行后转交成功 ==")
        rec = call("S-B", "/inventories", {"op_id": "op-recount-alpha",
                   "package_id": "Q-ALPHA", "recalled_qty": 0})
        check("当前持有校重新盘点受理并放行",
              rec["status"] == "inventory_recorded" and rec["stopped"] is False,
              rec)
        tx2 = call("S-B", "/transfers", {"op_id": "op-tx-alpha-2",
                   "package_id": "Q-ALPHA", "to_school": "S-C"})
        check("再次放行后转交 S-C 成功",
              tx2["status"] == "package_transferred"
              and tx2["to_school"] == "S-C", tx2)
        # S-B 更正自己的盘点须仍由 S-B 办理（演示更正链路 + 原盘点校权限）
        correction = call("S-B", "/inventories", {"op_id": "op-correct-alpha",
                           "package_id": "Q-ALPHA", "recalled_qty": 0})
        check("原盘点校 S-B 可更正（旧记录 SUPERSEDED）",
              correction["status"] == "inventory_corrected", correction)
        check("S-A 不能更正 S-B 的盘点",
              call("S-A", "/inventories", {"op_id": "op-correct-denied",
                   "package_id": "Q-ALPHA", "recalled_qty": 1}
                   ).get("error") == "forbidden")

        print("== 8. 操作号幂等与办理顺序 ==")
        replay = call("S-A", "/inventory-revoke",
                      {"op_id": "op-revoke-alpha", "package_id": "Q-ALPHA"})
        # 该撤销已生效且无 ACTIVE 记录：原样重放返回的是历史回执快照
        check("同 op_id 原样重放返回原回执（idempotent_replay）",
              replay.get("idempotent_replay") is True
              and replay["status"] == "inventory_revoked", replay)
        tampered = call("S-A", "/inventories", {"op_id": "op-count-alpha-0",
                        "package_id": "Q-ALPHA", "recalled_qty": 1})
        check("同号改内容拒绝 op_id_reused",
              tampered.get("error") == "op_id_reused", tampered)
        audit = call("S-A", "/audit", method="GET")["ops"]
        actions = [o["action"] for o in audit]
        check("S-A 办理留痕含全部写动作且 seq 连续",
              {"REGISTER_MODEL", "REGISTER_BATCH", "REPACK", "PUBLISH_RECALL",
               "RECORD_INVENTORY", "TRANSFER_PACKAGE",
               "REVOKE_INVENTORY"} <= set(actions)
              and [o["seq"] for o in audit] == list(range(1, len(audit) + 1)),
              actions)
        lineage = call("S-A", "/package?package_id=Q-ALPHA", method="GET")
        check("谱系可追溯到出生重装与两次转交",
              lineage["birth_event"]["event_id"] == "RP-1"
              and [t["to_school"] for t in lineage["transfers"]]
              == ["S-B", "S-C"], lineage)

        print("\n全部本地调用示例检查通过 ✅")
    except AssertionError as exc:
        failures += 1
        print("\n" + str(exc))
        if server.stdout:
            print("--- server log tail ---")
            print("\n".join(server.stdout.read().splitlines()[-20:]))
    finally:
        server.terminate()
        server.wait(timeout=10)
    return failures


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
