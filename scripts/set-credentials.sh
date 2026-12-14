#!/usr/bin/env bash
# Write code-platform credentials (or the IM webhook) into <ProjectName>/git-credentials.
# Merges with what is already there, so adding codeup keeps an existing gitee entry.
#
# Usage:
#   scripts/set-credentials.sh gitee  <username>             # prompts for the token (hidden input)
#   scripts/set-credentials.sh codeup <login-account> --check https://codeup.aliyun.com/<organization-id>/<repo>.git
#   scripts/set-credentials.sh gitee  <username> --repo order-service   # credentials for one repository only
#   scripts/set-credentials.sh --webhook wecom|dingtalk|feishu <webhook URL>
#   scripts/set-credentials.sh --webhook none
#   scripts/set-credentials.sh --show
# Options:
#   --check URL      before saving, verify the credentials can read this repository (git ls-remote); nothing is saved on failure
#   --params FILE    parameter file (default params.env)
# Non-interactive: put the token in env GIT_TOKEN.
set -euo pipefail
source "$(dirname "$0")/lib.sh"

MODE=creds PLATFORM="" USERNAME="" REPO="" CHECK_URL="" HOOK_TYPE="" HOOK_URL="" PARAMS_ARG=""
POS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --check) CHECK_URL="$2"; shift 2 ;;
    --params) PARAMS_ARG="$2"; shift 2 ;;
    --webhook) MODE=webhook; HOOK_TYPE="${2:-}"; shift 2 || shift
               if [ $# -gt 0 ] && [[ "$1" != --* ]]; then HOOK_URL="$1"; shift; fi ;;
    --show) MODE=show; shift ;;
    -h|--help) sed -n '2,/^[^#]/{/^#/p;}' "$0"; exit 0 ;;
    --*) die "Unknown option $1" ;;
    *) POS+=("$1"); shift ;;
  esac
done
load_params "$PARAMS_ARG"
SECRET_ID="$(secret_id)"

current_secret() {
  aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$SECRET_ID" \
    --query SecretString --output text 2>/dev/null \
    || die "Cannot read secret ${SECRET_ID} (Region ${AWS_REGION}). Deploy first (scripts/install.sh)"
}

show() {
  current_secret | python3 -c '
import json, sys
s = json.load(sys.stdin)
def line(name, c):
    t = c.get("token", "")
    state = "not set" if not t or t == "REPLACE_ME" else "set (..." + t[-4:] + ")"
    return "  %-20s username=%s  token %s" % (name, c.get("username", ""), state)
print("Platform credentials:")
plats = s.get("platforms", {})
print("\n".join(line(k, c) for k, c in plats.items()) or "  (none)")
repos = s.get("repos", {})
if repos:
    print("Per-repository credentials:")
    print("\n".join(line(k, c) for k, c in repos.items()))
print("Chat webhook: " + (s.get("webhook") or {}).get("type", "none"))
'
}

save() {  # stdin: merged JSON
  local tmp; tmp="$(mktemp)"; chmod 600 "$tmp"
  cat > "$tmp"
  aws secretsmanager put-secret-value --region "$AWS_REGION" --secret-id "$SECRET_ID" \
    --secret-string "file://$tmp" --query VersionId --output text >/dev/null || { rm -f "$tmp"; die "Could not write the secret"; }
  rm -f "$tmp"
}

case "$MODE" in
  show)
    show ;;

  webhook)
    case "$HOOK_TYPE" in
      none) HOOK_URL="" ;;
      wecom|dingtalk|feishu) [[ "$HOOK_URL" == https://* ]] || die "Give a webhook URL that starts with https://" ;;
      *) die "--webhook supports only wecom | dingtalk | feishu | none" ;;
    esac
    current_secret | H_TYPE="$HOOK_TYPE" H_URL="$HOOK_URL" python3 -c '
import json, os, sys
s = json.load(sys.stdin)
s["webhook"] = {"type": os.environ["H_TYPE"], "url": os.environ["H_URL"]}
print(json.dumps(s, ensure_ascii=False, indent=2))' | save
    echo "Updated chat webhook: $HOOK_TYPE"
    ;;

  creds)
    [ "${#POS[@]}" -eq 2 ] || die "Usage: scripts/set-credentials.sh <gitee|codeup> <username> [--check <clone URL>] (--help for more)"
    PLATFORM="$(echo "${POS[0]}" | tr '[:upper:]' '[:lower:]')"; USERNAME="${POS[1]}"
    [[ "$PLATFORM" =~ ^[a-z0-9-]+$ ]] || die "Invalid platform name: $PLATFORM"
    [ "$PLATFORM" = gitee ] || [ "$PLATFORM" = codeup ] || warn "Only gitee and codeup are supported; saving as '$PLATFORM' anyway"
    [ "$USERNAME" != oauth2 ] || die "The username cannot be oauth2: use your Gitee username, or your Codeup login account"
    [ -z "$REPO" ] || [[ "$REPO" =~ ^[A-Za-z0-9._-]+$ ]] || die "--repo may contain only letters, digits, - _ and ."
    TOKEN="${GIT_TOKEN:-}"
    if [ -z "$TOKEN" ]; then
      [ -t 0 ] || die "When not running interactively, pass the token in the GIT_TOKEN environment variable"
      read -r -s -p "Paste the $PLATFORM token (input is hidden): " TOKEN; echo
    fi
    [ -n "$TOKEN" ] || die "The token is empty"
    if [ -n "$CHECK_URL" ]; then
      CHECK_URL="$(check_clone_url "$CHECK_URL")"
      echo "Verifying: git ls-remote $CHECK_URL (up to ${GIT_TIMEOUT:-30} seconds)"
      rc=0; ERR="$(git_with_creds "$USERNAME" "$TOKEN" ls-remote --heads "$CHECK_URL" 2>&1 >/dev/null)" || rc=$?
      if [ "$rc" = 124 ] || [[ "$ERR" == *"timed out"* ]] || [[ "$ERR" == *"too slow"* ]] || [[ "$ERR" == *"Could not resolve"* ]]; then
        die "Cannot reach the code platform ($(echo "$ERR" | tail -1)); nothing saved. Check whether the platform restricts access by IP address: CodeBuild pulls from AWS and would hit the same problem"
      elif [ "$rc" != 0 ]; then
        echo "The platform returned:" >&2
        echo "$ERR" | grep -E '^(remote|fatal):' | head -3 | sed 's/^/  /' >&2
        if [ "$PLATFORM" = codeup ]; then
          die "These credentials cannot read the repository; nothing saved. The username is the 登录账号 (login account) on 个人设置 → 个人信息, not the nickname or group name. Use a personal access token: write-back also uses it for the Yunxiao OpenAPI"
        fi
        die "These credentials cannot read the repository; nothing saved. Check the username, the token permissions, and that the account is a member of the repository"
      fi
      echo "Verified"
    fi
    current_secret | C_PLATFORM="$PLATFORM" C_USER="$USERNAME" C_TOKEN="$TOKEN" C_REPO="$REPO" python3 -c '
import json, os, sys
s = json.load(sys.stdin)
entry = {"username": os.environ["C_USER"], "token": os.environ["C_TOKEN"]}
if os.environ["C_REPO"]:
    s.setdefault("repos", {})[os.environ["C_REPO"]] = entry
else:
    s.setdefault("platforms", {})[os.environ["C_PLATFORM"]] = entry
s.setdefault("default", {"username": "oauth2", "token": "REPLACE_ME"})
s.setdefault("repos", {})
s.setdefault("webhook", {"type": "none", "url": ""})
print(json.dumps(s, ensure_ascii=False, indent=2))' | save
    unset TOKEN GIT_TOKEN
    echo "Saved to ${SECRET_ID}; takes effect immediately."
    show
    ;;
esac
