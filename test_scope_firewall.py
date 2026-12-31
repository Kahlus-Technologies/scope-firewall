import contextlib
import io
import json
import os
import sys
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


if __name__ == "__main__":
    unittest.main()
