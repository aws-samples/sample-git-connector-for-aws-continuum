#!/usr/bin/env bash
# Register a repo for the scheduled pull (repo-sync). Writes meta/<name>.json only;
# the next repo-sync run clones it, uploads the code and triggers a scan.
#
# Usage (simple):
#   scripts/register-repo.sh https://gitee.com/my-org/order-service.git --scan-now
#   scripts/register-repo.sh https://codeup.aliyun.com/<organization-id>/continuum-demo.git --scan-now
#   scripts/register-repo.sh https://git-codecommit.us-east-1.amazonaws.com/v1/repos/order-service --scan-now
# Inferred from the URL unless given:
#   --platform  gitee.com -> gitee; codeup.aliyun.com or *.devops.aliyuncs.com/codeup -> codeup;
#               git-codecommit.<region>.amazonaws.com or codecommit::<region>://<name> -> codecommit;
#               any other host (e.g. a private Gitee deployment) needs --platform
#   --repo      URL path without leading / and trailing .git
#   --name      last path segment
#   --branch    remote default branch (git ls-remote, using the stored credentials)
# CodeCommit needs no stored credentials: the repository name comes from the URL and the default
# branch from GetRepository, using your AWS credentials. The script tags the repository
# continuum-connector=<ProjectName>; the deployment's IAM roles may use only repositories with that tag.
# Other options:
#   --api-base URL   private Gitee: https://<host>/api/v5
#   --exclude PATH   do not upload PATH (repeatable)
#   --scan-now       start repo-sync right after registering
#   --params FILE    params file (default params.env); BUCKET / AWS_REGION env vars also work
#   --clone-url URL  same as the positional URL (backward compatible)
set -euo pipefail
source "$(dirname "$0")/lib.sh"

NAME="" PLATFORM="" REPO="" CLONE_URL="" BRANCH="" API_BASE="" SCAN_NOW=0 PARAMS_ARG=""
EXCLUDES=()
while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="$2"; shift 2 ;;
    --platform) PLATFORM="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --clone-url) CLONE_URL="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --api-base) API_BASE="$2"; shift 2 ;;
    --exclude) EXCLUDES+=("$2"); shift 2 ;;
    --scan-now) SCAN_NOW=1; shift ;;
    --params) PARAMS_ARG="$2"; shift 2 ;;
    -h|--help) sed -n '2,/^[^#]/{/^#/p;}' "$0"; exit 0 ;;
    --*) die "Unknown option $1" ;;
    *) [ -z "$CLONE_URL" ] || die "Give only one repository URL"; CLONE_URL="$1"; shift ;;
  esac
done
[ -n "$CLONE_URL" ] || die "Missing repository URL. Usage: scripts/register-repo.sh <HTTPS clone URL> [--scan-now]"
if [ "$PLATFORM" = codecommit ] || { [ -z "$PLATFORM" ] && [ "$(platform_from_url "$CLONE_URL")" = codecommit ]; }; then
  PLATFORM=codecommit
  CLONE_URL="$(codecommit_clone_url "$CLONE_URL")"
else
  CLONE_URL="$(check_clone_url "$CLONE_URL")"
fi
if [ -n "$API_BASE" ]; then
  # The platform token is sent to this address, so it must be HTTPS.
  [[ "$API_BASE" == https://* ]] || die "--api-base must start with https:// (the platform token is sent to it)"
  api_host="${API_BASE#https://}"; api_host="${api_host%%/*}"
  [[ "$api_host" != *@* ]] || die "Remove the user name from --api-base and try again"
fi
HOSTPART="${CLONE_URL#https://}"; HOSTPART="${HOSTPART%%/*}"

load_params "$PARAMS_ARG"
if [ -z "${BUCKET:-}" ]; then
  BUCKET="$(stack_output BucketName)"
  [ -n "$BUCKET" ] || die "Cannot read BucketName of stack $STACK_NAME (Region ${AWS_REGION}). Run scripts/install.sh first"
fi

# ---- infer missing fields
PLATFORM="${PLATFORM:-$(platform_from_url "$CLONE_URL")}"
[ -n "$PLATFORM" ] || die "Cannot tell the platform from the URL; add --platform gitee or --platform codeup"
URL_PATH="${CLONE_URL#https://"$HOSTPART"/}"; URL_PATH="${URL_PATH%/}"; URL_PATH="${URL_PATH%.git}"
[ "$PLATFORM" != codecommit ] || REPO="${URL_PATH##*/}"
REPO="${REPO:-$URL_PATH}"
NAME="${NAME:-${URL_PATH##*/}}"
[[ "$NAME" =~ ^[A-Za-z0-9._-]+$ ]] || die "Repository name '$NAME' may contain only letters, digits, - _ and .; set one with --name"

if [ "$PLATFORM" = codecommit ]; then
  # ---- CodeCommit: no token. Your AWS credentials confirm the repository exists in this
  # account, read its default branch, and tag it so this deployment's roles may use it.
  # Every CodeCommit repository is private (reachable only with IAM permissions in its own
  # account), and GetRepository looks the name up in the caller's account only.
  CC_REGION="${HOSTPART#git-codecommit.}"; CC_REGION="${CC_REGION%%.*}"
  CC_JSON="$(aws codecommit get-repository --region "$CC_REGION" --repository-name "$REPO" --output json)" \
    || die "Cannot read CodeCommit repository $REPO in $CC_REGION with your AWS credentials. Check the name and Region; it must be in this AWS account"
  CC_ARN="$(printf '%s' "$CC_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["repositoryMetadata"]["Arn"])')"
  if [ -z "$BRANCH" ]; then
    BRANCH="$(printf '%s' "$CC_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["repositoryMetadata"].get("defaultBranch", ""))')"
    [ -n "$BRANCH" ] || die "Repository $REPO has no branch yet. Push code to it first, or set the branch with --branch"
  fi
  TAGGED="$(aws codecommit list-tags-for-resource --region "$CC_REGION" --resource-arn "$CC_ARN" \
            --query 'tags."continuum-connector"' --output text)" || die "Cannot read the tags of $CC_ARN"
  case "$TAGGED" in
    "$PROJECT_NAME"|""|None) ;;
    *) die "$REPO is tagged continuum-connector=$TAGGED, so it belongs to deployment '$TAGGED'. A repository can be used by one deployment only" ;;
  esac
elif [ -z "$BRANCH" ]; then
  read_creds "$PLATFORM" "$NAME" \
    || die "No $PLATFORM credentials in Secrets Manager yet. Run: scripts/set-credentials.sh $PLATFORM <username>"
  echo "Reading the default branch (up to ${GIT_TIMEOUT:-30} seconds)..."
  BRANCH="$(git_with_creds "$CRED_USER" "$CRED_TOKEN" ls-remote --symref "$CLONE_URL" HEAD 2>/dev/null \
            | sed -n 's#^ref: refs/heads/\([^[:space:]]*\)[[:space:]]*HEAD$#\1#p')" || true
  unset CRED_TOKEN
  [ -n "$BRANCH" ] || die "Cannot access the repository. Check the URL and credentials (scripts/set-credentials.sh --show), or set the branch with --branch"
fi

# ---- private repositories only: a patch discloses the vulnerability to everyone who can
# read the repository. patch-to-pr checks again before every write-back.
if [ "$PLATFORM" = codecommit ]; then
  :  # confirmed above with GetRepository
elif read_creds "$PLATFORM" "$NAME"; then
  VIS="$(M_PLATFORM="$PLATFORM" M_REPO="$REPO" M_CLONE_URL="$CLONE_URL" M_API_BASE="$API_BASE" \
         GIT_PASS="$CRED_TOKEN" python3 -c '
import os, sys
sys.path.insert(0, os.path.join(sys.argv[1], "patch-to-pr"))
import adapters
meta = {k: os.environ["M_" + k.upper()] for k in ["platform", "repo", "clone_url", "api_base"]}
try:
    print(adapters.visibility(meta, {"token": os.environ["GIT_PASS"]}))
except adapters.NotPrivate as e:
    print(f"error: {e}")' "$ROOT")"
  unset CRED_TOKEN
  case "$VIS" in
    private) echo "Repository visibility: private" ;;
    public|internal) die "Repository visibility is ${VIS}, not private. A patch discloses the vulnerability to everyone who can read the repository, so only private repositories are supported" ;;
    *) warn "Cannot confirm that the repository is private (${VIS}). patch-to-pr checks again before each write-back and writes nothing unless it is private" ;;
  esac
else
  warn "No $PLATFORM credentials; skipping the private repository check. patch-to-pr still checks before each write-back"
fi

# ---- avoid silently overwriting another repo with the same name
EXISTING="$(aws s3 cp --region "$AWS_REGION" --only-show-errors "s3://$BUCKET/meta/$NAME.json" - 2>/dev/null || true)"
if [ -n "$EXISTING" ]; then
  OLD_URL="$(printf '%s' "$EXISTING" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("clone_url",""))')"
  [ "$OLD_URL" = "$CLONE_URL" ] || die "Name '$NAME' is already used by $OLD_URL; choose another with --name"
  echo "Already registered; updating it (the next pull uploads and scans it again)"
fi

if [ "$PLATFORM" = codecommit ]; then
  if [ "$TAGGED" != "$PROJECT_NAME" ]; then
    aws codecommit tag-resource --region "$CC_REGION" --resource-arn "$CC_ARN" \
      --tags "continuum-connector=$PROJECT_NAME" || die "Cannot tag $CC_ARN"
  fi
  echo "Repository $CC_ARN is private and tagged continuum-connector=$PROJECT_NAME"
fi

M_NAME="$NAME" M_PLATFORM="$PLATFORM" M_REPO="$REPO" M_CLONE_URL="$CLONE_URL" M_BRANCH="$BRANCH" \
M_API_BASE="$API_BASE" M_EXCLUDE="$(printf '%s\n' "${EXCLUDES[@]+"${EXCLUDES[@]}"}")" \
python3 -c '
import json, os
m = {k: os.environ["M_" + k.upper()] for k in ["name", "platform", "repo", "clone_url", "branch", "api_base"]}
m["commit"] = ""
m["exclude"] = [x for x in os.environ["M_EXCLUDE"].splitlines() if x]
print(json.dumps(m))' | aws s3 cp --region "$AWS_REGION" --only-show-errors - "s3://$BUCKET/meta/$NAME.json" --content-type application/json

cat <<EOF
Registered:
  Name       $NAME
  Platform   $PLATFORM
  Repo       $REPO
  Branch     $BRANCH
  Location   s3://$BUCKET/meta/$NAME.json
EOF
COUNT="$(aws s3 ls --region "$AWS_REGION" "s3://$BUCKET/meta/" | grep -c '\.json$' || true)"
[ "$COUNT" -le 10 ] || warn "$COUNT repositories registered; the default limit is 10 per environment"

if [ "$SCAN_NOW" = 1 ]; then
  PROJECT="$PROJECT_NAME-repo-sync"
  BUILD_ID="$(aws codebuild start-build --region "$AWS_REGION" --project-name "$PROJECT" --query build.id --output text)" \
    || die "Could not start $PROJECT. Make sure scripts/install.sh completed"
  echo
  echo "Started the pull and scan: $BUILD_ID"
  echo "Check the scan results with scripts/status.sh in about 20 minutes."
else
  echo "The next scheduled pull scans it. To scan now, run again with --scan-now."
fi
