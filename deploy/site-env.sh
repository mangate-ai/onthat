# Sourced (not run) by the deploy scripts that run on your laptop: gcp-create-infra.sh,
# gcp-create-web-lb.sh and deploy.sh. It loads the site's own settings (GCP project, host
# names, bucket, team domain…) from
#
#   ${ONTHAT_SITE_ENV:-$HOME/.config/onthat/site.env}
#
# when that file exists: KEY=value lines, as in deploy/site.env.example. A ONTHAT_ variable
# already in the environment wins over the file, so a one-off override needs no edit.
# `site_require KEY…` then stops the script, naming every required setting that is unset.
ONTHAT_SITE_ENV="${ONTHAT_SITE_ENV:-$HOME/.config/onthat/site.env}"
if [[ -f "$ONTHAT_SITE_ENV" ]]; then
  _onthat_env="$(export -p | grep -E '^(declare -x|export) ONTHAT_[A-Z0-9_]+=' || true)"
  set -a
  # shellcheck source=/dev/null
  . "$ONTHAT_SITE_ENV"
  set +a
  eval "$_onthat_env"  # the environment's own ONTHAT_ values, back on top
  unset _onthat_env
fi

site_require() {  # site_require KEY…: exit 1 naming each KEY that is unset or empty
  local key missing=""
  for key in "$@"; do
    [[ -n "${!key:-}" ]] || missing="${missing} ${key}"
  done
  if [[ -n "$missing" ]]; then
    echo "✖ missing site setting(s):${missing}" >&2
    echo "  Set them in ${ONTHAT_SITE_ENV} (start from deploy/site.env.example) or export them." >&2
    exit 1
  fi
}
