# 成组调班后端（`class_transfer/`，Python + SQLite，零第三方依赖）

交换生实验课的**成组调班**服务：接收校登记实验课场次与初始名单，把"每个学生
从哪个现有场次换到同一门课的哪个场次"组成一张调班单；单内涉及哪些原校，
就由哪些原校**分别批准**；全部批准后接收校一次确认，名单与课表在一个事务里
一起改动。受理与每次名额/上限变更都保证：在**每张待办单各自生效或不生效的
任意组合**下，场次不超员、学生不撞课——所以两个满员班互换也能直接受理，
不需要先有空位。

与仓库内 `credit_exchange/`、`school_settlement/` 同一套架构约定：
HMAC-SHA256 签名鉴权、SQLite WAL + `BEGIN IMMEDIATE` 串行化写事务、
按学校操作号 `op_id` 幂等（同号原样重送返回原回执，同号改内容或换办理
事项拒绝）、`op_log.seq` 全局办理顺序可跨重启核对。

## 1. 领域规则与实现位置

| 业务要求 | 实现 |
| --- | --- |
| 接收校登记场次：课程编号、开/结时间、人数上限（可为 0） | `POST /sessions` → `services.register_session`；时间带时区且 end>start |
| 场次时间登记后固定，只能修订人数上限 | `POST /session-capacity` → `services.set_capacity`；无改时间接口 |
| 给本校接收的交换生登记初始场次 | `POST /enrollments` → `services.register_enrollment`；沿用 `students.origin_school/receiving_school` 归属 |
| 一人同一门课只上一个场次 | `enrollments` 主键 `(student_id, course_code)`；重复登记 `already_enrolled` |
| 不同课时间不重叠，首尾相接可以 | `schedule.intervals_overlap` 半开区间 `[start,end)`，`end==start` 合法 |
| 调班单逐行列出 学生/原场次/同课目标场次，场次全属提出接收校 | `POST /transfer-orders` → `create_order`，逐行强校验归属、同课、from 即当前名单 |
| 同一学生同一门课同时只能在一张待办单 | 受理时查 `order_lines` JOIN active 单（PENDING/READY），`student_course_pending` |
| 涉及哪些原校就由哪些原校分别批准 | 建单按学生原校去重生成 `order_approvals`；`POST /order-approve` 每校一个任务 |
| 全部批准后接收校确认，名单课表才一起改 | `POST /order-confirm` → 一个事务内逐条条件 UPDATE + 单状态 CONFIRMED |
| 待办期接收校可撤、任一原校可驳，整单失效原排课照常 | `/order-withdraw`（仅接收校）、`/order-reject`（任一有关原校）；终态后所有动作拒绝 |
| 批准只适用于本单列明变更 | 确认时逐行校验当前名单仍等于 `from_session`，并做具体物化硬校验 |
| 一张单兑现不等其他单 | 确认只依赖本单状态；受理闸门已证明任意其他在途组合下安全 |
| 任意待办组合下不超员、不撞课 | `schedule.evaluate`：容量用最坏净增量公式；撞课按学生枚举在途单组合 |
| 不把别的待办单可能腾出的位置当空位 | 容量最坏值 `base + Σ max(0, d_O(q))`，负增量（可能腾出）不抵扣 |
| 满员互换可受理 | 互换单对两场净增减均为 0，基表不超员即过闸门 |
| 接收校查本校场次实际名单 | `GET /session-roster`（只含 `enrollments` 实际名单，另附触及该场的待办变更） |
| 学校查有交换关系学生课表 | `GET /student-schedule`：`origin_school` 或 `receiving_school` 命中才放行 |
| 学校查本校参与的调班单与审批进度 | `GET /orders`、`GET /order`（接收校或审批原校可见） |
| 操作号重送得原回执；改内容/换事项拒绝 | `op_log UNIQUE(school_id, op_id)` + 动作/请求哈希比对；HTTP 层同 nonce 字节重放也回原结果 |
| 并发按完整生效先后成立；重启可续办；失败不留痕 | 所有写事务 `BEGIN IMMEDIATE`；失败 ROLLBACK；状态全在 SQLite，重启后继续 |

### 调班单状态机

```
                 建单受理
  (无) ───────────────────▶ PENDING ──各原校全部 APPROVED──▶ READY
                              │  │                              │
              接收校撤单      │  │  任一原校驳回                │ 接收校确认
                              ▼  ▼                              ▼
                         WITHDRAWN  REJECTED              CONFIRMED（名单已改）
                              └──── 终态，原排课照常 ────┘
```

## 2. 可行性闸门（核心）

`class_transfer/schedule.py` 是无 IO 纯函数，可用随机暴力枚举交叉验证
（`tests/test_services.py::FeasibilityAlgorithmCrossCheck`，500 个随机合法
小世界与全局 `2^n` 枚举结果一致）。

- **容量**：动作 `Move` 把一个学生从 `from` 移到 `to`。对场次 `q`，单 O 的
  净增减 `d_O(q) = #迁入 - #迁出`。任意生效子集下人数为
  `base(q) + Σ d_O(q)`，最坏为 `base(q) + Σ max(0, d_O(q))`。受理新单时把
  新单作为额外一张单计入；修订上限时用 `cap_override` 比对最坏值；登记初始
  场次时把新登记作为所有组合都成立的 +1 基表。
- **撞课**：同一学生在同一门课只有一个场次，且同一 (学生,课程) 至多属于一张
  在途单；但一张单可同时移动同一学生的多门课，故按"单"枚举该生涉及的在途单
  全部子集，逐组合物化半开区间课表并检查相交；找到任一违规组合即拒绝。
- **确认时**再对"本单应用后的具体课表"做一次 `concrete_violations` 硬校验，
  并逐行确认 `from` 仍是当前场次；任一不过整事务回滚。

典型冲突（demo 第 4 节）：`CF-Q` cap=2 现有 X-005、X-006；P1 把 X-005
迁出 Q（可能腾出一位）；P2 想把 X-002 从 `CF-T` 纯迁入 Q。组合
`{P1 不生效, P2 生效}` 下 Q=3 > 2，P2 被拒。而把 P2 改成 X-006↔X-002
的净零互换后即可与 P1 并存，二者随后各自独立批准兑现。

## 3. 可信身份

- 演示学校密钥预置在 `seed.py`（S-A/S-B 与仓库另两个子包一致，另加 S-C、S-D）：

  | 学校 | 角色 | 密钥 |
  | --- | --- | --- |
  | `S-A` 星河理工学院 | 原校 | `origin-secret-a-0123456789abcdef` |
  | `S-B` 海湾大学 | 接收校（场次都在该校） | `receiving-secret-b-fedcba9876543210` |
  | `S-C` 青岚理工学院 | 原校 | `origin-secret-c-2222222222222222` |
  | `S-D` 北港师范学院 | 无在办学生的第三方（鉴权反例） | `origin-secret-d-3333333333333333` |

- 每个请求带 `X-School-Id / X-Timestamp / X-Nonce / X-Signature`，
  签名串与另两个子包相同（HMAC-SHA256，±5 分钟窗口，`nonces` 防重放）。
- 业务幂等键是**按学校**的 `(school_id, op_id)`：不同学校可以复用同一操作号；
  同一学校同号同内容（即使换新 nonce 重发）返回原回执；同号不同内容或打到
  不同动作返回 `409 op_id_reused`。

## 4. HTTP 接口

所有 POST 均需签名且请求体带 `op_id`；GET 同样需要签名（`/health` 公开）。
错误响应为 `{"error": code, "message": ..., "details"?: ...}`。

| 方法 路径 | 调用方 | 请求体/参数要点 |
| --- | --- | --- |
| `GET /health` | 公开 | — |
| `POST /sessions` | 接收校 | `op_id, session_id?, course_code, course_name?, start_at, end_at, capacity(≥0)` |
| `POST /session-capacity` | 场次所属校 | `op_id, session_id, capacity`（过任意组合闸门） |
| `POST /enrollments` | 接收校 | `op_id, student_id, session_id`（初始场次） |
| `POST /transfer-orders` | 接收校 | `op_id, order_id?, note?, lines:[{student_id, from_session_id, to_session_id, course_code?}]` |
| `POST /order-approve` | 有关原校 | `op_id, order_id` |
| `POST /order-reject` | 任一有关原校 | `op_id, order_id, reason?` |
| `POST /order-withdraw` | 提出接收校 | `op_id, order_id, reason?` |
| `POST /order-confirm` | 提出接收校 | `op_id, order_id`（须全部原校 APPROVED） |
| `GET /sessions` | 本校 | 本校场次列表（含 `actual_count` 与 `worst_case_count`） |
| `GET /session-roster?session_id=` | 场次所属接收校 | 实际名单 + 触及该场的待办变更 |
| `GET /student-schedule?student_id=` | 有关系的学校 | 实际课表 + 该生待办移动 |
| `GET /students` | 本校 | 与本校有交换关系的学生 |
| `GET /orders?status=` | 参与校 | 本校作为接收校或审批原校的单子（含进度/事件） |
| `GET /order?order_id=` | 参与校 | 单详情：逐行场次时间、审批任务、op 事件流 |
| `GET /audit?ref_id=` | 本校 | 本校成功办理的 `op_log` 顺序 |

## 5. 本地运行与调用例子

仅需 Python 3.11+ 标准库。在仓库根目录 `credit_exchange/` 下：

```bash
# 1. 初始化示例库（4 所学校、6 名交换生、7 个场次、10 条初始名单）
python3 -m class_transfer.seed --db data/class_transfer.db --reset

# 2. 启动 HTTP 服务（默认 127.0.0.1:8082）
python3 -m class_transfer.server --db data/class_transfer.db --port 8082

# 3. 另开终端，用自动签名客户端走一遍"满员互换 + 双原校批准 + 确认"
python3 -m class_transfer.client --school S-B sessions
python3 -m class_transfer.client --school S-B order-create \
    --file class_transfer/req/order_swap_full.json
python3 -m class_transfer.client --school S-A approve --order TO-SWAP-1 --op op-cli-a
python3 -m class_transfer.client --school S-C approve --order TO-SWAP-1 --op op-cli-c
python3 -m class_transfer.client --school S-B confirm --order TO-SWAP-1 --op op-cli-ok
python3 -m class_transfer.client --school S-B roster --session CS101-A
python3 -m class_transfer.client --school S-A schedule --student X-2026-001
```

`class_transfer/req/order_swap_full.json` 就是"CS101-A（2 人满）↔ CS101-B
（2 人满）"的互换单：林一（S-A）A→B，周三（S-C）B→A。

**一键本地调用例子**（自动起停真实服务、临时库，演示满员换班、待办冲突、
撞课、撤驳、幂等、鉴权与查询，54 项检查）：

```bash
python3 -I class_transfer/tests/demo_http.py
```

**并发与重启**（真实 HTTP 多线程 + 杀进程重启，验证串行生效、幂等持久化、
`op_log` 连续、重启后续办）：

```bash
python3 -I class_transfer/tests/test_concurrency.py
```

**服务层单测**（29 个用例，含 500 组随机世界算法交叉验证）：

```bash
python3 -I -m unittest discover -s class_transfer/tests
```

## 6. 目录结构

```
class_transfer/
  db.py          SQLite schema（schools/students/lab_sessions/enrollments/
                 transfer_orders/order_lines/order_approvals/op_log/nonces）
  security.py    HMAC 签名、规范化 JSON、时间/随机 ID（与另两个子包同约定）
  schedule.py    纯函数：时间区间、容量最坏公式、按单组合撞课枚举、暴力参考实现
  services.py    全部业务规则、事务、幂等、权限、可行性闸门、查询序列化
  httpapp.py     http.server 路由、鉴权、nonce 重放与 op 幂等回放（薄 HTTP 层）
  server.py      服务入口（--host/--port/--db/--quiet）
  client.py      自动签名 CLI 与可复用 _request/KEYS（测试与示例共用）
  seed.py        多原校演示数据（满员互换舞台 + 首尾相接课表）
  req/           可直接提交的请求体示例
  tests/
    test_services.py      服务层/算法单测（unittest）
    demo_http.py          端到端本地调用例子（推荐先看这个）
    test_concurrency.py   并发串行化 + 重启续办脚本
```

## 7. 失败语义与可靠性

- 任何业务校验失败抛 `ServiceError`，HTTP 层回滚整个写事务：调班单、审批
  任务、名单、上限、`op_log` 都不会留下部分结果；失败的操作号不会占用
  幂等记录（换一个新 op 可重试）。
- 成功操作先在同一事务写业务数据与 `op_log`，HTTP 层再 COMMIT；重放只读取
  已提交回执。
- 写事务一律 `BEGIN IMMEDIATE`，配合 WAL 与 `busy_timeout=30s`，并发请求按
  SQLite 保留锁排成一个完整的生效先后；`op_log.seq` 单调连续，重启后可逐笔
  核对并继续办理。
