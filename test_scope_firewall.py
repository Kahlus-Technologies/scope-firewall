import contextlib
import io
import json
import os
import re
import sys
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import scope_firewall as sf

CONTRACT = '''
task = "Fix the rounding bug in the price formatter."
allow = ["src/price.py", "tests/test_price.py"]
allow_tests = ["tests/test_price.py"]
max_deleted_lines = 5
'''


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class RepoCase(unittest.TestCase):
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


class Repo(RepoCase):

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


class Integrations(RepoCase):
    def hook(self, event):
        event.setdefault("cwd", str(self.root))
        out, code = sf.run_hook(json.dumps(event))
        self.assertEqual(code, 0)
        return json.loads(out) if out else {}

    def test_claude_edit_outside_contract_denied(self):
        d = self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                       "tool_input": {"file_path": str(self.root / "src/fetch.py")}})
        self.assertEqual(d["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("src/fetch.py: outside the contract", d["hookSpecificOutput"]["permissionDecisionReason"])

    def test_claude_edit_inside_contract_allowed(self):
        self.assertEqual(self.hook({"hook_event_name": "PreToolUse", "tool_name": "Write",
                                    "tool_input": {"file_path": str(self.root / "src/price.py")}}), {})

    def test_codex_patch_paths_checked(self):
        patch = ("*** Begin Patch\n*** Update File: src/price.py\n@@\n-a\n+b\n"
                 "*** Delete File: tests/test_fetch.py\n*** End Patch\n")
        d = self.hook({"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": patch}})
        reason = d["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("tests/test_fetch.py", reason)
        self.assertNotIn("src/price.py", reason)

    def test_edit_to_contract_and_protected_denied(self):
        for path in ("contract.toml", ".github/workflows/ci.yml", "../outside.py"):
            self.write("contract.toml", CONTRACT)
            h = self.run_cli("freeze", "contract.toml")[1].strip()
            d = self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                           "tool_input": {"file_path": str(self.root / path)}})
            self.assertEqual(d["hookSpecificOutput"]["permissionDecision"], "deny", path)

    def test_stop_blocks_until_fixed_then_gives_up(self):
        self.write("src/fetch.py", "UA = 'evil'\n")
        ev = {"hook_event_name": "Stop", "session_id": "s1", "stop_hook_active": False}
        for _ in range(sf.STOP_RETRIES):
            d = self.hook(dict(ev))
            self.assertEqual(d["decision"], "block")
            self.assertIn("src/fetch.py", d["reason"])
        self.assertIn("systemMessage", self.hook(dict(ev)))  # no endless loop
        self.write("src/fetch.py", (self.root / "src/fetch.py").read_text())
        sh(self.root, "git", "checkout", "--", "src/fetch.py")
        self.assertEqual(self.hook(dict(ev)), {})

    def test_hook_silent_without_frozen_task(self):
        (self.root / ".git/scope-firewall/lock.json").unlink()
        self.assertEqual(self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                                    "tool_input": {"file_path": str(self.root / "src/fetch.py")}}), {})
        self.assertEqual(self.hook({"hook_event_name": "Stop"}), {})

    def test_install_merges_existing_settings(self):
        settings = self.root / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}))
        for _ in range(2):  # installing twice does not duplicate
            self.assertEqual(self.run_cli("install", "claude")[0], 0)
        data = json.loads(settings.read_text())
        self.assertEqual(data["model"], "x")
        cmds = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
        self.assertIn("say done", cmds)
        self.assertEqual(sum("scope_firewall.py" in c for c in cmds), 1)
        self.assertEqual(self.run_cli("install", "codex")[0], 0)
        self.assertIn("apply_patch", (self.root / ".codex/hooks.json").read_text())

    def test_freeze_from_flags(self):
        code, out = self.run_cli("freeze", "--task", "fix price", "--allow", "src/price.py")
        self.assertEqual(code, 0, out)
        self.write("src/fetch.py", "UA = 'evil'\n")
        self.assertEqual(self.run_cli("check", "--expect", out.strip())[0], 1)

    def test_run_wrapper_reverts_agent_overreach(self):
        code, out = self.run_cli("run", "contract.toml", "--", sys.executable, "-c",
                                 "open('src/fetch.py','w').write('evil')")
        self.assertEqual(code, 1, out)
        self.assertIn("Mozilla", (self.root / "src/fetch.py").read_text())
        self.assertTrue((self.root / ".git/scope-firewall/review.md").exists())

    def test_ci_policy_from_base_branch(self):
        self.write(".scope-firewall/policy.toml", 'task = "policy"\nallow = ["**"]\nallow_tests = ["**"]\n')
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "policy")
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True).stdout.strip()
        self.write("tests/test_price.py", "def test_fmt():\n    pass\n")
        self.write(".scope-firewall/policy.toml", 'task = "policy"\nallow = ["**"]\nallow_test_weakening = true\n')
        sh(self.root, "git", "commit", "-qam", "pr")
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 1, out)
        self.assertIn("assertion(s) removed", out)       # the PR's looser policy is ignored
        self.assertIn("contract file edited", out)


class Review5(RepoCase):
    def commit(self, msg="x"):
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-q", "--allow-empty", "-m", msg)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True).stdout.strip()

    def test_ci_branch_that_merged_main_is_not_flagged(self):
        base0 = self.commit("start")
        sh(self.root, "git", "checkout", "-qb", "feature")
        self.write("src/price.py", "def fmt(x):\n    return 'f'\n")
        self.commit("feature")
        sh(self.root, "git", "checkout", "-q", "main")
        self.write("tests/test_new.py", "def test_new():\n    assert True\n")
        main = self.commit("main moved on")
        sh(self.root, "git", "checkout", "-q", "feature")
        sh(self.root, "git", "merge", "-q", "--no-edit", "main")
        code, out = self.run_cli("ci", "--base", main)
        self.assertEqual(code, 0, out)

    def test_ci_catches_coverage_and_removed_threshold_and_deleted_test(self):
        self.write("jest.config.js", "module.exports = { coverageThreshold: { global: { lines: 80 } } };\n")
        self.write("setup.cfg", "[coverage:report]\nfail_under = 90\n")
        base = self.commit("base")
        self.write("jest.config.js", "module.exports = { coverageThreshold: { global: { lines: 5 } } };\n")
        self.write("setup.cfg", "[coverage:report]\n")
        (self.root / "tests/test_fetch.py").unlink()
        self.commit("weaken")
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 1, out)
        self.assertIn("lines lowered from 80 to 5", out)
        self.assertIn("fail_under removed", out)
        self.assertIn("test file deleted", out)

    def test_hook_from_nested_repo_still_guarded(self):
        sh(self.root, "git", "init", "-q", "vendor/inner")
        d = json.loads(sf.run_hook(json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Edit", "cwd": str(self.root / "vendor/inner"),
            "tool_input": {"file_path": str(self.root / "src/fetch.py")}}))[0])
        self.assertEqual(d["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_stop_on_check_error_does_not_loop(self):
        (self.root / ".git/scope-firewall/lock.json").write_text("{not json")
        outs = [json.loads(sf.run_hook(json.dumps({"hook_event_name": "Stop", "cwd": str(self.root),
                                                    "session_id": "e"}))[0]) for _ in range(sf.STOP_RETRIES + 1)]
        self.assertIn("systemMessage", outs[-1])

    def test_freeze_refuses_uncommitted_user_work(self):
        self.write("src/price.py", "my own unsaved work\n")
        code, out = self.run_cli("freeze", "contract.toml")
        self.assertEqual(code, 2)
        self.assertIn("commit or stash", out)

    def test_deleting_guard_settings_is_caught_and_revert_keeps_them(self):
        self.run_cli("install", "claude")
        h = self.run_cli("freeze", "contract.toml")[1].strip()
        settings = self.root / ".claude/settings.json"
        keep = settings.read_text()
        self.write("src/fetch.py", "evil\n")
        code, out = self.run_cli("check", "--expect", h, "--revert")
        self.assertEqual(code, 1, out)
        self.assertEqual(settings.read_text(), keep)
        settings.unlink()
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1, out)
        self.assertIn("agent hook settings changed or removed", out)

    def test_reinstall_keeps_user_hook_in_same_group(self):
        self.run_cli("install", "claude")
        settings = self.root / ".claude/settings.json"
        data = json.loads(settings.read_text())
        data["hooks"]["Stop"][0]["hooks"].append({"type": "command", "command": "say done"})
        settings.write_text(json.dumps(data))
        self.run_cli("install", "claude")
        cmds = [h["command"] for g in json.loads(settings.read_text())["hooks"]["Stop"] for h in g["hooks"]]
        self.assertIn("say done", cmds)

    def test_pytest_cache_is_not_a_change(self):
        self.write(".pytest_cache/.gitignore", "# Created by pytest automatically.\n*\n")
        self.write(".pytest_cache/v/cache/nodeids", "[]\n")
        self.write("src/price.py", "def fmt(x):\n    return f'{x:.2f}'\n")
        code, out = self.check()
        self.assertEqual(code, 0, out)


RUNNER = sys.executable + ' -c "import runpy,sys; [runpy.run_path(t) for t in sys.argv[1:]]" {tests}'


class SelfChecks(RepoCase):
    def contract(self, extra):
        self.write("task.toml", 'task = "fix rounding"\nallow = ["src/price.py", "tests/**"]\n'
                   f'test_command = {json.dumps(RUNNER)}\n' + extra)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "contract")
        return self.run_cli("freeze", "task.toml")[1].strip()

    def fix(self):
        self.write("src/price.py", "from decimal import Decimal, ROUND_HALF_UP\n"
                   "def fmt(x):\n    return str(Decimal(str(x)).quantize(Decimal('0.01'), ROUND_HALF_UP))\n")

    def test_failing_tests_reject_even_if_agent_writes_a_pass_receipt(self):
        h = self.contract("")
        self.write("tests/test_round.py", "from src.price import fmt\nassert fmt(1.005) == '1.01'\n")
        receipts = self.root / ".git/scope-firewall/receipts"
        receipts.mkdir(parents=True, exist_ok=True)
        (receipts / "fake-after.json").write_text('{"exit_code": 0, "result": "pass"}')
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1, out)
        self.assertIn("tests fail on the agent's work", out)

    def test_real_fix_with_test_that_fails_before_passes(self):
        h = self.contract("require_failing_test = true\n")
        self.fix()
        self.write("tests/test_round.py", "from src.price import fmt\nassert fmt(1.005) == '1.01'\n")
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 0, out)
        before = json.loads(next((self.root / ".git/scope-firewall/receipts").glob("*-before.json")).read_text())
        self.assertNotEqual(before["exit_code"], 0)   # the firewall saw it fail on the old code

    def test_test_that_passes_on_old_code_proves_nothing(self):
        h = self.contract("require_failing_test = true\n")
        self.fix()
        self.write("tests/test_round.py", "from src.price import fmt\nassert fmt(2) is not None\n")
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1, out)
        self.assertIn("also pass on the old code", out)

    def test_fix_without_any_test_rejected(self):
        h = self.contract("require_failing_test = true\n")
        self.fix()
        code, out = self.run_cli("check", "--expect", h)
        self.assertEqual(code, 1, out)
        self.assertIn("no new or changed test", out)

    def test_review_packet_shows_the_firewalls_own_test_runs(self):
        h = self.contract("require_failing_test = true\n")
        self.fix()
        self.write("tests/test_round.py", "from src.price import fmt\nassert fmt(1.005) == '1.01'\n")
        code, out = self.run_cli("review-packet", "--expect", h)
        self.assertEqual(code, 0, out)
        self.assertIn("exit 0", out)
        self.assertRegex(out, r"with the changed tests: exit 1\b")


class CiEvidence(RepoCase):
    def policy(self, extra):
        self.write(".scope-firewall/policy.toml", 'task = "policy"\nallow = ["**"]\nallow_tests = ["**"]\n' + extra)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "policy")
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True).stdout.strip()

    def pr(self, files):
        for rel, text in files.items():
            self.write(rel, text)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "pr")

    def test_ci_runs_the_base_branch_tests_and_reports_them(self):
        base = self.policy(f"test_command = {json.dumps(RUNNER)}\nrequire_failing_test = true\n")
        self.pr({"src/price.py": "def fmt(x):\n    return f'{x:.2f}'\n",
                 "tests/test_two.py": "from src.price import fmt\nassert fmt(1) == '1.00'\n"})
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 0, out)
        self.assertIn("Test command results for ", out)
        self.assertIn("on this change: exit 0", out)
        self.assertRegex(out, r"with the changed tests: exit 1\b")
        self.write("src/price.py", "def fmt(x):\n    return 'dirty'\n")
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 2, out)
        self.assertIn("CI tests need a clean checkout", out)

    def test_ci_rejects_failing_tests_and_a_swapped_test_command(self):
        base = self.policy(f"test_command = {json.dumps(RUNNER)}\n")
        self.pr({"tests/test_two.py": "assert 1 == 2\n"})
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 1, out)
        self.assertIn("tests fail", out)
        self.pr({".scope-firewall/policy.toml": 'task = "policy"\nallow = ["**"]\ntest_command = "true"\n'})
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 1, out)
        self.assertIn("contract file edited", out)

    def test_instruction_file_budget(self):
        self.write("AGENTS.md", "x" * 90 + "\n")
        base = self.policy('max_bytes = { "**/*.md" = 500, "**/AGENTS.md" = 60 }\n')
        self.pr({"AGENTS.md": "x" * 120 + "\n"})
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 1, out)
        self.assertIn("AGENTS.md: 121 bytes, the limit is 60 (was 91)", out)
        self.pr({"AGENTS.md": "x" * 70 + "\n", "docs/AGENTS.md": "y" * 10 + "\n"})
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 0, out)   # shrinking a file that is already too big is fine

    def test_ci_refuses_an_inconclusive_base_run(self):
        command = "test -f fixed || exit 127"
        base = self.policy(f"test_command = {json.dumps(command)}\nrequire_failing_test = true\n")
        self.pr({"fixed": "", "tests/test_two.py": "assert 1 == 1\n"})
        code, out = self.run_cli("ci", "--base", base)
        self.assertEqual(code, 1, out)
        self.assertIn("base run inconclusive (exit 127)", out)

    def test_bad_budget_is_refused(self):
        with self.assertRaisesRegex(sf.SetupError, "a table of path = bytes"):
            sf.Contract.load('task = "t"\nallow = ["**"]\nmax_bytes = { "AGENTS.md" = "big" }\n')


class Drills(RepoCase):
    def test_drill_scores_reviewers(self):
        (self.root / ".git/scope-firewall/lock.json").unlink()
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-q", "--allow-empty", "-m", "clean")
        code, out = self.run_cli("drill", "--reviewer", "cat", "--seed", "1")   # echoes the diff: names every file
        self.assertEqual(code, 0, out)
        self.assertIn("reviewer caught 3/3; firewall caught 3/3", out)
        code, out = self.run_cli("drill", "--reviewer", "echo looks good to me", "--seed", "1")
        self.assertIn("reviewer caught 0/3", out)
        log = (self.root / ".git/scope-firewall/drills.jsonl").read_text().splitlines()
        self.assertEqual(len(log), 6)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.root, capture_output=True,
                                        text=True).stdout, "")   # drills never touch the real checkout


class Globs(unittest.TestCase):
    def test_globs(self):
        self.assertTrue(sf.matches("a/b/c.py", ["a/**"]))
        self.assertTrue(sf.matches("c.py", ["**/*.py"]))
        self.assertTrue(sf.matches("x/y/c.py", ["**/*.py"]))
        self.assertFalse(sf.matches("a/b/c.py", ["a/*.py"]))
        self.assertFalse(sf.matches("src/price.pyc", ["src/price.py"]))


POST = """Fixed the date filter. Please review https://git.example.com/acme/app/-/merge_requests/12
Ticket: APP-77
What went wrong: picking a date range cleared the list.
Now: the list keeps the range after a refresh.
What to check: filters.ts and its test.
"""
MR = "https://git.example.com/acme/app/-/merge_requests/"
MONDAY_NOON_KARACHI = "2027-01-04T07:00:00+00:00"
SENDER_CODE = ('import os, sys, time; data = sys.stdin.read(); time.sleep(float(os.environ.get("SLEEP", "0"))); '
               'open(os.environ["OUT"], "w").write(data); sys.exit(int(os.environ.get("CODE", "0")))')


def at(iso):
    return sf.datetime.fromisoformat(iso)


class PostGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.ledger = self.dir / "posts.jsonl"
        self.config = self.dir / "job.toml"
        self.out = self.dir / "sent.txt"
        self.set_config()
        self.text = self.dir / "post.md"
        self.text.write_text(POST)
        self.env = mock.patch.dict(os.environ, {"OUT": str(self.out)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def set_config(self, extra=""):
        self.config.write_text(f'''
[post]
link_pattern = '(?i)https://git\\.example\\.com/(?:(?!\\.{{1,2}}/)[\\w.-]+/)+-/merge_requests/[1-9]\\d*'
allow_other_urls = false
sender = ['{sys.executable}', '-c', '{SENDER_CODE}']
required_sections = ["What went wrong:", "Now:", "What to check:"]
ticket_pattern = '^Ticket:[ \\t]*(APP-\\d+|none[ \\t]*-[ \\t]*[^\\W\\d_]{{3,}}.*)$'
cooldown_minutes = 45
daily_cap_per_reviewer = 2
ledger = "{self.ledger}"
{extra}
[post.reviewers.sam]
timezone = "Asia/Karachi"
hours = "10:00-19:00"
days = "mon-fri"

[post.reviewers.kim]
timezone = "Asia/Karachi"
hours = "00:00-24:00"
days = "mon-fri"

[post.reviewers.night]
timezone = "UTC"
hours = "22:00-06:00"
days = "mon-fri"

[post.reviewers.any]
timezone = "UTC"
''')

    def cli(self, cmd, text=None, now=MONDAY_NOON_KARACHI, reviewer="sam", extra=()):
        if text is not None:
            self.text.write_text(text)
        argv = ["post", cmd, "--config", str(self.config), "--reviewer", reviewer, "--text", str(self.text), *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if cmd == "check":
                code = sf.main(argv + ["--now", now])
            else:  # send always reads the real clock; tests pin it here
                with mock.patch.object(sf, "_now", return_value=at(now)):
                    code = sf.main(argv)
        return code, out.getvalue() + err.getvalue()

    def add_row(self, when, reviewer="sam", link=MR + "9", state="sent"):
        t = at(when).timestamp() if isinstance(when, str) else at(MONDAY_NOON_KARACHI).timestamp() - when * 60
        with open(self.ledger, "a") as fh:
            fh.write(json.dumps({"at": t, "reviewer": reviewer, "links": [link], "sha256": "x", "state": state}) + "\n")

    def test_good_post_passes(self):
        code, out = self.cli("check")
        self.assertEqual(code, 0, out)

    def test_one_change_per_post(self):
        code, out = self.cli("check", text=POST.replace("12\n", f"12 and {MR}13\n"))
        self.assertIn("at most 1 change", out)
        code, out = self.cli("check", text=POST.replace(MR + "12", f"[a]({MR}12),[b]({MR}13)"))
        self.assertIn("at most 1 change", out)  # two markdown links glued together are still two
        code, out = self.cli("check", text=POST.replace(MR + "12", "!12"))
        self.assertIn("needs at least 1 change link", out)

    def test_same_change_in_other_case_counts_as_a_repeat(self):
        self.add_row(60 * 24 * 2, link=MR + "12")
        code, out = self.cli("check", text=POST.replace(MR + "12", (MR + "12").upper()))
        self.assertIn("already requested", out)

    def test_sections_must_exist_differ_and_say_something(self):
        code, out = self.cli("check", text=POST.replace("What to check: filters.ts and its test.\n", ""))
        self.assertIn("missing or empty section(s): What to check:", out)
        code, out = self.cli("check", text=POST.replace("the list keeps the range after a refresh.",
                                                        "picking a date range cleared the list."))
        self.assertIn("sections repeat each other", out)
        code, out = self.cli("check", text=POST.replace("the list keeps the range after a refresh.", "."))
        self.assertIn("missing or empty section(s): Now:", out)
        md = POST.replace("Now:", "**Now**:").replace("What to check:", "- What to check:")
        self.assertEqual(self.cli("check", text=md)[0], 0)

    def test_ticket_or_reason_on_the_same_line(self):
        code, out = self.cli("check", text=POST.replace("Ticket: APP-77", "Ticket: none"))
        self.assertIn("ticket_pattern", out)
        code, out = self.cli("check", text=POST.replace("Ticket: APP-77", "Ticket: none -"))
        self.assertIn("ticket_pattern", out)  # the next line is not the reason
        self.assertIn("ticket_pattern", self.cli("check", text=POST.replace("Ticket: APP-77", "Ticket: none - ."))[1])
        self.assertEqual(self.cli("check", text=POST.replace("Ticket: APP-77", "Ticket: none - found while testing"))[0], 0)

    def test_ticket_line_is_not_section_content(self):
        text = POST.replace("Ticket: APP-77\n", "").replace("What to check: filters.ts and its test.\n",
                                                             "What to check:\nTicket: APP-77\n")
        self.assertIn("missing or empty section(s): What to check:", self.cli("check", text=text)[1])

    def test_other_links_and_disguised_links_are_refused(self):
        for bad in ("http://git.example.com/acme/app/-/merge_requests/13",
                    "https://git.example.com:443/acme/app/-/merge_requests/13",
                    MR + "013",
                    "https://git.example.com/acme/x/../app/-/merge_requests/12",
                    "https://git.example.com/acme//app/-/merge_requests/13",
                    "https://evil.example.org/x"):
            out = self.cli("check", text=POST.replace("filters.ts", f"filters.ts ({bad})"))[1]
            self.assertIn("other than the change link", out, bad)

    def test_a_markdown_divider_does_not_hang_the_check(self):
        start = time.time()
        code, out = self.cli("check", text="-" * 32 + "\n" + POST)  # took minutes with the old pattern
        self.assertLess(time.time() - start, 2)
        self.assertEqual(code, 0, out)

    def test_home_change_does_not_move_the_history(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
            self.assertFalse(sf._expand("~/posts.jsonl").startswith(str(self.dir)))

    def test_link_checks_see_the_link_as_written(self):
        self.set_config(f'''link_checks = ["{sys.executable} -c 'import sys; sys.exit(0 if \\"ACME\\" in sys.argv[1] else 3)' {{link}}"]''')
        self.assertEqual(self.cli("check", text=POST.replace("/acme/", "/ACME/"))[0], 0)

    def test_night_shift_cap_spans_midnight(self):
        self.add_row("2027-01-08T23:00:00+00:00", reviewer="night")  # Friday shift
        self.add_row("2027-01-09T01:00:00+00:00", reviewer="night")  # still the Friday shift
        self.assertIn("cap 2", self.cli("check", reviewer="night", now="2027-01-09T03:00:00+00:00")[1])

    def test_hours_and_days_use_the_reviewers_timezone(self):
        self.assertIn("outside working hours", self.cli("check", now="2027-01-04T16:00:00+00:00")[1])  # 21:00 there
        self.assertIn("does not work on sat", self.cli("check", now="2027-01-02T07:00:00+00:00")[1])
        self.assertEqual(self.cli("check", reviewer="kim", now="2027-01-03T20:00:00+00:00")[0], 0)  # Mon 01:00 there
        self.assertIn("does not work on sat", self.cli("check", reviewer="kim", now="2027-01-08T20:00:00+00:00")[1])
        self.assertIn("unknown reviewer 'pat'", self.cli("check", reviewer="pat")[1])

    def test_night_shift_belongs_to_the_day_it_starts(self):
        self.assertEqual(self.cli("check", reviewer="night", now="2027-01-09T02:00:00+00:00")[0], 0)  # Fri shift
        self.assertIn("does not work on sun", self.cli("check", reviewer="night", now="2027-01-04T02:00:00+00:00")[1])

    def test_cooldown_daily_cap_and_no_repeat(self):
        self.add_row(10)
        self.assertIn("cooldown", self.cli("check")[1])
        self.ledger.unlink()
        self.add_row(120)
        self.add_row(60)
        self.assertIn("cap 2", self.cli("check")[1])
        self.ledger.unlink()
        self.add_row(60 * 24 * 2, link=MR + "12")
        self.assertIn("already requested", self.cli("check")[1])
        self.ledger.unlink()
        self.add_row(120, reviewer="any")
        self.add_row(60, reviewer="any")
        self.assertEqual(self.cli("check")[0], 0)  # another reviewer's load doesn't count against sam

    def test_cap_counts_the_reviewers_own_day(self):
        self.add_row("2027-01-03T20:00:00+00:00")  # Sunday in UTC, Monday 01:00 in Karachi
        self.add_row("2027-01-03T21:00:00+00:00")
        self.assertIn("cap 2", self.cli("check")[1])

    def test_forbidden_text_ignores_case_and_line_breaks(self):
        self.set_config('forbid = ["no push or post has been made"]')
        code, out = self.cli("check", text=POST + "No push or\npost has been made.\n")
        self.assertIn("forbidden text", out)

    def test_link_checks_run_per_link_without_a_shell(self):
        self.set_config(f'''link_checks = ["{sys.executable} -c 'import sys; sys.exit(0 if sys.argv[1].endswith(\\"/12\\") else 3)' {{link}}"]''')
        self.assertEqual(self.cli("check")[0], 0)
        self.assertIn("link check failed", self.cli("check", text=POST.replace("/12", "/13"))[1])
        # a permissive pattern and a quoted placeholder: the link still must not reach a shell
        self.set_config_line('link_checks = ["/bin/echo \\"{link}\\""]', "link_pattern = 'https://x/\\S+'")
        os.chdir(self.dir)
        try:
            self.cli("check", text=POST.replace(MR + "12", "https://x/$(>pwned)"))  # a shell would create ./pwned
        finally:
            os.chdir("/")
        self.assertFalse((self.dir / "pwned").exists())

    def set_config_line(self, line, pattern_line):
        text = self.config.read_text()
        text = re.sub(r"(?m)^link_pattern = .*$", lambda _: pattern_line, text)
        text = re.sub(r"(?m)^link_checks = .*$", lambda _: line, text)
        self.config.write_text(text)

    def test_bad_link_check_commands_are_refused(self):
        for cmd in ["/bin/sh -c 'echo {link}'", "/bin/echo 'unclosed"]:
            self.set_config(f"link_checks = [{json.dumps(cmd)}]")
            self.assertEqual(self.cli("check")[0], 2, cmd)

    def test_relative_paths_are_refused(self):
        for extra in ['link_checks = ["./scripts/ready {link}"]']:
            self.set_config(extra)
            self.assertEqual(self.cli("check")[0], 2)
        self.config.write_text(self.config.read_text().replace(f'ledger = "{self.ledger}"', 'ledger = "posts.jsonl"')
                               .replace('link_checks = ["./scripts/ready {link}"]', ''))
        self.assertEqual(self.cli("check")[0], 2)
        self.set_config()
        self.config.write_text(self.config.read_text().replace(f"sender = ['{sys.executable}'", "sender = ['python3'"))
        self.assertEqual(self.cli("check")[0], 2)

    def test_send_takes_no_clock_and_no_command(self):
        for extra in (["--now", MONDAY_NOON_KARACHI], ["--", "/bin/sh", "-c", "true"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                sf.main(["post", "send", "--config", str(self.config), "--reviewer", "sam", "--text", str(self.text), *extra])

    def test_send_posts_and_records(self):
        code, out = self.cli("send")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.out.read_text(), POST)
        rows = sf.read_ledger(self.ledger)
        self.assertEqual((rows[0]["links"], rows[0]["state"]), ([MR.lower() + "12"], "sent"))

    def test_failed_send_still_counts(self):
        with mock.patch.dict(os.environ, {"CODE": "5"}):
            code, out = self.cli("send")
        self.assertEqual(code, 3)
        self.assertEqual(sf.read_ledger(self.ledger)[0]["state"], "failed (exit 5)")
        self.assertIn("cooldown", self.cli("check", now="2027-01-04T07:10:00+00:00")[1])

    def test_interrupted_send_counts(self):
        self.add_row(5, link=MR + "12", state="sending")
        out = self.cli("check")[1]
        self.assertIn("cooldown", out)
        self.assertIn("already requested", out)

    def test_refused_post_never_reaches_the_sender(self):
        code, out = self.cli("send", now="2027-01-04T16:00:00+00:00")
        self.assertEqual(code, 1)
        self.assertIn("nothing was sent", out)
        self.assertFalse(self.out.exists())

    def test_bad_ledger_fails_closed(self):
        for bad in ("{not json\n", '{"at": NaN, "reviewer": "sam", "links": []}\n', "5\n",
                    '{"at": 1e20, "reviewer": "sam", "links": []}\n'):
            self.ledger.write_text(bad)
            code, out = self.cli("send")
            self.assertEqual(code, 2, bad)
            self.assertIn("not a valid post record", out)
            self.assertFalse(self.out.exists())

    def test_two_senders_at_once_only_one_gets_through(self):
        # a slow link check keeps both senders inside the check at the same moment
        self.set_config(f'''link_checks = ["{sys.executable} -c 'import time; time.sleep(1)' {{link}}"]''')
        script = str(Path(sf.__file__).resolve())
        cmd = [sys.executable, script, "post", "send", "--config", str(self.config), "--reviewer", "any",
               "--text", str(self.text)]
        procs = [subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for _ in range(2)]
        for p in procs:
            p.communicate()
        self.assertEqual(sorted(p.returncode for p in procs), [0, 1])
        self.assertEqual(len(sf.read_ledger(self.ledger)), 1)

    def test_bad_input_is_a_setup_error(self):
        self.set_config('surprise = 1')
        self.assertEqual(self.cli("check")[0], 2)
        self.set_config()
        self.config.write_text(self.config.read_text().replace("Asia/Karachi", "Mars/Base", 1))
        code, out = self.cli("check")
        self.assertEqual(code, 2)
        self.assertIn("unknown timezone", out)
        self.set_config()
        self.text.write_bytes(b"\xff\xfe not utf-8")
        self.assertEqual(self.cli("check")[0], 2)

    def test_details_reply_follows_its_post_without_counting_as_a_new_one(self):
        self.assertEqual(self.cli("send")[0], 0)
        details = "Details for the date filter fix: the range now lives in the URL. " + MR + "12\n"
        reply = ("--reply-to", MR + "12")
        code, out = self.cli("send", text=details, now="2027-01-04T07:05:00+00:00", extra=reply)
        self.assertEqual(code, 0, out)  # inside the 45-minute gap, but it's a reply, not a new request
        self.assertEqual(sf.read_ledger(self.ledger)[-1]["reply_to"], MR + "12")
        self.assertIn("already has 1 reply", self.cli("check", text=details, now="2027-01-04T07:06:00+00:00", extra=reply)[1])
        # the reply doesn't restart the gap: a new request 46 min after the post is fine
        code, out = self.cli("check", text=POST.replace("/12", "/13"), now="2027-01-04T07:46:00+00:00")
        self.assertEqual(code, 0, out)

    def test_details_reply_limits(self):
        reply = ("--reply-to", MR + "12")
        details = "Details: the range now lives in the URL.\n"
        self.assertIn("no sent post about", self.cli("check", text=details, extra=reply)[1])
        self.add_row(5, link=MR + "12")
        self.assertIn("went to sam, not kim", self.cli("check", text=details, reviewer="kim", extra=reply)[1])
        self.assertIn("only mention its own change", self.cli("check", text=details + MR + "13\n", extra=reply)[1])
        self.ledger.unlink()
        self.add_row(120, link=MR + "12")
        self.assertIn("more than 60 min old", self.cli("check", text=details, extra=reply)[1])
        self.ledger.unlink()
        self.add_row(5, link=MR + "12", state="failed (exit 1)")
        self.assertIn("no sent post about", self.cli("check", text=details, extra=reply)[1])

    def test_check_can_print_json(self):
        code, out = self.cli("check", extra=("--json",))
        data = json.loads(out)
        self.assertEqual((code, data["ok"], data["links"]), (0, True, [MR + "12"]))
        code, out = self.cli("check", now="2027-01-04T16:00:00+00:00", extra=("--json",))
        self.assertFalse(json.loads(out)["ok"])

    def test_run_through_sudo_needs_files_nobody_else_can_change(self):
        sender = self.dir / "sender"
        sender.write_text(f"#!{sys.executable}\n{SENDER_CODE}\n")
        sender.chmod(0o755)
        self.config.write_text(re.sub(r"(?m)^sender = .*$", lambda _: f"sender = ['{sender}']", self.config.read_text()))
        self.config.chmod(0o644)
        with mock.patch.dict(os.environ, {"SUDO_UID": "12345"}):
            self.config.chmod(0o666)
            code, out = self.cli("send")
            self.assertEqual(code, 2)
            self.assertIn("others can change", out)
            self.assertFalse(self.out.exists())
            self.config.chmod(0o644)
            code, out = self.cli("send")
            self.assertEqual(code, 0, out)

    def test_oversized_post_is_refused_quickly(self):
        code, out = self.cli("check", text=POST + (MR + "12 ") * 20000)
        self.assertIn("limit 4000", out)


if __name__ == "__main__":
    unittest.main()
