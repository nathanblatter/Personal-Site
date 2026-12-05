#!/usr/bin/env bash
#
# deploy-site-node.sh <ssh-target> — build and roll the public site on one
# load-balanced site server (iMac NAS, GCP VM). Called by deploy.yml after the mini's
# own rollout, once per server, and safe to run by hand.
#
# The servers are x86-64 and the mini builds arm64, so each server builds the image
# itself from the same checkout and the same pre-built frontend. The new image is
# import-checked before the running app is replaced; while the app restarts, the
# server's edge proxy sends its requests to the mini.
set -euo pipefail

TARGET="${1:?usage: deploy-site-node.sh <ssh-target>}"
# optional: SERVICES="app redis cloudsql-proxy edge" to hold the tunnel back
REPO="${REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
REMOTE_DIR="${REMOTE_DIR:-site-node}"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 ${SSH_EXTRA:-})

log() { printf '%s  [%s] %s\n' "$(date '+%H:%M:%S')" "$TARGET" "$*"; }

[ -f "$REPO/frontend/dist/index.html" ] || { echo "no built frontend at $REPO/frontend/dist" >&2; exit 1; }

log "syncing build context"
ssh "${SSH_OPTS[@]}" "$TARGET" "mkdir -p '$REMOTE_DIR/build/backend' '$REMOTE_DIR/build/frontend/dist'"
rsync -az --delete -e "ssh ${SSH_OPTS[*]}" \
  --exclude='.venv/' --exclude='__pycache__/' --exclude='.pytest_cache/' --exclude='.env*' --exclude='.cloudsql/' \
  "$REPO/backend/" "$TARGET:$REMOTE_DIR/build/backend/"
rsync -az --delete -e "ssh ${SSH_OPTS[*]}" "$REPO/frontend/dist/" "$TARGET:$REMOTE_DIR/build/frontend/dist/"
rsync -az -e "ssh ${SSH_OPTS[*]}" "$REPO/backend/docker-compose.site.yml" "$TARGET:$REMOTE_DIR/docker-compose.site.yml"
rsync -az -e "ssh ${SSH_OPTS[*]}" "$REPO/backend/deploy/site-node/Caddyfile" "$TARGET:$REMOTE_DIR/Caddyfile"

log "building, checking and rolling"
ssh "${SSH_OPTS[@]}" "$TARGET" "REMOTE_DIR='$REMOTE_DIR' SERVICES='${SERVICES:-}' bash -s" <<'REMOTE'
set -euo pipefail
cd "$HOME/$REMOTE_DIR"
[ -f .env.site ] && [ -f .cloudsql/sa-key.json ] || { echo "not provisioned: run scripts/provision-site-node.sh first" >&2; exit 1; }
# Every docker command gets </dev/null: this script arrives on stdin, and a command
# that reads stdin would swallow the rest of it.
docker build -q -f build/backend/Dockerfile -t backend-api:next build >/dev/null </dev/null
docker run --rm backend-api:next python -c "import app.main" </dev/null
docker tag backend-api:next backend-api:latest
C="docker compose -f docker-compose.site.yml"
# SERVICES limits what starts (first bring-up: everything but the tunnel, so the
# server can be checked before it takes visitors). Empty = the whole stack.
$C up -d --remove-orphans $SERVICES </dev/null
# Caddy reads its config once; reload it in case only the Caddyfile changed.
$C exec -T edge caddy reload --config /etc/caddy/Caddyfile </dev/null >/dev/null 2>&1 || $C restart edge </dev/null >/dev/null
APP="$($C ps -q app)"
for i in $(seq 1 40); do
  S="$(docker inspect --format='{{.State.Health.Status}}' "$APP" 2>/dev/null || true)"
  [ "$S" = "healthy" ] && break
  [ "$S" = "unhealthy" ] && { echo "app is unhealthy" >&2; docker logs --tail 30 "$APP" >&2; exit 1; }
  sleep 5
done
[ "$S" = "healthy" ] || { echo "app did not become healthy" >&2; exit 1; }
# Through the edge proxy, the way the tunnel reaches it.
docker run --rm --network portfolio-site_default curlimages/curl:8.11.1 -fsS -o /dev/null -m 10 http://api:8000/api/v1/status/healthz </dev/null
docker image prune -f >/dev/null </dev/null
echo "healthy"
REMOTE
log "done"
