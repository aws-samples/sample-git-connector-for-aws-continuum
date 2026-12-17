"""Create a pull/merge request on the source platform.

Each adapter: create_pr(meta, creds, head, base, title, body) -> PR URL.
Raise ManualPR when the PR/MR cannot be created automatically: the branch is already
pushed and the notification asks a human to open the PR/MR.

Implemented: gitee (gitee.com or a private Gitee deployment via api_base), codeup
(Alibaba Cloud Yunxiao Codeup, central and region edition, via the Yunxiao OpenAPI) and
codecommit (AWS CodeCommit, with the CodeBuild role's IAM credentials instead of a token).
Every platform also needs a visibility check (VISIBILITY); patch-to-pr writes back only
to private repositories.
"""
import json
import re
import urllib.error
import urllib.parse
import urllib.request


class ManualPR(Exception):
    """Branch pushed, PR must be opened by a human."""


class NotPrivate(Exception):
    """The repository is not private, or its visibility could not be confirmed."""


def _request(method, url, headers=None, body=None, timeout=30):
    # Every request carries a platform token, so refuse anything but HTTPS (a mistyped
    # api_base such as http://host/api/v5 would otherwise send the token in clear text).
    if urllib.parse.urlparse(url).scheme != "https":
        raise ValueError(f"refusing to call a non-HTTPS URL: {url.split('?', 1)[0]}")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - scheme checked above
        return json.loads(resp.read().decode() or "{}")


def _owner_repo(path):
    owner, _, repo = path.strip("/").rpartition("/")
    if not owner:
        raise ValueError(f"repo must be owner/name, got {path!r}")
    return owner, repo


def gitee(meta, creds, head, base, title, body):
    api = (meta.get("api_base") or "https://gitee.com/api/v5").rstrip("/")
    owner, repo = _owner_repo(meta["repo"])
    r = _request("POST", f"{api}/repos/{owner}/{repo}/pulls", body={
        "access_token": creds["token"], "title": title, "head": head, "base": base, "body": body,
    })
    return r.get("html_url", "")


# ------------------------------------------------------------------ visibility
# A patch discloses the vulnerability it fixes to everyone who can read the repository.
# Like Continuum's native GitLab integration, write back only to private repositories, and
# treat "internal" (visible to every member of the enterprise or organization) as public.

def _gitee_visibility(meta, creds):
    api = (meta.get("api_base") or "https://gitee.com/api/v5").rstrip("/")
    owner, repo = _owner_repo(meta["repo"])
    q = urllib.parse.urlencode({"access_token": creds["token"]})
    r = _request("GET", f"{api}/repos/{owner}/{repo}?{q}")
    if r.get("public") or r.get("internal"):
        return "internal" if r.get("internal") else "public"
    return "private" if r.get("private") is True else "unknown"


def codeup_repository_url(meta):
    """GetRepository URL for a Codeup clone URL (Yunxiao central or region edition)."""
    u = urllib.parse.urlparse(meta["clone_url"])
    path = u.path.strip("/")
    path = path[:-4] if path.endswith(".git") else path
    if u.hostname == "codeup.aliyun.com":
        # Central edition: https://codeup.aliyun.com/<organizationId>/<group>/<repo>.git
        org = path.split("/", 1)[0]
        repo_id = urllib.parse.quote(path, safe="")
        return f"https://openapi-rdc.aliyuncs.com/oapi/v1/codeup/organizations/{org}/repositories/{repo_id}"
    if u.hostname and u.hostname.endswith(".devops.aliyuncs.com") and path.startswith("codeup/"):
        # Region edition: https://<org>-<region>.devops.aliyuncs.com/codeup/<group>/<repo>.git,
        # whose OpenAPI endpoint is the instance host itself.
        repo_id = urllib.parse.quote(path[len("codeup/"):], safe="")
        return f"https://{u.hostname}/oapi/v1/codeup/repositories/{repo_id}"
    raise NotPrivate(f"codeup: cannot derive the OpenAPI endpoint from {meta['clone_url']}")


def _codeup_visibility(meta, creds):
    r = _request("GET", codeup_repository_url(meta), headers={"x-yunxiao-token": creds["token"]})
    return r.get("visibility") or "unknown"


# scripts/register-repo.sh normalizes every accepted CodeCommit URL to this form.
# Repository names: letters, digits, . _ -, at most 100 characters, never ending in .git.
_CODECOMMIT_URL = re.compile(
    r"^https://git-codecommit\.(?P<region>[a-z]{2}(?:-[a-z]+)+-\d+)\.amazonaws\.com(?P<cn>\.cn)?"
    r"/v1/repos/(?P<name>[A-Za-z0-9._-]{1,100})/?$")


def codecommit_location(clone_url):
    """(region, repository name) of a CodeCommit HTTPS clone URL; ValueError if unsupported."""
    m = _CODECOMMIT_URL.match(clone_url or "")
    if not m:
        raise ValueError(f"codecommit: not a CodeCommit HTTPS clone URL: {clone_url!r}; expected "
                         "https://git-codecommit.<region>.amazonaws.com/v1/repos/<name>")
    region = m.group("region")
    if m.group("cn") or region.startswith(("cn-", "us-gov-")):
        # Continuum runs only in us-east-1 / us-west-2, so the stack and its IAM roles are in the
        # aws partition. IAM credentials do not work across partitions (aws-cn, aws-us-gov).
        raise ValueError(f"codecommit: {region} is outside the aws partition this stack runs in; "
                         "its IAM roles cannot reach China or GovCloud Regions")
    return region, m.group("name")


def _codecommit_client(region):
    import boto3  # CodeBuild has boto3; imported here so the token-based platforms do not need it
    return boto3.client("codecommit", region_name=region)


def _codecommit_visibility(meta, creds):
    # CodeCommit has no public or organization-wide visibility: every repository is reachable only
    # with IAM permissions in its own account. GetRepository resolves the name in the caller's
    # account and Region only, so a successful call confirms the repository exists in this
    # account; the stack's roles reach it only when register-repo.sh has tagged it.
    region, name = codecommit_location(meta["clone_url"])
    try:
        repo = _codecommit_client(region).get_repository(repositoryName=name)["repositoryMetadata"]
    except Exception as e:  # botocore ClientError / BotoCoreError; any failure means "not confirmed"
        raise NotPrivate(f"codecommit: GetRepository failed for {name} in {region}: {e}. If access was "
                         "denied, run scripts/register-repo.sh again: it tags the repository so this "
                         "deployment's roles may use it") from e
    return "private" if repo.get("repositoryName") == name else "unknown"


VISIBILITY = {"gitee": _gitee_visibility, "codeup": _codeup_visibility, "codecommit": _codecommit_visibility}


def visibility(meta, creds):
    """'private', 'internal', 'public' or 'unknown'; raises NotPrivate if the API call fails."""
    fn = VISIBILITY.get(meta["platform"].lower())
    if fn is None:
        raise NotPrivate(f"{meta['platform']}: no visibility check for this platform")
    try:
        return fn(meta, creds)
    except NotPrivate:
        raise
    except urllib.error.HTTPError as e:
        raise NotPrivate(f"could not read repository visibility: HTTP {e.code} {e.reason}") from e
    except (urllib.error.URLError, ValueError, KeyError) as e:
        raise NotPrivate(f"could not read repository visibility: {type(e).__name__}: {e}") from e


def require_private(meta, creds):
    """Raise NotPrivate unless the platform API reports the repository as private."""
    v = visibility(meta, creds)
    if v != "private":
        raise NotPrivate(f"repository visibility is '{v}', not private")


def codeup(meta, creds, head, base, title, body):
    """Open a merge request with the Yunxiao OpenAPI CreateChangeRequest.

    The token needs 代码管理 → 合并请求 (Merge requests): read/write. Tokens created for
    earlier versions may have only 代码仓库 (Code repository), so any failure here ends in
    ManualPR instead of a failed build: the branch is already pushed and a human can still
    open the merge request.
    """
    headers = {"x-yunxiao-token": creds["token"]}
    manual = f"open a merge request from '{head}' to '{base}' by hand"
    try:
        repo_url = codeup_repository_url(meta)
        # CreateChangeRequest takes the numeric repository ID, which GetRepository returns.
        repo_id = _request("GET", repo_url, headers=headers)["id"]
        r = _request("POST", f"{repo_url}/changeRequests", headers=headers, body={
            "title": title, "description": body, "sourceBranch": head, "targetBranch": base,
            "sourceProjectId": repo_id, "targetProjectId": repo_id, "createFrom": "WEB",
        })
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace").strip()[:300]
        hint = (" Check that the token has 代码管理 → 合并请求 (Merge requests): read/write."
                if e.code in (401, 403) else "")
        raise ManualPR(f"codeup: the merge request was not created: HTTP {e.code} {e.reason} "
                       f"{detail}".rstrip() + f".{hint} The branch is pushed; {manual}.") from e
    except (NotPrivate, urllib.error.URLError, ValueError, KeyError) as e:
        raise ManualPR(f"codeup: the merge request was not created: {type(e).__name__}: {e}. "
                       f"The branch is pushed; {manual}.") from e
    return r.get("detailUrl") or r.get("webUrl") or ""


def codecommit(meta, creds, head, base, title, body):
    """Open a pull request with CodeCommit CreatePullRequest, using the CodeBuild role.

    The branch is already pushed, so any failure ends in ManualPR instead of a failed build.
    """
    region, name = codecommit_location(meta["clone_url"])
    try:
        r = _codecommit_client(region).create_pull_request(
            title=title, description=body,
            targets=[{"repositoryName": name, "sourceReference": head, "destinationReference": base}])
        pr_id = r["pullRequest"]["pullRequestId"]
    except Exception as e:  # botocore ClientError / BotoCoreError, or an unexpected response
        raise ManualPR(f"codecommit: the pull request was not created: {type(e).__name__}: {e}. "
                       f"The branch is pushed; open a pull request from '{head}' to '{base}' by hand.") from e
    return (f"https://{region}.console.aws.amazon.com/codesuite/codecommit/repositories/"
            f"{urllib.parse.quote(name)}/pull-requests/{pr_id}/details?region={region}")


ADAPTERS = {
    "gitee": gitee,
    "codeup": codeup,
    "codecommit": codecommit,
}


def get(platform):
    try:
        return ADAPTERS[platform.lower()]
    except KeyError:
        raise ValueError(f"unknown platform {platform!r}; choose one of {sorted(ADAPTERS)}")
