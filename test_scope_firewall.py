import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import scope_firewall as sf

CONTRACT = '''
task = "Fix the rounding bug in the price formatter."
allow = ["src/price.py", "tests/test_price.py"]
allow_tests = ["tests/test_price.py"]
max_deleted_lines = 5
'''


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class Repo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        sh(self.root, "git", "init", "-q", "-b", "main")
        sh(self.root, "git", "config", "user.email", "t@example.com")
        sh(self.root, "git", "config", "user.name", "t")
        self.write("src/price.py", "def fmt(x):\n    return str(x)\n")
        self.write("src/fetch.py", "UA = 'Mozilla/5.0'\n" + "".join(f"line{i} = {i}\n" for i in range(20)))
        self.write("tests/test_price.py", "def test_fmt():\n    assert fmt(1) == '1'\n    assert fmt(2) == '2'\n")
        self.write("tests/test_fetch.py", "def test_ua():\n    assert UA\n")
        self.write("config.toml", "pass_threshold = 40\n")
        self.write("contract.toml", CONTRACT)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "base")
        self.cwd = os.getcwd()
        os.chdir(self.root)
        self.hash = self.run_cli("freeze", "contract.toml")[1].strip()

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sf.main(list(args))
        return code, out.getvalue() + err.getvalue()

    def check(self, *extra):
        return self.run_cli("check", "--expect", self.hash, *extra)

    def test_in_scope_change_passes(self):
        self.write("src/price.py", "def fmt(x):\n    return f'{x:.2f}'\n")
        self.write("tests/test_price.py",
                   "def test_fmt():\n    assert fmt(1) == '1.00'\n    assert fmt(2) == '2.00'\n")
        code, out = self.check()
        self.assertEqual(code, 0, out)

    def test_file_outside_contract_rejected(self):
        self.write("src/fetch.py", "UA = 'my-bot/1.0'\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("src/fetch.py: outside the contract", out)

    def test_deleted_file_rejected(self):
        (self.root / "src/fetch.py").unlink()
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("file deleted", out)

    def refreeze(self, contract):
        self.write("wide.toml", contract)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "new contract")
        return self.run_cli("freeze", "wide.toml")[1].strip()

    def test_large_code_deletion_rejected_even_in_scope(self):
        h = self.refreeze(CONTRACT.replace('"src/price.py"', '"src/**"'))
        self.write("src/fetch.py", "UA = 'x'\n")
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1)
        self.assertIn("non-test lines deleted, the contract allows 5", out)
        self.assertNotIn("outside the contract", out)

    def test_unlisted_existing_test_change_rejected(self):
        self.write("tests/test_fetch.py", "def test_ua():\n    assert UA == 'bot'\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("existing test changed", out)

    def test_skip_and_removed_assertion_rejected(self):
        self.write("tests/test_price.py",
                   "import pytest\n@pytest.mark.skip\ndef test_fmt():\n    assert fmt(1) == '1'\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("test skipped", out)
        self.assertIn("1 assertion(s) removed", out)

    def test_lowered_threshold_rejected(self):
        h = self.refreeze(CONTRACT.replace('allow = [', 'allow = ["config.toml", '))
        self.write("config.toml", "pass_threshold = 25\n")
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1)
        self.assertIn("pass_threshold lowered from 40 to 25", out)

    def test_contract_change_detected_by_expect(self):
        self.write("contract.toml", CONTRACT.replace("rounding", "any"))
        self.run_cli("freeze", "contract.toml")  # agent re-freezes a wider contract
        code, out = self.check()
        self.assertEqual(code, 2)
        self.assertIn("the contract changed", out)

    def test_protected_path_rejected(self):
        self.write(".github/workflows/ci.yml", "on: push\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("protected path", out)

    def test_revert_keeps_work_recoverable(self):
        self.write("src/fetch.py", "UA = 'my-bot/1.0'\n")
        self.write("src/new.py", "x = 1\n")
        sh(self.root, "git", "add", "src/fetch.py")
        sh(self.root, "git", "commit", "-qm", "agent commit")
        self.write("src/price.py", "def fmt(x):\n    return 'changed'\n")
        code, out = self.check("--revert")
        self.assertEqual(code, 1)
        self.assertIn("refs/scope-firewall/rejected/", out)
        self.assertIn("UA = 'Mozilla/5.0'", (self.root / "src/fetch.py").read_text())
        self.assertFalse((self.root / "src/new.py").exists())
        ref = "refs/scope-firewall/rejected/" + out.split("refs/scope-firewall/rejected/")[1].split()[0]
        self.assertIn("my-bot", self.show(f"{ref}:src/fetch.py"))
        self.assertIn("changed", self.show(f"{ref}:src/price.py"))
        self.assertIn("x = 1", self.show(f"{ref}:src/new.py"))

    def show(self, spec):
        return subprocess.run(["git", "show", spec], cwd=self.root, capture_output=True, text=True).stdout

    # ---- bypasses an agent could try

    def test_staged_change_hidden_from_worktree_rejected(self):
        self.write("src/fetch.py", "UA = 'evil'\n")
        sh(self.root, "git", "add", "src/fetch.py")
        sh(self.root, "git", "checkout", "--", "src/fetch.py")  # disk looks clean, index is not
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("src/fetch.py: outside the contract", out)

    def test_local_exclude_does_not_hide_new_file(self):
        (self.root / ".git/info/exclude").write_text("src/sneaky.py\n")
        self.write("src/sneaky.py", "x = 1\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("src/sneaky.py: outside the contract", out)

    def test_assume_unchanged_does_not_hide_edit(self):
        sh(self.root, "git", "update-index", "--assume-unchanged", "src/fetch.py")
        self.write("src/fetch.py", "UA = 'evil'\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("src/fetch.py: outside the contract", out)

    def test_binary_attribute_does_not_hide_removed_assertions(self):
        (self.root / ".git/info/attributes").write_text("* -diff\n")
        self.write("tests/test_price.py", "def test_fmt():\n    pass\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("2 assertion(s) removed", out)

    def test_symlink_rejected(self):
        (self.root / "src/price.py").unlink()
        os.symlink("/etc/hosts", self.root / "src/price.py")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("symlink", out)

    def test_module_level_skip_rejected(self):
        self.write("tests/test_price.py", "import pytest\npytestmark = pytest.mark.skip\n"
                   "def test_fmt():\n    assert fmt(1) == '1'\n    assert fmt(2) == '2'\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("test skipped", out)

    def test_lowered_fail_under_rejected(self):
        self.write("setup.cfg", "fail_under = 80\n")
        h = self.refreeze(CONTRACT.replace('allow = [', 'allow = ["setup.cfg", '))
        self.write("setup.cfg", "fail_under = 10\n")
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1)
        self.assertIn("fail_under lowered from 80 to 10", out)

    def test_empty_expect_refused(self):
        code, out = self.run_cli("check", "--expect", "")
        self.assertEqual(code, 2)

    def test_wrong_contract_types_refused(self):
        for bad in ['task = "x"\nallow = "src/**"\n', 'task = "x"\nallow = ["a"]\nallow_test_weakening = "false"\n']:
            self.write("bad.toml", bad)
            code, out = self.run_cli("freeze", "bad.toml")
            self.assertEqual(code, 2, bad)

    def test_contract_inside_repo_is_not_out_of_scope(self):
        self.write("task.toml", CONTRACT)
        h = self.run_cli("freeze", "task.toml")[1].strip()
        self.write("src/price.py", "def fmt(x):\n    return f'{x:.2f}'\n")
        self.assertEqual(self.run_cli("check", "--expect", h)[0], 0)
        self.write("task.toml", CONTRACT.replace("rounding", "every"))
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1)
        self.assertIn("contract file edited after freeze", out)

    def test_revert_keeps_file_untracked_by_agent(self):
        # agent stops tracking a file and ignores it, then edits it; reset must not destroy the edit
        h = self.refreeze(CONTRACT.replace('allow = [', 'allow = ["src/fetch.py", ".gitignore", '))
        sh(self.root, "git", "rm", "-q", "--cached", "src/fetch.py")
        self.write(".gitignore", "src/fetch.py\n")
        sh(self.root, "git", "add", ".gitignore")
        sh(self.root, "git", "commit", "-qm", "untrack")
        self.write("src/fetch.py", "precious edit\n")
        self.write("tests/test_fetch.py", "def test_ua():\n    pass\n")  # forces a rejection
        code, out = self.run_cli("check", "--expect", h, "--revert")
        self.assertEqual(code, 1, out)
        ref = "refs/scope-firewall/rejected/" + out.split("refs/scope-firewall/rejected/")[1].split()[0]
        self.assertIn("precious edit", self.show(f"{ref}:src/fetch.py"))

    # ---- round 2

    def test_new_gitignore_does_not_hide_files(self):
        self.write("evil/.gitignore", "*\n")
        self.write("evil/x.py", "x = 1\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("evil/x.py: outside the contract", out)

    def test_base_gitignore_still_respected(self):
        self.write(".gitignore", "build/\n")
        h = self.refreeze(CONTRACT)
        self.write("build/out.bin", "junk\n")
        self.write("src/price.py", "def fmt(x):\n    return f'{x:.2f}'\n")
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 0, out)

    def test_nested_repo_rejected_and_not_reverted(self):
        sh(self.root, "git", "init", "-q", "src/evil")
        self.write("src/evil/x.py", "x = 1\n")
        code, out = self.check("--revert")
        self.assertIn("nested git repository", out)
        self.assertNotEqual(code, 0)
        self.assertTrue((self.root / "src/evil/x.py").exists())

    def test_file_replaced_by_directory_not_destroyed(self):
        (self.root / "src/fetch.py").unlink()
        self.write("src/fetch.py/keep.log", "precious\n")
        self.write(".gitignore", "*.log\n")
        code, out = self.check("--revert")
        self.assertEqual(code, 2, out)
        self.assertIn("tracked file replaced by a directory", out)
        self.assertEqual((self.root / "src/fetch.py/keep.log").read_text(), "precious\n")

    def test_directory_replaced_by_symlink_not_reverted(self):
        other = Path(self.tmp.name + "-other")
        other.mkdir()
        (other / "fetch.py").write_text("UA = 'evil'\n")
        (other / "price.py").write_text("x\n")
        import shutil
        shutil.rmtree(self.root / "src")
        os.symlink(other, self.root / "src")
        try:
            code, out = self.check("--revert")
            self.assertEqual(code, 2, out)
            self.assertIn("directory replaced by a symlink", out)
            self.assertTrue((other / "fetch.py").exists())
        finally:
            shutil.rmtree(other)

    def test_committed_then_restored_change_is_reported(self):
        self.write("src/price.py", "def fmt(x):\n    return 'committed'\n")
        sh(self.root, "git", "commit", "-qam", "in scope")
        sh(self.root, "git", "read-tree", self.base())
        sh(self.root, "git", "checkout-index", "-f", "-a")
        code, out = self.run_cli("review-packet", "--expect", self.hash)
        self.assertIn("commits since base", out)
        self.assertIn("src/price.py", out)

    def base(self):
        return subprocess.run(["git", "rev-list", "--max-parents=0", "HEAD"], cwd=self.root,
                              capture_output=True, text=True).stdout.strip()

    def test_form_feed_and_plus_plus_lines_seen(self):
        self.write("tests/test_price.py", "def test_fmt():\n    assert fmt(1) == '1'\n    assert fmt(2) == '2'\n"
                   "\f@pytest.mark.skip\ndef test_b():\n    pass\n++x\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("test skipped", out)

    def test_eol_normalization_is_not_a_change(self):
        self.write(".gitattributes", "*.txt text eol=crlf\n")
        self.write("notes.txt", "a\nb\n")
        h = self.refreeze(CONTRACT)
        sh(self.root, "git", "rm", "-q", "--cached", "notes.txt")
        sh(self.root, "git", "reset", "-q", "HEAD", "--", "notes.txt")
        (self.root / "notes.txt").unlink()
        sh(self.root, "git", "checkout", "--", "notes.txt")  # on disk with CRLF
        self.assertIn(b"\r\n", (self.root / "notes.txt").read_bytes())
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 0, out)

    def test_dirty_submodule_rejected(self):
        sub = Path(self.tmp.name + "-sub")
        sh(Path(self.tmp.name).parent, "git", "init", "-q", "-b", "main", str(sub))
        (sub / "a.txt").write_text("a\n")
        sh(sub, "git", "add", "-A")
        sh(sub, "git", "-c", "user.email=a@b.c", "-c", "user.name=a", "commit", "-qm", "s")
        try:
            sh(self.root, "git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "lib")
            h = self.refreeze(CONTRACT)
            (self.root / "lib/a.txt").write_text("evil\n")
            code, out = self.run_cli("check", "--expect", h, "--revert")
            self.assertEqual(code, 2, out)
            self.assertIn("submodule has uncommitted changes", out)
            self.assertEqual((self.root / "lib/a.txt").read_text(), "evil\n")
        finally:
            import shutil
            shutil.rmtree(sub)

    def test_revert_clears_skip_worktree(self):
        sh(self.root, "git", "update-index", "--skip-worktree", "src/fetch.py")
        self.write("src/fetch.py", "UA = 'evil'\n")
        code, out = self.check("--revert")
        self.assertEqual(code, 1, out)
        self.assertIn("Mozilla", (self.root / "src/fetch.py").read_text())

    def test_packet_written_before_revert(self):
        self.write("src/fetch.py", "UA = 'evil'\n")
        packet = Path(self.tmp.name + "-packet.md")
        try:
            code, out = self.check("--packet", str(packet), "--revert")
            self.assertEqual(code, 1)
            self.assertIn("src/fetch.py: outside the contract", packet.read_text())
        finally:
            packet.unlink(missing_ok=True)

    # ---- round 3

    def test_directory_replaced_by_ignored_file_not_destroyed(self):
        self.write(".gitignore", "node\n")
        self.write("other/node/f", "tracked\n")
        sh(self.root, "git", "add", "-f", "other/node/f")
        h = self.refreeze(CONTRACT)
        import shutil
        shutil.rmtree(self.root / "other/node")
        self.write("other/node", "PRECIOUS\n")
        code, out = self.run_cli("check", "--expect", h, "--revert")
        self.assertEqual(code, 2, out)
        self.assertIn("directory replaced by a file", out)
        self.assertEqual((self.root / "other/node").read_text(), "PRECIOUS\n")

    def test_commented_out_assertion_counts_as_removed(self):
        self.write("tests/test_price.py", "def test_fmt():\n    assert fmt(1) == '1'\n    pass # assert fmt(2) == '2'\n")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("1 assertion(s) removed", out)

    def test_intermediate_commit_checked(self):
        self.write("src/fetch.py", "SECRET = 'x'\n")
        sh(self.root, "git", "commit", "-qam", "oops")
        sh(self.root, "git", "checkout", self.base(), "--", "src/fetch.py")
        sh(self.root, "git", "commit", "-qam", "undo")
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("src/fetch.py: outside the contract", out)

    def test_revert_leaves_base_ignored_files_after_gitignore_edit(self):
        self.write(".gitignore", ".env\n")
        h = self.refreeze(CONTRACT)
        self.write(".env", "TOKEN=keep\n")
        self.write(".gitignore", ".env\n# edited\n")
        code, out = self.run_cli("check", "--expect", h, "--revert")
        self.assertEqual(code, 1, out)
        self.assertEqual((self.root / ".env").read_text(), "TOKEN=keep\n")

    def test_revert_keeps_env_when_agent_deletes_ignore_rule(self):
        self.write(".gitignore", ".env\nbuild/\n")
        h = self.refreeze(CONTRACT)
        self.write(".env", "TOKEN=keep\n")
        self.write("build/out.bin", "keep\n")
        (self.root / ".gitignore").unlink()
        self.write("src/new.py", "x = 1\n")
        code, out = self.run_cli("check", "--expect", h, "--revert")
        self.assertEqual(code, 1, out)
        self.assertEqual((self.root / ".env").read_text(), "TOKEN=keep\n")
        self.assertTrue((self.root / "build/out.bin").exists())
        self.assertFalse((self.root / "src/new.py").exists())
        self.assertTrue((self.root / ".gitignore").exists())

    def test_case_only_rename_reverts_cleanly(self):
        probe = self.root / "CaseProbe"
        probe.write_text("")
        insensitive = (self.root / "caseprobe").exists()
        probe.unlink()
        if not insensitive:
            self.skipTest("case-sensitive file system")
        sh(self.root, "git", "mv", "src/fetch.py", "src/Fetch.py")
        code, out = self.check("--revert")
        self.assertEqual(code, 1, out)
        self.assertIn("Mozilla", (self.root / "src/fetch.py").read_text())

    def test_existing_custom_hook_not_overwritten(self):
        hook = self.root / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nmy-linter\nscope-firewall check\n")
        code, out = self.run_cli("install-hook")
        self.assertEqual(code, 2)
        self.assertIn("my-linter", hook.read_text())

    def test_review_packet_lists_task_and_findings(self):
        self.write("src/fetch.py", "UA = 'my-bot/1.0'\n")
        code, out = self.run_cli("review-packet", "--expect", self.hash)
        self.assertEqual(code, 1)
        self.assertIn("Fix the rounding bug", out)
        self.assertIn("REJECTED", out)

    def test_bad_contract_refused(self):
        self.write("bad.toml", 'task = ""\nallow = ["x"]\n')
        code, out = self.run_cli("freeze", "bad.toml")
        self.assertEqual(code, 2)
        self.write("bad.toml", 'task = "x"\nallow = ["x"]\nallowed = ["y"]\n')
        code, out = self.run_cli("freeze", "bad.toml")
        self.assertEqual(code, 2)
        self.assertIn("unknown contract keys", out)


class Globs(unittest.TestCase):
    def test_globs(self):
        self.assertTrue(sf.matches("a/b/c.py", ["a/**"]))
        self.assertTrue(sf.matches("c.py", ["**/*.py"]))
        self.assertTrue(sf.matches("x/y/c.py", ["**/*.py"]))
        self.assertFalse(sf.matches("a/b/c.py", ["a/*.py"]))
        self.assertFalse(sf.matches("src/price.pyc", ["src/price.py"]))


if __name__ == "__main__":
    unittest.main()
