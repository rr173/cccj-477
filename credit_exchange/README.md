# 双校交换学生学分互认后端（Python + SQLite，零第三方依赖）

面向教务处的交换学生毕业学分核定服务。原校（S-A）锁定学生实际修得的成绩与能力事实，
接收校（S-B）按双方签认的规则把这些额度折抵为毕业必修能力条件；支持规则升级重核、
双校分阶段签认、申诉订正与授证冻结。

## 1. 领域规则与实现位置

| 业务要求 | 实现 |
| --- | --- |
| 额度按 **0.5 学分** 消耗 | 全系统以"半单位"整数存储（1 = 0.5 学分），表 `quota_units` 每槽 0.5 |
| 部分学分可由不同课程合起来满足一个条件 | `engine.condition_candidates`：按课程分组后组合并截断到恰好所需槽位 |
| 带能力证明的整门课可替代 | `course_proofs(whole_course=1)` 生成 `COURSE` 选项，须该课全部槽位当前空闲 |
| 仅在互认允许的校际规则下折抵 | `condition_allowed_schools` 白名单，不在白名单的来源校槽位不进入候选 |
| 同一份实际额度不可重复消费 | 每条 `quota_units` 同一时刻只有一个状态，`offset_units` 关联，DFS 用 `used` 集合去重 |
| 原校签认锁定实际成绩/能力，仅原校可更正 | `ORIGIN_LOCK` + `_origin_fact_hash`；成绩改写被 `fact_locked` 拒绝，只能走 `/appeal` |
| 接收校签认锁定当时来源→目标 | `RECEIVING_LOCK` + `_receiving_fact_hash`，范围含全部生效折抵 |
| 新规则生效即重核未授证折抵 | `publish_rule` 自动对未授证学生 `run_allocation`；合规沿用、不合规撤确认并释放 |
| 已授证用量不释放 | 授证把槽位/折抵置 `FROZEN` 并写 `frozen_units`，申诉触碰冻结槽返回 `frozen_usage` |
| 折抵明细 + 可复算缺项 | `/report` 返回折抵、槽位、`gaps`（差额、可计来源、允许校）与证据缺口 |
| 分层最大化：高优先级条件数优先 | `engine.allocate` 的计数向量按优先级字典序比较，低级不得牺牲高级 |
| 同级数量相同最大化剩余额度 | 二级目标最小化已消费槽位数 |
| 仍相同按折抵固定 ID 字典序 | 固定 ID `O{cond}-CR/CO-{course}`，三级目标比较 ID 元组 |
| 以学生所选方向为限 | `students.direction` + 规则 `direction` 过滤 |
| 申诉：订正两考核条目之一/撤失实事实/补证明 | `/appeal` 三种 kind；按剩余额度只重核未授证部分 |
| 独立签认的校内成绩不被对方洗掉 | 写权限按 `is_origin/is_receiving` 与学生归属强校验，跨校操作返回 `forbidden` |
| 不得越过实际签认抢发毕业结果 | `/certify` 强制要求两类签认且无缺口，否则拒绝 |

### 槽位状态机

```
FREE ──预审──▶ PROPOSED ──接收校签认──▶ CONSUMED ──授证──▶ FROZEN（永不释放）
 ▲                │                         │
 └────撤确认/申诉释放（未授证）◀────────────┘
事实撤去/考核改判不通过 ──▶ INACTIVE（不进可选池；FROZEN 除外）
```

## 2. 可信身份

- 两校密钥预置在 `schools.hmac_key`（演示用，生产应轮换并由密钥管理服务托管）。
- 每个变更请求带 `X-School-Id / X-Timestamp / X-Nonce / X-Signature`，
  签名为 HMAC-SHA256，签名串见 `credit_exchange/security.py`。
- 时间戳允许 ±5 分钟偏差；`nonces` 表防重放。
- 规则需**双签**：请求方签名覆盖最终信封，对方反签名覆盖规范化规则文档
  （剔除传输字段与 `counter_signatures` 后的确定性 JSON）。

## 3. 目录结构

```
credit_exchange/
  db.py        SQLite schema 与连接（外键、WAL）
  security.py  HMAC 签名、规范化 JSON、时间/随机 ID
  engine.py    纯函数分配引擎（无 IO，可独立复算与单测）
  services.py  全部业务规则、事务、重核、申诉、授证
  httpapp.py   http.server 路由、鉴权、重放防护（薄 HTTP 层）
  server.py    服务启动入口
  client.py    自动签名的命令行客户端
  seed.py      两校身份/交换学生/课程与实际成绩的本地例子
req/           可直接发送的示例请求体（含规则 v1/v2、三类申诉）
tests/         引擎单测、服务单测、HTTP 端到端
```

## 4. 本地运行

仅需 Python 3.11+，标准库即可。

```bash
# 1. 初始化本地例子（两校身份 + 交换学生 X-2026-001 + 4 门课/8 个考核条目）
python3 -m credit_exchange.seed --db data/credit.db --reset

# 2. 启动 HTTP 服务
python3 -m credit_exchange.server --db data/credit.db --port 8080

# 另开终端，使用自动签名客户端
python3 -m credit_exchange.client --school S-A submit --file req/submit.json
python3 -m credit_exchange.client --school S-B rules  --file req/rule_v1.json --co-sign S-A
python3 -m credit_exchange.client --school S-B precheck --student X-2026-001
python3 -m credit_exchange.client --school S-A attest  --student X-2026-001 --kind ORIGIN_LOCK
python3 -m credit_exchange.client --school S-B attest  --student X-2026-001 --kind RECEIVING_LOCK
python3 -m credit_exchange.client --school S-B certify --student X-2026-001   # 有缺口时拒绝
python3 -m credit_exchange.client --school S-A appeal  --file req/appeal_item.json
python3 -m credit_exchange.client --school S-B report  --student X-2026-001
```

## 5. HTTP 入口

| 方法 路径 | 调用方 | 作用 |
| --- | --- | --- |
| `POST /submit` | 原校 | 提交课程、两考核条目实际成绩、能力事实、整课证明；建立原校签认 |
| `POST /rules` | 任一方（须对方反签） | 发布新版双方规则，生效即重核未授证学生 |
| `POST /precheck` | 双方 | 重算并持久化 PROPOSED 折抵，返回明细与缺项 |
| `POST /attest` | 分角色 | `ORIGIN_LOCK`（原校）/ `RECEIVING_LOCK`（接收校） |
| `POST /certify` | 接收校 | 双签认齐全且无缺口才授证，用量转 FROZEN |
| `POST /appeal` | 原校 | `CORRECT_ITEM` / `REMOVE_FACT` / `ADD_PROOF`，重核未授证部分 |
| `GET /report?student_id=` | 双方 | 折抵明细、槽位、签认、申诉、证据缺口的可复算报告 |
| `GET /health` | 公开 | 健康检查 |

## 6. 测试

```bash
python3 -I -m unittest discover -s tests     # 21 个引擎/服务单测
python3 -I tests/e2e_http.py                 # 起真实服务的端到端生命周期
```

端到端覆盖：无签名/重放拒绝、缺反签拒绝、双签发布与自动重核、跨校越权拒绝、
签认顺序门禁、规则 v1→v2→v3 重核、申诉订正、授证冻结与冻结保护。

## 7. 复算确定性说明

`engine.allocate` 是纯函数：输入为当前规则、FREE 槽位、整课证明与已固定折抵快照，
输出确定的最优方案。固定折抵 ID 与槽位序号（课程内 `seq_in_course`）保证：
相同输入永远得到相同的截断/组合结果，报告里的 `gaps` 可由同一函数独立复算核验。

## 8. 校际实验材料费结算（独立子包 `school_settlement/`）

同仓库内另含一套**校际财务结算**服务（同样 Python + SQLite + 标准库、同样的
HMAC 鉴权与薄 HTTP 分层），处理交换学期两校互相代收实验材料费的
代收 → 月结 → 汇款/到账 → FIFO 核销 → 银行退汇 LIFO 倒扣 闭环：

- 金额以正整数分存储；月结按两校代收净额（实收−实退）决定付款方向与差额；
- 核销按最早欠款月 FIFO 抵扣，可跨月分次，未用金额留在原汇款；
- 退汇先扣汇款未核销余额，再按抵扣先后逆序倒扣、重新打开历史月份欠款；
- 写请求带业务操作号实现幂等（原样重送返回原结果、同号改内容拒绝），
  `op_log` 给出可跨重启核对的全局办理顺序，失败请求整体回滚不留部分账目。

详见 [`school_settlement/README.md`](school_settlement/README.md)，本地一键示例：

```bash
python3 -m school_settlement.seed --db data/settlement.db --reset
python3 -m school_settlement.server --db data/settlement.db --port 8081
python3 -I school_settlement/tests/demo_http.py     # 代收→跨月核销→部分退汇
```

## 9. 实验课成组调班（独立子包 `class_transfer/`）

同仓库内第三套独立服务（同样 Python + SQLite + 标准库、同样的 HMAC 鉴权与
按学校操作号幂等），解决"逐人改名单会被满员或撞课卡住"：接收校登记实验课
**场次**（课程编号、开/结时间、人数上限，上限可为零；时间固定、上限可修订）
与交换生**初始场次**，再把每名学生"从哪个现有场次换到同一门课的哪个场次"
组成一张**调班单**；单内涉及的每个原校分别批准，全部批准后接收校确认，
名单与课表在一个事务里一起改动。待办期接收校可撤单、任一原校可驳回，
整单失效且原排课照常；一张单兑现无需等待其他单。

关键保证：受理新单、登记初始场次、修订上限时，都用纯函数引擎
[`class_transfer/schedule.py`](class_transfer/schedule.py) 校验"每张在途单
各自生效/不生效的**任意组合**"——容量取 `base + Σ max(0, 净增减)` 的最坏值
（不把别的待办单可能腾出的位置当空位），撞课按"单"枚举学生课表的半开区间
（首尾相接合法）。因此**两个满员班互换净增减为零，无空位也可受理**；
确认时再对具体物化课表做一次硬校验。并发写事务 `BEGIN IMMEDIATE` 串行化，
`op_log` 以 `(学校, 操作号)` 幂等并给出全局连续办理顺序，重启后可续办，
失败操作整体回滚不留痕迹。

- 接收校查本校场次**实际名单**（`GET /session-roster`）；学校按交换归属查
  学生课表（`GET /student-schedule`）、查本校参与的调班单与审批进度
  （`GET /orders`、`GET /order`）。
- 演示数据含 S-A/S-C 两个原校、S-B 接收校与两个 cap=2 的满员互换场次，
  以及首尾相接课表和无关系学校 S-D 鉴权反例。

```bash
# 初始化 + 启动（默认 8082）
python3 -m class_transfer.seed --db data/class_transfer.db --reset
python3 -m class_transfer.server --db data/class_transfer.db --port 8082

# CLI 走完整条满员互换（请求体示例见 class_transfer/req/order_swap_full.json）
python3 -m class_transfer.client --school S-B order-create \
    --file class_transfer/req/order_swap_full.json
python3 -m class_transfer.client --school S-A approve --order TO-SWAP-1 --op op-a
python3 -m class_transfer.client --school S-C approve --order TO-SWAP-1 --op op-c
python3 -m class_transfer.client --school S-B confirm --order TO-SWAP-1 --op op-ok
python3 -m class_transfer.client --school S-B roster --session CS101-A

# 本地调用例子（满员换班 + 待办单冲突 + 撤驳/幂等/鉴权，54 项检查）
python3 -I class_transfer/tests/demo_http.py
# 并发串行化与重启续办
python3 -I class_transfer/tests/test_concurrency.py
# 29 个服务/算法单测（含 500 组随机世界对暴力枚举的交叉验证）
python3 -I -m unittest discover -s class_transfer/tests
```

详见 [`class_transfer/README.md`](class_transfer/README.md)（接口表、状态机、
可行性公式与可靠性说明）。

## 10. 测试总览

```bash
python3 -I -m unittest discover -s tests                    # 学分互认：21 个
python3 -I -m unittest discover -s school_settlement/tests  # 结算：38 个
python3 -I -m unittest discover -s class_transfer/tests     # 成组调班：29 个
python3 -I tests/e2e_http.py                                # 学分 HTTP 端到端
python3 -I school_settlement/tests/demo_http.py             # 结算 HTTP 示例
python3 -I class_transfer/tests/demo_http.py                # 调班 HTTP 示例
python3 -I school_settlement/tests/test_http_concurrency.py  # 结算并发/重启
python3 -I class_transfer/tests/test_concurrency.py         # 调班并发/重启
```

