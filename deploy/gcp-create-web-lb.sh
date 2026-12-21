#!/usr/bin/env bash
# Create the HTTPS load balancer + IAP in front of the hub's web listener (:8788) at
# ONTHAT_WEB_HOST. Run gcp-create-infra.sh first: the VM must exist.
#
# Fill in your site.env (deploy/site.env.example) and review the vars below, then run it
# yourself. It CREATES BILLABLE RESOURCES (a global
# forwarding rule and a reserved static IP). Re-running is idempotent.
set -euo pipefail

# ── config ────────────────────────────────────────────────────────────────
# The site's own settings come from your site.env (deploy/site-env.sh says where it is); each
# can be overridden as ONTHAT_<NAME>, e.g. ONTHAT_PORT=… ./deploy/gcp-create-web-lb.sh. Only the
# ONTHAT_ names are read: a shell that already exports PORT or HOST, as dev tools often do,
# must not quietly change what gets created.
. "$(dirname "${BASH_SOURCE[0]}")/site-env.sh"
site_require ONTHAT_PROJECT ONTHAT_ZONE ONTHAT_VM ONTHAT_WEB_HOST ONTHAT_TEAM_DOMAIN
PROJECT="$ONTHAT_PROJECT"
ZONE="$ONTHAT_ZONE"
VM="$ONTHAT_VM"
HOST="$ONTHAT_WEB_HOST"
DOMAIN="$ONTHAT_TEAM_DOMAIN"  # IAP access goes to this whole domain
EXTRA_DOMAINS="${ONTHAT_EXTRA_DOMAINS:-}"  # and to these, comma-separated (optional)
IFS=',' read -r -a IAP_DOMAINS <<<"${DOMAIN}${EXTRA_DOMAINS:+,$EXTRA_DOMAINS}"
for d in "${IAP_DOMAINS[@]}"; do  # checked before anything is created
  [[ "$d" =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]] \
    || { echo "✖ not a domain in ONTHAT_TEAM_DOMAIN/ONTHAT_EXTRA_DOMAINS: '${d}'" >&2; exit 1; }
done
PORT="${ONTHAT_PORT:-8788}"   # web_port in /etc/onthat/hub.toml
TAG="${ONTHAT_TAG:-onthat}"    # the VM's network tag (gcp-create-infra.sh)
# ──────────────────────────────────────────────────────────────────────────

g() { gcloud --project="$PROJECT" "$@"; }
have() { "$@" >/dev/null 2>&1; }

DESC="DO NOT DELETE — ${HOST}, owned by the Onthat hub (web LB + IAP for :${PORT} \
on VM ${VM}; recreate with deploy/gcp-create-web-lb.sh)."

echo "» enabling APIs…"
g services enable compute.googleapis.com iap.googleapis.com

echo "» static IP onthat-lb-ip…"
have g compute addresses describe onthat-lb-ip --global \
  || g compute addresses create onthat-lb-ip --global --ip-version=IPV4 \
       --description="$DESC"
IP="$(g compute addresses describe onthat-lb-ip --global --format='value(address)')"

# The LB and Google's health checkers are the only outside callers allowed on :8788.
echo "» firewall onthat-allow-lb-hc (LB + health-check ranges → :${PORT})…"
have g compute firewall-rules describe onthat-allow-lb-hc \
  || g compute firewall-rules create onthat-allow-lb-hc --network=default \
       --direction=INGRESS --action=ALLOW --rules="tcp:${PORT}" \
       --source-ranges=130.211.0.0/22,35.191.0.0/16 --target-tags="$TAG" --priority=900 \
       --description="$DESC"

echo "» health check onthat-hc (HTTP /healthz on :${PORT})…"
have g compute health-checks describe onthat-hc \
  || g compute health-checks create http onthat-hc --port="$PORT" --request-path=/healthz \
       --description="$DESC"

# add-instances and add-backend fail when the target is already attached, so each is
# guarded by a look at what is attached rather than by hiding its errors: a missing VM or a
# permission problem must stop the script, not read as "already there".
echo "» instance group onthat-ig (named port http:${PORT})…"
have g compute instance-groups unmanaged describe onthat-ig --zone="$ZONE" \
  || g compute instance-groups unmanaged create onthat-ig --zone="$ZONE" \
       --description="$DESC"
g compute instance-groups unmanaged set-named-ports onthat-ig --zone="$ZONE" \
  --named-ports="http:${PORT}"
if grep -q "/instances/${VM}\"" <<<"$(g compute instance-groups unmanaged list-instances \
    onthat-ig --zone="$ZONE" --format=json)"; then
  echo "  (instance already in group)"
else
  g compute instance-groups unmanaged add-instances onthat-ig --zone="$ZONE" \
    --instances="$VM"
fi

# 150 s: an Ask may take up to 120 s. Logging off: request logs would hold page URLs,
# including search words.
echo "» backend service onthat-bes…"
have g compute backend-services describe onthat-bes --global \
  || g compute backend-services create onthat-bes --global \
       --protocol=HTTP --port-name=http --health-checks=onthat-hc \
       --timeout=150s --no-enable-logging \
       --description="$DESC"
if grep -q "/instanceGroups/onthat-ig\"" <<<"$(g compute backend-services describe onthat-bes \
    --global --format=json)"; then
  echo "  (backend already attached)"
else
  g compute backend-services add-backend onthat-bes --global \
    --instance-group=onthat-ig --instance-group-zone="$ZONE"
fi

echo "» url map onthat-urlmap…"
have g compute url-maps describe onthat-urlmap \
  || g compute url-maps create onthat-urlmap --default-service=onthat-bes \
       --description="$DESC"

echo "» managed certificate onthat-cert (${HOST})…"
have g compute ssl-certificates describe onthat-cert --global \
  || g compute ssl-certificates create onthat-cert --global --domains="$HOST" \
       --description="$DESC"

echo "» target https proxy onthat-hproxy…"
have g compute target-https-proxies describe onthat-hproxy \
  || g compute target-https-proxies create onthat-hproxy \
       --url-map=onthat-urlmap --ssl-certificates=onthat-cert \
       --description="$DESC"

echo "» forwarding rule onthat-fr (:443)…"
have g compute forwarding-rules describe onthat-fr --global \
  || g compute forwarding-rules create onthat-fr --global \
       --address=onthat-lb-ip --target-https-proxy=onthat-hproxy --ports=443 \
       --description="$DESC"

# IAP last: the backend must already be behind an HTTPS front end. No OAuth client id or
# secret: IAP uses Google-managed OAuth. Timeout and logging are re-applied so an existing
# backend converges too.
echo "» IAP on onthat-bes…"
g compute backend-services update onthat-bes --global \
  --iap=enabled --timeout=150s --no-enable-logging

for d in "${IAP_DOMAINS[@]}"; do
  echo "» granting domain:${d} roles/iap.httpsResourceAccessor…"
  g iap web add-iam-policy-binding --resource-type=backend-services \
    --service=onthat-bes --member="domain:${d}" \
    --role=roles/iap.httpsResourceAccessor >/dev/null
done

PROJECT_NUMBER="$(g projects describe "$PROJECT" --format='value(projectNumber)')"
BES_ID="$(g compute backend-services describe onthat-bes --global --format='value(id)')"
AUDIENCE="/projects/${PROJECT_NUMBER}/global/backendServices/${BES_ID}"

cat <<MSG

────────────────────────────────────────────────────────────────────────────
✓ ${HOST} load balancer ready in ${PROJECT}.

  LB static IP : ${IP}

  iap_audience = "${AUDIENCE}"

Next (deploy/GOOGLE-CLOUD.md):
  1. DNS: A record ${HOST} -> ${IP}, DNS-only (not proxied; a proxy blocks the
     managed cert). The cert provisions 15-60 min after the name resolves:
       gcloud compute ssl-certificates describe onthat-cert --global \\
         --project ${PROJECT} --format='value(managed.status)'
  2. Put the iap_audience line above into /etc/onthat/hub.toml on the VM and
     restart onthat-hub. Re-creating onthat-bes mints a new id: update it then too.
────────────────────────────────────────────────────────────────────────────
MSG
