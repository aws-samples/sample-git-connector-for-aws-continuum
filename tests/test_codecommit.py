import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "patch-to-pr"))
sys.modules.setdefault("boto3", types.ModuleType("boto3"))  # patch_to_pr imports boto3 at module level

import adapters  # noqa: E402
import patch_to_pr  # noqa: E402
import repo_sync  # noqa: E402

try:
    import botocore.session
    from botocore.stub import Stubber
except ImportError:  # the tests below that need botocore are skipped
    botocore = None

try:
    import yaml
except ImportError:
    yaml = None

URL = "https://git-codecommit.eu-west-1.amazonaws.com/v1/repos/demo"
META = {"name": "demo", "platform": "codecommit", "repo": "demo", "clone_url": URL,
        "branch": "main", "api_base": "", "commit": "abc"}
PR_URL = ("https://eu-west-1.console.aws.amazon.com/codesuite/codecommit/repositories/demo"
          "/pull-requests/7/details?region=eu-west-1")
ARGS = ("continuum/issue1", "main", "[skip ci] fix: AWS Continuum issue1", "body text")


def fake_client(pr_id="7", get_error=None, pr_error=None):
    client = mock.Mock()
    if get_error:
        client.get_repository.side_effect = get_error
    else:
        client.get_repository.return_value = {"repositoryMetadata": {
            "repositoryName": "demo", "accountId": "111122223333",
            "Arn": "arn:aws:codecommit:eu-west-1:111122223333:demo"}}
    if pr_error:
        client.create_pull_request.side_effect = pr_error
    else:
        client.create_pull_request.return_value = {"pullRequest": {"pullRequestId": pr_id}}
    return client


class CodeCommitUrlTest(unittest.TestCase):
    def test_https_clone_url(self):
        self.assertEqual(adapters.codecommit_location(URL), ("eu-west-1", "demo"))
        self.assertEqual(adapters.codecommit_location(
            "https://git-codecommit.ap-southeast-1.amazonaws.com/v1/repos/My.Repo_1-x/"),
            ("ap-southeast-1", "My.Repo_1-x"))

    def test_other_urls_rejected(self):
        for url in ("https://gitee.com/o/demo.git",
                    "https://git-codecommit.eu-west-1.amazonaws.com.evil.example/v1/repos/demo",
                    "https://git-codecommit.eu-west-1.amazonaws.com/v1/repos/a/b",
                    "http://git-codecommit.eu-west-1.amazonaws.com/v1/repos/demo",
                    "codecommit::eu-west-1://demo", ""):
            with self.assertRaisesRegex(ValueError, "not a CodeCommit HTTPS clone URL"):
                adapters.codecommit_location(url)

    def test_china_and_govcloud_rejected(self):
        for url in ("https://git-codecommit.cn-north-1.amazonaws.com.cn/v1/repos/demo",
                    "https://git-codecommit.cn-northwest-1.amazonaws.com.cn/v1/repos/demo",
                    "https://git-codecommit.us-gov-west-1.amazonaws.com/v1/repos/demo"):
            with self.assertRaisesRegex(ValueError, "outside the aws partition"):
                adapters.codecommit_location(url)


class CodeCommitAdapterTest(unittest.TestCase):
    def test_existing_repository_counts_as_private(self):
        client = fake_client()
        with mock.patch.object(adapters, "_codecommit_client", return_value=client) as make:
            adapters.require_private(META, {})
        make.assert_called_once_with("eu-west-1")  # the repository's Region, not the stack's
        client.get_repository.assert_called_once_with(repositoryName="demo")

    def test_get_repository_failure_stops(self):
        client = fake_client(get_error=RuntimeError("AccessDeniedException"))
        with mock.patch.object(adapters, "_codecommit_client", return_value=client), \
                self.assertRaisesRegex(adapters.NotPrivate, "register-repo.sh"):
            adapters.require_private(META, {})

    def test_china_url_stops_before_any_call(self):
        meta = dict(META, clone_url="https://git-codecommit.cn-north-1.amazonaws.com.cn/v1/repos/demo")
        with mock.patch.object(adapters, "_codecommit_client") as make, \
                self.assertRaisesRegex(adapters.NotPrivate, "partition"):
            adapters.require_private(meta, {})
        make.assert_not_called()

    def test_pull_request_created(self):
        client = fake_client()
        with mock.patch.object(adapters, "_codecommit_client", return_value=client):
            url = adapters.get("codecommit")(META, {}, *ARGS)
        self.assertEqual(url, PR_URL)
        client.create_pull_request.assert_called_once_with(
            title="[skip ci] fix: AWS Continuum issue1", description="body text",
            targets=[{"repositoryName": "demo", "sourceReference": "continuum/issue1",
                      "destinationReference": "main"}])

    def test_pull_request_failure_falls_back_to_manual(self):
        client = fake_client(pr_error=RuntimeError("AccessDeniedException"))
        with mock.patch.object(adapters, "_codecommit_client", return_value=client), \
                self.assertRaises(adapters.ManualPR) as cm:
            adapters.get("codecommit")(META, {}, *ARGS)
        self.assertIn("from 'continuum/issue1' to 'main'", str(cm.exception))


@unittest.skipIf(botocore is None, "botocore not installed")
class CodeCommitRequestShapeTest(unittest.TestCase):
    """The calls match the real CodeCommit API model (botocore Stubber, no network)."""

    def test_calls_match_service_model(self):
        client = botocore.session.get_session().create_client(
            "codecommit", region_name="eu-west-1", aws_access_key_id="test", aws_secret_access_key="test")
        with Stubber(client) as stub:
            stub.add_response("get_repository", {"repositoryMetadata": {"repositoryName": "demo"}},
                              {"repositoryName": "demo"})
            stub.add_response("create_pull_request", {"pullRequest": {"pullRequestId": "7"}}, {
                "title": ARGS[2], "description": ARGS[3],
                "targets": [{"repositoryName": "demo", "sourceReference": "continuum/issue1",
                             "destinationReference": "main"}]})
            with mock.patch.object(adapters, "_codecommit_client", return_value=client):
                adapters.require_private(META, {})
                self.assertEqual(adapters.get("codecommit")(META, {}, *ARGS), PR_URL)
            stub.assert_no_pending_responses()


class GitCredentialHelperTest(unittest.TestCase):
    def test_codecommit_needs_no_token(self):
        creds = patch_to_pr.creds_for({}, META)  # an empty secret is enough
        env = patch_to_pr.git_env("/nonexistent", creds)
        self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
        self.assertEqual([env[f"GIT_CONFIG_KEY_{i}"] for i in range(3)],
                         ["credential.helper", "credential.helper", "credential.UseHttpPath"])
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "")  # clears inherited helpers
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], "!aws codecommit credential-helper $@")
        self.assertNotIn("GIT_PASS", env)
        self.assertNotIn("GIT_ASKPASS", env)

    def test_china_url_is_a_handled_stop(self):
        meta = dict(META, clone_url="https://git-codecommit.cn-north-1.amazonaws.com.cn/v1/repos/demo")
        with self.assertRaisesRegex(patch_to_pr.Stop, "partition"):
            patch_to_pr.creds_for({}, meta)

    def test_helper_works_with_real_git(self):
        # git itself reads the GIT_CONFIG_* variables (git 2.31+).
        env = patch_to_pr.git_env("/nonexistent", patch_to_pr.creds_for({}, META))
        out = subprocess.run(["git", "config", "--get-all", "credential.helper"], env=env,
                             capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(out[-1], "!aws codecommit credential-helper $@")

    def test_repo_sync_clones_with_the_role(self):
        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(repo_sync, "run", return_value=types.SimpleNamespace(stdout="abc\n")) as run:
            s3 = mock.Mock()
            self.assertIsNone(repo_sync.sync_repo(s3, "b", META, repo_sync.creds_for({}, META), work))
        clone = run.call_args_list[0]
        self.assertEqual(clone.args[0][:2], ["git", "clone"])
        self.assertIn(URL, clone.args[0])
        self.assertEqual(clone.kwargs["env"]["GIT_CONFIG_VALUE_1"], "!aws codecommit credential-helper $@")


OK_PATCH = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1 +1 @@
-a
+b
"""
KEY = "continuum-patches/env/issue1/demo-" + "0" * 32 + ".patch"

UNSAFE = {
    "CI config": OK_PATCH.replace("app.py", ".github/workflows/ci.yml"),
    "CodeBuild": OK_PATCH.replace("app.py", "buildspec.yml"),
    "symlink": "diff --git a/link b/link\nnew file mode 120000\n--- /dev/null\n+++ b/link\n",
    "submodule": ("diff --git a/vendor/lib b/vendor/lib\nnew file mode 160000\n--- /dev/null\n"
                  "+++ b/vendor/lib\n@@ -0,0 +1 @@\n+Subproject commit abc\n"),
    "binary": "diff --git a/img.png b/img.png\nGIT binary patch\n",
    "outside the repository": "--- a/../etc/passwd\n+++ b/../etc/passwd\n",
}


class FakeBody:
    def __init__(self, text):
        self.text = text

    def read(self):
        return self.text.encode()


def fake_run(cmd, **_):
    # The branch does not exist yet (ls-remote exits 2); every other git command succeeds.
    return types.SimpleNamespace(returncode=2 if "ls-remote" in cmd else 0)


class PatchToPrCodeCommitTest(unittest.TestCase):
    def run_main(self, patch_text, client, meta=META, extra_env=None):
        s3 = mock.Mock()
        s3.get_object.return_value = {"Body": FakeBody(patch_text)}
        secret = {"SecretString": json.dumps({"default": {"username": "oauth2", "token": "REPLACE_ME"}})}
        clients = {"s3": s3, "sns": mock.Mock(),
                   "secretsmanager": mock.Mock(get_secret_value=mock.Mock(return_value=secret))}
        env = dict({"BUCKET": "b", "PATCH_KEY": KEY, "SECRET_ID": "s"}, **(extra_env or {}))
        with mock.patch.dict("os.environ", env), \
                mock.patch.object(patch_to_pr, "boto3", types.SimpleNamespace(client=clients.__getitem__)), \
                mock.patch.object(patch_to_pr, "load_metas", return_value={"demo": meta}), \
                mock.patch.object(patch_to_pr, "run", side_effect=fake_run) as run, \
                mock.patch.object(patch_to_pr.notify, "send") as send, \
                mock.patch.object(adapters, "_codecommit_client", return_value=client):
            self.assertEqual(patch_to_pr.main(), 0)
        return [c.args[0] for c in run.call_args_list], [c for c in run.call_args_list], send.call_args[0]

    def test_branch_pushed_and_pull_request_opened(self):
        client = fake_client()
        cmds, calls, (subject, text, *_) = self.run_main(OK_PATCH, client)
        pushes = [c for c in cmds if c[:2] == ["git", "push"]]
        self.assertEqual(pushes, [["git", "push", "origin", "HEAD:refs/heads/continuum/issue1"]])
        self.assertFalse([c for c in cmds if "merge" in c])
        clone = next(c for c in calls if c.args[0][:2] == ["git", "clone"])
        self.assertIn(URL, clone.args[0])
        self.assertEqual(clone.kwargs["env"]["GIT_CONFIG_VALUE_1"], "!aws codecommit credential-helper $@")
        commit = next(c for c in cmds if "commit" in c)
        self.assertIn("[skip ci] fix: AWS Continuum issue1", commit)
        target = client.create_pull_request.call_args.kwargs["targets"][0]
        self.assertEqual((target["sourceReference"], target["destinationReference"]), ("continuum/issue1", "main"))
        self.assertEqual(subject, "[Continuum] PR created: demo")
        self.assertIn(PR_URL, text)  # the WeCom / DingTalk / Feishu message carries the same text

    def test_branch_pushed_when_pull_request_fails(self):
        cmds, _, (subject, text, *_) = self.run_main(OK_PATCH, fake_client(pr_error=RuntimeError("denied")))
        self.assertTrue([c for c in cmds if c[:2] == ["git", "push"]])
        self.assertEqual(subject, "[Continuum] Branch pushed, open PR manually: demo")
        self.assertIn("continuum/issue1", text)

    def test_safety_controls_stop_before_clone(self):
        cases = dict(UNSAFE, ExtraDenyPaths=OK_PATCH)
        for label, patch_text in cases.items():
            with self.subTest(label):
                client = fake_client()
                extra = {"EXTRA_DENY_PATHS": "app.py"} if label == "ExtraDenyPaths" else None
                cmds, _, (subject, text, *_) = self.run_main(patch_text, client, extra_env=extra)
                self.assertEqual(cmds, [])
                client.create_pull_request.assert_not_called()
                self.assertEqual(subject, "[Continuum] Patch needs manual handling")
                self.assertIn("safety check failed", text)

    def test_missing_or_untagged_repository_stops_before_clone(self):
        client = fake_client(get_error=RuntimeError("AccessDeniedException"))
        cmds, _, (subject, text, *_) = self.run_main(OK_PATCH, client)
        self.assertEqual(cmds, [])
        self.assertEqual(subject, "[Continuum] Patch needs manual handling")
        self.assertIn("no branch was pushed", text)

    def test_china_region_stops_before_clone(self):
        meta = dict(META, clone_url="https://git-codecommit.cn-north-1.amazonaws.com.cn/v1/repos/demo")
        client = fake_client()
        cmds, _, (subject, text, *_) = self.run_main(OK_PATCH, client, meta=meta)
        self.assertEqual(cmds, [])
        client.get_repository.assert_not_called()
        self.assertIn("partition", text)


FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_AWS_DIR"]
args = sys.argv[1:]
with open(os.path.join(d, "calls"), "a") as f:
    f.write(json.dumps(args) + "\n")
def opt(name):
    return args[args.index(name) + 1] if name in args else None
if args[:2] == ["codecommit", "get-repository"]:
    name, region = opt("--repository-name"), opt("--region")
    meta = {"repositoryName": name, "accountId": "111122223333",
            "Arn": f"arn:aws:codecommit:{region}:111122223333:{name}"}
    if os.environ.get("FAKE_DEFAULT_BRANCH", "main"):
        meta["defaultBranch"] = os.environ.get("FAKE_DEFAULT_BRANCH", "main")
    print(json.dumps({"repositoryMetadata": meta}))
elif args[:2] == ["codecommit", "list-tags-for-resource"]:
    print(os.environ.get("FAKE_TAG", "None"))
elif args[:2] == ["s3", "cp"]:
    if args.index("-") < next(i for i, a in enumerate(args) if a.startswith("s3://")):
        with open(os.path.join(d, "meta.json"), "w") as f:
            f.write(sys.stdin.read())
    else:
        sys.exit(1)  # meta/<name>.json does not exist yet
elif args[:2] == ["s3", "ls"]:
    print("2026-12-15 00:00:00        100 demo.json")
'''


class ShellScriptTest(unittest.TestCase):
    def run_script(self, script, *args, **env):
        with tempfile.TemporaryDirectory() as d:
            bin_dir = pathlib.Path(d, "bin")
            bin_dir.mkdir()
            aws = bin_dir / "aws"
            aws.write_text(FAKE_AWS)
            aws.chmod(0o755)
            params = pathlib.Path(d, "params.env")
            params.write_text("AWS_REGION=us-east-1\nSTACK_NAME=test\nProjectName=test\n")
            p = subprocess.run(["bash", str(ROOT / "scripts" / script), *args, "--params", str(params)],
                               capture_output=True, text=True,
                               env=dict({"PATH": f"{bin_dir}:/usr/bin:/bin", "BUCKET": "b", "FAKE_AWS_DIR": d},
                                        **env))
            calls_file = pathlib.Path(d, "calls")
            calls = [json.loads(x) for x in calls_file.read_text().splitlines()] if calls_file.exists() else []
            meta_file = pathlib.Path(d, "meta.json")
            meta = json.loads(meta_file.read_text()) if meta_file.exists() else None
        return p, calls, meta

    def assert_registered(self, url, **env):
        p, calls, meta = self.run_script("register-repo.sh", url, **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(["codecommit", "get-repository", "--region", "eu-west-1", "--repository-name", "demo",
                       "--output", "json"], calls)
        self.assertEqual(meta["platform"], "codecommit")
        self.assertEqual(meta["clone_url"], URL)
        self.assertEqual((meta["name"], meta["repo"], meta["branch"]), ("demo", "demo", "main"))
        return calls

    def test_https_url_registered_and_tagged(self):
        calls = self.assert_registered(URL)
        self.assertIn(["codecommit", "tag-resource", "--region", "eu-west-1", "--resource-arn",
                       "arn:aws:codecommit:eu-west-1:111122223333:demo", "--tags", "continuum-connector=test"],
                      calls)

    def test_url_variants_normalized(self):
        for url in (URL + "/", URL + ".git", "codecommit::eu-west-1://demo", "codecommit::eu-west-1://dev@demo"):
            with self.subTest(url):
                self.assert_registered(url)

    def test_already_tagged_repository_not_tagged_again(self):
        calls = self.assert_registered(URL, FAKE_TAG="test")
        self.assertFalse([c for c in calls if c[:2] == ["codecommit", "tag-resource"]])

    def test_repository_of_another_deployment_rejected(self):
        p, calls, meta = self.run_script("register-repo.sh", URL, FAKE_TAG="other")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("belongs to deployment 'other'", p.stderr)
        self.assertFalse([c for c in calls if c[:2] == ["codecommit", "tag-resource"]])
        self.assertIsNone(meta)

    def test_empty_repository_rejected(self):
        p, _, meta = self.run_script("register-repo.sh", URL, FAKE_DEFAULT_BRANCH="")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("has no branch yet", p.stderr)
        self.assertIsNone(meta)

    def test_china_and_govcloud_urls_rejected_before_any_aws_call(self):
        for url in ("https://git-codecommit.cn-north-1.amazonaws.com.cn/v1/repos/demo",
                    "codecommit::cn-northwest-1://demo",
                    "https://git-codecommit.us-gov-west-1.amazonaws.com/v1/repos/demo"):
            with self.subTest(url):
                p, calls, _ = self.run_script("register-repo.sh", url)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("aws-cn or aws-us-gov partition", p.stderr)
                self.assertEqual(calls, [])

    def test_url_without_region_rejected(self):
        p, calls, _ = self.run_script("register-repo.sh", "codecommit://demo")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Put the Region in the URL", p.stderr)
        self.assertEqual(calls, [])


@unittest.skipIf(yaml is None, "PyYAML not installed")
class TemplateIamTest(unittest.TestCase):
    """CodeCommit permissions stay scoped to tagged repositories and continuum/* branches."""

    @classmethod
    def setUpClass(cls):
        class Loader(yaml.SafeLoader):
            pass

        def tag(loader, suffix, node):
            ctor = {yaml.ScalarNode: loader.construct_scalar, yaml.SequenceNode: loader.construct_sequence,
                    yaml.MappingNode: loader.construct_mapping}[type(node)]
            return {suffix: ctor(node)}
        Loader.add_multi_constructor("!", tag)
        cls.resources = yaml.load((ROOT / "template.yaml").read_text(), Loader=Loader)["Resources"]

    def statements(self, role):
        stmts = self.resources[role]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        return [s for s in stmts if "Sid" in s and "codecommit" in json.dumps(s.get("Action"))]

    def test_no_wildcard_codecommit_actions(self):
        for role in ("PatchToPrRole", "RepoSyncRole"):
            for s in self.statements(role):
                actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
                self.assertFalse([a for a in actions if "*" in a], s["Sid"])

    def test_allow_only_tagged_repositories(self):
        for role, expected in (("PatchToPrRole", {"codecommit:GetRepository", "codecommit:GitPull",
                                                  "codecommit:GitPush", "codecommit:CreatePullRequest"}),
                               ("RepoSyncRole", {"codecommit:GitPull"})):
            allows = [s for s in self.statements(role) if s["Effect"] == "Allow"]
            self.assertEqual(len(allows), 1)
            actions = allows[0]["Action"] if isinstance(allows[0]["Action"], list) else [allows[0]["Action"]]
            self.assertEqual(set(actions), expected)
            self.assertEqual(allows[0]["Condition"],
                             {"StringEquals": {"aws:ResourceTag/continuum-connector": {"Ref": "ProjectName"}}})

    def test_push_denied_outside_continuum_branches(self):
        denies = [s for s in self.statements("PatchToPrRole") if s["Effect"] == "Deny"]
        self.assertEqual(len(denies), 1)
        self.assertEqual(denies[0]["Action"], "codecommit:GitPush")
        self.assertEqual(denies[0]["Condition"], {
            "StringNotLikeIfExists": {"codecommit:References": ["refs/heads/continuum/*"]},
            "Null": {"codecommit:References": "false"}})
        self.assertFalse([s for s in self.statements("RepoSyncRole") if s["Effect"] == "Deny"])


if __name__ == "__main__":
    unittest.main()
