#!/usr/bin/env bash
# One vault sync with nextcloudcmd per folder, and a JSON status the runner shows in vault_sync_status.
# Runs on the management VM as the vault user, from vault-sync.service (see docs/deploy.md).
#
# Settings (environment, e.g. /etc/default/vault-sync):
#   NC_URL         Nextcloud URL, e.g. https://cloud.example.com
#   VAULT_DIR      local vault root (default /opt/infra-brain/vault)
#   VAULT_FOLDERS  "local=remote" pairs (default "documentacion=/Documentacion buenas-practicas=/BuenasPracticas")
#   STATUS_DIR     where status.json goes (default /var/lib/infra-brain/vault-sync), shared with the runner
set -u
: "${NC_URL:?NC_URL is not set}"
vault="${VAULT_DIR:-/opt/infra-brain/vault}"
folders="${VAULT_FOLDERS:-documentacion=/Documentacion buenas-practicas=/BuenasPracticas}"
status_dir="${STATUS_DIR:-/var/lib/infra-brain/vault-sync}"
mkdir -p "$status_dir"

started="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
results=""
ok=true
for pair in $folders; do
    local_dir="${pair%%=*}"
    remote="${pair#*=}"
    log="$(mktemp)"
    nextcloudcmd -n --non-interactive --path "$remote" "$vault/$local_dir" "$NC_URL" >"$log" 2>&1
    code=$?
    [ "$code" -eq 0 ] || ok=false
    # Last error-looking lines only: the log can be long and must not carry credentials (-n reads .netrc).
    errors="$(grep -iE 'error|fail|conflict' "$log" | tail -n 5 | sed 's/[[:cntrl:]]/ /g; s/\\/\\\\/g; s/"/\\"/g' | paste -sd '|' -)"
    rm -f "$log"
    results+="${results:+,}{\"folder\":\"$local_dir\",\"exit_code\":$code,\"errors\":\"$errors\"}"
done

tmp="$status_dir/.status.json.tmp"
printf '{"started_at":"%s","finished_at":"%s","ok":%s,"folders":[%s]}\n' \
    "$started" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$ok" "$results" >"$tmp"
mv -f "$tmp" "$status_dir/status.json"
$ok
