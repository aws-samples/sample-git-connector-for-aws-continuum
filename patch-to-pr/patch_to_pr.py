#!/usr/bin/env python3
"""Turn a Continuum patch delivered to S3 into a branch + PR/MR on the source platform.

Triggered by EventBridge (S3 Object Created under continuum-patches/) via CodeBuild.
Env: BUCKET, PATCH_KEY, SECRET_ID, TOPIC_ARN, AWS_REGION (set by CodeBuild).

Never pushes to the target branch, never merges. Any failure ends in a notification.
"""
import json
import os
import re
import subprocess
import sys
import tempfile

import boto3

import adapters
import notify
import safety

BOT_NAME = "AWS Continuum Bot"
BOT_EMAIL = "continuum-bot@noreply.local"


class Stop(Exception):
    """Handled stop: notify and exit 0."""


def run(cmd, cwd=None, env=None, check=True):
    print("+ " + " ".join(cmd))
    p = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)
    if p.stdout:
        print(p.stdout[-4000:])
    if p.stderr:
        print(p.stderr[-4000:], file=sys.stderr)
    if check and p.returncode != 0:
        raise subprocess.CalledProcessError(p.returncode, cmd, p.stdout, p.stderr)
    return p


def load_metas(s3, bucket):
    metas = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="meta/"):
        for obj in page.get("Contents", []):
            if obj["Key"].endswith(".json"):
                body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
                m = json.loads(body)
                metas[m.get("name") or obj["Key"][5:-5]] = m
    return metas


# Observed 2026-11-25:
#   continuum-patches/<environmentId>/<issueId>/<repoName>-<patchId>.patch
# where <repoName> is the uploaded zip name without ".zip" and <patchId> is 32 hex chars.
_PATCH_KEY = re.compile(
    r"^continuum-patches/(?P<env>[^/]+)/(?P<issue>[^/]+)/(?P<repo>.+)-(?P<patch>[0-9a-f]{32})\.patch$")


def parse_patch_key(key):
    m = _PATCH_KEY.match(key)
    return m.groupdict() if m else None


def resolve_repo(patch_key, patch_text, metas):
    """Find which repo a patch belongs to.

    Uses the observed key layout first; falls back to heuristics for other layouts.
    """
    if not metas:
        raise Stop("no meta/*.json found; register a repo with scripts/register-repo.sh first")
    parsed = parse_patch_key(patch_key)
    if parsed:
        if parsed["repo"] in metas:
            return metas[parsed["repo"]]
        raise Stop(f"patch is for repo '{parsed['repo']}' but meta/{parsed['repo']}.json not found")
    segments = set(re.split(r"[/]", patch_key))
    hits = [n for n in metas if n in segments or any(s.startswith(n + ".") for s in segments)]
    if len(hits) == 1:
        return metas[hits[0]]
    hits = [n for n in metas if re.search(rf"(^|[\s/]){re.escape(n)}([\s/.]|$)", patch_text[:2000])]
    if len(hits) == 1:
        return metas[hits[0]]
    if len(metas) == 1:
        return next(iter(metas.values()))
    raise Stop(f"cannot determine repository for {patch_key}; candidates={sorted(metas)}")


# CodeCommit needs no token: git signs each request with the CodeBuild role's credentials.
CODECOMMIT_HELPER = "!aws codecommit credential-helper $@"


def creds_for(secret, meta):
    if meta["platform"].lower() == "codecommit":
        try:
            adapters.codecommit_location(meta["clone_url"])
        except ValueError as e:
            raise Stop(str(e))
        return {"credential_helper": CODECOMMIT_HELPER}
    c = secret.get("repos", {}).get(meta["name"]) or secret.get("platforms", {}).get(meta["platform"]) \
        or secret.get("default")
    if not c or not c.get("token") or c["token"] == "REPLACE_ME":
        raise Stop(f"no credentials configured for {meta['name']} / {meta['platform']}")
    return c


def git_env(workdir, creds):
    if creds.get("credential_helper"):
        # GIT_CONFIG_* (git 2.31+) applies to every git command run with this env. The empty
        # helper first clears any helper from the system or global config.
        return dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="3",
                    GIT_CONFIG_KEY_0="credential.helper", GIT_CONFIG_VALUE_0="",
                    GIT_CONFIG_KEY_1="credential.helper", GIT_CONFIG_VALUE_1=creds["credential_helper"],
                    GIT_CONFIG_KEY_2="credential.UseHttpPath", GIT_CONFIG_VALUE_2="true")
    askpass = os.path.join(workdir, "askpass.sh")
    with open(askpass, "w") as f:
        f.write('#!/bin/sh\ncase "$1" in *sername*) echo "$GIT_USER";; *) echo "$GIT_PASS";; esac\n')
    os.chmod(askpass, 0o700)
    env = dict(os.environ, GIT_ASKPASS=askpass, GIT_TERMINAL_PROMPT="0",
               GIT_USER=creds.get("username", "oauth2"), GIT_PASS=creds["token"])
    return env


def issue_id_from_key(key):
    parsed = parse_patch_key(key)
    if parsed:
        return parsed["issue"]
    base = os.path.basename(key)
    base = re.sub(r"\.(patch|diff|txt)$", "", base)
    return re.sub(r"[^A-Za-z0-9._-]", "-", base)[:60] or "patch"


def main():
    bucket, key = os.environ["BUCKET"], os.environ["PATCH_KEY"]
    s3 = boto3.client("s3")
    sns = boto3.client("sns")
    s3_uri = f"s3://{bucket}/{key}"
    try:
        secret = json.loads(boto3.client("secretsmanager")
                            .get_secret_value(SecretId=os.environ["SECRET_ID"])["SecretString"])
    except Exception as e:
        notify.send("[Continuum] patch-to-pr cannot read credentials secret",
                    f"{type(e).__name__}: {e}\nPatch: {s3_uri}", None, sns)
        raise
    webhook = secret.get("webhook")

    try:
        patch_text = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8", "replace")
        if not safety.looks_like_patch(patch_text):
            print(f"{key} does not look like a patch; ignoring")
            return 0

        meta = resolve_repo(key, patch_text, load_metas(s3, bucket))
        problems = safety.check(patch_text)
        if problems:
            raise Stop("safety check failed, PR not created:\n- " + "\n- ".join(problems))

        creds = creds_for(secret, meta)
        try:
            adapters.require_private(meta, creds)
        except adapters.NotPrivate as e:
            raise Stop(f"{e}. A patch discloses the vulnerability to everyone who can read the "
                       "repository, so no branch was pushed. Make the repository private, then "
                       "re-run patch-to-pr for this patch.")
        issue = issue_id_from_key(key)
        branch = f"continuum/{issue}"
        base = meta["branch"]

        with tempfile.TemporaryDirectory() as wd:
            env = git_env(wd, creds)
            repo_dir = os.path.join(wd, "repo")
            patch_file = os.path.join(wd, "fix.patch")
            with open(patch_file, "w") as f:
                f.write(patch_text)

            run(["git", "clone", "--depth", "50", "-b", base, meta["clone_url"], repo_dir], env=env)
            if run(["git", "ls-remote", "--exit-code", "--heads", "origin", branch],
                   cwd=repo_dir, env=env, check=False).returncode == 0:
                raise Stop(f"branch {branch} already exists; skipping duplicate")

            run(["git", "checkout", "-b", branch], cwd=repo_dir)
            if run(["git", "apply", "--check", patch_file], cwd=repo_dir, check=False).returncode == 0:
                run(["git", "apply", "--index", patch_file], cwd=repo_dir)
            elif run(["git", "apply", "--3way", patch_file], cwd=repo_dir, check=False).returncode == 0:
                print("applied with --3way")
            else:
                raise Stop(f"patch does not apply cleanly on {base} (code changed since scan?)")

            title = f"[skip ci] fix: AWS Continuum {issue}"
            run(["git", "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}",
                 "commit", "-m", title, "-m", f"Patch: {s3_uri}\nScanned commit: {meta.get('commit', '')}"],
                cwd=repo_dir)
            run(["git", "push", "origin", f"HEAD:refs/heads/{branch}"], cwd=repo_dir, env=env)

        body = (f"Automated fix proposed by AWS Continuum.\n\nPatch: {s3_uri}\n"
                f"Scanned commit: {meta.get('commit', '')}\n\nReview carefully before merging. "
                "CI was skipped via [skip ci]; trigger it manually after review.")
        try:
            url = adapters.get(meta["platform"])(meta, creds, branch, base, title, body)
            notify.send(f"[Continuum] PR created: {meta['name']}", f"{url}\nbranch: {branch}\n{s3_uri}",
                        webhook, sns)
        except adapters.ManualPR as e:
            notify.send(f"[Continuum] Branch pushed, open PR manually: {meta['name']}",
                        f"{e}\n{s3_uri}", webhook, sns)
        return 0

    except Stop as e:
        print(f"STOP: {e}")
        notify.send("[Continuum] Patch needs manual handling",
                    f"{e}\nPatch: {s3_uri}\nDownload it from S3 or the Continuum console.", webhook, sns)
        return 0
    except Exception as e:
        notify.send("[Continuum] patch-to-pr failed", f"{type(e).__name__}: {e}\nPatch: {s3_uri}", webhook, sns)
        raise


if __name__ == "__main__":
    sys.exit(main())
