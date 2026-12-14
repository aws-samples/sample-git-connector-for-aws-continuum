import json
import os
import pathlib
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "patch-to-pr"))
sys.modules.setdefault("boto3", types.ModuleType("boto3"))  # repo_sync imports boto3 at module level
import repo_sync  # noqa: E402

METAS = {"repo-a": {"name": "repo-a", "platform": "gitee", "branch": "master",
                    "clone_url": "https://gitee.com/o/repo-a.git", "commit": "old"}}
SECRET = {"default": {"username": "u", "token": "t"}}


class FakeS3:
    class exceptions:
        ClientError = KeyError

    def __init__(self):
        self.puts, self.uploads = {}, []

    def head_object(self, Bucket, Key):
        raise KeyError(Key)  # nothing uploaded yet

    def upload_file(self, path, Bucket, Key):
        self.uploads.append(Key)

    def put_object(self, Bucket, Key, Body, ContentType):
        self.puts[Key] = json.loads(Body)


class FakeContinuum:
    def __init__(self, error=None):
        self.error, self.calls = error, 0

    def create_code_scan(self, environmentId, clientToken):
        self.calls += 1
        if self.error:
            raise self.error
        return {"scan": {"scanId": "s1"}}


class FakeSecrets:
    def get_secret_value(self, SecretId):
        return {"SecretString": json.dumps(SECRET)}


def run_main(continuum):
    s3 = FakeS3()
    clients = {"s3": s3, "sns": None, "secretsmanager": FakeSecrets(), "continuum": continuum}
    env = {"BUCKET": "b", "ENV_ID": "e", "SECRET_ID": "s"}
    with mock.patch.dict(os.environ, env), \
            mock.patch.object(repo_sync, "boto3", types.SimpleNamespace(client=clients.__getitem__)), \
            mock.patch.object(repo_sync, "load_metas", return_value=dict(METAS)), \
            mock.patch.object(repo_sync, "run", return_value=types.SimpleNamespace(stdout="new\n")), \
            mock.patch.object(repo_sync.notify, "send"):
        try:
            rc = repo_sync.main()
        except RuntimeError:
            rc = "raised"
    return rc, s3


class RepoSyncTest(unittest.TestCase):
    def test_commit_recorded_after_scan_triggered(self):
        rc, s3 = run_main(FakeContinuum())
        self.assertEqual(rc, 0)
        self.assertEqual(s3.puts["meta/repo-a.json"]["commit"], "new")

    def test_commit_not_recorded_when_scan_fails(self):
        # The next run must still see repo-a as changed, so it re-uploads and retries the scan.
        rc, s3 = run_main(FakeContinuum(error=RuntimeError("concurrent scan limit")))
        self.assertEqual(rc, "raised")
        self.assertIn("code/repo-a.zip", s3.uploads)
        self.assertNotIn("meta/repo-a.json", s3.puts)

    def test_scan_token_differs_per_build(self):
        # Observed 2026-12-08: a repeated token returns the earlier scan instead of starting one.
        with mock.patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "p:1"}):
            first, again = repo_sync.scan_token({}), repo_sync.scan_token({})
        with mock.patch.dict(os.environ, {"CODEBUILD_BUILD_ID": "p:2"}):
            second = repo_sync.scan_token({})
        self.assertEqual(first, again)
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
