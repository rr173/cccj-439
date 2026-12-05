#!/usr/bin/env bash
# 本地对账示例：计量 -> 费率 -> 账单 -> 银行来款/冲正 -> 更正补差 -> 重启恢复
#
# 用法:
#   bash examples/reconciliation_demo.sh            # 临时端口，数据落 /tmp
#   PORT=9090 STATE=/tmp/ps.journal bash examples/reconciliation_demo.sh
#
# 需要 curl 与 python3（仅标准库）。脚本结束后会停掉自己启动的服务。

set -euo pipefail

PORT="${PORT:-18099}"
HOST="127.0.0.1"
BASE="http://${HOST}:${PORT}"
STATE="${STATE:-/tmp/paperstation-demo.journal}"
WORKDIR="$(mktemp -d)"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

rm -f "$STATE"
python3 -m paperstation --host "$HOST" --port "$PORT" --state-file "$STATE" \
    >"$WORKDIR/server.log" 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT

# 等待端口就绪
for _ in $(seq 1 50); do
    curl -s "$BASE/finance/tariffs" >/dev/null 2>&1 && break
    sleep 0.1
done

jq_get() { python3 -c "import sys,json; d=json.load(sys.stdin); print(eval(\"d$1\"))"; }
say() { printf '\n=== %s ===\n' "$1"; }

say "1. 基础档案与两个处理月"
curl -s -X POST "$BASE/workshops" -d '{"id":"A","name":"甲作坊"}' >/dev/null
curl -s -X POST "$BASE/workshops" -d '{"id":"B","name":"乙作坊"}' >/dev/null
for m in 2026-11 2026-12; do
    curl -s -X PUT  "$BASE/workshops/A/quota" -d "{\"month\":\"$m\",\"load_limit\":\"1000\"}" >/dev/null
    curl -s -X PUT  "$BASE/workshops/B/quota" -d "{\"month\":\"$m\",\"load_limit\":\"1000\"}" >/dev/null
done
curl -s -X POST "$BASE/cycles" -d '{"id":"c11","month":"2026-11","volume_capacity":"10000","load_capacity":"1000"}' >/dev/null
curl -s -X POST "$BASE/cycles" -d '{"id":"c12","month":"2026-12","volume_capacity":"10000","load_capacity":"1000"}' >/dev/null

say "2. 11 月：甲厂直入池 10 负荷；乙厂经槽混合抽走"
I_A1=$(curl -s -X POST "$BASE/intakes" -d '{"workshop":"A","volume":"100","load":"10"}' | jq_get "['intake']['id']")
curl -s -X POST "$BASE/intakes/$I_A1/verify" -d '{"volume":"100","load":"10"}' >/dev/null
curl -s -X POST "$BASE/intakes/$I_A1/feed"   -d '{"cycle_id":"c11"}' >/dev/null
I_B1=$(curl -s -X POST "$BASE/intakes" -d '{"workshop":"B","volume":"300","load":"30"}' | jq_get "['intake']['id']")
curl -s -X POST "$BASE/intakes/$I_B1/verify" -d '{"volume":"300","load":"30"}' >/dev/null
curl -s -X POST "$BASE/intakes/$I_B1/stage"  -d '{"slot_id":"slot-1"}' >/dev/null
curl -s -X POST "$BASE/withdrawals" -d '{"slot_id":"slot-1","cycle_id":"c11","volume":"200"}' >/dev/null
curl -s -X POST "$BASE/cycles/c11/open"  -d '{}' >/dev/null
curl -s -X POST "$BASE/cycles/c11/close" -d '{}' >/dev/null

say "3. 设 11 月费率（门槛 5，内 100 分/负荷，超 300 分/负荷）并签发账单"
curl -s -X PUT "$BASE/finance/tariffs" \
    -d '{"month":"2026-11","threshold":"5","in_rate":"100","over_rate":"300"}' >/dev/null
BILL11=$(curl -s -X POST "$BASE/finance/bills" -d '{"month":"2026-11"}')
echo "$BILL11" | python3 -m json.tool | grep -E '"id"|workshop|billable_load|"cents"' | head -20
BILL11_ID=$(echo "$BILL11" | jq_get "['bill']['id']")

say "4. 银行来款：一笔限定 11 月、一笔通用；通用款按最早欠费月抵扣"
curl -s -X POST "$BASE/bank/payments" \
    -d '{"bank_serial":"BK-1101","workshop":"A","amount_cents":1000,"month":"2026-11"}' >/dev/null
curl -s -X POST "$BASE/bank/payments" \
    -d '{"bank_serial":"BK-1102","workshop":"A","amount_cents":5000}' >/dev/null
curl -s "$BASE/finance/accounts/A" | python3 -m json.tool | grep -E 'month|receivable|allocated|due|bank_serial|available'

say "5. 12 月再出一单，验证通用款从最早欠费月开始的 FIFO 抵扣"
I_A2=$(curl -s -X POST "$BASE/intakes" -d '{"workshop":"A","volume":"100","load":"10"}' | jq_get "['intake']['id']")
curl -s -X POST "$BASE/intakes/$I_A2/verify" -d '{"volume":"100","load":"10"}' >/dev/null
curl -s -X POST "$BASE/intakes/$I_A2/feed"   -d '{"cycle_id":"c12"}' >/dev/null
curl -s -X POST "$BASE/cycles/c12/open"  -d '{}' >/dev/null
curl -s -X POST "$BASE/cycles/c12/close" -d '{}' >/dev/null
curl -s -X PUT "$BASE/finance/tariffs" \
    -d '{"month":"2026-12","threshold":"5","in_rate":"100","over_rate":"300"}' >/dev/null
curl -s -X POST "$BASE/finance/bills" -d '{"month":"2026-12"}' >/dev/null
curl -s "$BASE/finance/accounts/A" | python3 -m json.tool | grep -E 'month|receivable|allocated|due|bank_serial'

say "6. 银行冲正 BK-1102（全额），抵扣关系按当前有效金额重算，流水本身不改写"
curl -s -X POST "$BASE/bank/reversals" \
    -d '{"bank_serial":"RV-1101","payment_serial":"BK-1102"}' >/dev/null
curl -s "$BASE/finance/accounts/A" | python3 -m json.tool | grep -E 'month|due|bank_serial|status'
echo "原流水仍可查:"
curl -s "$BASE/bank/transactions/BK-1102" | python3 -m json.tool | grep -E 'bank_serial|kind|status'

say "7. 计量更正（11 月甲厂负荷 10 -> 12）：原单不动，出一笔 +600 分补差"
curl -s -X POST "$BASE/intakes/$I_A1/correct" \
    -d '{"mode":"post_hoc","volume":"100","load":"12","reason":"复检加严","receipt":"CORR-1"}' \
    | python3 -m json.tool | grep -E 'adjustment|delta|previous_total|new_total|cents'
echo "原账单金额保持不变:"
curl -s "$BASE/finance/bills/$BILL11_ID" | python3 -m json.tool | grep -E '"total"|current_receivable|adjustment_total|cents'
echo "重复回执返回同一补差（ID 不变）且不新增:"
echo -n "  首次/重放返回的补差 ID: "
curl -s -X POST "$BASE/intakes/$I_A1/correct" \
    -d '{"mode":"post_hoc","volume":"100","load":"12","reason":"复检加严","receipt":"CORR-1"}' \
    | python3 -c "import sys,json;print(','.join(json.load(sys.stdin)['correction']['adjustment_ids']))"
echo -n "  系统补差总数(仍为 1): "
curl -s "$BASE/finance/adjustments" | python3 -c "import sys,json;print(len(json.load(sys.stdin)['adjustments']))"

say "8. 同一银行流水号重送同内容只登记一次，冲突内容被拒绝"
curl -s -X POST "$BASE/bank/payments" \
    -d '{"bank_serial":"BK-1103","workshop":"B","amount_cents":700}' >/dev/null
echo -n "重送登记到的来款总数(仍为 3 笔有效/含冲正): "
curl -s "$BASE/bank/payments" | python3 -c "import sys,json;print(len(json.load(sys.stdin)['payments']))"
curl -s -X POST "$BASE/bank/payments" \
    -d '{"bank_serial":"BK-1103","workshop":"B","amount_cents":700}' >/dev/null
echo -n "同内容重送后总数不变: "
curl -s "$BASE/bank/payments" | python3 -c "import sys,json;print(len(json.load(sys.stdin)['payments']))"
echo "冲突内容返回 409:"
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$BASE/bank/payments" \
    -d '{"bank_serial":"BK-1103","workshop":"B","amount_cents":701}'

say "9. 冲正先到：先登记冲正，再来款自动置为 reversed"
curl -s -X POST "$BASE/bank/reversals" \
    -d '{"bank_serial":"RV-EARLY","payment_serial":"BK-FUTURE"}' >/dev/null
curl -s -X POST "$BASE/bank/payments" \
    -d '{"bank_serial":"BK-FUTURE","workshop":"B","amount_cents":900}' \
    | python3 -m json.tool | grep -E 'status|reversal_id'

say "10. 重启进程，账单、补差、流水、抵扣关系全部从日志恢复"
kill "$SERVER_PID"; wait "$SERVER_PID" 2>/dev/null || true
python3 -m paperstation --host "$HOST" --port "$PORT" --state-file "$STATE" \
    >"$WORKDIR/server2.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do
    curl -s "$BASE/finance/tariffs" >/dev/null 2>&1 && break
    sleep 0.1
done
cat "$WORKDIR/server2.log"
curl -s "$BASE/finance/accounts" | python3 -m json.tool | grep -E 'workshop|month|receivable|due|bank_serial' | head -25

say "完成。日志文件: $STATE"
