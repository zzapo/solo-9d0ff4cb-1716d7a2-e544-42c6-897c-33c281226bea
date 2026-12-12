#!/usr/bin/env bash
# 联调端到端演示：共读（副屏只读第 2 点）与分送（暂停/恢复补显、强停/重启补显）。
# 用法: scripts/demo_joint.sh [服务基址，默认 http://127.0.0.1:8080]
set -euo pipefail

BASE="${1:-http://127.0.0.1:8080}"
HERE="$(cd "$(dirname "$0")" && pwd)"
J() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps(d, ensure_ascii=False, indent=2))'; }
JID() { python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])'; }

echo "== 共读 shared：A 探头、原码 4 去皮，送 7/19/10，副屏只读第 2 点 =="
SID=$(curl -fsS -X POST "$BASE/api/joint/sessions" -H 'Content-Type: application/json' \
      --data-binary @"$HERE/../examples/joint_shared.json" | JID)
echo "会话 $SID"
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/batches" -H 'Content-Type: application/json' \
  --data-binary @"$HERE/../examples/joint_batch_shared.json" \
  | python3 -c '
import json, sys
d = json.load(sys.stdin); s = d["snapshot"]
print("逐点:", [(p["point"], p["reader"], p["force"]) for p in d["points"]])
print("副屏实读/已显示:", s["display"]["read_points"], s["display"]["shown_points"])
print("记录机峰值:", s["recorder"]["peak"], "（期望力值 30 / 峰值 12）")
print("管道 inode:", s["pipe"])'
curl -fsS -X DELETE "$BASE/api/joint/sessions/$SID" > /dev/null

echo
echo "== 分送 split：暂停副屏→积压→恢复补显（首达最大力值点+末点）=="
SID=$(curl -fsS -X POST "$BASE/api/joint/sessions" -H 'Content-Type: application/json' \
      --data-binary @"$HERE/../examples/joint_split.json" | JID)
echo "会话 $SID"
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/batches" -H 'Content-Type: application/json' \
  -d '{"raw_codes":[7,19,10]}' > /dev/null
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/control" -H 'Content-Type: application/json' \
  -d '{"action":"pause_display"}' \
  | python3 -c 'import json,sys; s=json.load(sys.stdin)["snapshot"]; print("副屏状态:", s["display"]["state"], s["display"]["proc_state"])'
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/batches" -H 'Content-Type: application/json' \
  -d '{"raw_codes":[8,25,9]}' \
  | python3 -c 'import json,sys; s=json.load(sys.stdin)["snapshot"]; print("积压:", s["backlog"]["points"]); print("记录机已收:", [p["point"] for p in s["recorder"]["read_points"]])'
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/control" -H 'Content-Type: application/json' \
  -d '{"action":"resume_display"}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("补显:", d["result"]["backfilled"], "已显示:", d["snapshot"]["display"]["shown_points"])'

echo
echo "== 分送 split：副屏读到第 9 点未显示即被强停→重启补显 =="
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/control" -H 'Content-Type: application/json' \
  -d '{"action":"kill_display_after_read","point":9}' > /dev/null
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/batches" -H 'Content-Type: application/json' \
  -d '{"raw_codes":[6,11,20]}' \
  | python3 -c 'import json,sys; s=json.load(sys.stdin)["snapshot"]; print("副屏状态:", s["display"]["state"], "积压:", [p["point"] for p in s["backlog"]["points"]])'
curl -fsS -X POST "$BASE/api/joint/sessions/$SID/control" -H 'Content-Type: application/json' \
  -d '{"action":"restart_display"}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); s=d["snapshot"]; print("重启: 新 pid", s["display"]["pid"], "补显:", d["result"]["backfilled"], "已显示:", s["display"]["shown_points"])'
curl -fsS -X DELETE "$BASE/api/joint/sessions/$SID" > /dev/null
echo "演示完成"
