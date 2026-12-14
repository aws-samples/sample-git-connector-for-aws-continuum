import io
import json
import pathlib
import sys
import types
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "patch-to-pr"))
sys.modules.setdefault("boto3", types.ModuleType("boto3"))  # patch_to_pr imports boto3 at module level

import adapters  # noqa: E402
import patch_to_pr  # noqa: E402

CENTRAL = {"name": "Demo", "platform": "codeup", "branch": "master",
           "clone_url": "https://codeup.aliyun.com/60d54f3d/grp/Demo.git"}
REGION = {"name": "Demo", "platform": "codeup", "branch": "master",
          "clone_url": "https://acme-cn-shanghai.devops.aliyuncs.com/codeup/grp/Demo.git"}
CREDS = {"username": "u", "token": "pt-secret"}
MR_URL = "https://acme-cn-shanghai.devops.aliyuncs.com/codeup/grp/Demo/change/7"
ARGS = ("continuum/issue1", "master", "[skip ci] fix: AWS Continuum issue1", "body text")


def http_error(code, reason, body=b""):
    return urllib.error.HTTPError("u", code, reason, {}, io.BytesIO(body))


class CodeupMergeRequestTest(unittest.TestCase):
    def create(self, meta, responses):
        with mock.patch.object(adapters, "_request", side_effect=responses) as request:
            return adapters.get("codeup")(meta, CREDS, *ARGS), request

    def test_region_edition_request(self):
        url, request = self.create(REGION, [{"id": 2813489, "visibility": "private"}, {"detailUrl": MR_URL}])
        self.assertEqual(url, MR_URL)
        repo = "https://acme-cn-shanghai.devops.aliyuncs.com/oapi/v1/codeup/repositories/grp%2FDemo"
        get, post = request.call_args_list
        self.assertEqual(get.args, ("GET", repo))
        self.assertEqual(post.args, ("POST", repo + "/changeRequests"))
        self.assertEqual(post.kwargs["headers"], {"x-yunxiao-token": "pt-secret"})
        self.assertEqual(post.kwargs["body"], {
            "title": "[skip ci] fix: AWS Continuum issue1", "description": "body text",
            "sourceBranch": "continuum/issue1", "targetBranch": "master",
            "sourceProjectId": 2813489, "targetProjectId": 2813489, "createFrom": "WEB"})

    def test_central_edition_url(self):
        url, request = self.create(CENTRAL, [{"id": 1}, {"webUrl": MR_URL}])
        self.assertEqual(url, MR_URL)  # falls back to webUrl
        self.assertEqual(request.call_args_list[1].args[1],
                         "https://openapi-rdc.aliyuncs.com/oapi/v1/codeup/organizations/60d54f3d"
                         "/repositories/60d54f3d%2Fgrp%2FDemo/changeRequests")

    def test_missing_permission_falls_back_to_manual(self):
        err = http_error(403, "Forbidden", b'{"errorCode":"Forbidden","errorMessage":"no permission"}')
        with self.assertRaises(adapters.ManualPR) as cm:
            self.create(REGION, [{"id": 1}, err])
        msg = str(cm.exception)
        self.assertIn("HTTP 403 Forbidden", msg)
        self.assertIn("no permission", msg)
        self.assertIn("合并请求", msg)
        self.assertIn("from 'continuum/issue1' to 'master'", msg)
        self.assertNotIn("pt-secret", msg)

    def test_other_failures_fall_back_to_manual(self):
        for responses in ([http_error(500, "Server Error")],          # GetRepository fails
                          [{"visibility": "private"}],                # no repository ID
                          [{"id": 1}, urllib.error.URLError("timed out")]):
            with self.assertRaises(adapters.ManualPR) as cm:
                self.create(REGION, responses)
            self.assertNotIn("Merge requests", str(cm.exception))  # permission hint only for 401/403

    def test_unsupported_clone_url_falls_back_to_manual(self):
        with self.assertRaises(adapters.ManualPR):
            self.create(dict(REGION, clone_url="https://example.com/grp/Demo.git"), [])


PATCH = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1 +1 @@
-a
+b
"""
KEY = "continuum-patches/env/issue1/Demo-" + "0" * 32 + ".patch"


class FakeBody:
    def read(self):
        return PATCH.encode()


def fake_run(cmd, **_):
    # The branch does not exist yet (ls-remote exits 2); every other git command succeeds.
    return types.SimpleNamespace(returncode=2 if "ls-remote" in cmd else 0)


class PatchToPrCodeupTest(unittest.TestCase):
    def run_main(self, responses):
        s3 = mock.Mock()
        s3.get_object.return_value = {"Body": FakeBody()}
        secret = {"SecretString": json.dumps({"platforms": {"codeup": CREDS}})}
        clients = {"s3": s3, "sns": mock.Mock(),
                   "secretsmanager": mock.Mock(get_secret_value=mock.Mock(return_value=secret))}
        env = {"BUCKET": "b", "PATCH_KEY": KEY, "SECRET_ID": "s"}
        with mock.patch.dict("os.environ", env), \
                mock.patch.object(patch_to_pr, "boto3", types.SimpleNamespace(client=clients.__getitem__)), \
                mock.patch.object(patch_to_pr, "load_metas", return_value={"Demo": REGION}), \
                mock.patch.object(patch_to_pr.safety, "check", return_value=[]), \
                mock.patch.object(patch_to_pr, "run", side_effect=fake_run) as run, \
                mock.patch.object(patch_to_pr.notify, "send") as send, \
                mock.patch.object(adapters, "_request", side_effect=responses):
            self.assertEqual(patch_to_pr.main(), 0)
        pushed = any(cmd.args[0][:2] == ["git", "push"] for cmd in run.call_args_list)
        return pushed, send.call_args[0]

    def test_merge_request_created(self):
        repo = {"id": 1, "visibility": "private"}
        pushed, (subject, text, *_) = self.run_main([repo, repo, {"detailUrl": MR_URL}])
        self.assertTrue(pushed)
        self.assertEqual(subject, "[Continuum] PR created: Demo")
        self.assertIn(MR_URL, text)

    def test_branch_pushed_when_merge_request_fails(self):
        repo = {"id": 1, "visibility": "private"}
        pushed, (subject, text, *_) = self.run_main([repo, repo, http_error(403, "Forbidden")])
        self.assertTrue(pushed)
        self.assertEqual(subject, "[Continuum] Branch pushed, open PR manually: Demo")
        self.assertIn("continuum/issue1", text)


if __name__ == "__main__":
    unittest.main()
