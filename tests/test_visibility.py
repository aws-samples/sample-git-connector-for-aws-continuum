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

GITEE = {"name": "repo-a", "platform": "gitee", "repo": "o/repo-a", "api_base": "",
         "clone_url": "https://gitee.com/o/repo-a.git", "branch": "master"}
CODEUP_CENTRAL = {"platform": "codeup", "clone_url": "https://codeup.aliyun.com/60d54f3d/grp/Demo.git"}
CODEUP_REGION = {"platform": "codeup", "clone_url": "https://acme-cn-shanghai.devops.aliyuncs.com/codeup/grp/Demo.git"}
CREDS = {"username": "u", "token": "t"}


def api_returns(body):
    return mock.patch.object(adapters, "_request", return_value=body)


class VisibilityTest(unittest.TestCase):
    def test_gitee_private(self):
        with api_returns({"private": True, "public": False, "internal": False}):
            adapters.require_private(GITEE, CREDS)

    def test_gitee_public_and_internal_rejected(self):
        for body, word in [({"private": False, "public": True, "internal": False}, "public"),
                           ({"private": False, "public": False, "internal": True}, "internal")]:
            with api_returns(body), self.assertRaisesRegex(adapters.NotPrivate, word):
                adapters.require_private(GITEE, CREDS)

    def test_missing_fields_rejected(self):
        with api_returns({}), self.assertRaisesRegex(adapters.NotPrivate, "unknown"):
            adapters.require_private(GITEE, CREDS)

    def test_api_error_rejected(self):
        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b""))
        with mock.patch.object(adapters, "_request", side_effect=err), \
                self.assertRaisesRegex(adapters.NotPrivate, "HTTP 401"):
            adapters.require_private(GITEE, CREDS)

    def test_codeup_urls(self):
        self.assertEqual(adapters.codeup_repository_url(CODEUP_CENTRAL),
                         "https://openapi-rdc.aliyuncs.com/oapi/v1/codeup/organizations/60d54f3d"
                         "/repositories/60d54f3d%2Fgrp%2FDemo")
        self.assertEqual(adapters.codeup_repository_url(CODEUP_REGION),
                         "https://acme-cn-shanghai.devops.aliyuncs.com/oapi/v1/codeup/repositories/grp%2FDemo")

    def test_codeup_internal_rejected(self):
        with api_returns({"visibility": "internal"}), self.assertRaisesRegex(adapters.NotPrivate, "internal"):
            adapters.require_private(CODEUP_CENTRAL, CREDS)
        with api_returns({"visibility": "private"}):
            adapters.require_private(CODEUP_REGION, CREDS)

    def test_unknown_platform_rejected(self):
        with self.assertRaises(adapters.NotPrivate):
            adapters.require_private(dict(GITEE, platform="other"), CREDS)


PATCH = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1 +1 @@
-a
+b
"""
KEY = "continuum-patches/env/issue1/repo-a-" + "0" * 32 + ".patch"


class FakeBody:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data


class PatchToPrStopsOnPublicRepoTest(unittest.TestCase):
    def test_no_clone_or_push_for_public_repo(self):
        s3 = mock.Mock()
        s3.get_object.return_value = {"Body": FakeBody(PATCH.encode())}
        secret = {"SecretString": json.dumps({"default": CREDS})}
        clients = {"s3": s3, "sns": mock.Mock(),
                   "secretsmanager": mock.Mock(get_secret_value=mock.Mock(return_value=secret))}
        env = {"BUCKET": "b", "PATCH_KEY": KEY, "SECRET_ID": "s"}
        with mock.patch.dict("os.environ", env), \
                mock.patch.object(patch_to_pr, "boto3", types.SimpleNamespace(client=clients.__getitem__)), \
                mock.patch.object(patch_to_pr, "load_metas", return_value={"repo-a": GITEE}), \
                mock.patch.object(patch_to_pr, "run") as run, \
                mock.patch.object(patch_to_pr.notify, "send") as send, \
                api_returns({"private": False, "public": True}):
            self.assertEqual(patch_to_pr.main(), 0)
        run.assert_not_called()
        self.assertEqual(send.call_args[0][0], "[Continuum] Patch needs manual handling")
        self.assertIn("not private", send.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
