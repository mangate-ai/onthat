#!/usr/bin/env bash
# Create the Onthat hub's GCP infra in your project: service account, static IP, VM,
# backup bucket and firewall rules. The web load balancer is gcp-create-web-lb.sh.
#
# Fill in your site.env (deploy/site.env.example) and review the vars below, then run it
# yourself after `gcloud auth login`. It CREATES BILLABLE
# RESOURCES. Re-running is idempotent: create calls for things that exist are skipped.
set -euo pipefail

# ── config ────────────────────────────────────────────────────────────────
# The site's own settings come from your site.env (deploy/site-env.sh says where it is); each
# can be overridden as ONTHAT_<NAME>, e.g. ONTHAT_ZONE=… ./deploy/gcp-create-infra.sh. Only the
# ONTHAT_ names are read: a shell that already exports ZONE or VM, as dev tools often do,
# must not quietly change what gets created.
. "$(dirname "${BASH_SOURCE[0]}")/site-env.sh"
site_require ONTHAT_PROJECT ONTHAT_REGION ONTHAT_ZONE ONTHAT_VM ONTHAT_API_HOST ONTHAT_WEB_HOST \
  ONTHAT_BUCKET
PROJECT="$ONTHAT_PROJECT"
REGION="$ONTHAT_REGION"
ZONE="$ONTHAT_ZONE"
VM="$ONTHAT_VM"
API_HOST="$ONTHAT_API_HOST"  # the laptop API's name: an A record to this VM's static IP
WEB_HOST="$ONTHAT_WEB_HOST"  # the web pages' name (gcp-create-web-lb.sh)
# The VM reads it from /etc/onthat/site.env (deploy/onthat-backup.service).
BUCKET="$ONTHAT_BUCKET"
# Not site-specific: each keeps its default unless overridden.
# Network tag on the VM. Every firewall rule here and in gcp-create-web-lb.sh targets it;
# a rule naming a tag no instance carries attaches to nothing, silently.
TAG="${ONTHAT_TAG:-onthat}"
MACHINE="${ONTHAT_MACHINE:-e2-small}"
DISK_GB="${ONTHAT_DISK_GB:-20}"
SA_NAME="${ONTHAT_SA_NAME:-onthat-vm}"
IP_NAME="${ONTHAT_IP_NAME:-onthat-ip}"
# ──────────────────────────────────────────────────────────────────────────

SA_EMAIL="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
g() { gcloud --project="$PROJECT" "$@"; }
have() { "$@" >/dev/null 2>&1; }

# Stamped on every resource: an infra sweep that cannot tell who owns a resource deletes it
# (it has happened to load balancers before). This is the answer, where such a sweep looks.
DESC="DO NOT DELETE — ${WEB_HOST}, owned by the Onthat hub (team hub VM ${VM}; \
recreate with deploy/gcp-create-infra.sh)."

echo "» enabling APIs…"
g services enable compute.googleapis.com storage.googleapis.com iam.googleapis.com \
  iap.googleapis.com

# No project roles at all: its only grant is objectCreator on the backup bucket, below.
echo "» service account ${SA_EMAIL}…"
have g iam service-accounts describe "$SA_EMAIL" \
  || g iam service-accounts create "$SA_NAME" --display-name="Onthat hub VM" \
       --description="$DESC"

echo "» backup bucket gs://${BUCKET}…"
LIFECYCLE="$(mktemp)"
trap 'rm -f "$LIFECYCLE"' EXIT
cat >"$LIFECYCLE" <<'JSON'
{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 7}}]}
JSON
# Buckets take no description, so the same notice goes on as labels (a label value has no
# dots or capitals: hub.example.com becomes hub-example-com).
LABEL="$(tr '.' '-' <<<"$WEB_HOST" | tr '[:upper:]' '[:lower:]')"
have gcloud storage buckets describe "gs://${BUCKET}" --project="$PROJECT" \
  || gcloud storage buckets create "gs://${BUCKET}" --project="$PROJECT" \
       --location="$REGION" --uniform-bucket-level-access --public-access-prevention \
       --soft-delete-duration=0 --lifecycle-file="$LIFECYCLE"
# Re-applied every run, so an existing bucket converges: 7-day objects, no soft delete.
gcloud storage buckets update "gs://${BUCKET}" --project="$PROJECT" \
  --lifecycle-file="$LIFECYCLE" --clear-soft-delete \
  --update-labels="do-not-delete=${LABEL},owner=onthat-hub" >/dev/null
# Readable only by the project's owners and editors: drop the viewers' default read access.
# A removal fails when the binding is not there (a re-run), so the policy is read first and
# only the bindings it has are removed. Nothing here hides an error: a failed read or removal
# stops the script. The policy is then read again, and any projectViewer left stops it too.
VIEWER="projectViewer:${PROJECT}"
bucket_policy() {  # the bucket's IAM policy as one line of JSON (no spaces or newlines)
  gcloud storage buckets get-iam-policy "gs://${BUCKET}" --project="$PROJECT" --format=json \
    | tr -d ' \n'
}
POLICY="$(bucket_policy)"
for ROLE in roles/storage.legacyBucketReader roles/storage.legacyObjectReader; do
  if grep -Eq "\"members\":\[[^]]*\"${VIEWER}\"[^]]*\],\"role\":\"${ROLE}\"" <<<"$POLICY"; then
    gcloud storage buckets remove-iam-policy-binding "gs://${BUCKET}" --project="$PROJECT" \
      --member="$VIEWER" --role="$ROLE" >/dev/null
  fi
done
POLICY="$(bucket_policy)"
if grep -q '"projectViewer:' <<<"$POLICY"; then
  echo "bucket gs://${BUCKET} still grants read to project viewers; fix it by hand" >&2
  exit 1
fi
# The VM uploads a new backup each night. objectCreator creates; `gcloud storage cp` also reads
# the object it writes, so the VM gets objectViewer too (it could read the last 7 days of
# backups, next to the live database it already holds). Neither role can overwrite or delete.
for ROLE in roles/storage.objectCreator roles/storage.objectViewer; do
  gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" --project="$PROJECT" \
    --member="serviceAccount:${SA_EMAIL}" --role="$ROLE" >/dev/null
done

echo "» static IP ${IP_NAME} (${API_HOST} points here)…"
have g compute addresses describe "$IP_NAME" --region="$REGION" \
  || g compute addresses create "$IP_NAME" --region="$REGION" --description="$DESC"
IP="$(g compute addresses describe "$IP_NAME" --region="$REGION" --format='value(address)')"

echo "» VM ${VM} (${MACHINE})…"
have g compute instances describe "$VM" --zone="$ZONE" \
  || g compute instances create "$VM" --zone="$ZONE" \
       --machine-type="$MACHINE" \
       --image-family=debian-12 --image-project=debian-cloud \
       --boot-disk-size="${DISK_GB}GB" \
       --address="$IP" \
       --service-account="$SA_EMAIL" --scopes=storage-rw \
       --tags="$TAG" --shielded-secure-boot --deletion-protection \
       --description="$DESC"

# SSH only through IAP: allow Google's IAP range, deny everyone else at a lower priority
# (a higher number), which also overrides the default network's default-allow-ssh.
echo "» firewall: SSH through IAP only, :80/:443 for Caddy…"
have g compute firewall-rules describe onthat-allow-iap-ssh \
  || g compute firewall-rules create onthat-allow-iap-ssh --network=default \
       --direction=INGRESS --action=ALLOW --rules=tcp:22 \
       --source-ranges=35.235.240.0/20 --target-tags="$TAG" --priority=900 \
       --description="$DESC"
have g compute firewall-rules describe onthat-deny-public-ssh \
  || g compute firewall-rules create onthat-deny-public-ssh --network=default \
       --direction=INGRESS --action=DENY --rules=tcp:22 \
       --source-ranges=0.0.0.0/0 --target-tags="$TAG" --priority=950 \
       --description="$DESC"
have g compute firewall-rules describe onthat-allow-https \
  || g compute firewall-rules create onthat-allow-https --network=default \
       --direction=INGRESS --action=ALLOW --rules=tcp:80,tcp:443 \
       --source-ranges=0.0.0.0/0 --target-tags="$TAG" --priority=900 \
       --description="$DESC"

cat <<MSG

────────────────────────────────────────────────────────────────────────────
✓ Onthat infra ready in ${PROJECT}.

  VM              : ${VM} (${ZONE})
  VM static IP    : ${IP}
  backup bucket   : gs://${BUCKET}
  service account : ${SA_EMAIL}

Next (deploy/GOOGLE-CLOUD.md):
  1. DNS: A record ${API_HOST} -> ${IP}, DNS-only (not proxied).
  2. Run deploy/gcp-create-web-lb.sh.
────────────────────────────────────────────────────────────────────────────
MSG
