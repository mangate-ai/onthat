#!/usr/bin/env bash
# Let GitHub Actions deploy the hub (deploy/github-deploy.yml.example): a deployer service account that
# GitHub reaches through Workload Identity Federation (no stored key), allowed to SSH to the
# hub VM only, through IAP, with OS Login.
#
# Run it yourself after `gcloud auth login`, with your site.env or ONTHAT_ variables, plus:
#   ONTHAT_GITHUB_REPO   owner/name of the repo whose main deploys (e.g. your-org/onthat)
#   ONTHAT_WIF_POOL      an existing workload identity pool (global) to add the provider to
#   ONTHAT_SSH_ADMINS    who else keeps sudo SSH to the VM, comma-separated IAM members
#                       (e.g. user:a@example.com,user:b@example.com)
# Re-running is idempotent: what exists is kept, bindings are re-added.
#
# It turns on OS Login for the VM (instance metadata enable-oslogin=TRUE). From then on SSH
# keys in the VM's metadata stop working: ONTHAT_SSH_ADMINS get roles/compute.osAdminLogin on
# the VM first, so nobody listed there is locked out. Project owners already have it.
set -euo pipefail

. "$(dirname "${BASH_SOURCE[0]}")/site-env.sh"
site_require ONTHAT_PROJECT ONTHAT_ZONE ONTHAT_VM ONTHAT_GITHUB_REPO ONTHAT_WIF_POOL ONTHAT_SSH_ADMINS
PROJECT="$ONTHAT_PROJECT"
ZONE="$ONTHAT_ZONE"
VM="$ONTHAT_VM"
REPO="$ONTHAT_GITHUB_REPO"
POOL="$ONTHAT_WIF_POOL"
VM_SA="${ONTHAT_SA_NAME:-onthat-vm}@${PROJECT}.iam.gserviceaccount.com"
DEPLOYER="${ONTHAT_DEPLOYER_NAME:-onthat-deployer}"
PROVIDER="${ONTHAT_WIF_PROVIDER:-onthat-provider}"
WORKFLOW="${ONTHAT_DEPLOY_WORKFLOW:-.github/workflows/deploy.yml}"
DEPLOYER_SA="${DEPLOYER}@${PROJECT}.iam.gserviceaccount.com"

g() { gcloud --project="$PROJECT" "$@"; }
have() { "$@" >/dev/null 2>&1; }

NUMBER="$(g projects describe "$PROJECT" --format='value(projectNumber)')"
# Ids, not names: a renamed or re-created repo or owner of the same name gets no token.
REPO_ID="$(gh api "repos/$REPO" --jq .id)"
OWNER_ID="$(gh api "repos/$REPO" --jq .owner.id)"

echo "» deployer service account ${DEPLOYER_SA}"
have g iam service-accounts describe "$DEPLOYER_SA" \
  || g iam service-accounts create "$DEPLOYER" --display-name="Onthat hub deploys from GitHub"

# Google accepts a GitHub token only from this repo's main branch, from the deploy workflow
# file on main: a pull request, another branch or another workflow in the repo gets nothing.
CONDITION="assertion.repository_id=='${REPO_ID}' && assertion.repository_owner_id=='${OWNER_ID}'"
CONDITION+=" && assertion.ref=='refs/heads/main'"
CONDITION+=" && assertion.workflow_ref=='${REPO}/${WORKFLOW}@refs/heads/main'"
MAPPING="google.subject=assertion.sub,attribute.repository=assertion.repository"
MAPPING+=",attribute.repository_id=assertion.repository_id,attribute.ref=assertion.ref"
echo "» provider ${POOL}/${PROVIDER}"
if have g iam workload-identity-pools providers describe "$PROVIDER" \
  --workload-identity-pool="$POOL" --location=global; then
  g iam workload-identity-pools providers update-oidc "$PROVIDER" \
    --workload-identity-pool="$POOL" --location=global \
    --attribute-mapping="$MAPPING" --attribute-condition="$CONDITION" >/dev/null
else
  g iam workload-identity-pools providers create-oidc "$PROVIDER" \
    --workload-identity-pool="$POOL" --location=global \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="$MAPPING" --attribute-condition="$CONDITION"
fi

echo "» bindings"
POOL_ID="projects/${NUMBER}/locations/global/workloadIdentityPools/${POOL}"
g iam service-accounts add-iam-policy-binding "$DEPLOYER_SA" --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/${POOL_ID}/attribute.repository_id/${REPO_ID}" \
  >/dev/null
# SSH through IAP with OS Login, as an admin (the deploy script uses sudo), on this VM only.
# The IAP tunnel grant is project-wide in GA gcloud, so a condition limits it to port 22 of
# this VM's internal address (re-run this script if the VM is re-created with a new one).
VM_IP="$(g compute instances describe "$VM" --zone="$ZONE" --format='value(networkInterfaces[0].networkIP)')"
have g projects remove-iam-policy-binding "$PROJECT" --role=roles/iap.tunnelResourceAccessor \
  --member="serviceAccount:${DEPLOYER_SA}" --condition=None || true  # an earlier, unlimited one
g projects add-iam-policy-binding "$PROJECT" --role=roles/iap.tunnelResourceAccessor \
  --member="serviceAccount:${DEPLOYER_SA}" \
  --condition="expression=destination.port == 22 && destination.ip == '${VM_IP}',title=${DEPLOYER}-ssh-${VM},description=SSH to ${VM} only" \
  >/dev/null
# gcloud compute ssh reads the project's and the VM's metadata first.
g projects add-iam-policy-binding "$PROJECT" --role=roles/compute.viewer \
  --member="serviceAccount:${DEPLOYER_SA}" --condition=None >/dev/null
IFS=',' read -r -a ADMINS <<<"$ONTHAT_SSH_ADMINS"
for MEMBER in "serviceAccount:${DEPLOYER_SA}" "${ADMINS[@]}"; do
  g compute instances add-iam-policy-binding "$VM" --zone="$ZONE" \
    --role=roles/compute.osAdminLogin --member="$MEMBER" >/dev/null
done
# OS Login on a VM with a service account needs actAs on that account.
g iam service-accounts add-iam-policy-binding "$VM_SA" --role=roles/iam.serviceAccountUser \
  --member="serviceAccount:${DEPLOYER_SA}" >/dev/null

echo "» OS Login on ${VM}"
g compute instances add-metadata "$VM" --zone="$ZONE" --metadata=enable-oslogin=TRUE >/dev/null

cat <<EOF
done. Set the repository variables ${WORKFLOW} reads:
  gh variable set ONTHAT_PROJECT --repo ${REPO} --body ${PROJECT}
  gh variable set ONTHAT_ZONE --repo ${REPO} --body ${ZONE}
  gh variable set ONTHAT_VM --repo ${REPO} --body ${VM}
  gh variable set ONTHAT_WIF_PROVIDER --repo ${REPO} --body ${POOL_ID}/providers/${PROVIDER}
  gh variable set ONTHAT_DEPLOYER_SA --repo ${REPO} --body ${DEPLOYER_SA}
Check your own access still works:
  gcloud compute ssh ${VM} --zone ${ZONE} --project ${PROJECT} --tunnel-through-iap --command 'sudo true && echo ok'
EOF
