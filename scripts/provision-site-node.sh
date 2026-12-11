#!/usr/bin/env bash
#
# provision-site-node.sh <ssh-target> — one-time (and after a secret rotation): put the
# site-role secrets on a load-balanced site server. Run by hand from the mini.
#
# Copies only what APP_ROLE=site needs out of .env.prod; KPI, journal, health-ingest,
# Anthropic and dev-status secrets stay on the mini. The database URL points at the
# server's own Cloud SQL proxy. Nothing is printed.
set -euo pipefail

TARGET="${1:?usage: provision-site-node.sh <ssh-target>}"
PROD="${PROD:-/Users/nathanblatter/deploy/Personal-Site/backend}"
REMOTE_DIR="${REMOTE_DIR:-site-node}"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 ${SSH_EXTRA:-})

KEEP='^(TUNNEL_TOKEN|JWT_SECRET|MINIO_ROOT_USER|MINIO_ROOT_PASSWORD|UMAMI_BASE_URL|UMAMI_WEBSITE_ID|UMAMI_USERNAME|UMAMI_PASSWORD|COOKIE_SECURE|ENVIRONMENT|SITE_URL|imessage_api_key|ZOOM_ACCOUNT_ID|ZOOM_CLIENT_ID|ZOOM_CLIENT_SECRET|ZOOM_SECRET_TOKEN|NATHAN_PHONE|FLIGHTDECK_URL|FLIGHTDECK_INGEST_KEY|GITHUB_TOKEN|QUICK_UPDATE_TOKEN|PRIVACY_REFRESH_TOKEN|EMAIL_API_KEY|SQUAWK_ISSUER|SQUAWK_SERVICE_ID|SQUAWK_CREDENTIAL|SQUAWK_CLIENT_ID|SQUAWK_RESOURCE|STRIPE_[A-Z_]*|SMS_PROGRAM_NUMBER)='

umask 077
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
grep -E "$KEEP" "$PROD/.env.prod" > "$TMP/.env.site"
printf 'DATABASE_URL=postgresql+asyncpg://portfolio_app:%s@cloudsql-proxy:5432/portfolio\n' \
  "$(cat "$PROD/.cloudsql/portfolio-app-password")" >> "$TMP/.env.site"

ssh "${SSH_OPTS[@]}" "$TARGET" "umask 077; mkdir -p '$REMOTE_DIR/.cloudsql'"
chmod 600 "$TMP/.env.site"
rsync -a -e "ssh ${SSH_OPTS[*]}" "$TMP/.env.site" "$TARGET:$REMOTE_DIR/.env.site"
# The proxy container runs as a non-root user, so the key must be world-readable
# inside a directory only this account can enter.
cp "$PROD/.cloudsql/sa-key.json" "$TMP/sa-key.json" && chmod 644 "$TMP/sa-key.json"
rsync -a -e "ssh ${SSH_OPTS[*]}" "$TMP/sa-key.json" "$TARGET:$REMOTE_DIR/.cloudsql/sa-key.json"
ssh "${SSH_OPTS[@]}" "$TARGET" "chmod 700 '$REMOTE_DIR' '$REMOTE_DIR/.cloudsql'"
echo "provisioned $TARGET:$REMOTE_DIR ($(wc -l < "$TMP/.env.site" | tr -d ' ') settings)"
