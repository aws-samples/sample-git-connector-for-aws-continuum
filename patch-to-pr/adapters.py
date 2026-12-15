"""Create a pull/merge request on the source platform.

Each adapter: create_pr(meta, creds, head, base, title, body) -> PR URL.
Raise ManualPR when the PR/MR cannot be created automatically: the branch is already
pushed and the notification asks a human to open the PR/MR.

Implemented: gitee (gitee.com or a private Gitee deployment via api_base) and codeup
(Alibaba Cloud Yunxiao Codeup, central and region edition, via the Yunxiao OpenAPI).
Every platform also needs a visibility check (VISIBILITY); patch-to-pr writes back only
to private repositories.
"""
import json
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


VISIBILITY = {"gitee": _gitee_visibility, "codeup": _codeup_visibility}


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


ADAPTERS = {
    "gitee": gitee,
    "codeup": codeup,
}


def get(platform):
    try:
        return ADAPTERS[platform.lower()]
    except KeyError:
        raise ValueError(f"unknown platform {platform!r}; choose one of {sorted(ADAPTERS)}")
