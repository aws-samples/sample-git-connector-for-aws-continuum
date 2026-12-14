#!/usr/bin/env python3
"""Re-deliver Continuum patches whose S3 delivery failed (e.g. S3_ACCESS_DENIED).

Continuum does not retry failed deliveries. Patches remain available as PATCH
artifacts on each issue; this script fetches them and writes each one to the S3
key Continuum intended, which triggers the normal EventBridge -> CodeBuild ->
PR flow. Verifies the SHA-256 reported by Continuum before writing.

Usage:
  python3 scripts/redeliver_patches.py --environment-id <id> --region us-east-1 [--dry-run]
      [--status FAILED] [--status SUCCEEDED] [--interval 60]

--interval spaces out writes so patch-to-pr builds stay under the project's
concurrent build limit (2).
"""
import argparse
import hashlib
import sys
import time

import boto3


def patch_artifacts(ct, env, issue):
    token = None
    while True:
        kw = {"environmentId": env, "issueId": issue}
        if token:
            kw["nextToken"] = token
        r = ct.list_code_issue_artifacts(**kw)
        for a in r.get("items", []):
            if a.get("artifactType") == "PATCH":
                yield a["artifactId"]
        token = r.get("nextToken")
        if not token:
            return


def completed_issues(ct, env):
    token = None
    while True:
        kw = {"environmentId": env}
        if token:
            kw["nextToken"] = token
        r = ct.list_code_issues(**kw)
        for i in r.get("items", []):
            if i.get("status") == "COMPLETED":
                yield i
        token = r.get("nextToken")
        if not token:
            return


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--environment-id", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--status", action="append",
                    help="Delivery status to redeliver; repeatable (default: FAILED). "
                         "Use --status SUCCEEDED to re-trigger patch-to-pr for delivered patches.")
    ap.add_argument("--interval", type=int, default=60, help="Seconds between writes (default 60)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    statuses = set(args.status or ["FAILED"])

    session = boto3.Session(region_name=args.region)
    ct, s3 = session.client("continuum"), session.client("s3")
    todo = []
    for issue in completed_issues(ct, args.environment_id):
        for art in patch_artifacts(ct, args.environment_id, issue["issueId"]):
            body = ct.get_code_issue_artifact(environmentId=args.environment_id, issueId=issue["issueId"],
                                              artifactId=art)["body"].get("patch", {})
            delivery = body.get("delivery", {})
            target = delivery.get("target", {}).get("s3")
            if delivery.get("status") not in statuses or not target:
                continue
            text = body.get("patch", "")
            sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if body.get("patchSha256") and sha != body["patchSha256"]:
                print(f"SKIP sha mismatch: {issue['name'][:60]}")
                continue
            todo.append((issue["name"], target["bucket"], target["key"], text, body.get("format")))

    print(f"{len(todo)} patch(es) with delivery status in {sorted(statuses)}")
    for n, (name, bucket, key, text, fmt) in enumerate(todo, 1):
        print(f"[{n}/{len(todo)}] {fmt} {name[:70]}\n    -> s3://{bucket}/{key}")
        if args.dry_run:
            continue
        s3.put_object(Bucket=bucket, Key=key, Body=text.encode("utf-8"), ContentType="text/x-patch")
        if n < len(todo):
            time.sleep(args.interval)
    if args.dry_run:
        print("dry run: nothing written")


if __name__ == "__main__":
    sys.exit(main())
