import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "patch-to-pr"))
sys.modules.setdefault("boto3", types.ModuleType("boto3"))

import adapters  # noqa: E402
import notify  # noqa: E402

CREDS = {"username": "u", "token": "secret-token"}


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.data


class RequestRequiresHttpsTest(unittest.TestCase):
    def test_https_url_is_sent(self):
        url = "https://gitee.com/api/v5/repos/o/r?access_token=secret-token"
        with mock.patch.object(adapters.urllib.request, "urlopen",
                               return_value=FakeResponse(b'{"private": true}')) as urlopen:
            self.assertEqual(adapters._request("GET", url, headers={"x-test": "1"}), {"private": True})
        urlopen.assert_called_once()
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, url)
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("X-test"), "1")

    def test_non_https_url_is_refused_before_any_connection(self):
        for url in ("http://git.example.com/api/v5/repos/o/r?access_token=secret-token",
                    "file:///etc/passwd", "ftp://example.com/x"):
            with mock.patch.object(adapters.urllib.request, "urlopen") as urlopen, \
                    self.assertRaisesRegex(ValueError, "non-HTTPS") as cm:
                adapters._request("GET", url)
            urlopen.assert_not_called()
            self.assertNotIn("secret-token", str(cm.exception))

    def test_http_api_base_stops_the_visibility_check(self):
        meta = {"platform": "gitee", "repo": "o/r", "api_base": "http://git.example.com/api/v5",
                "clone_url": "https://git.example.com/o/r.git"}
        with mock.patch.object(adapters.urllib.request, "urlopen") as urlopen, \
                self.assertRaisesRegex(adapters.NotPrivate, "non-HTTPS"):
            adapters.require_private(meta, CREDS)
        urlopen.assert_not_called()

    def test_http_api_base_never_reaches_pr_creation(self):
        meta = {"platform": "gitee", "repo": "o/r", "api_base": "http://git.example.com/api/v5"}
        with mock.patch.object(adapters.urllib.request, "urlopen") as urlopen, \
                self.assertRaises(ValueError):
            adapters.gitee(meta, CREDS, "continuum/x", "master", "t", "b")
        urlopen.assert_not_called()


class WebhookRequiresHttpsTest(unittest.TestCase):
    def test_http_webhook_is_skipped(self):
        with mock.patch.object(notify.urllib.request, "urlopen") as urlopen:
            notify.send("s", "t", {"type": "wecom", "url": "http://hooks.example.com/x?key=k"})
        urlopen.assert_not_called()

    def test_https_webhook_is_sent(self):
        with mock.patch.object(notify.urllib.request, "urlopen") as urlopen:
            notify.send("s", "t", {"type": "wecom", "url": "https://hooks.example.com/x?key=k"})
        urlopen.assert_called_once()


class RegisterRepoApiBaseTest(unittest.TestCase):
    def run_register(self, *args):
        with tempfile.TemporaryDirectory() as d:
            params = pathlib.Path(d, "params.env")
            params.write_text("AWS_REGION=us-east-1\nSTACK_NAME=test\nProjectName=test\n")
            return subprocess.run(["bash", str(ROOT / "scripts/register-repo.sh"), *args, "--params", str(params)],
                                  capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "BUCKET": "b"})

    def test_http_api_base_is_rejected(self):
        p = self.run_register("https://git.example.com/o/r.git", "--platform", "gitee",
                              "--api-base", "http://git.example.com/api/v5")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("--api-base must start with https://", p.stderr)

    def test_api_base_with_user_name_is_rejected(self):
        p = self.run_register("https://git.example.com/o/r.git", "--platform", "gitee",
                              "--api-base", "https://admin@git.example.com/api/v5")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Remove the user name from --api-base", p.stderr)


if __name__ == "__main__":
    unittest.main()
