#!/usr/bin/env bash
# One-screen status: email subscription, registered repos, last repo-sync,
# recent scans, issues, and recent patch-to-pr builds. Read-only.
# Usage: scripts/status.sh [params.env]
set -euo pipefail
source "$(dirname "$0")/lib.sh"
case "${1:-}" in -h|--help) sed -n '2,/^[^#]/{/^#/p;}' "$0"; exit 0 ;; esac
load_params "${1:-}"

BUCKET="$(stack_output BucketName)"
[ -n "$BUCKET" ] || die "Cannot read stack ${STACK_NAME} (Region ${AWS_REGION}). Run scripts/install.sh first"
export BUCKET STACK_NAME PROJECT_NAME
ENV_ID="$(param EnvironmentId 2>/dev/null || true)"
TOPIC="$(stack_output NotificationTopicArn)"
EMAIL="$(param NotificationEmail 2>/dev/null || true)"
DLQ_URL="$(stack_output PatchEventsDLQUrl)"
export ENV_ID TOPIC EMAIL DLQ_URL

python3 - <<'PY'
import json, os, subprocess
from collections import Counter

R = os.environ["AWS_REGION"]
P = os.environ["PROJECT_NAME"]
B = os.environ["BUCKET"]
ENV = os.environ.get("ENV_ID", "")

def aws(*args):
    r = subprocess.run(["aws", *args, "--region", R, "--output", "json"], capture_output=True, text=True)
    if r.returncode:
        return None
    return json.loads(r.stdout or "null")

def t(ts):
    return (ts or "")[:19].replace("T", " ")

def head(title):
    print(f"\n== {title}")

print(f"Deployment {os.environ['STACK_NAME']}  Region {R}")
print(f"Bucket {B}")
print(f"Environment {ENV or '(not created; run scripts/install.sh)'}")

head("Email subscription")
email, topic = os.environ.get("EMAIL"), os.environ.get("TOPIC")
if not email:
    print("NotificationEmail is not set")
elif topic:
    subs = (aws("sns", "list-subscriptions-by-topic", "--topic-arn", topic) or {}).get("Subscriptions", [])
    arn = next((s["SubscriptionArn"] for s in subs if s.get("Endpoint") == email), None)
    if arn is None:
        print(f"{email}: not subscribed; run scripts/deploy.sh again")
    elif arn == "PendingConfirmation":
        print(f"{email}: pending. Choose Confirm subscription in the email, or no notifications arrive")
    else:
        print(f"{email}: confirmed")

head("Registered repositories")
listing = aws("s3api", "list-objects-v2", "--bucket", B, "--prefix", "meta/") or {}
keys = [o["Key"] for o in listing.get("Contents", []) if o["Key"].endswith(".json")]
if not keys:
    print("None. Register one: scripts/register-repo.sh <HTTPS clone URL> --scan-now")
for k in keys:
    r = subprocess.run(["aws", "s3", "cp", f"s3://{B}/{k}", "-", "--region", R], capture_output=True, text=True)
    try:
        m = json.loads(r.stdout)
    except ValueError:
        print(f"  {k}: cannot read"); continue
    commit = (m.get("commit") or "")[:12] or "not uploaded yet"
    print(f"  {m.get('name',''):<24} {m.get('platform',''):<7} {m.get('branch',''):<10} {commit}")

def builds(project, n):
    ids = (aws("codebuild", "list-builds-for-project", "--project-name", project,
               "--sort-order", "DESCENDING") or {}).get("ids", [])[:n]
    if not ids:
        return []
    return (aws("codebuild", "batch-get-builds", "--ids", *ids) or {}).get("builds", [])

STATUS = {"SUCCEEDED": "succeeded", "FAILED": "failed", "IN_PROGRESS": "in progress", "STOPPED": "stopped",
          "FAULT": "failed", "TIMED_OUT": "timed out"}

head("Last pull (repo-sync)")
sync = builds(f"{P}-repo-sync", 1)
if not sync:
    print("Has not run yet")
for b in sync:
    print(f"  {t(b.get('startTime'))}  {STATUS.get(b['buildStatus'], b['buildStatus'])}")
    if b["buildStatus"] in ("FAILED", "FAULT"):
        print(f"  Logs: aws logs tail /aws/codebuild/{P}-repo-sync --since 2h --region {R}")

head("Scans")
if ENV:
    scans = (aws("continuum", "list-code-scans", "--environment-id", ENV, "--max-results", "3") or {}).get("scans", [])
    if not scans:
        print("No scans yet")
    for s in scans[:3]:
        line = f"  {t(s.get('createdAt'))}  {s.get('status','')}"
        if s.get("completedAt"):
            line += f"  completed {t(s['completedAt'])}"
        if s.get("failureMessage"):
            msg = s["failureMessage"]
            if "No successful Build" in msg:
                msg += " (the empty first scan when the environment was created; ignore it)"
            line += f"\n      {msg}"
        print(line)
    if scans and not scans[0].get("completedAt"):
        print("  Scan in progress; usually 15-20 minutes")

    head("Vulnerabilities")
    issues = (aws("continuum", "list-code-issues", "--environment-id", ENV) or {}).get("items", [])
    if not issues:
        print("None yet")
    else:
        sev = Counter(i.get("severity", "?") for i in issues)
        print("  %d in total: %s" % (len(issues), ", ".join(f"{k} {v}" for k, v in sev.most_common())))
        for i in sorted(issues, key=lambda x: x.get("updatedAt", ""), reverse=True)[:10]:
            print(f"  {i.get('severity',''):<8} {i.get('status',''):<12} {i['issueId']}  {i.get('name','')[:60]}")

head("Patch write-back (patch-to-pr, last 5)")
pr = builds(f"{P}-patch-to-pr", 5)
if not pr:
    print("No patches yet")
for b in pr:
    print(f"  {t(b.get('startTime'))}  {STATUS.get(b['buildStatus'], b['buildStatus'])}")
if any(b["buildStatus"] in ("FAILED", "FAULT") for b in pr):
    print(f"  Logs: aws logs tail /aws/codebuild/{P}-patch-to-pr --since 2h --region {R}")

dlq = os.environ.get("DLQ_URL")
if dlq:
    attrs = (aws("sqs", "get-queue-attributes", "--queue-url", dlq,
                 "--attribute-names", "ApproximateNumberOfMessages") or {}).get("Attributes", {})
    n = int(attrs.get("ApproximateNumberOfMessages", "0"))
    if n:
        print(f"  Warning: {n} patch event(s) could not start patch-to-pr within 24 hours and are in the dead-letter queue. See \"Troubleshooting\" in DEPLOY.html")
PY
