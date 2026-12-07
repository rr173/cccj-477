# 双校校际实验材料费结算（Python + SQLite，零第三方依赖）

交换学期里两校互相代对方收取学生的实验材料费。本服务在与 `credit_exchange`
相同的分层与 HMAC 鉴权约定下，处理**代收 → 月结 → 汇款/到账 → 核销 → 退汇倒扣**
的完整校际结算闭环。金额一律为正整数「分」。

## 1. 领域规则与实现位置

| 业务要求 | 实现 |
| --- | --- |
| 学校以交换学生编号登记代对方收取的费用，金额正整数分 | `services.register_fee` → 表 `fees`，`_amount` 强制正整数 |
| 原收款校按原费用编号分次退款，累计不超过原收金额 | `services.register_refund`，校验 `refunded_cents + 额 <= amount_cents` |
| 费用/退款登记到当前开放月 | 登记时取 `partnerships.open_month`，请求不能指定月份 |
| 双方都可指定年月结账，仅当前开放月可结 | `services.close_month` 校验 `month == open_month`，结后 `next_month` |
| 当月实收减实退=该校代收净额，净额高的一方付差额 | `settle.school_net` / `settle.settle`（纯函数） |
| 结账保留当月收退明细、两边净额、零差额结果 | 表 `monthly_statements` + 不可变快照 `statement_entries` |
| 结账后开放下一个月 | `settle.next_month` 推进 `open_month` |
| 已结账费用后来退款计入新月份，可使下一单方向相反，原单金额与明细仍可查 | 退款写当前开放月；月结单为只增快照，`/statements` 永久可查 |
| 付款校用唯一汇款编号登记汇出额 | `services.send_remittance`，状态 `IN_TRANSIT`，编号唯一 |
| 收款校核对银行记录、确认**全额**到账后才能核销 | `services.confirm_arrival`（仅收款校），到账置 `ARRIVED` |
| 核销由收款校指定汇款与金额，按最早欠款月依次抵扣，可跨月分次 | `settle.allocate_fifo` + 表 `writeoff_applications`（`application_id` 即抵扣次序） |
| 核销额不超过汇款可用额或同方向总欠款，未用金额留在原汇款 | 双重上限校验；`settle.remittance_available` 计算余额 |
| 退汇用独立流水号引用已到账原汇款，累计不超过原到账额 | `services.bank_return`，校验 `returned_cents <= amount_cents` |
| 先扣汇款未核销的钱，再按抵扣先后**逆序**倒扣仍有效明细，恢复对应月份欠款 | `settle.plan_return`（LIFO）+ 表 `return_reversals`，欠款重新 `OPEN` |
| 这些月份收到的其他汇款仍照原记录生效 | 倒扣只动本汇款的抵扣与对应欠款，不触碰其他汇款 |
| 后来到账的钱只在办理核销时抵扣 | 在途汇款不参与核销（`not_arrived`），到账后须显式 `/write-offs` |
| 双方可查月结单、按月欠款、在途汇款、已到账汇款可用余额、抵扣与退回来源 | `/statements` `/debts` `/in-transit` `/remittance-balances` `/remittance` `/debt` |
| 只允许相应学校办理各环节 | 收款/付款/原收款校角色校验，越权返回 `forbidden` |
| 写请求带业务操作号，原样重送返回原结果，同号改内容拒绝 | 表 `op_log`：`request_hash` 去重；HTTP 同 nonce 重放命中同 op 也返回原结果 |
| 并发或重启后已办结果可按一个完整办理顺序核对，失败不留部分账目 | 每写事务 `BEGIN IMMEDIATE` 串行化；`op_log.seq` 单调；失败整体 `ROLLBACK` |

### 资金台账状态机

```
费用 FEE ──分次退款 REFUND（累计 ≤ 原额，可跨月）
月份 OPEN ──结账──▶ 月结单（只增快照）+ 欠款 OPEN ──开放下一月
汇款 IN_TRANSIT ──收款校确认全额──▶ ARRIVED（产生可用余额）
ARRIVED 可用余额 ──核销 FIFO──▶ 抵扣各月欠款（欠款 OPEN→CLEARED）
银行退汇 ──先吃可用余额，再 LIFO 倒扣抵扣──▶ 对应月份欠款重新 OPEN
```

汇款可用余额恒等式（见 `remittances` 的 CHECK 约束）：

```
available = amount - applied + reversed - returned
```

## 2. 可信身份与幂等

- 两校密钥预置在 `schools.hmac_key`，每个请求带
  `X-School-Id / X-Timestamp / X-Nonce / X-Signature`，HMAC-SHA256，
  时间戳 ±5 分钟，`nonces` 表防重放。
- 建立合作关系需**双签**：请求方签名覆盖最终信封，对方反签覆盖规范化
  合作文档（剔除传输字段与 `counter_signatures` 后的确定性 JSON）。
- **两层幂等**：
  1. nonce 防重放——同 nonce 重发时，若签名合法且命中同一 `op_id` 同内容，
     返回原办理结果（`idempotent_replay: true`），否则按重放攻击拒绝；
  2. 业务操作号 `op_id`——同号改内容（请求体哈希变化）返回 `op_id_reused`。
- 只有成功提交的操作写 `op_log`，其自增 `seq` 即全局办理顺序；失败请求随
  事务回滚，不留部分账目。

## 3. 目录结构

```
school_settlement/
  db.py        SQLite schema 与连接（外键、WAL、金额 CHECK 约束）
  security.py  HMAC 签名、规范化 JSON、时间/随机 ID
  settle.py    纯函数：月份、净额、月结、FIFO 核销、LIFO 退汇倒扣（无 IO）
  services.py  全部业务规则、事务、幂等、权限
  httpapp.py   http.server 路由、鉴权、重放/幂等（薄 HTTP 层）
  server.py    服务启动入口
  client.py    自动签名的命令行客户端
  seed.py      两校身份本地例子（合作关系走会签接口建立）
  req/         可直接发送的示例请求体
  tests/       纯函数单测、服务单测、HTTP 端到端、并发与重启测试
```

## 4. 本地运行

仅需 Python 3.11+ 标准库（在仓库根目录 `credit_exchange/` 下执行）：

```bash
# 1. 初始化两校身份
python3 -m school_settlement.seed --db data/settlement.db --reset

# 2. 启动 HTTP 服务（默认端口 8081）
python3 -m school_settlement.server --db data/settlement.db --port 8081

# 另开终端
python3 -m school_settlement.client --school S-B partnerships \
    --partnership P-1 --other S-A --start-month 2026-09 --op op-p-1
python3 -m school_settlement.client --school S-A fee \
    --partnership P-1 --op op-f-1 --student X-2026-001 --amount 1000 --fee-id F-A1
python3 -m school_settlement.client --school S-B fee \
    --partnership P-1 --op op-f-2 --student X-2026-002 --amount 600 --fee-id F-B1
python3 -m school_settlement.client --school S-A close \
    --partnership P-1 --op op-c-1 --month 2026-09
python3 -m school_settlement.client --school S-A remit \
    --partnership P-1 --op op-r-1 --remittance RM-1 --amount 1000
python3 -m school_settlement.client --school S-B arrive --op op-a-1 --remittance RM-1
python3 -m school_settlement.client --school S-B writeoff \
    --partnership P-1 --op op-w-1 --remittance RM-1 --amount 400
python3 -m school_settlement.client --school S-B return \
    --partnership P-1 --op op-t-1 --remittance RM-1 --return-id RT-1 --amount 700
python3 -m school_settlement.client --school S-A debts --partnership P-1
```

## 5. HTTP 入口

| 方法 路径 | 调用方 | 作用 |
| --- | --- | --- |
| `POST /partnerships` | 任一方（须对方反签） | 建立合作关系，指定起始月份 |
| `POST /fees` | 任一方 | 登记本校代对方收取的费用（记到开放月） |
| `POST /refunds` | 原收款校 | 按原费用编号分次退款 |
| `POST /close-month` | 双方 | 开放月结账，生成月结单/欠款并推进月份 |
| `POST /remittances` | 付款校 | 用唯一汇款编号登记汇出（在途） |
| `POST /arrivals` | 收款校 | 核对银行记录，确认全额到账 |
| `POST /write-offs` | 收款校 | 指定汇款与金额，FIFO 核销同方向欠款 |
| `POST /bank-returns` | 收款校 | 独立流水号登记退汇，先扣可用再 LIFO 倒扣 |
| `GET /partnerships` | 双方 | 本校参与的合作关系与开放月 |
| `GET /statements?partnership_id=` | 双方 | 历次月结单（含不可变收退明细、两边净额） |
| `GET /debts?partnership_id=` | 双方 | 按月欠款及 OPEN/CLEARED 状态 |
| `GET /in-transit?partnership_id=` | 双方 | 在途汇款 |
| `GET /remittance-balances?partnership_id=` | 双方 | 每笔已到账汇款的可用余额 |
| `GET /remittance?remittance_id=` | 双方 | 单笔汇款的到账/核销抵扣/退汇倒扣来源 |
| `GET /debt?debt_id=` | 双方 | 单月欠款的核销与退汇恢复来源 |
| `GET /audit?partnership_id=` | 双方 | 按全局办理顺序返回成功操作（重启可核对） |
| `GET /health` | 公开 | 健康检查 |

## 6. 测试与端到端示例

```bash
# 纯函数 + 服务层单测（38 个）：幂等、权限、回滚、FIFO/LIFO、跨月反转
python3 -I -m unittest discover -s school_settlement/tests -p 'test_*.py'

# 从代收走到跨月核销与部分退汇的真实 HTTP 示例（自动起停服务）
python3 -I school_settlement/tests/demo_http.py

# 并发月结/核销、失败回滚、服务重启后办理顺序核对
python3 -I school_settlement/tests/test_http_concurrency.py
```

`demo_http.py` 覆盖：双签建关系与原样重放/同号改内容、两校代收、九月月结
（A 付 B 400）、十月退款致方向反转、汇款在途→全额到账、FIFO 跨月分次核销、
部分退汇（600 吃可用 + 100 LIFO 倒扣重新打开九月欠款）、新汇款再核销，
以及月结单/欠款/在途/余额/来源/办理顺序的全部查询。

## 7. 复算确定性说明

`settle.py` 是无 IO 纯函数：月份序号、净额、付款方向、FIFO 分配与 LIFO 倒扣
都只取决于输入快照，相同输入永远得到相同结果。`writeoff_applications`
的自增 `application_id` 固化了实际抵扣先后次序，退汇据此逆序倒扣；
`op_log.seq` 固化了全局办理顺序，服务重启后可用 `/audit` 逐笔复算核对。
