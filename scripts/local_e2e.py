#!/usr/bin/env python3
"""Local end-to-end test of patch-to-pr against a REAL git platform, with AWS mocked (moto).

No AWS account needed. Generates a harmless patch (adds CONTINUUM_TEST.md), then runs
patch_to_pr.main() exactly as CodeBuild would: clone -> apply -> push branch -> create PR.

Usage (token via env, never on the command line):
  export GIT_TOKEN=<platform token>
  uv run --with boto3 --with moto python scripts/local_e2e.py \
      --platform gitee --repo <owner>/<repo> \
      --clone-url https://gitee.com/<owner>/<repo>.git \
      --username <gitee-username> --branch master
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

import boto3
from moto import mock_aws

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "patch-to-pr"))


def make_patch(clone_url, branch, username, token, workdir):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_USER=username, GIT_PASS=token)
    askpass = pathlib.Path(workdir, "askpass.sh")
    askpass.write_text('#!/bin/sh\ncase "$1" in *sername*) echo "$GIT_USER";; *) echo "$GIT_PASS";; esac\n')
    askpass.chmod(0o700)
    env["GIT_ASKPASS"] = str(askpass)
    repo = pathlib.Path(workdir, "seed")
    subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", branch, clone_url, str(repo)], env=env, check=True)
    (repo / "CONTINUUM_TEST.md").write_text(f"sample-git-connector-for-aws-continuum local e2e test {time.strftime('%F %T')}\n")
    subprocess.run(["git", "add", "-N", "CONTINUUM_TEST.md"], cwd=repo, check=True)
    return subprocess.run(["git", "diff"], cwd=repo, check=True, capture_output=True, text=True).stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--clone-url", required=True)
    ap.add_argument("--username", required=True, help="real platform username (Gitee rejects oauth2)")
    ap.add_argument("--branch", default="master")
    ap.add_argument("--api-base", default="")
    ap.add_argument("--name", default="e2e-repo")
    args = ap.parse_args()
    token = os.environ.get("GIT_TOKEN") or sys.exit("set GIT_TOKEN")

    with tempfile.TemporaryDirectory() as wd:
        patch = make_patch(args.clone_url, args.branch, args.username, token, wd)
        print(f">> generated patch ({len(patch)} bytes)")

    issue = f"e2e-{int(time.time())}"
    bucket = "local-e2e-continuum-connector"
    key = f"continuum-patches/{args.name}/{issue}.patch"
    with mock_aws():
        os.environ.update(AWS_DEFAULT_REGION="us-east-1", BUCKET=bucket, SECRET_ID="e2e", TOPIC_ARN="",
                          PATCH_KEY=key)
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=bucket)
        s3.put_object(Bucket=bucket, Key=f"meta/{args.name}.json", Body=json.dumps({
            "name": args.name, "platform": args.platform, "repo": args.repo, "clone_url": args.clone_url,
            "branch": args.branch, "commit": "local-e2e", "api_base": args.api_base}))
        s3.put_object(Bucket=bucket, Key=key, Body=patch)
        boto3.client("secretsmanager").create_secret(Name="e2e", SecretString=json.dumps({
            "default": {"username": args.username, "token": token}, "webhook": {"type": "none"}}))

        # Print notifications instead of sending them.
        import notify
        notify.send = lambda subject, text, webhook=None, sns=None: print(f"\n[NOTIFY] {subject}\n{text}\n")
        import patch_to_pr
        rc = patch_to_pr.main()
    print(f">> rc={rc}. Expect branch continuum/{issue} and a PR on {args.platform}.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
