#!/usr/bin/env bash
# Deploy (or update) the connector stack and publish the patch-to-pr tooling.
# Usage: scripts/deploy.sh [params.env]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PARAMS_FILE="${1:-$ROOT/params.env}"
[ -f "$PARAMS_FILE" ] || { echo "missing $PARAMS_FILE (copy params.example.env)"; exit 1; }

# Template parameter names (the indented keys under "Parameters:")
TEMPLATE_PARAMS=" $(sed -n '/^Parameters:/,/^[A-Za-z]/s/^  \([A-Za-z0-9]*\):$/\1/p' "$ROOT/template.yaml" | tr '\n' ' ') "

# Read KEY=VALUE lines (ignore comments/blank). Keys the template does not define are
# skipped, so a params.env from an older version still deploys.
OVERRIDES=()
while IFS='=' read -r k v; do
  [[ -z "$k" || "$k" == \#* ]] && continue
  case "$k" in
    AWS_REGION) AWS_REGION="$v" ;;
    STACK_NAME) STACK_NAME="$v" ;;
    *) if [[ "$TEMPLATE_PARAMS" == *" $k "* ]]; then OVERRIDES+=("$k=$v")
       else echo "Warning: $k is not a template parameter; ignored" >&2; fi ;;
  esac
done < "$PARAMS_FILE"
: "${AWS_REGION:?AWS_REGION not set}" "${STACK_NAME:?STACK_NAME not set}"

echo ">> Identity"
aws sts get-caller-identity --output table

echo ">> Deploying stack $STACK_NAME in $AWS_REGION"
aws cloudformation deploy \
  --region "$AWS_REGION" \
  --stack-name "$STACK_NAME" \
  --template-file "$ROOT/template.yaml" \
  --capabilities CAPABILITY_NAMED_IAM \
  --no-fail-on-empty-changeset \
  --parameter-overrides "${OVERRIDES[@]}"

BUCKET="$(aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text)"

echo ">> Publishing patch-to-pr tooling to s3://$BUCKET/tooling/patch-to-pr.zip"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
(cd "$ROOT/patch-to-pr" && zip -qr "$TMP/patch-to-pr.zip" . -x '__pycache__/*' '*.pyc')
aws s3 cp --region "$AWS_REGION" "$TMP/patch-to-pr.zip" "s3://$BUCKET/tooling/patch-to-pr.zip"

echo ">> Stack outputs"
aws cloudformation describe-stacks --region "$AWS_REGION" --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs" --output table

# scripts/install.sh calls this script and prints its own next steps.
[ -n "${CONNECTOR_INSTALL:-}" ] && exit 0

cat <<EOF

Next steps (scripts/install.sh does all of these for you):
  1. scripts/set-credentials.sh <gitee|codeup> <username>
  2. First time only: create the Continuum integration + environment
     (scripts/install.sh, or python3 scripts/setup_continuum.py --stack-name $STACK_NAME --region $AWS_REGION)
  3. Put the EnvironmentId into $PARAMS_FILE and re-run this script to scope permissions and enable the schedule.
EOF
