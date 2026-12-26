#!/bin/sh
# Seeds n8n with the demo credentials and workflows, then keeps n8n running.
#
# Why this is shaped the way it is: every n8n CLI command boots a full copy of
# n8n (30 s to several minutes on a slow machine). So we:
#   * skip seeding entirely when nothing changed since the last start;
#   * otherwise start n8n ONCE, import while it runs (credential import needs
#     the encryption key that n8n 3.x creates during its first start), and
#     let the running n8n pick up the published workflows instead of
#     restarting it.
set -e

# Escalation settings (second channel) and the retry limit are written into the workflows at import
# time, like the credentials below. Check them first: they end up in SQL/JSON.
ESCALATE_AFTER_MINUTES=${ESCALATE_AFTER_MINUTES:-15}
ESCALATION_WEBHOOK_URL=${ESCALATION_WEBHOOK_URL:-http://team-chat:8026/hooks/enquiry-alerts}
MAX_ALERT_ATTEMPTS=${MAX_ALERT_ATTEMPTS:-12}
case "$MAX_ALERT_ATTEMPTS" in
  ''|*[!0-9]*|0|0*) echo "[seed] MAX_ALERT_ATTEMPTS must be a whole number of attempts, 1 or more"; exit 1 ;;
esac
case "$ESCALATE_AFTER_MINUTES" in
  ''|*[!0-9]*) echo "[seed] ESCALATE_AFTER_MINUTES must be a whole number of minutes"; exit 1 ;;
esac
case "$ESCALATION_WEBHOOK_URL" in
  http://*|https://*) ;;
  *) echo "[seed] ESCALATION_WEBHOOK_URL must start with http:// or https://"; exit 1 ;;
esac
case "$ESCALATION_WEBHOOK_URL" in
  *[\"\\\ ]*) echo "[seed] ESCALATION_WEBHOOK_URL must not contain quotes, backslashes or spaces"; exit 1 ;;
esac

STAMP=/home/node/.n8n/.demo-seed-hash
HASH=$( (cat /seed/credentials.template.json /seed/workflows/*.json
         echo "$POSTGRES_PASSWORD$REPLAY_TOKEN$ESCALATE_AFTER_MINUTES$ESCALATION_WEBHOOK_URL$MAX_ALERT_ATTEMPTS") | md5sum | cut -d' ' -f1)
if [ -f "$STAMP" ] && [ "$(cat "$STAMP")" = "$HASH" ]; then
  echo "[seed] workflows unchanged since last start, skipping import"
  exec n8n start
fi

LOG=/tmp/n8n.log
start_n8n() {
  : > "$LOG"
  n8n start > "$LOG" 2>&1 &
  N8N_PID=$!
}
wait_until_ready() {
  i=0
  until grep -q "Editor is now accessible" "$LOG" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -gt 300 ]; then echo "[seed] n8n did not finish starting"; cat "$LOG"; exit 1; fi
    if ! kill -0 "$N8N_PID" 2>/dev/null; then echo "[seed] n8n exited during start-up"; cat "$LOG"; exit 1; fi
    sleep 2
  done
}

echo "[seed] starting n8n and seeding the demo (first start is slow, see README)"
start_n8n
tail -f "$LOG" &
TAIL_PID=$!
trap 'kill -TERM "$N8N_PID" 2>/dev/null; wait "$N8N_PID"; kill "$TAIL_PID" 2>/dev/null; exit 0' TERM INT
wait_until_ready

# Credentials are rendered from a template so secrets come from environment
# variables (see .env.example), not from files in the repository.
mkdir -p /tmp/seed
sed -e "s|__POSTGRES_PASSWORD__|${POSTGRES_PASSWORD}|g" \
    -e "s|__REPLAY_TOKEN__|${REPLAY_TOKEN}|g" \
    /seed/credentials.template.json > /tmp/seed/credentials.json
echo "[seed] importing credentials"
n8n import:credentials --input=/tmp/seed/credentials.json
rm -f /tmp/seed/credentials.json

echo "[seed] importing workflows"
mkdir -p /tmp/seed/workflows
URL_SED=$(printf '%s' "$ESCALATION_WEBHOOK_URL" | sed -e 's/[|&]/\\&/g')
for f in /seed/workflows/*.json; do
  sed -e "s|__ESCALATE_AFTER_MINUTES__|${ESCALATE_AFTER_MINUTES}|g" \
      -e "s|__ESCALATION_WEBHOOK_URL__|${URL_SED}|g" \
      -e "s|__MAX_ALERT_ATTEMPTS__|${MAX_ALERT_ATTEMPTS}|g" \
      "$f" > "/tmp/seed/workflows/$(basename "$f")"
done
n8n import:workflow --separate --input=/tmp/seed/workflows
rm -rf /tmp/seed/workflows
# (--activeState=fromJson would save these steps, but n8n 3.x allows it only in
#  queue/multi-main mode, so each workflow is published separately.)
# Publishing runs a second n8n process next to the running one; both use n8n's
# own SQLite database, which can be briefly locked (SQLITE_BUSY, seen once on a
# fresh start). Retry a few times instead of failing the whole start.
for id in enquiryIntake001 enquiryReplay0002 enquiryAutoRetry3; do
  echo "[seed] publishing $id"
  n=0
  until n8n publish:workflow --id="$id"; do
    n=$((n + 1))
    if [ "$n" -ge 5 ]; then echo "[seed] could not publish $id after 5 tries"; exit 1; fi
    echo "[seed] publishing $id failed (try $n of 5), retrying in 5 s"
    sleep 5
  done
done

# The running n8n should pick up the newly published workflows by itself.
# Check that the intake webhook answers; if it doesn't, restart n8n once.
i=0
until node -e "fetch('http://localhost:5678/webhook/enquiry',{method:'POST',headers:{'content-type':'application/json'},body:'{}'}).then(r=>process.exit(r.status===422?0:1)).catch(()=>process.exit(1))"; do
  i=$((i + 1))
  if [ "$i" -gt 20 ]; then
    echo "[seed] webhooks not live yet, restarting n8n once"
    kill -TERM "$N8N_PID"; wait "$N8N_PID" 2>/dev/null || true
    start_n8n
    wait_until_ready
    break
  fi
  sleep 3
done

echo "$HASH" > "$STAMP"
echo "[seed] ready: http://localhost:5678 (form: open form/index.html)"
wait "$N8N_PID"
