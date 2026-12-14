import pathlib
import sys
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "patch-to-pr"))
sys.modules.setdefault("boto3", types.ModuleType("boto3"))  # patch_to_pr imports boto3 at module level
import patch_to_pr  # noqa: E402

# Real key observed from AWS Continuum on 2026-11-25
REAL = ("continuum-patches/01a2000000000000000000000000e0e1/01a2000000000000000000000000a1a1/"
        "continuum-test-01a2000000000000000000000000b2b2.patch")


class PatchKeyTest(unittest.TestCase):
    def test_parse_real_key(self):
        p = patch_to_pr.parse_patch_key(REAL)
        self.assertEqual(p["env"], "01a2000000000000000000000000e0e1")
        self.assertEqual(p["issue"], "01a2000000000000000000000000a1a1")
        self.assertEqual(p["repo"], "continuum-test")
        self.assertEqual(p["patch"], "01a2000000000000000000000000b2b2")

    def test_issue_id(self):
        self.assertEqual(patch_to_pr.issue_id_from_key(REAL), "01a2000000000000000000000000a1a1")

    def test_resolve_among_many(self):
        metas = {"continuum-test": {"name": "continuum-test"}, "continuum": {"name": "continuum"},
                 "other": {"name": "other"}}
        self.assertEqual(patch_to_pr.resolve_repo(REAL, "", metas)["name"], "continuum-test")

    def test_missing_meta(self):
        with self.assertRaises(patch_to_pr.Stop):
            patch_to_pr.resolve_repo(REAL, "", {"other": {"name": "other"}})

    def test_legacy_layout_fallback(self):
        metas = {"repo-a": {"name": "repo-a"}}
        key = "continuum-patches/repo-a/issue-123.patch"
        self.assertEqual(patch_to_pr.resolve_repo(key, "", metas)["name"], "repo-a")
        self.assertEqual(patch_to_pr.issue_id_from_key(key), "issue-123")


if __name__ == "__main__":
    unittest.main()
