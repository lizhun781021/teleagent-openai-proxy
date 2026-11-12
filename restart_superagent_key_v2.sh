#!/bin/bash
# =============================================================================
# v2: 带自定义 SUPER_AGENT_LOCAL_SESSION_KEY 重启 TeleAgent 全链（主程序→ais→super-agent）
# 并拉起 8088 代理。全程写日志到 logs/restart_run.log，供会话恢复后核验。
#
# v2 要点（相对 v1）：
#   - TeleAgent 有自动重启机制（--teleagent-clean-relaunch，quit 后由 launchd 拉回），
#     必须强杀全链残留并确认清零，再带 KEY 启动，否则自动重启会抢跑导致 KEY 丢失；
#   - 端口可能漂移（4397→4398），健康/签名验证需探测多端口；
#   - 所有步骤带时间戳记日志，失败也继续执行后续步骤并如实记录。
# =============================================================================
KEY_FILE="/Users/lizhun/Desktop/星小辰工作空间/openai-proxy/session.key"
PROXY_DIR="/Users/lizhun/Desktop/星小辰工作空间/openai-proxy"
LOG="$PROXY_DIR/logs/restart_run.log"
KEY="$(cat "$KEY_FILE")"

mkdir -p "$PROXY_DIR/logs"
log(){ echo "[$(date '+%H:%M:%S')] $*" >> "$LOG"; }

log "=========== 带KEY重启 TeleAgent 全链（v2）==========="

# ---------- 1. 温和退出 ----------
log "步骤1: osascript quit TeleAgent"
osascript -e 'tell application "TeleAgent" to quit' 2>/dev/null
sleep 5

# ---------- 2. 强杀残留（主程序/ais/super-agent），确认清零 ----------
CHAINS='TeleAgent.app/Contents/MacOS/TeleAgent|super-agent-code/bin/TeleAgent|runtimes/ais/bin/ais'
for i in 1 2 3 4 5 6; do
  REMAIN=$(pgrep -f "$CHAINS" | wc -l | tr -d ' ')
  if [ "$REMAIN" = "0" ]; then break; fi
  log "步骤2: 第${i}轮清理，剩 $REMAIN 个进程"
  pkill -f "TeleAgent.app/Contents/MacOS/TeleAgent" 2>/dev/null
  sleep 1
  pkill -f "super-agent-code/bin/TeleAgent" 2>/dev/null
  pkill -f "runtimes/ais/bin/ais" 2>/dev/null
  sleep 3
done
REMAIN=$(pgrep -f "$CHAINS" | wc -l | tr -d ' ')
log "步骤2完成: 残留 $REMAIN 个"

# ---------- 3. 带 KEY 启动主程序 ----------
log "步骤3: 带 KEY 启动 TeleAgent 主程序"
cd /Users/lizhun/Desktop/星小辰工作空间
SUPER_AGENT_LOCAL_SESSION_KEY="$KEY" nohup \
  /Applications/TeleAgent.app/Contents/MacOS/TeleAgent \
  >> "$PROXY_DIR/logs/restart_gui.log" 2>&1 &
log "步骤3: 主程序已提交启动(PID=$!)"

# ---------- 4. 等待 4397/4398 健康（最多90秒）----------
SA_PORT=""
for i in $(seq 1 45); do
  for p in 4397 4398; do
    CODE=$(curl -s -m 2 -o /dev/null -w "%{http_code}" "http://127.0.0.1:$p/health" 2>/dev/null)
    if [ "$CODE" = "200" ]; then SA_PORT="$p"; break 2; fi
  done
  sleep 2
done
if [ -n "$SA_PORT" ]; then
  log "步骤4: super-agent 健康，端口=$SA_PORT"
else
  log "步骤4: [失败] 90秒内 4397/4398 均未健康"
fi

# ---------- 5. 签名验证（确认 KEY 生效）----------
log "步骤5: 用 session.key 对 /v1/models 做签名验证"
python3 - <<'PYEOF' >> "$LOG" 2>&1
import hmac, hashlib, uuid, time, urllib.request
key = open('/Users/lizhun/Desktop/星小辰工作空间/openai-proxy/session.key').read().strip()
for port in ('4397','4398'):
    version, method, path = "local-v1", "GET", "/v1/models"
    ts = str(int(time.time() * 1000)); nonce = uuid.uuid4().hex[:24]
    payload = "\n".join([version, method, path, ts, nonce])
    sig = hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    for k, v in {"X-SA-Sign-Version": version, "X-SA-Timestamp": ts,
                 "X-SA-Nonce": nonce, "X-SA-Signature": sig}.items():
        req.add_header(k, v)
    try:
        r = urllib.request.urlopen(req, timeout=5)
        print(f"  [签名验证] 端口{port}: HTTP {r.status} —— KEY已生效")
    except Exception as e:
        print(f"  [签名验证] 端口{port}: 失败 {e}")
PYEOF

# ---------- 6. 拉起 8088 代理 ----------
log "步骤6: 拉起 8088 代理"
pkill -f "openai_proxy.py" 2>/dev/null
sleep 1
nohup python3 "$PROXY_DIR/openai_proxy.py" >> "$PROXY_DIR/logs/proxy_boot.log" 2>&1 &
sleep 5
if lsof -i :8088 >/dev/null 2>&1; then
  log "步骤6: 8088 已监听"
else
  log "步骤6: [失败] 8088 未监听，proxy_boot.log 末尾:"
  tail -10 "$PROXY_DIR/logs/proxy_boot.log" | sed 's/^/    /' >> "$LOG"
fi

# ---------- 7. 端到端验证 ----------
log "步骤7: 8088 端到端验证"
MODELS_CODE=$(curl -s -m 5 -o /dev/null -w "%{http_code}" http://127.0.0.1:8088/v1/models)
log "步骤7: GET http://127.0.0.1:8088/v1/models -> HTTP $MODELS_CODE"
log "=========== v2 重启流程结束 (models=$MODELS_CODE) ==========="