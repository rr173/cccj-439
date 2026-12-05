# 区域纸作坊废水处理站后端

用 Python 标准库实现的本地 HTTP 接口，记录作坊申报量、站点实测值、两个中间槽的混合与按比例抽取、处理周期容量与月度负荷额度，并输出归属、合规和待复核信息。

所有金额（体积与污染负荷）在内部一律使用 `fractions.Fraction`。小数只出现在响应里，并且是单向的显示舍入（默认 6 位，可用 `?precision=` 或启动参数调整），舍入值不会回写、不参与任何余额或分摊计算。

## 运行

```bash
cd /workspace
python3 -m paperstation --port 8080            # 默认 127.0.0.1:8080，精度 6
python3 -I -m unittest discover -s tests       # 测试
```

需要 Python 3.9+，无第三方依赖。数据保存在进程内存中（重启即清空），适合单站点本地部署或作为上层系统的记账内核。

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

- 状态只在内存中，没有持久化；进程重启后清空。
- 槽内货一旦发生回溯更正使原物理抽走体积超过更正后该时刻槽内体积，超出部分无法归属到任何作坊：系统会在 `correction.unattributable_withdrawals` 与复核项中明确列出，而不是把差额塞给某一家或改小实测抽走体积。
- `before_intake` 更正只适用于尚未入池的 pending 货；已入槽或已入池的必须走 `post_hoc`（会回溯重算分摊）。
- 未提供删除/撤销入池条目的接口；更正通过改实测值与重放实现。
