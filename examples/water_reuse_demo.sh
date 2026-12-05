#!/usr/bin/env bash
# 达标出水供纸作坊回用：批次登记 -> 装水口班次档 -> 作坊承诺确认 -> 开装/交车
# -> 报损后 FIFO 保承诺 -> 优先级拦截 -> 过班到期欠交 -> 高等级顶替普通需求
# -> 补库存不改写 -> 重启续办已开装的车
#
# 本地全流程示例（仅需 curl 与 python3，服务仅用标准库）。
# 用法:
#   bash examples/water_reuse_demo.sh
#   PORT=18096 STATE=/tmp/water.journal bash examples/water_reuse_demo.sh
#
# 脚本结束后会停掉自己启动的服务；WAL 保留在 $STATE 可自行重启查看。

set -euo pipefail

PORT="${PORT:-18095}"
HOST="127.0.0.1"
BASE="http://${HOST}:${PORT}"
STATE="${STATE:-/tmp/paperstation-water-demo.journal}"
WORKDIR="$(mktemp -d)"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

rm -f "$STATE"
python3 -m paperstation --host "$HOST" --port "$PORT" --state-file "$STATE" \
    >"$WORKDIR/server.log" 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 50); do
    curl -s "$BASE/water/state" >/dev/null 2>&1 && break
    sleep 0.1
done

jq_get() { python3 -c "import sys,json; d=json.load(sys.stdin); print(eval(\"d$1\"))"; }
say() { printf '\n=== %s ===\n' "$1"; }

print_dispatch() {
    curl -s "$BASE/water/dispatch" | python3 -c "
import sys, json
r = json.load(sys.stdin)
print('  当前班次:', r['current_shift'])
for c in r['commitments']:
    print('   ', c['id'], c['workshop'], c['grade_label'], '需求', c['liters'],
          '窗口', str(c['start_shift']) + '-' + str(c['end_shift']), c['status'],
          '| 已提', c['delivered_liters'], '装水中占用', c['occupied_liters'],
          '还能安排', c['arrangeable_liters'], '短缺', c['short_liters'],
          '到期欠交', c['overdue_liters'])
for line in r['arrangement']:
    print('       剩余安排:', line['batch_no'], '|', line['batch_grade_label'],
          '| 装水口', line['point_id'], '| 班次', line['shift'], '|', line['liters'], 'L')
for l in r['open_loadings']:
    print('       在装卡车:', l['id'], '承诺', l['commitment_id'],
          l['point_id'], '班次', l['shift'], '上限', l['max_liters'], 'L')
"
}

say "1. 建两个纸作坊；为一个已关闭处理周期登记实测可售批次（批号/水质/正整数升）"
curl -s -X POST "$BASE/workshops" -d '{"id":"PAPER-A","name":"清泉纸作坊"}' >/dev/null
curl -s -X POST "$BASE/workshops" -d '{"id":"PAPER-B","name":"再造纸坊"}' >/dev/null
curl -s -X POST "$BASE/cycles" \
    -d '{"id":"cyc-water","month":"2026-12","volume_capacity":"100000","load_capacity":"10000"}' >/dev/null
curl -s -X POST "$BASE/cycles/cyc-water/open"  -d '{}' >/dev/null
curl -s -X POST "$BASE/cycles/cyc-water/close" -d '{}' >/dev/null
curl -s -X POST "$BASE/water/batches" -d '{
  "cycle_id":"cyc-water","batch_no":"W-ORD-01","grade":"ordinary","liters":1000,
  "receipt":"batch-ord"}' | jq_get "['batch']['batch_no']"
echo "W-ORD-01 = 普通水 1000L（只有 closed 周期才能登记批次）"

say "2. 登记装水档：每个装水口的一个班次指定一个批次和当班上限；同批可跨口跨班"
curl -s -X POST "$BASE/water/loading-slots" -d '{
  "point_id":"bay-1","shift":1,"batch_no":"W-ORD-01","cap_liters":600,"receipt":"slot-b1s1"}' >/dev/null
curl -s -X POST "$BASE/water/loading-slots" -d '{
  "point_id":"bay-3","shift":1,"batch_no":"W-ORD-01","cap_liters":400,"receipt":"slot-b3s1"}' >/dev/null
curl -s -X POST "$BASE/water/loading-slots" -d '{
  "point_id":"bay-1","shift":2,"batch_no":"W-ORD-01","cap_liters":600}' >/dev/null
curl -s -X POST "$BASE/water/loading-slots" -d '{
  "point_id":"bay-1","shift":3,"batch_no":"W-ORD-01","cap_liters":400}' >/dev/null
echo "班次1: bay-1 上限600 / bay-3 上限400（均供 W-ORD-01）；班次2、3 各有 bay-1 档"

say "3. 作坊按可提班次范围申请；调度员当场确认（新单与所有未到期承诺都须足量兑现）"
C1=$(curl -s -X POST "$BASE/water/commitments" -d '{
  "workshop":"PAPER-A","grade":"ordinary","liters":600,
  "start_shift":1,"end_shift":3,"receipt":"req-c1"}' | jq_get "['commitment']['id']")
C2=$(curl -s -X POST "$BASE/water/commitments" -d '{
  "workshop":"PAPER-B","grade":"ordinary","liters":300,
  "start_shift":1,"end_shift":2,"receipt":"req-c2"}' | jq_get "['commitment']['id']")
echo "C1=$C1 清泉 普通600L 可提班次1-3（确认顺序第1）"
echo "C2=$C2 再造 普通300L 可提班次1-2（确认顺序第2）"
print_dispatch

say "4. 开装第一步：C1 的车在 bay-1 当前班次(1)申请最多 500L，同时留住批次库存与本班额度"
OPEN1=$(curl -s -X POST "$BASE/water/loadings" -d "{
  \"commitment_id\":\"$C1\",\"point_id\":\"bay-1\",\"max_liters\":500,
  \"receipt\":\"open-c1\"}")
L1=$(echo "$OPEN1" | jq_get "['loading']['id']")
echo "开装单 $L1 放行；C1 装水中占用=$(echo "$OPEN1" | jq_get "['commitment']['occupied_liters']")L，" \
     "还能安排=$(echo "$OPEN1" | jq_get "['commitment']['arrangeable_liters']")L"

say "5. 本班仍有车在装水，推进班次被拒绝（409 truck_loading_in_shift）"
CODE=$(curl -s -o "$WORKDIR/advance-err.json" -w '%{http_code}' -X POST \
  "$BASE/water/shifts/advance" -d '{"receipt":"adv-too-early"}' || true)
echo "HTTP $CODE；错误码: $(python3 -c "import json;print(json.load(open('$WORKDIR/advance-err.json'))['error']['code'])")"

say "6. 交车第二步：登记本车实提 480L（允许为零、不得超过开装上限；未提的 20L 归还）"
DONE1=$(curl -s -X POST "$BASE/water/loadings/$L1/complete" -d '{
  "actual_liters":480,"receipt":"done-c1"}')
echo "实提=$(echo "$DONE1" | jq_get "['delivery']['liters']")L；C1 已提=$(echo "$DONE1" | jq_get "['commitment']['delivered_liters']")L，" \
     "还能安排=$(echo "$DONE1" | jq_get "['commitment']['arrangeable_liters']")L"

say "7. W-ORD-01 报损 200L（据实只扣未被装水口占用的库存）；短缺按确认先后 FIFO 保每笔"
curl -s -X POST "$BASE/water/batches/W-ORD-01/loss" -d '{
  "liters":200,"reason":"管路渗漏+抽检不合格报损","receipt":"loss-ord1"}' >/dev/null
echo "报损后逐单视图：C1（先确认）剩余 120L 仍保住；C2 只保住 200L，短缺 100L"
print_dispatch

say "8. C2 想在 bay-3 一次开 300L（超过 FIFO 为其保住的 200L）：开装前保全校验拒绝"
CODE=$(curl -s -o "$WORKDIR/open-blocked.json" -w '%{http_code}' -X POST "$BASE/water/loadings" -d "{
  \"commitment_id\":\"$C2\",\"point_id\":\"bay-3\",\"max_liters\":300,
  \"receipt\":\"open-c2-bad\"}" || true)
echo "HTTP $CODE；错误码: $(python3 -c "import json;print(json.load(open('$WORKDIR/open-blocked.json'))['error']['code'])")"
python3 -c "
import json
e = json.load(open('$WORKDIR/open-blocked.json'))['error']
for v in e['details']['violations']:
    print('  拦截：', v['commitment_id'], '开装前可兑现', v['before_coverable_liters'],
          'L -> 若放行后仅', v['after_coverable_liters'], 'L（会损害更早承诺', v['lost_liters'], 'L）')
"
echo "改为按 FIFO 保住的 200L 开装并交车实提 200L："
L2=$(curl -s -X POST "$BASE/water/loadings" -d "{
  \"commitment_id\":\"$C2\",\"point_id\":\"bay-3\",\"max_liters\":200,
  \"receipt\":\"open-c2\"}" | jq_get "['loading']['id']")
curl -s -X POST "$BASE/water/loadings/$L2/complete" -d '{
  "actual_liters":200,"receipt":"done-c2"}' >/dev/null
echo "C2 累计已提 200L，仍短缺 100L"

say "9. 无在装车辆，班次 1 -> 2；再推进 2 -> 3：C2 过了末班仍欠 100L，冻结为到期欠交"
echo "推进到班次 $(curl -s -X POST "$BASE/water/shifts/advance" -d '{"receipt":"adv-1-2"}' | jq_get "['current_shift']")"
ADV2=$(curl -s -X POST "$BASE/water/shifts/advance" -d '{"receipt":"adv-2-3"}')
echo "推进到班次 $(echo "$ADV2" | jq_get "['current_shift']")；本次到期欠交: $(echo "$ADV2" | python3 -c 'import sys,json; print([(o["commitment_id"], o["liters"], "L") for o in json.load(sys.stdin)["overdue"]])')"
print_dispatch

say "10. 高等级水可供应普通需求：登记 W-HIGH-01=200L 与 bay-2 班次3 档，C3 普通100L 由高等级批兑现"
curl -s -X POST "$BASE/water/batches" -d '{
  "cycle_id":"cyc-water","batch_no":"W-HIGH-01","grade":"high","liters":200,
  "receipt":"batch-high"}' >/dev/null
curl -s -X POST "$BASE/water/loading-slots" -d '{
  "point_id":"bay-2","shift":3,"batch_no":"W-HIGH-01","cap_liters":200}' >/dev/null
C3=$(curl -s -X POST "$BASE/water/commitments" -d '{
  "workshop":"PAPER-A","grade":"ordinary","liters":100,
  "start_shift":3,"end_shift":3,"receipt":"req-c3"}' | jq_get "['commitment']['id']")
curl -s "$BASE/water/commitments/$C3" | python3 -c "
import sys, json
c = json.load(sys.stdin)['commitment']
print('  C3=', c['id'], '要求', c['grade_label'], c['liters'], 'L；剩余安排:',
      [(l['batch_no'], l['batch_grade_label'], l['point_id'], l['shift'], l['liters']) for l in c['arrangement']])
"
L3=$(curl -s -X POST "$BASE/water/loadings" -d "{
  \"commitment_id\":\"$C3\",\"point_id\":\"bay-2\",\"max_liters\":100,
  \"receipt\":\"open-c3\"}" | jq_get "['loading']['id']")
curl -s -X POST "$BASE/water/loadings/$L3/complete" -d '{
  "actual_liters":100,"receipt":"done-c3"}' >/dev/null
echo "C3 已从高等级批 W-HIGH-01 实提 100L（普通需求被高等级满足）"

say "11. 后续补库存 W-ORD-02=500L + bay-9 班次3 档；C2 的到期欠交仍为 100L，不改写"
curl -s -X POST "$BASE/water/batches" -d '{
  "cycle_id":"cyc-water","batch_no":"W-ORD-02","grade":"ordinary","liters":500,
  "receipt":"batch-ord2"}' >/dev/null
curl -s -X POST "$BASE/water/loading-slots" -d '{
  "point_id":"bay-9","shift":3,"batch_no":"W-ORD-02","cap_liters":500}' >/dev/null
curl -s "$BASE/water/commitments/$C2" | python3 -c "
import sys, json
c = json.load(sys.stdin)['commitment']
print('  C2 状态:', c['status'], '| 到期欠交冻结:', c['overdue_liters'],
      'L | 还能安排:', c['arrangeable_liters'], 'L（新库存不冲抵过期欠交）')
"

say "12. C1 剩余 120L 在班次3 的 bay-1 档开装并交清；再用新批次建 C4 并开装，故意保留在装状态后重启"
L1B=$(curl -s -X POST "$BASE/water/loadings" -d "{
  \"commitment_id\":\"$C1\",\"point_id\":\"bay-1\",\"max_liters\":120,
  \"receipt\":\"open-c1b\"}" | jq_get "['loading']['id']")
curl -s -X POST "$BASE/water/loadings/$L1B/complete" -d '{
  "actual_liters":120,"receipt":"done-c1b"}' >/dev/null
echo "C1 累计已提 600L，承诺结清（L1B=$L1B）"
C4=$(curl -s -X POST "$BASE/water/commitments" -d '{
  "workshop":"PAPER-A","grade":"ordinary","liters":200,
  "start_shift":3,"end_shift":3,"receipt":"req-c4"}' | jq_get "['commitment']['id']")
L4=$(curl -s -X POST "$BASE/water/loadings" -d "{
  \"commitment_id\":\"$C4\",\"point_id\":\"bay-9\",\"max_liters\":200,
  \"receipt\":\"open-c4\"}" | jq_get "['loading']['id']")
echo "新承诺 $C4 的开装单 $L4 在 bay-9 上限 200L，状态 open（跨重启保留）"

say "13. 重启进程：批次/档位/承诺/报损/提水事实/在装开装单全部从 WAL 恢复"
kill "$SERVER_PID"; wait "$SERVER_PID" 2>/dev/null || true
python3 -m paperstation --host "$HOST" --port "$PORT" --state-file "$STATE" \
    >"$WORKDIR/server2.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do
    curl -s "$BASE/water/state" >/dev/null 2>&1 && break
    sleep 0.1
done
curl -s "$BASE/water/loadings?status=open" | python3 -c "
import sys, json
ls = json.load(sys.stdin)['loadings']
print('  重启后在装开装单:', [(l['id'], l['commitment_id'], l['point_id'], l['max_liters']) for l in ls])
assert any(l['id'] == '$L4' for l in ls), 'open loading did not survive restart'
"

say "14. 重启后继续办理已开装的车：交车实提 200L；同一 receipt 重放不重复消耗"
curl -s -o "$WORKDIR/done-c4.json" -X POST \
  "$BASE/water/loadings/$L4/complete" -d '{"actual_liters":200,"receipt":"done-c4"}' >/dev/null
curl -s -D "$WORKDIR/replay2.headers" -o "$WORKDIR/done-c4-replay.json" -X POST \
  "$BASE/water/loadings/$L4/complete" -d '{"actual_liters":200,"receipt":"done-c4"}' >/dev/null
grep -qi 'Idempotent-Replay: true' "$WORKDIR/replay2.headers" \
    && echo "  同 receipt 重放响应头 Idempotent-Replay: true，返回首次交车结果"
python3 -c "
import json
d = json.load(open('$WORKDIR/done-c4.json'))
print('  交车事实:', d['delivery']['id'], '实提', d['delivery']['liters'], 'L；开装单状态:', d['loading']['status'])
c = d['commitment']
print('  C4:', c['status'], '已提', c['delivered_liters'], '还能安排', c['arrangeable_liters'])
"

say "15. 最终调度查询与批次/提水事实核对"
print_dispatch
echo "批次剩余量（剩余=登记-报损-实提）:"
for B in W-ORD-01 W-HIGH-01 W-ORD-02; do
    curl -s "$BASE/water/batches/$B" | python3 -c "
import sys, json
b = json.load(sys.stdin)['batch']
print('  ', b['batch_no'], b['grade_label'], '登记', b['liters'],
      '| 报损', b['loss_liters'], '| 已提', b['delivered_liters'],
      '| 在装占用', b['reserved_liters'], '| 剩余', b['remaining_liters'], 'L')
"
done
echo "单笔提水事实共 $(curl -s "$BASE/water/deliveries" | python3 -c 'import sys,json; print(len(json.load(sys.stdin)["deliveries"]))') 笔；" \
     "承诺单共 $(curl -s "$BASE/water/commitments" | python3 -c 'import sys,json; print(len(json.load(sys.stdin)["commitments"]))') 单"
echo "WAL 日志: $STATE"
echo "完成。可继续查询，或用同一 STATE 再次重启: python3 -m paperstation --state-file $STATE --port $PORT"
