# 区域纸作坊废水处理站后端

用 Python 标准库实现的本地 HTTP 接口，记录作坊申报量、站点实测值、两个中间槽的混合与按比例抽取、处理周期容量与月度负荷额度，并输出归属、合规和待复核信息。

所有金额（体积与污染负荷）在内部一律使用 `fractions.Fraction`。小数只出现在响应里，并且是单向的显示舍入（默认 6 位，可用 `?precision=` 或启动参数调整），舍入值不会回写、不参与任何余额或分摊计算。

## 运行

```bash
cd /workspace
python3 -m paperstation --port 8080            # 默认 127.0.0.1:8080，精度 6
python3 -m paperstation --state-file data/journal.log   # 重启后状态保留
python3 -I -m unittest discover -s tests       # 测试
bash examples/reconciliation_demo.sh           # 计量→账单→银行对账→重启 全流程示例
```

需要 Python 3.9+，无第三方依赖。默认数据保存在进程内存中（重启即清空）；加 `--state-file` 后所有写请求进入只追加的预写日志（每行一个 JSON、写入即 `fsync`），启动时按序重放，账单、补差、银行流水与抵扣关系都能跨重启恢复，适合单站点本地部署或作为上层系统的记账内核。

## 输入约定

- 数量字段可写十进制字符串 `"12.5"` 或精确分数字符串 `"1/3"`；JSON 中的整数值也可直接使用。
- 不接受 JSON 浮点字面量（如 `0.1`），以免引入二进制浮点误差；请求体以 `parse_float=Decimal` 解析，若确有小数字面量也不会丢精度。
- 所有响应中的数量都是 `{"exact": "5/2", "display": "2.500000"}` 形式。
- 写接口可带 `"receipt"` 字段。同一 receipt 重复提交会返回首次结果（响应头 `Idempotent-Replay: true`）且不会重复记账；同一 receipt 用于不同请求内容会返回 409 `receipt_conflict`。
- 失败响应：`{"error": {"code", "message", "details"}}`。`details` 中的数量同样以 exact/display 表示。

## 业务规则对应

| 规则 | 落点 |
| --- | --- |
| 来车先申报，站点量验后以实测值为准 | `POST /intakes` 建单（pending）；`POST /intakes/{id}/verify` 写实测值。未量验的货不得入槽或入池 |
| 两个中间槽暂存或直接入池 | `stage`（只接受已量验的 pending 货）、`feed`（直接入池） |
| 槽内混合后任意抽取都按抽取前实际组成等比例带走各家的体积与负荷 | `simulate_slot` 按事件顺序精确重放；抽取按 `volume / 当前槽内总体积` 比例分摊，不能单独挑走某家 |
| 月度负荷额度只按实际入池负荷核销 | `quota_used` 只累加处理池中条目（含槽抽取分摊），槽中暂存、预留、被取消的货都不计 |
| 预留有优先权，但不能偷偷抵扣额度或取消 | 预留占用周期容量和额度（`reserved_*`），履约时先释放自身占位再校验，不会双扣；只有显式 release 才会取消 |
| 周期容量在开启前可调；已入池量保留并从新剩余额度扣除 | `PATCH /cycles/{id}`；返回 `used_*` 不变、`remaining_*` 按新容量减已用量与预留 |
| 容量超限的单子另行列出且不得再进新料 | 缩容到低于已用量或回溯更正导致超限时生成 `over-limit` 单并置 `blocked`，后续所有入池/抽取请求返回 409 `cycle_blocked`；容量回调足够后自动解除 |
| 验量更正两类 | `mode=before_intake`：仅在尚未入池前有效，直接改实测值；`mode=post_hoc`：回溯重算其后所有抽样转移的分摊 |
| 事后更正要回溯重算、已结账批保留旧量并出具各家差额、物理抽走总体积保持实测 | `post_hoc` 重放槽历史；未结账条目的分摊按新组成更新，已结账（closed）条目保留 `booked` 旧值，在 `correction.settled_differences` 中给出每家 `volume_difference`/`load_difference`；`withdrawal.volume` 永不改写 |
| 重复回执不重复核销 | 所有写操作先查 receipt，命中即原样返回 |
| 财务按月设负荷费率（分档门槛、门槛内/外单价），月内周期全部关闭后才能签单 | `PUT /finance/tariffs`；`POST /finance/bills` 校验该月周期均为 closed，按作坊汇总实际入池且能归属的负荷；未入池、无法归属的部分不计 |
| 按签发当时最新核实的归属计费，门槛内外分别计价，每作坊总额最后一次四舍五入到整数分 | 单价以 `Fraction` 分/负荷精确计价，档内档外分别求和，仅作坊月总额做一次 `ROUND_HALF_UP`；账单保存费率快照、周期范围与逐笔入池明细 |
| 重送签发取回原单；签发即锁定费率与周期范围 | 同月再次 `POST /finance/bills` 返回原单（`reissued=true`）；之后改费率报 `tariff_locked`，新建该月周期报 `month_locked` |
| 更正走原入口，已签发月份按锁定费率重算并出可正可负补差 | `post_hoc` 更正与全部补差在同一事务内生效；补差注明更正、原单、新旧金额；原单与历史补差原样可查；重复回执不再出补差 |
| 银行流水模拟：来款正整数分、可限定单月、可全额冲正（允许先到） | `POST /bank/payments`、`POST /bank/reversals`；同一流水号同内容重登记一次、冲突拒绝；每笔来款至多一笔冲正；已冲正来款退出可用余额 |
| 抵扣按当前有效金额派生重算，不改写银行流水 | 账单先本月限定款后通用户，通用户从最早欠费月起、同类按登记顺序；签发/补差/冲正后自动重定抵扣，用不完的余额保留原适用范围 |
| 并发与重启下不重复计费、不重复收款、不出现半套账款 | 全部操作在同一把可重入锁内；写请求落 WAL，启动重放，幂等回执与银行流水号双重去重 |

## 接口

### 登记

- `POST /workshops` `{id, name}` — 新建作坊
- `PUT /workshops/{id}/quota` `{month: "YYYY-MM", load_limit}` — 设该月负荷额度
- `GET /workshops/{id}?month=YYYY-MM` — 作坊信息、各月额度用量（limit/used/reserved/available）、来货记录
- `POST /cycles` `{id, month, volume_capacity, load_capacity}` — 新建处理周期（planned）
- `PATCH /cycles/{id}` `{volume_capacity?, load_capacity?}` — 仅 planned 且未超限时允许；已入池量保留
- `POST /cycles/{id}/open` — planned → opened；仍有未履约预留时拒绝开启（须先履约或显式 release），避免预留被悄悄取消
- `POST /cycles/{id}/close` — opened → closed；为每个条目冻结分摊（`booked`），生成按作坊汇总
- `GET /cycles/{id}` — 容量、已用、预留、剩余、条目归属、over-limit、告警

### 来货与入池

- `POST /intakes` `{workshop, volume, load}` → pending
- `POST /intakes/{id}/verify` `{volume, load}` — 站点实测（只能一次，之后用更正）
- `POST /intakes/{id}/correct` `{mode, volume, load, reason}`
  - `before_intake`：未入池前有效
  - `post_hoc`：回溯重算；返回 `correction`（含被重算的抽单、已结账差额、无法归属的抽单）、`review`（需要复核时）、`affected_cycles`
- `POST /intakes/{id}/stage` `{slot_id}` 或 `{slot: 1|2}` — 入中间槽（该槽有未履约预留时拒绝，防止计划组成漂移）
- `POST /intakes/{id}/feed` `{cycle_id}` — 直接入池
- `GET /intakes/{id}`
- `GET /slots/{slot_id}` — 当前组成（按作坊）、投入记录、抽取记录及每次抽取的分摊、异常
- `GET /entries/{id}` — 单条入池归属（含已结账旧值）

### 计划抽取（预判）

- `GET /cycles/{id}/eligibility` — 一次性给出周期剩余容量、两个槽的当前组成与是否被预留冻结、各作坊当月额度余量
- `POST /cycles/{id}/preview` `{kind, slot_id?, volume?, intake_id?}`
  纯预览、不改状态。返回本次抽取会带走的体积与各作坊负荷、周期容量剩余（抽取后剩余）、额度是否够、以及 `acceptable` 总判定。
- `POST /cycles/{id}/reservations` 同参数 — 登记预留。预留占用周期容量与额度，并冻结该槽新增投入（防止计划体积与组成漂移）；同一槽同时只允许一条有效预留。
- `POST /reservations/{id}/release` `{reason?}` — 取消预留（释放容量与额度）
- `POST /reservations/{id}/feed` — 履约直接入池预留
- `GET /reservations/{id}`

### 实际动作

- `POST /withdrawals` `{slot_id, cycle_id, volume, reservation_id?}`
  登记实际从槽抽走的体积（可指自己的预留）；系统按抽走前实际组成分摊到各作坊并生成入池条目。若有同槽同周期的有效预留会自动匹配。返回抽单分摊、条目、周期与槽的最新状态。
  实际抽走总体积永远按请求实测值记录，不会因事后更正而变化。

### 合规与复核

- `GET /compliance?month=YYYY-MM` — 超限周期、额度超支、待复核项、未解除的超限单
- `GET /reviews?status=pending|resolved` — 复核列表
- `POST /reviews/{id}/resolve` `{resolution}` — 处理复核项
- `GET /over-limits?cycle_id=...` — 未解除的超限单

### 财务与模拟银行

金额以整数**分**记账（`amount_cents` 为正整数；响应同时给出 `yuan` 两位小数）。费率单价仍是精确 `Fraction`，计费量沿用 exact/display 表达。

- `PUT /finance/tariffs` `{month, threshold, in_rate, over_rate}` — 设某月负荷费率（门槛、门槛内单价、超出单价，单位：分/单位负荷）；账单签发前可改，签发后锁定
- `GET /finance/tariffs?month=YYYY-MM` — 费率及锁定状态
- `POST /finance/bills` `{month, receipt?}` — 该月周期全部关闭后签发；重送返回原单（`reissued=true`）。账单含锁定费率、周期清单、每作坊计费量/档内档外负荷与费用/入池明细 `details`、原额 `total`、累计补差 `adjustment_total`、当前应收 `current_receivable` 与抵扣明细
- `GET /finance/bills?month=...` / `GET /finance/bills/{id}` — 列账单 / 查原单（含当前抵扣关系，原单金额永不改写）
- `GET /finance/adjustments?correction_id=&bill_id=&workshop=` / `GET /finance/adjustments/{id}` — 补差（正数补收、负数退回），附更正号、原单号、新旧总额
- `POST /bank/payments` `{bank_serial, workshop, amount_cents, month?, receipt?}` — 登记来款；不带 `month` 为通用户，带 `month` 只能抵扣该月
- `POST /bank/reversals` `{bank_serial, payment_serial, receipt?}` — 用另一流水号全额冲正；来款尚未登记时记为待挂接（`pending`），来款到达自动冲正
- `GET /bank/payments?workshop=`、`GET /bank/payments/{id}`、`GET /bank/reversals/{id}`、`GET /bank/transactions/{bank_serial}` — 流水查询（含可用余额、已用额、冲正状态）
- `GET /finance/accounts` / `GET /finance/accounts/{workshop}` — 逐作坊逐月当前应收、已抵扣、欠款，未抵扣来款及其适用范围，并可追到账单号、补差号与银行流水号

抵扣规则（全部由当前有效金额派生，每次签发/补差/冲正后重算）：

1. 每张账单先用**限定本月**的有效来款（按登记顺序）；
2. 再用该作坊**通用**来款，通用户从最早欠费月份开始抵扣；
3. 同类来款按登记顺序（`registered_order`）使用；
4. 用不完的余额保留原适用范围；冲正使来款退出余额后，抵扣关系整体重算，银行流水本身不改写。

## 财务对账示例（curl）

```bash
# 11 月周期关闭后设费率并签单（甲厂入池负荷 10）
curl -s -X PUT  localhost:8080/finance/tariffs \
     -d '{"month":"2026-11","threshold":"5","in_rate":"100","over_rate":"300"}'
curl -s -X POST localhost:8080/finance/bills -d '{"month":"2026-11"}'
# 档内 5*100 + 档外 5*300 = 2000 分

# 限定 11 月来款 1000 分 + 通用户 5000 分
curl -s -X POST localhost:8080/bank/payments \
     -d '{"bank_serial":"BK-1","workshop":"A","amount_cents":1000,"month":"2026-11"}'
curl -s -X POST localhost:8080/bank/payments \
     -d '{"bank_serial":"BK-2","workshop":"A","amount_cents":5000}'
curl -s localhost:8080/finance/accounts/A          # 11 月先扣限定款再扣通用户

# 全额冲正通用户，抵扣按有效金额重算，BK-2 流水原样保留
curl -s -X POST localhost:8080/bank/reversals \
     -d '{"bank_serial":"RV-1","payment_serial":"BK-2"}'

# 签单后计量更正：原单不动，出带符号补差
curl -s -X POST localhost:8080/intakes/intake-0001/correct \
     -d '{"mode":"post_hoc","volume":"100","load":"12","reason":"复检加严","receipt":"C-1"}'
# 新总额 2600 vs 已出 2000 -> 补差 +600 分；重送同一 receipt 不再产生补差
```

## 一个完整例子

```bash
curl -s -X POST localhost:8080/workshops -d '{"id":"A","name":"甲厂"}'
curl -s -X PUT localhost:8080/workshops/A/quota -d '{"month":"2026-12","load_limit":"100"}'
curl -s -X POST localhost:8080/cycles -d '{"id":"c1","month":"2026-12","volume_capacity":"1000","load_capacity":"100"}'

# 甲厂来车 100/10，站点实测 90/9，暂存槽一
curl -s -X POST localhost:8080/intakes -d '{"workshop":"A","volume":"100","load":"10"}'
curl -s -X POST localhost:8080/intakes/intake-0001/verify -d '{"volume":"90","load":"9"}'
curl -s -X POST localhost:8080/intakes/intake-0001/stage -d '{"slot_id":"slot-1"}'

# 预判抽 45 是否放得下
curl -s -X POST localhost:8080/cycles/c1/preview \
     -d '{"kind":"slot_transfer","slot_id":"slot-1","volume":"45"}'

# 实际抽取（receipt 防重复回执）
curl -s -X POST localhost:8080/withdrawals \
     -d '{"slot_id":"slot-1","cycle_id":"c1","volume":"45","receipt":"w-001"}'
```

## 精确性与舍入

- 分摊比例 `pulled / 槽内总体积` 直接作用在各家 `Fraction` 上，因此多次抽取、按 1/3 或 1/7 之类的比例都不会因中间舍入漂移。
- `display` 使用十进制定点、ROUND_HALF_EVEN，仅用于展示；`exact` 是唯一可信值。
- 同一请求用不同 `precision` 查询，只改变 `display` 字符串，不改变任何 `exact` 值或后续余额。

## 已知边界

- 不带 `--state-file` 时状态只在内存中，进程重启清空；带日志文件时为单进程只追加 WAL，不支持多进程同时写同一文件。日志若出现损坏行会在启动时直接报错（`JournalReplayError`），不会静默截断。
- 槽内货一旦发生回溯更正使原物理抽走体积超过更正后该时刻槽内体积，超出部分无法归属到任何作坊：系统会在 `correction.unattributable_withdrawals` 与复核项中明确列出，而不是把差额塞给某一家或改小实测抽走体积。财务计费同样跳过无法归属的部分。
- `before_intake` 更正只适用于尚未入池的 pending 货；已入槽或已入池的必须走 `post_hoc`（会回溯重算分摊）。
- 未提供删除/撤销入池条目的接口；更正通过改实测值与重放实现。账单与补差也不可删除或改写，只能由后续补差与冲正改变当前应收与可用余额。
- 补差按作坊月总额的**整数分**差额出具；若精确费用有变化但四舍五入后整数分相同，则不出补差（金额未变化）。
- 银行接口为本地模拟：冲正按全额处理，不支持部分冲正；同一来款最多接受一笔冲正。
