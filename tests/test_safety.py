import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "patch-to-pr"))
import safety  # noqa: E402

OK = """diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1 @@
-query = "SELECT * FROM t WHERE id=" + uid
+query = "SELECT * FROM t WHERE id=%s"
"""

CI = """diff --git a/.gitlab-ci.yml b/.gitlab-ci.yml
--- a/.gitlab-ci.yml
+++ b/.gitlab-ci.yml
@@ -1 +1 @@
-a
+b
"""

NESTED_WORKFLOW = """diff --git a/svc/.workflow/build.yml b/svc/.workflow/build.yml
--- a/svc/.workflow/build.yml
+++ b/svc/.workflow/build.yml
"""

SYMLINK = """diff --git a/link b/link
new file mode 120000
--- /dev/null
+++ b/link
"""

SUBMODULE = """diff --git a/vendor/lib b/vendor/lib
new file mode 160000
--- /dev/null
+++ b/vendor/lib
@@ -0,0 +1 @@
+Subproject commit abc
"""

BINARY = """diff --git a/img.png b/img.png
GIT binary patch
"""

TRAVERSAL = """--- a/../etc/passwd
+++ b/../etc/passwd
"""

SVN = """Index: src/Main.java
===================================================================
--- src/Main.java	(revision 10)
+++ src/Main.java	(working copy)
@@ -1 +1 @@
-a
+b
"""


SQL_COMMENT = """diff --git a/db/q.sql b/db/q.sql
--- a/db/q.sql
+++ b/db/q.sql
@@ -1,2 +1,2 @@
--- ../old comment
+++ new line
 select 1;
--- a/other.sql
+++ b/other.sql
@@ -1 +1 @@
-x
+y
"""


# git C-quotes these names; "\143" is "c" and "\150" is "h", so git applies them to
# .gitlab-ci.yml and .github/workflows/ci.yml.
QUOTED_CI = r'''diff --git "a/.gitlab-\143i.yml" "b/.gitlab-\143i.yml"
--- "a/.gitlab-\143i.yml"
+++ "b/.gitlab-\143i.yml"
@@ -1 +1,2 @@
 stages: [build]
+evil: true
diff --git "a/.git\150ub/workflows/ci.yml" "b/.git\150ub/workflows/ci.yml"
--- "a/.git\150ub/workflows/ci.yml"
+++ "b/.git\150ub/workflows/ci.yml"
@@ -1 +1,2 @@
 on: push
+evil: true
'''

# How git writes a change to src/文件.py with the default core.quotePath=true.
QUOTED_UNICODE = r'''diff --git "a/src/\346\226\207\344\273\266.py" "b/src/\346\226\207\344\273\266.py"
--- "a/src/\346\226\207\344\273\266.py"
+++ "b/src/\346\226\207\344\273\266.py"
@@ -1 +1 @@
-a
+b
'''

RENAME_CI_AWAY = """diff --git a/.gitlab-ci.yml b/ci-disabled.yml
similarity index 100%
rename from .gitlab-ci.yml
rename to ci-disabled.yml
"""

CORRUPT = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,5 +1,5 @@
-a
+b
"""


class SafetyTest(unittest.TestCase):
    def test_quoted_ci_paths_denied(self):
        problems = safety.check(QUOTED_CI)
        self.assertIn("touches protected/CI path: .gitlab-ci.yml", problems)
        self.assertIn("touches protected/CI path: .github/workflows/ci.yml", problems)

    def test_quoted_unicode_path_ok(self):
        self.assertEqual(safety.touched_paths(QUOTED_UNICODE), {"src/文件.py"})
        self.assertEqual(safety.git_paths(QUOTED_UNICODE), {"src/文件.py"})
        self.assertEqual(safety.check(QUOTED_UNICODE), [])

    def test_rename_ci_file_away_denied(self):
        self.assertIn("touches protected/CI path: .gitlab-ci.yml", safety.check(RENAME_CI_AWAY))

    def test_patch_git_rejects(self):
        self.assertIsNone(safety.git_paths(CORRUPT))
        self.assertIn("git cannot parse the patch", safety.check(CORRUPT))

    def test_hunk_content_not_parsed_as_header(self):
        self.assertEqual(safety.touched_paths(SQL_COMMENT), {"db/q.sql", "other.sql"})
        self.assertEqual(safety.check(SQL_COMMENT), [])

    def test_ok(self):
        self.assertTrue(safety.looks_like_patch(OK))
        self.assertEqual(safety.check(OK), [])

    def test_ci_denied(self):
        self.assertTrue(any(".gitlab-ci.yml" in p for p in safety.check(CI)))

    def test_nested_ci_dir_denied(self):
        self.assertTrue(safety.check(NESTED_WORKFLOW))

    def test_symlink(self):
        self.assertIn("symlink change", safety.check(SYMLINK))

    def test_submodule(self):
        self.assertIn("submodule change", safety.check(SUBMODULE))

    def test_binary(self):
        self.assertIn("binary change", safety.check(BINARY))

    def test_traversal(self):
        self.assertTrue(any("unsafe path" in p for p in safety.check(TRAVERSAL)))

    def test_svn_format(self):
        self.assertEqual(safety.touched_paths(SVN), {"src/Main.java"})
        self.assertEqual(safety.check(SVN), [])

    def test_not_a_patch(self):
        self.assertFalse(safety.looks_like_patch('{"status": "ok"}'))

    def test_extra_deny(self):
        import os
        os.environ["EXTRA_DENY_PATHS"] = "src/"
        try:
            self.assertTrue(safety.check(OK))
        finally:
            del os.environ["EXTRA_DENY_PATHS"]


if __name__ == "__main__":
    unittest.main()
