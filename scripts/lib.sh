# shellcheck shell=bash
# Shared helpers for scripts/*.sh. Source it; do not execute.
# Requires bash 3.2+ (macOS default), AWS CLI v2, python3 (standard library only).

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

die()  { echo "Error: $*" >&2; exit 1; }
warn() { echo "Warning: $*" >&2; }
step() { echo; echo ">> $*"; }

# param KEY [FILE] -> last value of KEY=... in a params file
param() { sed -n "s/^$1=//p" "${2:-$PARAMS_FILE}" | tail -1; }

# set_param KEY VALUE [FILE] -> replace KEY=... in place, or append it
set_param() {
  python3 - "$1" "$2" "${3:-$PARAMS_FILE}" <<'PY'
import sys
key, value, path = sys.argv[1:]
lines = open(path).read().splitlines()
out, done = [], False
for line in lines:
    if line.startswith(key + "="):
        out.append(f"{key}={value}")
        done = True
    else:
        out.append(line)
if not done:
    out.append(f"{key}={value}")
open(path, "w").write("\n".join(out) + "\n")
PY
}

# load_params [FILE] -> sets PARAMS_FILE, AWS_REGION, STACK_NAME, PROJECT_NAME.
# Values in the file win over environment variables: CloudShell presets AWS_REGION to the
# console's region, which may differ from where the stack was deployed. Without a params
# file, AWS_REGION / STACK_NAME from the environment are used.
load_params() {
  PARAMS_FILE="${1:-${PARAMS_FILE:-$ROOT/params.env}}"
  local v
  if [ -f "$PARAMS_FILE" ]; then
    v="$(param AWS_REGION)";  [ -z "$v" ] || AWS_REGION="$v"
    v="$(param STACK_NAME)";  [ -z "$v" ] || STACK_NAME="$v"
    v="$(param ProjectName)"; [ -z "$v" ] || PROJECT_NAME="$v"
  fi
  STACK_NAME="${STACK_NAME:-continuum-connector}"
  PROJECT_NAME="${PROJECT_NAME:-$STACK_NAME}"
  [ -n "${AWS_REGION:-}" ] || die "AWS_REGION is not set: run scripts/install.sh first, or set the AWS_REGION environment variable"
  export AWS_REGION
}

# stack_output KEY -> CloudFormation output value ("" if missing)
stack_output() {
  local v
  v="$(aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name "$STACK_NAME" \
        --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text 2>/dev/null || true)"
  [ "$v" = "None" ] && v=""
  echo "$v"
}

secret_id() { echo "$PROJECT_NAME/git-credentials"; }

# git_with_creds USER TOKEN git-args... -> run git with credentials supplied through
# GIT_ASKPASS (never on the command line, never stored in a credential helper).
# Gives up after GIT_TIMEOUT seconds (default 30) so an unreachable host cannot hang
# the caller; returns 124 in that case.
git_with_creds() {
  local user="$1" token="$2"; shift 2
  local dir; dir="$(mktemp -d)"
  printf '#!/bin/sh\ncase "$1" in *sername*) echo "$GIT_USER";; *) echo "$GIT_PASS";; esac\n' > "$dir/askpass"
  chmod 700 "$dir/askpass"
  local rc=0 limit=()
  if command -v timeout >/dev/null; then limit=(timeout "${GIT_TIMEOUT:-30}")
  elif command -v perl >/dev/null; then  # macOS: no timeout(1); kill the whole process group,
    # otherwise an orphaned git-remote-https keeps the output pipe open and the caller still hangs
    limit=(perl -e '$t = shift; $p = fork; if (!$p) { setpgrp(0, 0); exec @ARGV; exit 127 }
      $SIG{ALRM} = sub { kill "KILL", -$p; exit 124 }; alarm $t; waitpid($p, 0); exit($? >> 8)' "${GIT_TIMEOUT:-30}")
  fi
  GIT_ASKPASS="$dir/askpass" GIT_TERMINAL_PROMPT=0 GIT_USER="$user" GIT_PASS="$token" \
    "${limit[@]+"${limit[@]}"}" git -c credential.helper= \
      -c http.lowSpeedLimit=1000 -c http.lowSpeedTime="${GIT_TIMEOUT:-30}" "$@" || rc=$?
  rm -rf "$dir"
  return $rc
}

# shellcheck disable=SC2034  # CRED_USER / CRED_TOKEN are read by the scripts that source this file
# read_creds PLATFORM [REPO_NAME] -> sets CRED_USER / CRED_TOKEN from the secret,
# using the same lookup order as patch-to-pr (repos -> platforms -> default).
read_creds() {
  local out
  out="$(aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$(secret_id)" \
          --query SecretString --output text | python3 -c '
import json, sys
s = json.load(sys.stdin)
platform, repo = sys.argv[1], sys.argv[2]
c = s.get("repos", {}).get(repo) or s.get("platforms", {}).get(platform) or s.get("default") or {}
if c.get("token") and c["token"] != "REPLACE_ME":
    print(c.get("username", "oauth2")); print(c["token"])
' "$1" "${2:-}")" || return 1
  CRED_USER="$(printf '%s\n' "$out" | sed -n 1p)"
  CRED_TOKEN="$(printf '%s\n' "$out" | sed -n 2p)"
  [ -n "$CRED_TOKEN" ]
}

# platform_from_url URL -> gitee | codeup | codecommit | ""
# Codeup has two domains: codeup.aliyun.com (classic) and
# <org>-<region>.devops.aliyuncs.com/codeup/... (new Yunxiao, region-based).
# CodeCommit: the HTTPS clone URL, or the git-remote-codecommit form codecommit::<region>://<name>.
platform_from_url() {
  case "$1" in
    https://gitee.com/*) echo gitee ;;
    https://codeup.aliyun.com/*) echo codeup ;;
    https://*.devops.aliyuncs.com/codeup/*) echo codeup ;;
    https://git-codecommit.*|codecommit:*) echo codecommit ;;
    *) echo "" ;;
  esac
}

# codecommit_clone_url URL -> https://git-codecommit.<region>.amazonaws.com/v1/repos/<name>
# Accepts that HTTPS clone URL or codecommit::<region>://[<profile>@]<name> (git-remote-codecommit;
# the profile is dropped: CodeBuild uses its own role). Dies for China and GovCloud Regions.
codecommit_clone_url() {
  local url="${1%/}" region name
  url="${url%.git}"   # CodeCommit repository names cannot end in .git
  case "$url" in
    https://git-codecommit.*.amazonaws.com/v1/repos/*)
      region="${url#https://git-codecommit.}"; region="${region%%.amazonaws.com/*}"
      name="${url#*/v1/repos/}" ;;
    https://git-codecommit.*.amazonaws.com.cn/*)
      region="${url#https://git-codecommit.}"; region="${region%%.*}" ;;
    codecommit::*://*)
      region="${url#codecommit::}"; region="${region%%://*}"
      name="${url#*://}"; name="${name#*@}" ;;
    codecommit:*)
      die "Put the Region in the URL: codecommit::<region>://<name>, or use the HTTPS clone URL" ;;
    *)
      die "Not a CodeCommit clone URL. Use https://git-codecommit.<region>.amazonaws.com/v1/repos/<name> (CodeCommit console → Clone URL → Clone HTTPS)" ;;
  esac
  case "$url:$region" in
    *.amazonaws.com.cn/*|*:cn-*|*:us-gov-*)
      die "CodeCommit in ${region:-a China Region} is not supported: this deployment runs in the aws partition (Continuum is only in us-east-1 / us-west-2), and its IAM roles cannot reach the aws-cn or aws-us-gov partition" ;;
  esac
  [[ "$region" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]+$ ]] || die "Cannot read the Region from $1"
  [[ "$name" =~ ^[A-Za-z0-9._-]{1,100}$ ]] || die "Invalid CodeCommit repository name '$name' in $1"
  echo "https://git-codecommit.$region.amazonaws.com/v1/repos/$name"
}

# check_clone_url URL -> dies with a hint unless URL looks like an HTTPS clone URL.
# Prints the normalized URL (".git" appended when missing: Codeup hangs on clone URLs
# without it instead of failing).
check_clone_url() {
  local url="$1" host
  [[ "$url" == https://* ]] || die "Use the HTTPS clone URL (https://...); SSH URLs are not supported"
  host="${url#https://}"; host="${host%%/*}"
  [[ "$host" != *@* ]] || die "Remove the user name from the clone URL ('${host%@*}@') and try again"
  # A URL ending in .git is a clone URL even when an organization or repository name
  # happens to look like a page path (for example .../changelog.git).
  case "${url%/}" in
    *.git) ;;
    */tree/*|*/blob/*|*/-/*|*/commits/*|*/merge_requests*|*/change/*)
      die "This is the repository web page URL, not the clone URL. On the repository page choose 克隆/下载 (Clone/Download) → HTTPS and copy the URL ending in .git" ;;
  esac
  url="${url%/}"
  if [[ "$url" != *.git ]]; then
    url="$url.git"
    warn "Appended .git to the URL: $url"
  fi
  echo "$url"
}
