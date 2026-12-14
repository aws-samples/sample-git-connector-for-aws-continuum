#!/usr/bin/env bash
# One-command install: deploy the stack, store platform credentials, create the Continuum
# integration + environment, then redeploy with the EnvironmentId. Safe to re-run: every
# step reuses what already exists.
#
# Usage:
#   scripts/install.sh                         # interactive: asks for each parameter when params.env is missing
#   scripts/install.sh params.env              # use an existing parameter file, no questions
# Options:
#   --allowed-domain D   private dependency registry the build may reach (repeatable); only applies when the environment is created
#   --skip-credentials   skip platform credentials (add them later with scripts/set-credentials.sh)
#   -y, --yes            deploy without asking for confirmation
set -euo pipefail
source "$(dirname "$0")/lib.sh"

DOMAINS=() SKIP_CREDS=0 ASSUME_YES=0 PARAMS_ARG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --allowed-domain) DOMAINS+=("$2"); shift 2 ;;
    --skip-credentials) SKIP_CREDS=1; shift ;;
    -y|--yes) ASSUME_YES=1; shift ;;
    -h|--help) sed -n '2,/^[^#]/{/^#/p;}' "$0"; exit 0 ;;
    --*) die "Unknown option $1" ;;
    *) PARAMS_ARG="$1"; shift ;;
  esac
done
PARAMS_FILE="${PARAMS_ARG:-$ROOT/params.env}"
INTERACTIVE=0; [ -t 0 ] && INTERACTIVE=1

ask() {  # ask "prompt" default -> echo answer
  local a; read -r -p "$1${2:+ [$2]}: " a; echo "${a:-$2}"
}
confirm() {  # confirm "question" -> 0 if yes (default yes)
  [ "$ASSUME_YES" = 1 ] && return 0
  local a; read -r -p "$1 [Y/n]: " a
  case "$a" in n|N|no|NO) return 1 ;; *) return 0 ;; esac
}

# ------------------------------------------------------------------ 0. preflight
step "Checking local tools"
for t in aws git zip python3; do
  command -v "$t" >/dev/null || die "Command ${t} not found. Install it and retry, or use AWS CloudShell, which has every tool preinstalled"
done
aws --version 2>&1 | grep -q '^aws-cli/2' || die "AWS CLI v2 is required (found: $(aws --version 2>&1))"
CALLER_ARN="$(aws sts get-caller-identity --query Arn --output text 2>/dev/null)" \
  || die "No usable AWS credentials. Run aws configure, aws configure sso or aws login first"
ACCOUNT="$(echo "$CALLER_ARN" | cut -d: -f5)"
echo "AWS identity: $CALLER_ARN"

# ------------------------------------------------------------------ 1. params
if [ ! -f "$PARAMS_FILE" ]; then
  [ "$INTERACTIVE" = 1 ] || die "${PARAMS_FILE} not found. Run this script interactively, or cp params.example.env params.env and fill it in"
  step "Deployment parameters (press Enter to accept the default in brackets)"
  while :; do
    REGION="$(ask "Region (us-east-1 or us-west-2)" us-east-1)"
    case "$REGION" in us-east-1|us-west-2) break ;; *) echo "  Continuum is available only in us-east-1 and us-west-2" ;; esac
  done
  while :; do
    PROJECT="$(ask "Deployment name (lowercase letters, digits and -, 3-41 characters)" continuum-connector)"
    [[ "$PROJECT" =~ ^[a-z0-9][a-z0-9-]{2,40}$ ]] && break || echo "  Invalid name"
  done
  while :; do
    EMAIL="$(ask "Email address for notifications" "")"
    [[ "$EMAIL" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]] && break || echo "  Enter a valid email address"
  done
  echo "How often to pull and scan:"
  echo "  1) daily at 02:00 Beijing time (default)  2) Mondays at 02:00 Beijing time  3) every 12 hours  4) manual only"
  case "$(ask "Choose" 1)" in
    2) SCHEDULE='cron(0 18 ? * SUN *)' ;;
    3) SCHEDULE='rate(12 hours)' ;;
    4) SCHEDULE='' ;;
    *) SCHEDULE='cron(0 18 * * ? *)' ;;
  esac
  echo "Does the code platform only accept connections from allowlisted IP addresses?"
  echo "  If so, CodeBuild needs one fixed outbound IP (a NAT gateway and an Elastic IP, billed by the hour)."
  case "$(ask "Create a fixed outbound IP? y/N" N)" in y|Y) FIXED_IP=true ;; *) FIXED_IP=false ;; esac
  cp "$ROOT/params.example.env" "$PARAMS_FILE"
  set_param AWS_REGION "$REGION"
  set_param STACK_NAME "$PROJECT"
  set_param ProjectName "$PROJECT"
  set_param NotificationEmail "$EMAIL"
  set_param SyncSchedule "$SCHEDULE"
  set_param FixedEgressIp "$FIXED_IP"
  set_param EnvironmentId ""
  echo "Wrote $PARAMS_FILE"
fi
AWS_REGION="" STACK_NAME="" PROJECT_NAME=""   # always take them from the file here
load_params "$PARAMS_FILE"
case "$AWS_REGION" in us-east-1|us-west-2) ;; *) die "AWS_REGION=${AWS_REGION}: Continuum is available only in us-east-1 and us-west-2" ;; esac
[[ "$PROJECT_NAME" =~ ^[a-z0-9][a-z0-9-]{2,40}$ ]] || die "ProjectName=${PROJECT_NAME}: use lowercase letters, digits and -, 3-41 characters"
[ "$(param EncryptionMode)" != SSE-KMS ] || warn "EncryptionMode=SSE-KMS makes patch delivery fail (S3_ACCESS_DENIED); use SSE-S3"

EXT_ID="$(param ExternalId)"
if [ -z "$EXT_ID" ] || [[ "$EXT_ID" == REPLACE* ]]; then
  set_param ExternalId "$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
  echo "Generated ExternalId"
fi

aws continuum list-environments --region "$AWS_REGION" --max-results 1 >/dev/null 2>&1 || {
  err="$(aws continuum list-environments --region "$AWS_REGION" --max-results 1 2>&1 || true)"
  case "$err" in
    *"Invalid choice"*|*"invalid choice"*) die "This AWS CLI does not know the continuum command. Upgrade AWS CLI v2 to the latest version" ;;
    *) die "Cannot call the Continuum API: $err" ;;
  esac
}

cat <<EOF

About to deploy:
  Account      $ACCOUNT
  Region       $AWS_REGION
  Deployment   $STACK_NAME
  Email        $(param NotificationEmail)
  Schedule     $(param SyncSchedule)
  Fixed IP     $(param FixedEgressIp)
EOF
if [ "$INTERACTIVE" = 1 ]; then confirm "Continue?" || die "Cancelled"; fi

ENV_ID="$(param EnvironmentId)"
FIRST_DEPLOY_HAD_ENV="$ENV_ID"

# ------------------------------------------------------------------ 2. deploy
step "[1/4] Deploying AWS resources (3-5 minutes)"
CONNECTOR_INSTALL=1 "$ROOT/scripts/deploy.sh" "$PARAMS_FILE"

# ------------------------------------------------------------------ 3. credentials
step "[2/4] Code platform credentials"
has_creds() {
  aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$(secret_id)" \
    --query SecretString --output text | python3 -c '
import json, sys
s = json.load(sys.stdin)
ok = [c for c in list(s.get("platforms", {}).values()) + list(s.get("repos", {}).values())
      if c.get("token") and c["token"] != "REPLACE_ME"]
sys.exit(0 if ok else 1)'
}
if has_creds; then
  "$ROOT/scripts/set-credentials.sh" --params "$PARAMS_FILE" --show
  echo "To change or add a platform, run: scripts/set-credentials.sh <gitee|codeup> <username>"
elif [ "$SKIP_CREDS" = 1 ] || [ "$INTERACTIVE" = 0 ]; then
  warn "No platform credentials yet. Before registering a repository, run: scripts/set-credentials.sh <gitee|codeup> <username>"
else
  retry_creds() {
    # Drop anything typed or pasted while git was running (e.g. an extra Enter after the
    # token), so it is not taken as the answer to the next question.
    while read -r -t 1 _; do :; done
    echo
    echo "Try again. The username and token must match the platform. To skip for now, press Ctrl+C and run scripts/set-credentials.sh later."
  }
  while :; do
    echo "Code platform: 1) Gitee   2) Alibaba Cloud Yunxiao Codeup"
    case "$(ask "Choose" 1)" in 2) P=codeup; U_HINT="Login account (the 登录账号 field on 个人设置 → 个人信息)" ;;
                              *) P=gitee;  U_HINT="Gitee username (the part after gitee.com/ in your profile URL, not oauth2)" ;; esac
    U="$(ask "$U_HINT" "")"
    URL="$(ask "HTTPS clone URL of a repository to verify the credentials (Enter to skip)" "")"
    if [ -n "$URL" ]; then
      "$ROOT/scripts/set-credentials.sh" --params "$PARAMS_FILE" "$P" "$U" --check "$URL" || { retry_creds; continue; }
    else
      "$ROOT/scripts/set-credentials.sh" --params "$PARAMS_FILE" "$P" "$U" || { retry_creds; continue; }
    fi
    a="$(ask "Add another platform? y/N" N)"; case "$a" in y|Y) ;; *) break ;; esac
  done
fi

# ------------------------------------------------------------------ 4. continuum
step "[3/4] Continuum integration and environment"
BUCKET="$(stack_output BucketName)"
ROLE_ARN="$(stack_output IntegrationRoleArn)"
[ -n "$BUCKET" ] && [ -n "$ROLE_ARN" ] || die "Cannot read the stack outputs. Check the status of $STACK_NAME in CloudFormation"

if [ -n "$ENV_ID" ] && aws continuum get-environment --region "$AWS_REGION" --environment-id "$ENV_ID" >/dev/null 2>&1; then
  echo "Environment exists: $ENV_ID"
  [ "${#DOMAINS[@]}" -eq 0 ] || warn "The environment already exists, so --allowed-domain was not applied. Change its network settings in the Continuum console"
else
  INTEG_ID="$(aws continuum list-integrations --region "$AWS_REGION" \
      --query "items[?name=='$PROJECT_NAME' && providerDetails.s3.bucket=='$BUCKET'].integrationId | [0]" --output text)"
  if [ -z "$INTEG_ID" ] || [ "$INTEG_ID" = None ]; then
    TOKEN="$(python3 -c 'import hashlib,sys; print(hashlib.sha256("|".join(sys.argv[1:]).encode()).hexdigest()[:32])' \
              integration "$PROJECT_NAME" "$BUCKET" "$ROLE_ARN" "$(param ExternalId)")"
    # ExternalId is part of the token: a reinstall with a regenerated ExternalId within
    # 8 hours would otherwise be rejected ("clientToken was already used with different
    # CreateIntegration parameters").
    PROVIDER="$(B="$BUCKET" R="$ROLE_ARN" E="$(param ExternalId)" python3 -c '
import json, os
print(json.dumps({"s3": {"bucket": os.environ["B"], "roleArn": os.environ["R"], "externalId": os.environ["E"]}}))')"
    INTEG_ID="$(aws continuum create-integration --region "$AWS_REGION" --name "$PROJECT_NAME" \
        --client-token "$TOKEN" --provider-configuration "$PROVIDER" --query integrationId --output text)"
    echo "Created S3 integration: $INTEG_ID"
  else
    echo "Reusing S3 integration: $INTEG_ID"
  fi

  ENV_ID="$(aws continuum list-environments --region "$AWS_REGION" \
      --query "items[?name=='$PROJECT_NAME'].environmentId | [0]" --output text)"
  if [ -z "$ENV_ID" ] || [ "$ENV_ID" = None ]; then
    CONFIG="$(I="$INTEG_ID" D="$(printf '%s\n' "${DOMAINS[@]+"${DOMAINS[@]}"}")" python3 -c '
import json, os
env = {"scanFrequency": "PT0H", "patchCreationPolicy": "ENABLED"}
domains = [d for d in os.environ["D"].splitlines() if d]
if domains:
    env["network"] = {"allowedDomains": domains}
print(json.dumps({"codeConfiguration": {
    "sourceConfiguration": {"s3Sources": [{"integrationId": os.environ["I"],
                                           "codePrefix": "code/", "contextPrefix": "context/"}]},
    "environmentConfiguration": env}}))')"
    ENV_ID="$(aws continuum create-environment --region "$AWS_REGION" --name "$PROJECT_NAME" \
        --configuration "$CONFIG" --query environmentId --output text)"
    echo "Created environment: $ENV_ID"
    echo "(Creating an environment starts a scan. There is no code yet, so that scan fails; this is expected)"
  else
    echo "Reusing environment: $ENV_ID"
  fi
  set_param EnvironmentId "$ENV_ID"
  echo "Wrote EnvironmentId to $PARAMS_FILE"
fi

# ------------------------------------------------------------------ 5. redeploy
step "[4/4] Enabling the scheduled pull"
if [ "$FIRST_DEPLOY_HAD_ENV" = "$ENV_ID" ]; then
  echo "Parameters unchanged; skipping the second deploy"
else
  CONNECTOR_INSTALL=1 "$ROOT/scripts/deploy.sh" "$PARAMS_FILE"
fi

# ------------------------------------------------------------------ summary
EMAIL="$(param NotificationEmail)"
PENDING=""
TOPIC="$(stack_output NotificationTopicArn)"
if [ -n "$EMAIL" ] && [ -n "$TOPIC" ]; then
  PENDING="$(aws sns list-subscriptions-by-topic --region "$AWS_REGION" --topic-arn "$TOPIC" \
      --query "Subscriptions[?Endpoint=='$EMAIL'].SubscriptionArn | [0]" --output text 2>/dev/null || true)"
fi
EGRESS_IP="$(stack_output EgressIp)"
cat <<EOF

========================================================
 Installation complete
   BucketName      $BUCKET
   EnvironmentId   $ENV_ID${EGRESS_IP:+
   EgressIp        $EGRESS_IP}
========================================================
Next steps:
EOF
N=1
if [ -n "$EGRESS_IP" ]; then
  echo "  $N. Add $EGRESS_IP to the IP allowlist of your code platform"; N=$((N+1))
fi
if [ "$PENDING" = PendingConfirmation ]; then
  echo "  $N. In $EMAIL, open the email \"AWS Notification - Subscription Confirmation\" and choose Confirm subscription"; N=$((N+1))
fi
cat <<EOF
  $N. Register a repository and scan it now:
       scripts/register-repo.sh <HTTPS clone URL> --scan-now
  $((N+1)). About 20 minutes later, check the results:
       scripts/status.sh
EOF
