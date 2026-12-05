#!/usr/bin/env bash
# 污泥追封（异常化验 -> 追溯实物/保管方/待办 -> 拒收返抵/厂方隔离回执 -> 办结）
# 本地全流程示例：封袋 -> 换装 -> 外运 -> 签收/拒收 -> 异常报告 -> 隔离回执/返抵 -> 办结 -> 重启恢复
#
# 用法:
#   bash examples/sludge_trace_demo.sh
#   PORT=18094 STATE=/tmp/sludge.journal bash examples/sludge_trace_demo.sh
#
# 需要 curl 与 python3（仅标准库）。脚本结束后会停掉自己启动的服务。

set -euo pipefail

PORT="${PORT:-18093}"
HOST="127.0.0.1"
BASE="http://${HOST}:${PORT}"
STATE="${STATE:-/tmp/paperstation-sludge-demo.journal}"
WORKDIR="$(mktemp -d)"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

rm -f "$STATE"
python3 -m paperstation --host "$HOST" --port "$PORT" --state-file "$STATE" \
    >"$WORKDIR/server.log" 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 50); do
    curl -s "$BASE/sludge/overview" >/dev/null 2>&1 && break
    sleep 0.1
done

jq_get() { python3 -c "import sys,json; d=json.load(sys.stdin); print(eval(\"d$1\"))"; }
say() { printf '\n=== %s ===\n' "$1"; }

say "1. 建一个已关闭的处理周期（封袋只接受 closed 周期）"
curl -s -X POST "$BASE/cycles" \
    -d '{"id":"cyc-sludge","month":"2026-12","volume_capacity":"10000","load_capacity":"1000"}' >/dev/null
curl -s -X POST "$BASE/cycles/cyc-sludge/open"  -d '{}' >/dev/null
curl -s -X POST "$BASE/cycles/cyc-sludge/close" -d '{}' >/dev/null

say "2. 周期结束后压滤污泥装袋：唯一袋号 + 正整数净重(kg)，同周期可多袋"
curl -s -X POST "$BASE/sludge/bags" \
    -d '{"cycle_id":"cyc-sludge","bag_no":"BAG-01","net_kg":120,"receipt":"seal-01"}' \
    | jq_get "['bag']['bag_no']"
curl -s -X POST "$BASE/sludge/bags" \
    -d '{"cycle_id":"cyc-sludge","bag_no":"BAG-02","net_kg":80}' >/dev/null
echo "已封袋 BAG-01=120kg, BAG-02=80kg（共 200kg）"

say "3. 站内整袋彻底混合后重新分装：一次换装登记全部旧袋与各新袋净重，总重相等"
REBAG=$(curl -s -X POST "$BASE/sludge/rebags" -d '{
  "old_bags": ["BAG-01", "BAG-02"],
  "new_bags": [{"bag_no":"BAG-A","net_kg":90}, {"bag_no":"BAG-B","net_kg":80}, {"bag_no":"BAG-C","net_kg":30}],
  "receipt": "rebag-01"}')
echo "$REBAG" | jq_get "['rebag']['id']"
echo "新旧总重: $(echo "$REBAG" | jq_get "['rebag']['old_total_kg']") == $(echo "$REBAG" | jq_get "['rebag']['new_total_kg']")"
echo "每个新袋都同时挂在两个旧袋的换装边上（完整二分血缘）"

say "4. 外运单：承运人 + 目的处置厂 + 所载袋号；发运后由承运人保管"
SHIP=$(curl -s -X POST "$BASE/sludge/shipments" -d '{
  "carrier": "顺达运输", "plant": "绿源处置厂",
  "bags": ["BAG-A", "BAG-B", "BAG-C"], "receipt": "ship-01"}')
SID=$(echo "$SHIP" | jq_get "['shipment']['id']")
echo "外运单 $SID: 顺达运输 -> 绿源处置厂, 袋 BAG-A/BAG-B/BAG-C"

say "5. 同一次交接可同时有签收与拒收；BAG-C 仍在承运人手上待交接（支持分次）"
curl -s -X POST "$BASE/sludge/shipments/$SID/handover" -d '{
  "items": [
    {"bag": "BAG-A", "action": "signed"},
    {"bag": "BAG-B", "action": "rejected", "reason": "袋面污染、标签不清"}
  ], "receipt": "handover-01"}' \
  | jq_get "['shipment']['state_counts']"
echo "BAG-A 已由绿源处置厂签收（保管转厂方，签收事实永久保留）"
echo "BAG-B 被拒收，仍由顺达运输保管；BAG-C 待目的厂交接"

say "6. 化验离站后才出异常：凭化验单号 + 旧袋号 BAG-01（已因换装停用）登记追封"
REPORT=$(curl -s -X POST "$BASE/sludge/reports" -d '{
  "lab_no": "LAB-2026-0001", "bag_no": "BAG-01",
  "note": "复检指标异常", "receipt": "report-01"}')
RID=$(echo "$REPORT" | jq_get "['report']['id']")
echo "追封报告 $RID (化验单号 LAB-2026-0001)"
echo "$REPORT" | python3 -c "
import sys, json
r = json.load(sys.stdin)['report']
print('  涵盖现存实物（每袋一次）:')
for b in r['affected_bags']:
    c, i, rel = b['custodian'], b['isolation'], b['relationship']
    print('    - %s %skg 关系=%s 保管=%s/%s 隔离=%s' % (
        b['bag_no'], b['net_kg'], rel['relation'], c['holder'], c['state'], i['status']))
print('  仍须办的交接:')
for t in r['todos']:
    print('    - %s: %s（责任方 %s）' % (t['action'], t['bag_no'], t.get('required_by')))
"

say "7. 承运人手上的追封袋 BAG-C 不得正常签收：整批拒绝（409 quarantined_sign_forbidden）"
CODE=$(curl -s -o "$WORKDIR/err.json" -w '%{http_code}' -X POST \
  "$BASE/sludge/shipments/$SID/handover" \
  -d '{"items":[{"bag":"BAG-C","action":"signed"}],"receipt":"handover-bad"}' || true)
echo "HTTP $CODE; 错误码: $(python3 -c "import json;print(json.load(open('$WORKDIR/err.json'))['error']['code'])")"

say "8. 已签收的 BAG-A 保留签收记录，由实际签收厂为这份报告逐袋回执隔离"
curl -s -X POST "$BASE/sludge/reports/$RID/isolation-receipts" -d '{
  "items": [{"bag": "BAG-A", "ack_no": "ISO-LAB-0001-A", "plant": "绿源处置厂"}],
  "receipt": "iso-01"}' | jq_get "['isolation_receipts'][0]['ack_no']"

say "9. 其余在承运人手上的追封袋走拒收返抵：先拒收 BAG-C，再确认 BAG-B/BAG-C 返抵"
curl -s -X POST "$BASE/sludge/shipments/$SID/handover" -d '{
  "items": [{"bag": "BAG-C", "action": "rejected", "reason": "追封要求拒收"}],
  "receipt": "handover-02"}' >/dev/null
curl -s -X POST "$BASE/sludge/shipments/$SID/return" \
  -d '{"bags": ["BAG-B", "BAG-C"], "note": "实物返站", "receipt": "return-01"}' \
  | jq_get "['shipment']['state_counts']['returned']"
echo "BAG-B/BAG-C 返抵后在站内视为就地隔离"

say "10. 全部涉及袋子均已隔离：凭解除化验单号办结追封，冻结办结清单与凭据"
curl -s -X POST "$BASE/sludge/reports/$RID/complete" -d '{
  "release_lab_no": "REL-2026-0001", "note": "复测合格，解除追封", "receipt": "close-01"}' \
  | python3 -c '
import sys, json
r = json.load(sys.stdin)["report"]
print("  办结状态:", r["status"], "解除单号:", r["release_lab_no"])
print("  办结清单袋数:", len(r["snapshot"]["bags"]),
      "隔离凭据:", [a["ack_no"] for a in r["snapshot"]["isolation_receipts"]])
'

say "11. 幂等回执：同一 receipt 同内容重放返回首次结果；同号不同内容 409"
curl -s -o /dev/null -w '  重放办结请求 HTTP %{http_code}（返回首次办结结果）\n' \
  -X POST "$BASE/sludge/reports/$RID/complete" \
  -d '{"release_lab_no": "REL-2026-0001", "note": "复测合格，解除追封", "receipt": "close-01"}'
curl -s -o "$WORKDIR/conflict.json" -w '  同 receipt 不同内容 HTTP %{http_code}\n' \
  -X POST "$BASE/sludge/reports/$RID/complete" \
  -d '{"release_lab_no": "OTHER", "receipt": "close-01"}'
python3 -c "import json;print('  冲突错误码:', json.load(open('$WORKDIR/conflict.json'))['error']['code'])"

say "12. 重启进程：封袋/换装/外运/交接/报告/回执/办结全部从 WAL 恢复"
kill "$SERVER_PID"; wait "$SERVER_PID" 2>/dev/null || true
python3 -m paperstation --host "$HOST" --port "$PORT" --state-file "$STATE" \
    >"$WORKDIR/server2.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do
    curl -s "$BASE/sludge/overview" >/dev/null 2>&1 && break
    sleep 0.1
done
curl -s "$BASE/sludge/reports/$RID" | python3 -c '
import sys, json
r = json.load(sys.stdin)["report"]
print("  重启后报告状态:", r["status"], "| 解除单号:", r["release_lab_no"],
      "| 冻结清单:", len(r["snapshot"]["bags"]), "袋")
'
curl -s "$BASE/sludge/bags/BAG-01" | python3 -c '
import sys, json
b = json.load(sys.stdin)["bag"]
print("  旧袋 BAG-01 仍可查: status =", b["status"], "| 换装事件 =", b["retired_by_event"],
      "| 下游新袋 =", [c["output_bag"] for c in b["lineage"]["children"]])
'
head -3 "$WORKDIR/server2.log"

say "完成。WAL 日志: $STATE"
