# 区域纸作坊废水处理站后端

用 Python 标准库实现的本地 HTTP 接口，记录作坊申报量、站点实测值、两个中间槽的混合与按比例抽取、处理周期容量与月度负荷额度，并输出归属、合规和待复核信息。此外还提供压滤污泥的封袋、整袋换装血缘、外运签收/拒收/返抵保管链与异常化验追封（隔离、回执、办结）业务，见下文「污泥封袋、换装与追封」；以及把达标出水按批次/装水口班次档供给纸作坊回用的承诺确认、FIFO 保供、报损短缺、到期欠交与「开装→交车」两步提水业务，见下文「达标出水回用」。

所有金额（体积与污染负荷）在内部一律使用 `fractions.Fraction`。小数只出现在响应里，并且是单向的显示舍入（默认 6 位，可用 `?precision=` 或启动参数调整），舍入值不会回写、不参与任何余额或分摊计算。

## 运行

```bash
cd /workspace
python3 -m paperstation --port 8080            # 默认 127.0.0.1:8080，精度 6
python3 -m paperstation --state-file data/journal.log   # 重启后状态保留
python3 -I -m unittest discover -s tests       # 测试
bash examples/reconciliation_demo.sh           # 计量→账单→银行对账→重启 全流程示例
bash examples/sludge_trace_demo.sh             # 污泥封袋→换装→外运→异常追封→办结→重启 示例
bash examples/water_reuse_demo.sh              # 达标出水批次→班次档→承诺→报损FIFO→开装/交车→到期欠交→重启续办 示例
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
| 周期结束后压滤污泥装袋：登记已关闭周期、唯一袋号、正整数千克净重，同周期多袋 | `POST /sludge/bags`；袋号全局唯一且永不复用（旧袋停用后仍可查） |
| 若干整袋站内彻底混合后重新分装：一次换装登记全部旧袋与各新袋净重，新旧总重相等 | `POST /sludge/rebags`；任一项不成立整批不生效；旧袋退出流转；每个新袋记录来自每个旧袋的完整方向边 |
| 沿换装方向追溯；投入袋的其他去向不受另一袋后来混合影响 | 血缘为旧袋→新袋有向图，`GET /sludge/trace` 与报告清单按实际事件方向 BFS，关系链逐跳给出换装单号 |
| 外运单记录承运人、目的处置厂与袋号；发运后承运人保管；分次/混合签收拒收 | `POST /sludge/shipments`、`POST /sludge/shipments/{id}/handover`（`items` 可同时含 `signed`/`rejected`）；事件只追加，签收事实永不覆盖 |
| 同一袋一条当前保管链；拒收后承运人保管至站方确认返抵，返抵后可再发运 | `POST /sludge/shipments/{id}/return`；状态机 station→carrier→plant / carrier(rejected)→station |
| 异常化验按化验单号 + 来源周期或任意袋号（含已停用旧袋）登记追封 | `POST /sludge/reports`；清单为来源沿换装方向的全部现存下游袋，袋号+净重、每袋一次、附关系链 |
| 周期有未办结报告时，该周期后来登记的原装袋立即追封 | 报告范围实时派生，按登记先后把后续原装袋并入清单（关系 `later_original_of_source_cycle`） |
| 站内受影响袋就地隔离，禁换装/发运；承运人手上的追封袋禁正常签收，走拒收返抵；同车未追封袋仍可签收 | 换装/装车/签收前统一校验开放报告；违规返回 409（`bag_quarantined`/`quarantined_sign_forbidden`），批量整次不生效 |
| 已由处置厂签收的袋保留签收记录，由实际签收厂按报告逐袋回执隔离 | `POST /sludge/reports/{id}/isolation-receipts`（按 报告×袋 唯一凭据，厂名须与签收厂一致） |
| 追封查询随返抵/回执更新，给出保管方与待办；办结须解除化验单号且全部袋子站内隔离或厂方确认 | `GET /sludge/reports/{id}` 的 `affected_bags`/`todos`/`ready_to_close`；`POST .../complete` 校验，办结时冻结清单与凭据快照 |
| 多份报告可涉及同一袋；一份办结不影响其余 | 覆盖与凭据均按报告独立派生；仅 `open` 报告参与拦截；办结报告保留 `snapshot` |
| 污泥新业务同样回执幂等、批量原子、并发线性一致、重启可查 | 全部 `/sludge/*` 写接口支持 `receipt`（同号同内容重放、同号异内容 409 `receipt_conflict`），写 WAL 并重放 |
| 已关闭周期登记实测可售水批次：唯一批号、普通/高等级、正整数升 | `POST /water/batches`（`cycle_id` 必须 `closed`，否则 409 `cycle_not_closed`；批号唯一）；`GET /water/batches/{batch_no}` 给登记/报损/已提/在装占用/剩余 |
| 每个装水口的一班指定一个批次与当班上限；同批可跨口跨班；班次为递增整数、站方推进、过班额度失效；只能登记当前/未来档 | `POST /water/loading-slots`（`(point_id,shift)` 唯一，`shift>=current_shift`）；`POST /water/shifts/advance` 逐班推进；过去班次的档位不再参与安排 |
| 作坊申请：所需等级、正整数升、含两端起止班次，可分次提；高等级可供普通需求 | `POST /water/commitments`；统一 FIFO 覆盖引擎按确认顺序分配「批次×装水口×班次」格子，优先早班次、同班次优先普通批以节省高等级 |
| 新申请与已有未到期承诺都能足量兑现才确认 | 确认前用同一引擎做候选 dry-run；任一未到期单（含新单）`short>0` 即整单拒绝 409 `commitment_not_fully_coverable`，不建承诺 |
| 报损只扣尚未被装水口占用的库存；即便承诺短缺也据实扣；短缺按确认先后尽量保住每笔 | `POST /water/batches/{no}/loss`（上限=登记-累计报损-实提-在装占用，超报 409 `loss_exceeds_unoccupied`）；报损响应直接带回 FIFO 调度视图 |
| 调度逐单列已提/装水中占用/还能安排/短缺，并给剩余提水安排（批次、口、班次、升） | `GET /water/dispatch`（或 `/water/report`）；单查 `GET /water/commitments/{id}`；恒等式 `需求=已提+占用+可安排+短缺+到期欠交` |
| 过了末班仍未提到的量冻结为到期欠交，后续补库存不改写 | 推进班次时为 `end_shift` 刚过且未清的承诺建 `water-overdue` 冻结记录；过期单退出覆盖引擎，新批次/新档不冲抵 |
| 开装两步之一：指定承诺单、当前装水口、本车上限，同时留住批次库存与本班额度 | `POST /water/loadings`；先做批次可用量与档剩余上限硬校验，再用「加入虚拟占用后的同一 FIFO 引擎」比对各单开装前可兑现量，任一单下降即 409 `loading_breaks_priority` |
| 交车登记实提（可为零、不得超过开装上限），实提才消耗库存与额度，未提归还 | `POST /water/loadings/{id}/complete`（或 `POST /water/deliveries` 带 `loading_id`）；消耗全部由只追加提水事实派生，开装占用在交车后按实提核销、差额自动释放 |
| 本班仍有车在装不得推进班次 | `advance` 检查 `status=open` 开装单，有则 409 `truck_loading_in_shift` 并列明车辆 |
| 并发开装/报损/交车不超用批次库存与装水额度；回执去重；重启可续办在装车 | 全部 `/water/*` 写接口在同一把可重入锁内、支持 `receipt` 与 WAL；开装单及其交车按日志顺序重放，重启后 `GET /water/loadings?status=open` 仍可交车 |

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

## 污泥封袋、换装与追封（新增业务）

处理周期关闭后，压滤污泥装袋交承运人送处置厂。化验可能在离站后才发现异常，原袋号也可能已因换装停用。本模块在同一服务、同一把锁与同一 WAL 上提供完整的「封袋 → 换装 → 外运 → 签收/拒收/返抵 → 异常追封 → 隔离回执 → 办结」链路。所有重量均为**正整数千克**（`net_kg` 为 JSON 整数），不涉及分数分摊；血缘只记录「哪一次换装把哪些旧袋的整袋物料混进了哪些新袋」。

### 封袋与换装

- `POST /sludge/bags` `{cycle_id, bag_no, net_kg, note?, receipt?}` — 为**已关闭（closed）**周期登记一个原装袋；`bag_no` 全局唯一、永不复用（含后来停用的旧袋号），同一周期可登记多袋。返回 `bag`（含 `custody`、`lineage`、`events`、`open_reports`）。
- `GET /sludge/bags?cycle_id=&status=active|retired&affected=true`、`GET /sludge/bags/{bag_no}` — 袋清单/详情；旧袋 `status=retired` 仍可查，详情含全部保管事实与血缘。
- `POST /sludge/rebags` `{old_bags:[...], new_bags:[{bag_no,net_kg},...], note?, receipt?}` — 登记一次换装：`old_bags` 是本次彻底混合的**全部整袋**，`new_bags` 是各新袋及净重。校验：旧袋存在且未停用、均在站内保管、均未被未办结报告追封；新袋号从未使用且批内不重复；`Σ new.net_kg == Σ old.net_kg`。**任一项不成立整次不生效**（不产生事件、不建袋、旧袋不停用）。成功后旧袋置 `retired` 并记录 `retired_by_event`，每个旧袋到每个新袋都有方向边（每个新袋都可能含每个投入袋的物料）。
- `GET /sludge/rebags`、`GET /sludge/rebags/{id}` — 换装单（含新旧袋视图、完整 `edges`、总重）。
- `GET /sludge/trace?cycle_id=...` 或 `?bag_no=...` — 只读追溯：沿换装方向 BFS 给出全部现存下游袋（`current_bags`，含每袋 `relationship.path` 逐跳链）与 `reachable_bag_nos`（含途经的停用袋）。

### 外运与交接（保管链）

- `POST /sludge/shipments` `{carrier, plant, bags:[...], note?, receipt?}` — 登记外运单并装车发运：`carrier` 承运人、`plant` 目的处置厂、`bags` 所载袋号。批量校验每袋存在、未停用、当前在站（无活跃保管链）、未被追封；任一不成立整单不生效。成功后每袋追加一条 `load` 事实，保管方为承运人。
- `GET /sludge/shipments?carrier=&plant=`、`GET /sludge/shipments/{id}` — 外运单详情：每袋当前保管状态 `bag_states`、计数 `state_counts`、同车全部 `batches` 与只追加的 `events`（装车/签收/拒收/返抵）。
- `POST /sludge/shipments/{id}/handover` `{items:[{bag, action:"signed"|"rejected", reason?, plant?}], receipt?}` — 一次交接批量登记；一车可分多次交接，**同一请求内可同时有签收与拒收**。每个袋在当前装车链上只能有一个结局：已签收再操作返回 `handover_already_signed`（早先签收事实保留），已拒收再操作返回 `handover_already_rejected`。签收把保管转给 `plant`（实际签收厂，默认外运单目的厂，可用项内 `plant` 覆盖并据实记录）；拒收后保管仍为 `carrier`（状态 `carrier_rejected`）。若签收项对应的袋正被未办结报告覆盖，返回 409 `quarantined_sign_forbidden` 且**整批不生效**（同批中未追封袋的签收也不会落账，需拆成合法批次）。动作也接受 `sign/reject/签收/拒收` 等别名。
- `POST /sludge/shipments/{id}/return` `{bags?:[...], note?, receipt?}` — 处理站确认拒收袋实物返抵；`bags` 省略时默认本单全部处于拒收状态的袋。逐袋校验必须是本单上 `rejected` 状态；成功后追加 `return` 事实，保管回到站内，之后该袋可再次装车（新外运单）或参与换装（仍受追封约束）。
- 另有动作别名：`POST /sludge/seal`、`POST /sludge/rebag`、`POST /sludge/loading`（=`/sludge/load`）、`POST /sludge/handover`（体带 `shipment_id`）、`POST /sludge/return`（体带 `shipment_id`）、`POST/GET /sludge/quarantine/reports`。

### 异常化验追封

- `POST /sludge/reports` `{lab_no, cycle_id? | bag_no?, note?, receipt?}` — 登记异常化验报告；`lab_no` 化验单号唯一；`cycle_id` 与 `bag_no` **恰好指定一个**，袋号可以是已停用的换装旧袋。报告 ID 形如 `report-0001`。
- `GET /sludge/reports?status=open|closed&lab_no=`、`GET /sludge/reports/{id}` — 追封报告视图。未办结报告的清单**实时派生**：
  - 周期来源：该周期全部原装袋（含报告之后登记的）为种子；袋号来源：以该袋为种子；
  - 沿换装有向边求全部可达节点，只列当前仍流通（未停用）的袋，按登记顺序每袋一次，给出 `net_kg` 与 `relationship`（`cycle_original_bag` / `target_bag` / `repacked_descendant`（含 `hops` 与 `path` 换装链）/ `later_original_of_source_cycle`）；
  - 袋号来源还会把其根周期在报告登记**之后**新封的原装袋立即并入（该周期存在未办结报告的通用规则）；
  - 每袋附 `custodian`（holder/state/party/carrier/plant/shipment_id）与 `isolation` 判定：站内 → `station_isolated`（视为就地隔离，已满足）；厂方已签收但无本报告回执 → `awaiting_plant_receipt`；承运人待交接 → `awaiting_rejection`（待厂方拒收）；承运人已拒收 → `awaiting_return`（待站方确认返抵）；
  - `todos` 汇总「还需谁处理哪些袋子」（`plant_reject` / `station_confirm_return` / `plant_isolation_receipt`，含责任方与外运单），`summary` 给出计数，`ready_to_close` 表示是否全部隔离到位。
- `POST /sludge/reports/{id}/isolation-receipts` `{items:[{bag, ack_no?, note?, plant?}], receipt?}` — 对**已由处置厂签收**的受影响袋，由实际签收厂按本报告逐袋回执隔离；`(report, bag)` 凭据唯一，项内 `plant` 若给出必须与该袋签收事实的厂一致。批量同样原子。
- `POST /sludge/reports/{id}/complete` `{release_lab_no, note?, receipt?}` — 办结追封：必须给解除化验单号；当前清单中每袋都须已在站内隔离或已有对应厂方隔离回执，否则 409 `report_not_ready` 并在 `details.pending` 列出未到位袋子与所需动作。成功后置 `closed`，并把**办结时的清单、保管状态与全部隔离凭据冻结进 `snapshot`**；之后查询该报告返回冻结快照（不再随新事实变化）。
- `GET /sludge/overview` — 袋/换装/外运/报告计数与所有未办结报告的摘要和待办。

### 追封规则要点

1. 未办结报告对其范围内的站内袋禁止 `rebags` 与 `shipments`（409 `bag_quarantined`，`details.blocked_bags` 列出报告号/化验单号）；对承运人手上的袋禁止正常签收（必须拒收→返抵）。
2. 同一车未被报告覆盖的袋不受影响，仍可正常签收/交接；批次内只要有一项不成立，整次请求不生效。
3. 报告登记前已被处置厂签收的袋，签收与交接事实原样保留，只需厂方补本报告的隔离回执。
4. 多份报告可覆盖同一袋；拦截与回执按报告独立生效，一份办结（带解除单号与快照）后其余报告继续约束该袋。
5. 所有 `/sludge/*` 写接口都支持顶层 `receipt`：同一回执同内容重放返回首次响应（响应头 `Idempotent-Replay: true`），同一回执用于不同请求体返回 409 `receipt_conflict`；所有写请求与既有接口一样在锁内落 WAL，重启按序重放后事实与待办完整恢复。

curl 全流程见 `examples/sludge_trace_demo.sh`（自动建周期、封袋、换装、装车、混合交接、报告、拦截演示、厂方回执、拒收返抵、办结、回执冲突与重启恢复）。

## 达标出水回用（纸作坊供水，新增业务）

处理站把达标出水登记为可售批次，按「装水口 × 班次」开放供水档，作坊在可提班次范围内申请承诺；调度员当场确认，车辆在装水口分「开装（预留）→ 交车（实提）」两步放行。批次报损后按承诺确认先后（FIFO）尽量保住每笔能兑现的升数；过了末班未提的量冻结为到期欠交。所有升数均为**正整数整数**（请求/报损/上限也接受整数字符串），不涉及分数。本模块与既有业务共用同一把锁、同一套 receipt 幂等与同一 WAL，代码在 `paperstation/water.py`（`WaterLedger` 混入 `Station`），测试见 `tests/test_water.py`，全流程示例见 `examples/water_reuse_demo.sh`。

### 核心口径（一个引擎贯穿确认、查询、报损与开装）

- 两类稀缺资源：**批次库存**（`登记升数 − 累计报损 − 已实提`，开装单按 `max_liters` 占用）与**装水档当班上限**（`cap_liters − 该口该班已实提 − 开装占用`）。
- 每个承诺单按确认序号 `seq` 参与 FIFO 贪心：依次把其未满足需求分配到可行格子 `(批次, 装水口, 班次)`，约束为班次落在 `[start_shift,end_shift]` 且 `shift>=当前班次`（过班额度失效）、水质 `批次等级 >= 需求等级`（`ordinary < high`，高等级可供普通）、批次剩余与档剩余。格子排序为「班次升序 → 兼容等级升序（优先普通批，节省高等级）→ 批次登记序 → 装水口」，保证方案确定。
- 每单派生四量：`delivered_liters`（交车实提事实之和）、`occupied_liters`（在装开装单上限之和）、`arrangeable_liters`（引擎新分配的剩余安排）、`short_liters`（资源不足部分）；过期单另有冻结的 `overdue_liters`。活动单恒等式：`liters = delivered + occupied + arrangeable + short`。
- **确认**用同一引擎对「已有单 + 候选新单」dry-run，要求所有未到期单 `short=0`，否则整次拒绝且不落单。
- **报损**只接受不超过「未被开装占用的库存」的数量；报损本身只累加 `loss_liters`，覆盖方案下次查询时整体重算（不存储易失分配）。
- **开装**先过批次/档硬上限与承诺余量校验，再用「加入这笔虚拟占用」的同一引擎重算；只有每笔承诺的 `coverable_liters` 都不低于开装前（含既有在办占用）才放行，否则 409 `loading_breaks_priority` 并在 `details.violations` 给出每单前后可兑现量。
- **交车**只追加一笔提水事实；库存与额度消耗全部由事实派生，开装占用在单完成后移除，`max−actual` 自动归还。

### 班次与基础数据

- `GET /water/state`（根路径 `GET /water` 同义）— 当前班次（初始为 `1`）、各类计数、登记/报损/已提/占用/欠交总量、`shift_advance_blocked` 与在装单 id。`GET /water/overview` 等价于完整调度总览。
- `GET /water/shifts` — 班次推进事件历史（每次推进记录新生效的到期欠交单）。
- `POST /water/shifts/advance`（别名 `POST /water/shift/advance`）`{shift?（必须=当前+1）, receipt?}` — 推进一班；存在 `open` 开装单时 409 `truck_loading_in_shift`（`details.open_loadings` 列明车辆）。推进时把所有 `end_shift < 新班次` 且未冻结的承诺按 `需求−已提` 生成到期欠交记录（零余量不建）。

### 批次（售水批次）

- `POST /water/batches` `{cycle_id, batch_no, grade:"ordinary"|"high"（也接受 普通/高等级/高级 等别名）, liters:正整数, receipt?}` — 为**已关闭**周期登记批次；`batch_no` 全局唯一。返回 `batch` 视图。
- `GET /water/batches?grade=&cycle_id=`、`GET /water/batches/{batch_no}` — 清单/详情。详情含 `loss_events`、该批全部 `deliveries`，以及 `liters / loss_liters / delivered_liters / reserved_liters / remaining_liters(=登记−报损−已提) / available_liters(=剩余−在装占用)`。
- `POST /water/batches/{batch_no}/loss`（顶层别名 `POST /water/losses`，体带 `batch_no`；`GET /water/losses?batch_no=` 列报损事件）`{liters:正整数, reason?, receipt?}` — 报损；超过可损量 409 `loss_exceeds_unoccupied`（details 给出登记/报损/已提/占用/可损量）。成功响应含 `loss`、更新后的 `batch` 与完整 `dispatch`（可当场看到 FIFO 影响）。

### 装水口班次档（装水档）

- `POST /water/loading-slots`（别名 `POST /water/slots`）`{point_id（或 bay_id）, shift:正整数, batch_no, cap_liters:正整数, receipt?}` — 登记「某装水口某班供某批、上限若干升」；`(point_id,shift)` 唯一（重复 409 `loading_slot_exists`），`shift < current_shift` 报 409 `shift_in_past`，批次须存在。
- `GET /water/loading-slots?point_id=&shift=&batch_no=`（别名 `/water/slots`）、`GET /water/loading-slots/{point_id}`（或 `/water/points/{point_id}`）— 档清单/某口全部班次；每个档视图含 `delivered_liters / reserved_liters / remaining_cap_liters` 与批次等级。

### 作坊承诺单

- `POST /water/commitments`（别名 `POST /water/requests`）`{workshop（须为已建作坊）, grade, liters:正整数, start_shift, end_shift（含两端、start<=end、end>=当前班）, receipt?}` — 确认新承诺；资源不足（含任一既有未到期单不能足量）返回 409 `commitment_not_fully_coverable`，`details.candidate` 与 `details.uncovered_commitments` 给出缺口与各自安排。成功返回 `commitment`（含四量、`arrangement` 剩余安排、`loadings`、`deliveries`）。
- `GET /water/commitments?workshop=&status=active|expired`（别名 `/water/requests`）、`GET /water/commitments/{id}` — 逐单查询。

### 调度总览与剩余安排

- `GET /water/dispatch`（别名 `GET /water/report`，支持 `?workshop=&status=`）— 返回：
  - `current_shift`、`summary`（各列合计、安排行数/升数、在装车辆数）；
  - `commitments[]`：按确认顺序逐单给出 `status`、`liters`、窗口、`delivered_liters`、`occupied_liters`、`arrangeable_liters`、`short_liters`、`overdue_liters` 与本单 `arrangement[]`；
  - `arrangement[]`：全局**剩余提水安排**，每行 `{commitment_id, workshop, batch_no, batch_grade(_label), point_id, shift, cap_liters, liters}`，即「哪笔承诺、哪个批次、哪个装水口、哪个班次、多少升」；
  - `batches[]`、`loading_slots[]`、`open_loadings[]`、`shift_events[]` 供调度员核对资源与在途车辆。

### 实际提水（两步）

- `POST /water/loadings` `{commitment_id, point_id, max_liters:正整数, receipt?}` — **开装**。校验：承诺未过期且当前班在窗口内；该口当前班有档位且批次等级满足；`本车上限 + 该单既有在装 <= 需求−已提`；`max` 不超过批次 `available_liters` 与档 `remaining_cap_liters`；最后通过 FIFO 保全校验。成功返回 `loading`（id 形如 `water-loading-0001`，状态 `open`，快照 `batch_no/shift`）、更新后的 `commitment/slot/batch`。
- `GET /water/loadings?status=open|completed&commitment_id=&point_id=`、`GET /water/loadings/{id}` — 开装单查询（含交车事实）。
- `POST /water/loadings/{id}/complete`（别名 `.../deliver`；顶层 `POST /water/deliveries` 体带 `loading_id`）`{actual_liters:非负整数（可 0）, receipt?}` — **交车**：仅 `open` 单可交一次（重复交车 409 `loading_not_open`），`actual <= max_liters`（否则 409 `actual_exceeds_max`）。追加 `water-delivery-*` 单笔提水事实并把开装单置 `completed`；实提才正式消耗批次库存与当班额度，未提部分随占用释放归还。
- `GET /water/deliveries?commitment_id=&batch_no=&loading_id=&workshop=&point_id=&shift=`、`GET /water/deliveries/{id}` — 单笔提水事实可查（只追加、永不改写）。

所有 `/water/*` 写接口都支持顶层 `receipt`：同一回执同内容重放返回首次响应（响应头 `Idempotent-Replay: true`），同回执不同内容 409 `receipt_conflict`；写请求与既有接口一样在锁内落 WAL，重启按序重放后，已开装未交车的单仍是 `open`，可直接调 complete 继续办理。

### 快速 curl 示例

```bash
# 前置：建作坊、建并关闭周期（略，见 examples/water_reuse_demo.sh）
curl -s -X POST localhost:8080/water/batches -d '{
  "cycle_id":"cyc-1","batch_no":"W-001","grade":"ordinary","liters":1000}'
curl -s -X POST localhost:8080/water/loading-slots -d '{
  "point_id":"bay-1","shift":1,"batch_no":"W-001","cap_liters":600}'
curl -s -X POST localhost:8080/water/commitments -d '{
  "workshop":"A","grade":"ordinary","liters":600,"start_shift":1,"end_shift":3}'
curl -s localhost:8080/water/dispatch                 # 逐单四量 + 剩余安排
# 开装 500 -> 交车实提 480
LID=$(curl -s -X POST localhost:8080/water/loadings -d '{
  "commitment_id":"water-commitment-0001","point_id":"bay-1","max_liters":500}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["loading"]["id"])')
curl -s -X POST localhost:8080/water/loadings/$LID/complete -d '{"actual_liters":480}'
# 报损 200 后看 FIFO 结果；推进班次；重启后继续交在装车
curl -s -X POST localhost:8080/water/batches/W-001/loss -d '{"liters":200}'
curl -s -X POST localhost:8080/water/shifts/advance -d '{}'
```

`bash examples/water_reuse_demo.sh` 会自动起停带 WAL 的服务并演示：双作坊三承诺确认与安排、开装占用、推进拦截、480/200/100/120/200 各笔交车、报损后 C1 优先保供与 C2 短缺、300L 违规开装被 `loading_breaks_priority` 拦截并给出前后可兑现量、过班冻结 100L 到期欠交、高等级批顶替普通需求、补新批次不改写欠交、杀进程重启后在装单 `water-loading-0005` 仍可交车且回执重放不重复记账。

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
