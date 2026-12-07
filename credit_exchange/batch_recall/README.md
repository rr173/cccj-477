# 备用转接头批次召回（`batch_recall/`，Python + SQLite，零第三方依赖）

交换实验课的备用转接头会在学校间调拨。同型号不同批次拆开混装后，库房只记得
用过哪些整包、重装后各包件数，却不一定知道每件具体来自哪个批次。本服务在与
仓库内 `credit_exchange/`、`class_transfer/`、`school_settlement/` 相同的分层
与 HMAC 鉴权约定下，提供**型号/原批次登记 → 拆开重装 → 整包转交 → 批次召回
→ 盘点举证 → 放行/停发重判**的完整闭环。件数一律为正整数。

## 1. 领域规则与实现位置

| 业务要求 | 实现 |
| --- | --- |
| 型号有唯一负责校，负责校登记型号与本校入库原批次 | `POST /models` → `register_model`；`POST /batches` → `register_batch` |
| 每个原批次登记为一包，件数为正整数 | `packages.source_batch` 非空即原批次包，`quantity CHECK (>0)` |
| 持有校把同型号若干整包拆成若干新包，记录全部输入与每个输出件数 | `POST /repack` → `repack`，落 `repack_events/_inputs/_outputs` |
| 进出总数相等，否则拒绝 | 服务层 `quantity_mismatch`，返回 input/output 两个合计 |
| 旧包随即退出库存，历史仍可核对 | 输入包 `active=0`；谱系经 `repack_inputs/outputs` 永久可查 |
| 整包转交只改保管学校，包号与内容不变 | `POST /transfers` → `transfer_package`，另留 `package_transfers` 轨迹 |
| 沿用学校身份，只有当前持有校可重装或转交 | 办理前逐条校验 `current_holder_school`，越权 `forbidden` |
| 负责校对已登记批次发布持续生效召回，每型号一个召回批次 | `POST /recalls` → `publish_recall`；`recalls.model_id UNIQUE`，重复 `recall_exists` |
| 给每个在库包算召回件数可能的最小/最大值 | `flow.recall_ranges`（带下界可行环流 + 网络流，见 §2） |
| 每个端点都能在一份符合全部记录的装包历史中实现，两端可对应不同历史 | 网络矩阵全幺模 ⇒ 极值为整数且各自可达；测试用钉值可行环流与暴力枚举交叉验证 |
| 最大值 > 0 的包立即停发，禁止转交或作为重装输入 | `_assert_packages_releasable` 在两处办理前拦截，错误 `package_held` |
| 负责校查本型号各校在库包号/持有校/件数/召回范围/停发 | `GET /recall-overview`、`GET /packages`（负责校看全部） |
| 其他学校只查自己持有的包及其召回状态 | `GET /packages` 按持有校过滤；`GET /package` 非负责校且非持有校 `forbidden` |
| 召回后当前持有校盘点实际召回件数，含零；盘点不改内容 | `POST /inventories` → `record_inventory`，只写证据不动 `packages.quantity` |
| 原盘点校可更正或撤销自己的记录，即使包后来已转交或拆开 | 更正置旧记录 `SUPERSEDED`；`POST /inventory-revoke` 置 `REVOKED`；按 `school_id` 鉴权 |
| 补录/更正无法与其余有效盘点和历史同时成立则拒绝 | `_inventory_gate` → `flow.check_feasible`，错误 `inventory_infeasible` |
| 证据变化后重判所有受影响在库包，含其他学校持有者 | 范围不物化，每次读取/办理对整棵装包历史实时重算 |
| 过去已成功的转交与重装是既成事实，不回滚 | 只写不改历史；停发闸门只约束新办理 |
| 盘点更正可让已放行的包重新停发 | 撤销/更正后重算，`max>0` 即 `stopped=true`（demo 第 6 节） |
| 按学校操作号幂等；并发按同一办理顺序成立；重启可续办 | `op_log UNIQUE(school_id,op_id)`、`BEGIN IMMEDIATE`、WAL、全局 `seq` |

### 包的生命周期

```
原批次登记            拆开重装                         整包转交
BATCH 包 ──active=1──▶ 旧包 active=0（历史保留）        持有校 A ──▶ 持有校 B
                       └─▶ 新输出包 active=1            （包号/内容不变，留轨迹）
召回发布后：每个 active=1 包按 max_recalled 是否 >0 标 stopped
盘点（补录/更正/撤销）只改证据，下一次读取即对全包重算 stopped
```

## 2. 召回范围算法（核心，`flow.py`，无 IO 纯函数）

记 `x_p` 为包 `p` 中来自召回批次的件数。一次重装事件 `e` 满足流量守恒
`Σ_in x_i = Σ_out x_o`；召回批次原包 `x_p = 件数`（常量），非召回批次原包
`x_p = 0`；有效盘点把 `x_p` 钉成盘点值。于是问题是线性约束下每个变量的取值
区间。约束矩阵是「事件—包」二部图的节点-弧关联矩阵（**网络矩阵，全幺模**），
整数右端 ⇒ 线性流给出的极值本身就是整数、且各自落在某份相容装包历史里。

- 节点：超源 `S`、超汇 `T`、每个重装事件一个节点。
- 召回原包：`S → 消费事件`，容量钉为件数；其余包建 `出生 → 消费（或 T）`
  的弧，下界 0、上界件数；盘点把该弧上下界都钉成盘点值。
- 带下界可行环流用 demand 节点 + Dinic 最大流判定；单弧最小/最大值各做一次
  二分可行判定（先取一个可行环流作可达基点，再向两侧收缩）。
- `tests/test_flow.py` 用 **800 组随机小世界对整数暴力枚举**逐包比对，并断言
  每个端点都能被钉值可行环流实现。

## 3. 盘点可行性与跨校重判

- 补录/更正/撤销在**提交前**用「拟议盘点覆盖该包、其余盘点不变」的快照跑一次
  `check_feasible`；不可行整笔回滚，不留 ACTIVE 记录、不占操作号。
- 范围不物化：任意证据变化后，下一次 `/packages`、`/package`、转交或重装
  办理都会对整棵历史重算，因此他校持有的包也会立即改判。
- 被拆开而退出库存的包仍在网络里（其弧参与守恒），故其盘点事后被更正/撤销时
  能正确影响下游在库包。

## 4. 可信身份与幂等

四所学校密钥预置在 `seed.py`（与另三个子包同一套 S-A…S-D 演示密钥）。每个请求
带 `X-School-Id / X-Timestamp / X-Nonce / X-Signature`，HMAC-SHA256，±5 分钟
窗口，`nonces` 防重放。业务幂等键是按学校的 `(school_id, op_id)`：同号原样重送
返回原回执；同号改内容或换办理事项回 `409 op_id_reused`。只有成功提交的操作写
`op_log`，其自增 `seq` 即全局办理顺序，失败随事务回滚，重启后可用 `/audit` 续核。

## 5. HTTP 入口

| 方法 路径 | 调用方 | 作用 |
| --- | --- | --- |
| `POST /models` | 负责校 | 登记型号（唯一负责校即登记者） |
| `POST /batches` | 型号负责校 | 登记本校入库原批次，同时生成一包 |
| `POST /repack` | 当前持有校 | 同型号整包拆开重装（进出件数相等，受停发闸门） |
| `POST /transfers` | 当前持有校 | 整包转交另一已登记学校（受停发闸门） |
| `POST /recalls` | 型号负责校 | 对已登记批次发布持续召回（每型号一个） |
| `POST /inventories` | 当前持有校（更正限原盘点校） | 补录/更正召回件数盘点（含零） |
| `POST /inventory-revoke` | 原盘点校 | 撤销自己的有效盘点 |
| `GET /packages?model_id=` | 负责校看各校 / 他校只看自己 | 在库包号、持有校、件数、召回范围、停发、有效盘点 |
| `GET /recall-overview?model_id=` | 仅负责校 | 召回信息 + 各校在库包总览 |
| `GET /package?package_id=` | 负责校或当前持有校 | 单包详情：谱系、重装事件、转交轨迹、盘点历史 |
| `GET /inventory-history?package_id=` | 负责校或当前持有校 | 该包全部盘点记录（含 SUPERSEDED/REVOKED） |
| `GET /audit?ref_id=` | 本校 | 按全局办理顺序返回成功操作 |
| `GET /health` | 公开 | 健康检查 |

## 6. 本地运行

仅需 Python 3.11+ 标准库，在仓库根目录 `credit_exchange/` 下：

```bash
# 1. 初始化四所学校身份
python3 -m batch_recall.seed --db data/batch_recall.db --reset

# 2. 启动 HTTP 服务（默认 127.0.0.1:8083）
python3 -m batch_recall.server --db data/batch_recall.db --port 8083

# 3. 另开终端：登记 → 重装（示例请求体见 req/）→ 召回 → 盘点 → 转交
python3 -m batch_recall.client --school S-A model --op op-m1 --model ADP-9 --name 转接头
python3 -m batch_recall.client --school S-A batch --op op-b1 --model ADP-9 --batch B-26-1 --qty 10 --pkg P-RECALLED
python3 -m batch_recall.client --school S-A batch --op op-b2 --model ADP-9 --batch B-26-2 --qty 10 --pkg P-CLEAN
python3 -m batch_recall.client --school S-A repack --file batch_recall/req/repack_two_to_two.json
python3 -m batch_recall.client --school S-A recall --op op-rc1 --model ADP-9 --batch B-26-1
python3 -m batch_recall.client --school S-A count --op op-c1 --pkg Q-ALPHA --qty 0
python3 -m batch_recall.client --school S-A packages --model ADP-9
```

**一键本地调用例子**（自动起停真实服务、临时库；演示「一包盘点让另一包放行」
与「原盘点撤销后在新持有校重新停发」，含鉴权、越权、不可行盘点、幂等、可见性）：

```bash
python3 -I batch_recall/tests/demo_http.py
```

**并发与重启**（真实 HTTP 多线程 + 杀进程重启，验证串行生效、矛盾盘点拒绝、
停发判定与库存变动同序、幂等持久化、`op_log` 连续、重启续办）：

```bash
python3 -I batch_recall/tests/test_concurrency.py
```

**纯函数 + 服务层单测**（含 800 组随机世界对暴力枚举的算法交叉验证）：

```bash
python3 -I -m unittest discover -s batch_recall/tests -p 'test_*.py'
```

## 7. 端到端主线（demo 逐步断言）

型号 ADP-9（S-A 负责）原批次 B-26-1（召回，10 件，包 P-RECALLED）与 B-26-2
（10 件，包 P-CLEAN）在召回前重装成 Q-ALPHA(8)、Q-BETA(12)。召回 B-26-1 后：

1. 无盘点：Q-ALPHA `[0,8]`、Q-BETA `[2,10]`，两者 `max>0` 立即停发，转交/重装被拒。
2. S-A 盘点 Q-ALPHA=0：Q-ALPHA `max` 降到 0 **放行**；守恒把 10 件召回量钉到
   Q-BETA `[10,10]`。Q-ALPHA 成功转交 S-B。
3. S-A **撤销**自己当年的盘点（包已在 S-B 手里）：证据消失，Q-ALPHA 在**新持有校
   S-B 手里**重新停发 `[0,8]`，S-B 再转交 S-C 被拒。
4. S-B 作为当前持有校重新盘点 Q-ALPHA=0，再次放行后转交成功。

## 8. 目录结构

```
batch_recall/
  db.py        SQLite schema（schools/models/batches/packages/repack_*/
               package_transfers/recalls/inventory_counts/op_log/nonces）
  security.py  HMAC 签名、规范化 JSON、时间/随机 ID（与另三个子包同约定）
  flow.py      纯函数：装包 DAG→网络流、带下界可行环流、单弧 min/max、暴力可证端点
  services.py  全部业务规则、事务、幂等、权限、停发闸门、盘点可行性、查询序列化
  httpapp.py   http.server 路由、鉴权、nonce 重放与 op 幂等回放（薄 HTTP 层）
  server.py    服务入口（--host/--port/--db/--quiet）
  client.py    自动签名 CLI 与可复用 _request/KEYS（测试与示例共用）
  seed.py      四所学校身份本地例子
  req/         可直接提交的请求体示例
  tests/
    test_flow.py        网络流单测 + 800 组随机世界暴力枚举交叉验证
    test_services.py    服务层单测（登记/重装/转交/召回/盘点/权限/幂等/回滚）
    demo_http.py        端到端本地调用例子（推荐先看这个）
    test_concurrency.py 并发串行化 + 重启续办脚本
```

## 9. 失败语义与可靠性

- 任何业务校验失败抛 `ServiceError`，HTTP 层回滚整个写事务：包、重装、盘点、
  召回、`op_log` 都不会留下部分结果；失败的操作号不占幂等记录，换新 op 可重试。
- 未预期异常也在 HTTP 层兜底回 500 并回滚，不留半开连接（便于排障而非吞错）。
- 写事务一律 `BEGIN IMMEDIATE`，配合 WAL 与 `busy_timeout=30s`，并发请求按
  SQLite 保留锁排成一个完整生效先后；停发判定与实际库存变动在同一事务内成立，
  `op_log.seq` 单调连续，重启后可逐笔核对并继续办理。
