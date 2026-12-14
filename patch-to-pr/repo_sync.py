#!/usr/bin/env python3
"""Scheduled pull: clone every registered repo, upload changed ones to S3, trigger one Continuum scan.

Runs in CodeBuild on an EventBridge schedule. Repos are registered by meta/<name>.json
(scripts/register-repo.sh). Credentials come from the same secret
as patch-to-pr (read access is enough here).
Env: BUCKET, SECRET_ID, TOPIC_ARN, ENV_ID, AWS_REGION; optional FORCE_SCAN=1.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid

import boto3

import notify
from patch_to_pr import Stop, creds_for, git_env, load_metas, run

CONTEXT_FILES = [".gitlab-ci.yml", ".coding-ci.yml", "Jenkinsfile", "buildspec.yml", ".drone.yml"]
CONTEXT_DIRS = [".workflow", ".gitea/workflows"]


def sync_repo(s3, bucket, meta, creds, work):
    name = meta["name"]
    repo_dir = os.path.join(work, name)
    env = git_env(work, creds)
    run(["git", "clone", "--depth", "1", "-b", meta["branch"], meta["clone_url"], repo_dir], env=env)
    head = run(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    try:
        s3.head_object(Bucket=bucket, Key=f"code/{name}.zip")
        uploaded = True
    except s3.exceptions.ClientError:
        uploaded = False
    if uploaded and head == meta.get("commit"):
        print(f"{name}: unchanged at {head[:12]}")
        return None

    zip_path = os.path.join(work, f"{name}.zip")
    excludes = [f":(exclude){p}" for p in meta.get("exclude", [])]
    run(["git", "archive", "--format=zip", "-o", zip_path, "HEAD", "--", "."] + excludes, cwd=repo_dir)
    s3.upload_file(zip_path, bucket, f"code/{name}.zip")

    ctx = [f for f in CONTEXT_FILES if os.path.isfile(os.path.join(repo_dir, f))]
    for d in CONTEXT_DIRS:
        full = os.path.join(repo_dir, d)
        if os.path.isdir(full):
            ctx += [f"{d}/{f}" for f in os.listdir(full) if f.endswith(".yml")]
    for f in ctx:
        s3.upload_file(os.path.join(repo_dir, f), bucket, f"context/{name}/{f.replace('/', '_')}")
    print(f"{name}: uploaded {head[:12]}")
    return head


def record_commits(s3, bucket, metas, changed):
    """Store the uploaded commit in meta/<name>.json. Call only after the scan was triggered:
    a repo whose commit is not recorded counts as changed on the next run, which retries the scan."""
    for name, head in changed.items():
        s3.put_object(Bucket=bucket, Key=f"meta/{name}.json",
                      Body=json.dumps(dict(metas[name], commit=head)).encode(),
                      ContentType="application/json")


def scan_token(changed):
    """clientToken for CreateCodeScan, unique per build.

    Continuum binds a token to the first scan it started, with no expiry, and returns that scan
    for every later request with the same token. A token derived from the commits alone would
    therefore make FORCE_SCAN, and a rescan after scripts/register-repo.sh clears the commit,
    silently return an old scan. The SDK's own retries inside this build reuse the token.
    """
    build = os.environ.get("CODEBUILD_BUILD_ID") or uuid.uuid4().hex
    return hashlib.sha256(json.dumps([build, changed], sort_keys=True).encode()).hexdigest()[:64]


def main():
    bucket, env_id = os.environ["BUCKET"], os.environ["ENV_ID"]
    s3 = boto3.client("s3")
    sns = boto3.client("sns")
    secret = json.loads(boto3.client("secretsmanager").get_secret_value(
        SecretId=os.environ["SECRET_ID"])["SecretString"])
    webhook = secret.get("webhook")

    metas = load_metas(s3, bucket)
    if not metas:
        print("no git repos registered under meta/; nothing to do")
        return 0

    changed, failed = {}, {}
    for name, meta in sorted(metas.items()):
        try:
            with tempfile.TemporaryDirectory() as work:
                head = sync_repo(s3, bucket, meta, creds_for(secret, meta), work)
            if head:
                changed[name] = head
        except (Stop, subprocess.CalledProcessError, KeyError) as e:
            failed[name] = f"{type(e).__name__}: {e}"
            print(f"{name}: FAILED {failed[name]}")

    if failed:
        notify.send("[Continuum] repo sync failed for some repos",
                    "\n".join(f"{n}: {e}" for n, e in failed.items()), webhook, sns)

    if not changed and os.environ.get("FORCE_SCAN") != "1":
        print("no changes; scan not triggered")
        return 1 if failed else 0

    try:
        r = boto3.client("continuum").create_code_scan(environmentId=env_id, clientToken=scan_token(changed))
        print(f"scan triggered: {json.dumps(r.get('scan', r), default=str)}")
    except Exception as e:  # e.g. concurrent scan limit; commits stay unrecorded, so the next run retries
        notify.send("[Continuum] scan not triggered", f"{type(e).__name__}: {e}\nchanged: {changed}",
                    webhook, sns)
        raise
    record_commits(s3, bucket, metas, changed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
