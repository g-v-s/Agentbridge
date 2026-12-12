"""Regression tests use throwaway repositories and user profiles."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "agentbridge" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bridge
import hook_config
import install
import receipt
import record
import setup


def unused_drive():
    return next((letter + ":\\" for letter in "QRSTUVWXYZ" if not os.path.exists(letter + ":\\")), None)


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="AgentBridge profile ")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home [test]"
        self.project = self.base / "project"
        self.home.mkdir()
        self.project.mkdir()
        self.core = self.home / ".agentbridge"
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        APPDATA=str(self.home / "AppData" / "Roaming"),
                        LOCALAPPDATA=str(self.home / "AppData" / "Local"))
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "COPILOT_HOME"):
            self.env.pop(name, None)

    def script(self, name, *args, code=0):
        done = subprocess.run([sys.executable, "-I", "-B", str(SCRIPTS / (name + ".py")), *map(str, args)],
                              cwd=str(self.project if self.project.is_dir() else self.base),
                              env=self.env, capture_output=True, timeout=120,
                              **bridge.NO_WINDOW)
        self.assertEqual(done.returncode, code, (done.stdout, done.stderr))
        return done

    def git(self, *args):
        result = bridge.git_run(self.project, *args)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_rejects_invalid_arguments_before_changes(self):
        self.script("install", "--help")
        self.script("setup", "--help")
        self.script("install", "--uninstall", "--tools", code=2)
        self.script("install", "--tools=", code=2)
        self.script("install", "--remove", code=2)
        self.script("install", "--uninstall", "--projects", "--keep-projects", code=2)
        self.script("setup", "--uninstall", code=2)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(list(self.project.iterdir()), [])

    def test_install_and_byte_exact_uninstall_with_custom_homes(self):
        codex = self.home / "Codex config"
        codex.mkdir()
        original = b"\xef\xbb\xbf{\r\n  \"hooks\": {}\r\n}"
        (codex / "hooks.json").write_bytes(original)
        claude = self.home / ".claude"
        claude.mkdir()
        (claude / "settings.json").write_bytes(b"")
        self.env["CODEX_HOME"] = str(codex)
        self.env["COPILOT_HOME"] = str(self.home / "Copilot config")
        self.script("install", "--tools=codex,claude,copilot")
        self.assertTrue((self.home / "Copilot config" / "skills" / "agentbridge" / "SKILL.md").is_file())
        self.assertTrue((self.home / "Copilot config" / "hooks" / "agentbridge.json").is_file())
        self.script("install", "--uninstall", "--tools=codex")
        self.assertEqual((codex / "hooks.json").read_bytes(), original)
        self.assertTrue((self.core / "scripts" / "global_hook.py").is_file())
        self.script("install", "--uninstall")
        self.assertEqual((claude / "settings.json").read_bytes(), b"")
        self.assertFalse(self.core.exists())
        self.assertTrue(codex.is_dir())

    def test_settings_collision_and_invalid_json_are_preflight_errors(self):
        copilot = self.home / ".copilot" / "hooks" / "agentbridge.json"
        copilot.parent.mkdir(parents=True)
        original = b'{"version":1,"hooks":{"sessionStart":[{"command":"user script"}]}}'
        copilot.write_bytes(original)
        self.script("install", "--tools=claude,copilot", code=1)
        self.assertEqual(copilot.read_bytes(), original)
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse(self.core.exists())
        antigravity = self.home / ".gemini" / "config" / "hooks.json"
        antigravity.parent.mkdir(parents=True)
        antigravity.write_bytes(b"malformed")
        self.script("install", "--tools=claude,antigravity", code=1)
        self.assertEqual(antigravity.read_bytes(), b"malformed")
        self.assertFalse((self.home / ".claude").exists())

    def test_project_preserves_empty_files_case_and_user_text(self):
        agents = self.project / "agents.md"
        original = b"\xef\xbb\xbf# Existing\r\n\r\n## Project instructions\r\n\r\nA convention.\n"
        agents.write_bytes(original)
        github = self.project / ".GitHub"
        github.mkdir()
        copilot = github / "Copilot-Instructions.md"
        copilot.write_bytes(b"")
        claude = self.project / "CLAUDE.md"
        claude.write_bytes(b"@AGENTS.md\r\n\r\nKeep this.\n")
        incoming = self.project / "handoff.md"
        incoming.write_bytes(b"User-owned handoff.")
        before_check = self.script("install", "--check", self.project)
        self.assertIn(b"not enabled", before_check.stdout)
        self.script("setup", self.project, "--no-hooks")
        after_check = self.script("install", "--check", self.project)
        self.assertIn(b"enabled", after_check.stdout)
        self.assertFalse((self.project / ".git").exists())
        self.assertEqual(agents.read_bytes().count(b"## Project instructions"), 1)
        self.assertEqual(claude.read_bytes().lower().count(b"@agents.md"), 1)
        self.assertTrue(agents.read_bytes().startswith(original))
        self.assertEqual(incoming.read_bytes(), b"User-owned handoff.")
        unknown = self.project / ".handoff" / "user-notes.txt"
        unknown.write_bytes(b"Keep.")
        self.script("setup", self.project, "--remove")
        self.assertEqual(agents.read_bytes(), original)
        self.assertEqual(claude.read_bytes(), b"@AGENTS.md\r\n\r\nKeep this.\n")
        self.assertEqual(copilot.read_bytes(), b"")
        self.assertEqual(unknown.read_bytes(), b"Keep.")

    def test_modified_handoff_survives_and_missing_receipt_refuses(self):
        self.script("setup", self.project, "--no-hooks")
        notes = self.project / "HANDOFF.md"
        notes.write_text("Useful text entered since setup.", encoding="utf-8")
        self.script("setup", self.project, "--remove")
        self.assertEqual(notes.read_text(encoding="utf-8"), "Useful text entered since setup.")
        self.script("setup", self.project, "--remove", code=1)
        self.assertTrue(notes.exists())

    def test_project_refresh_keeps_user_edits_on_remove(self):
        self.script("setup", self.project, "--no-hooks")
        agents = self.project / "AGENTS.md"
        agents.write_bytes(agents.read_bytes() + b"Keep this convention after refresh.\n")
        self.script("setup", self.project, "--no-hooks")
        self.script("setup", self.project, "--remove")
        self.assertIn(b"Keep this convention after refresh.", agents.read_bytes())
        self.assertNotIn(b"HANDOFF-PROTOCOL", agents.read_bytes())

    def test_shared_standalone_checkout_can_enroll_and_keep_inherited_files(self):
        self.script("setup", self.project, "--project-hooks")
        other = self.base / "other checkout"
        shutil.copytree(self.project, other)
        note = (other / "AGENTS.md").read_bytes()
        self.script("setup", other, "--project-hooks")
        antigravity = json.loads((other / ".agents" / "hooks.json").read_bytes())
        command = antigravity["AgentBridge"]["SessionStart"][0]["command"]
        payload = {"hookEventName": "SessionStart", "conversationId": "clone", "cwd": str(other)}
        result = subprocess.run(install.host_command(command), input=bridge.json_bytes(payload), cwd=str(other),
                                env=self.env, capture_output=True, timeout=20, **bridge.NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("injectSteps", json.loads(result.stdout))
        self.script("setup", other, "--remove")
        self.assertEqual((other / "AGENTS.md").read_bytes(), note)
        self.assertFalse((other / ".handoff" / "journal.md").exists())

    def test_moves_project_ownership_and_recorded_artifacts(self):
        self.script("setup", self.project, "--project-hooks")
        journal = self.project / ".handoff" / "journal.md"
        journal.write_bytes(b"Managed activity")
        areas = self.core / "projects"
        old = next(areas.iterdir())
        (old / "runtime.json").write_bytes(bridge.json_bytes({
            "artifacts": {str(journal): bridge.digest(journal.read_bytes())},
        }))
        relocated = self.base / "moved checkout"
        self.project.rename(relocated)
        self.script("setup", relocated, "--project-hooks")
        self.assertFalse(old.exists())
        self.assertEqual(len(list(areas.iterdir())), 1)
        self.script("setup", relocated, "--remove")
        self.assertEqual(list(relocated.iterdir()), [])

    def test_protection_only_receipt_still_enables_standalone_hooks(self):
        protected = self.base / "protected"
        protected.mkdir()
        self.script("install", "--protect", protected)
        self.script("setup", self.project)
        self.assertTrue((self.project / ".codex" / "hooks.json").is_file())
        self.script("install", "--uninstall", "--projects")
        self.assertFalse((protected / ".no-handoff").exists())
        self.assertEqual(list(self.project.iterdir()), [])

    def test_clean_standalone_projects_removes_empty_agentbridge_home(self):
        self.script("setup", self.project, "--no-hooks")
        self.script("install", "--uninstall", "--projects")
        self.assertFalse(self.core.exists())
        self.assertEqual(list(self.project.iterdir()), [])

    def test_keep_then_clean_projects_and_remove_only_owned_diagnostics(self):
        self.script("install", "--tools=codex")
        self.script("setup", self.project)
        unowned = self.core / "errors.log"
        unowned.write_bytes(b"Keep my log.")
        log = self.core / bridge.DIAGNOSTICS.name
        log.write_bytes(log.read_bytes() + b"Recorded diagnostic\n")
        kept = self.script("install", "--uninstall", "--keep-projects")
        self.assertIn(b"Kept project data", kept.stdout)
        self.assertIn(b"WARNING: Kept a modified or unverified file", kept.stdout)
        self.assertTrue((self.project / "HANDOFF.md").exists())
        self.assertFalse(log.exists())
        self.script("install", "--uninstall", "--projects")
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertEqual(unowned.read_bytes(), b"Keep my log.")
        self.assertFalse((self.core / "projects").exists())

    def test_reinstall_one_tool_keeps_missing_interpreter_visible_for_others(self):
        self.script("install", "--tools=claude,codex")
        ledger = self.core / "receipt.json"
        data = json.loads(ledger.read_bytes())
        data["python"] = str(self.base / "old missing python.exe")
        for info in data["tools"].values():
            del info["python"]
        ledger.write_bytes(bridge.json_bytes(data))
        self.script("install", "--tools=codex")
        checked = self.script("install", "--check").stdout
        self.assertRegex(checked, rb"claude\s+Partial install")
        self.assertRegex(checked, rb"codex\s+Installed")
        self.assertIn(b"Python interpreter", checked)

    def test_git_ignores_temporary_private_artifacts(self):
        self.git("init", "-q")
        self.script("setup", self.project, "--no-hooks")
        self.git("check-ignore", "-q", "--", ".handoff/.agentbridge-interrupted")

    def test_retained_transcript_keeps_git_ignore_after_cleanup(self):
        self.git("init", "-q")
        self.script("setup", self.project, "--no-hooks")
        data = self.project / ".handoff"
        directory = data / "transcripts"
        directory.mkdir()
        kept = directory / "edited.jsonl"
        kept.write_bytes(b"User-edited private notes")
        area = next((self.core / "projects").iterdir())
        (area / "runtime.json").write_bytes(bridge.json_bytes({
            "artifacts": {str(kept): bridge.digest(b"original recording")}, "dirs": [str(directory)],
        }))
        (data / ".gitignore").unlink()
        removed = self.script("setup", self.project, "--remove")
        self.assertIn(b"Kept Git ignore rules", removed.stdout)
        self.assertEqual(kept.read_bytes(), b"User-edited private notes")
        self.assertFalse(area.exists())
        self.git("check-ignore", "-q", "--", ".handoff/transcripts/edited.jsonl")

    def test_partial_cleanup_removes_other_hooks_and_recovers_pending_artifact(self):
        self.script("setup", self.project, "--project-hooks")
        claude = self.project / ".claude" / "settings.json"
        claude.write_bytes(b"{unfinished")
        agents = self.project / "AGENTS.md"
        agents.write_bytes(agents.read_bytes().replace(b"<!-- HANDOFF-PROTOCOL:END -->", b""))
        data = self.project / ".handoff"
        directory = data / "transcripts"
        directory.mkdir()
        copied = directory / "interrupted.jsonl"
        copied.write_bytes(b"Synthetic recording")
        area = next((self.core / "projects").iterdir())
        (area / "runtime.json").write_bytes(bridge.json_bytes({
            "artifact_write": {"path": str(copied), "before": None, "after": bridge.digest(copied.read_bytes()),
                               "dirs": [str(directory)]},
        }))

        result = self.script("setup", self.project, "--remove", code=1)
        self.assertIn(b"cleanup needs attention", result.stderr)
        self.assertFalse(copied.exists())
        self.assertFalse((self.project / ".codex" / "hooks.json").exists())
        self.assertFalse((self.project / ".github" / "hooks" / "agentbridge.json").exists())
        self.assertEqual(claude.read_bytes(), b"{unfinished")
        state = json.loads((area / "receipt.json").read_bytes())
        self.assertTrue(state["cleanup_pending"])
        self.assertEqual(list(state["hooks"]), ["claude"])

    def test_refresh_keeps_existing_standalone_providers(self):
        self.script("setup", self.project, "--project-hooks")
        (self.core / "receipt.json").write_bytes(bridge.json_bytes({"tools": {"codex": {}}}))
        self.script("setup", self.project)
        area = next((self.core / "projects").iterdir())
        recorded = json.loads((area / "receipt.json").read_bytes())
        self.assertEqual(set(recorded["hooks"]), set(bridge.EVENTS))
        self.assertTrue((self.project / ".agents" / "hooks.json").exists())

    def test_vendor_paths_and_claude_import_use_the_filesystem_case_rules(self):
        notes = self.project / "agents.md"
        notes.write_bytes(b"# Project notes\n")
        (self.project / "CLAUDE.md").write_bytes(b"@AGENTS.md\n")
        old_dir = self.project / ".GitHub"
        old_dir.mkdir()
        case_sensitive = not (self.project / ".github").exists()
        self.script("setup", self.project, "--project-hooks")
        self.assertTrue((self.project / ".github" / "hooks" / "agentbridge.json").is_file())
        if case_sensitive:
            self.assertFalse((old_dir / "hooks").exists())
            self.assertIn(b"\n@agents.md\n", (self.project / "CLAUDE.md").read_bytes())

    def test_project_setup_respects_opt_out(self):
        (self.base / ".no-handoff").touch()
        self.script("setup", self.project, code=1)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_project_refuses_reparse_point_in_parent(self):
        from types import SimpleNamespace
        claimed = self.project / ".handoff"
        original = Path.lstat

        def stat(filename):
            if filename == claimed:
                return SimpleNamespace(st_file_attributes=0x400, st_mode=0x4000)
            return original(filename)

        with patch.object(Path, "lstat", stat), self.assertRaises(bridge.BridgeError):
            bridge.checked(claimed / "journal.md")

    def test_onedrive_cloud_reparse_allowed_while_junction_refused(self):
        from types import SimpleNamespace
        folder = self.project / "OneDriveFolder"
        folder.mkdir()
        original = Path.lstat

        def cloud_stat(filename):
            if filename == folder:
                return SimpleNamespace(st_file_attributes=0x400, st_reparse_tag=0x9000001A, st_mode=0x4000)
            return original(filename)

        def junction_stat(filename):
            if filename == folder:
                return SimpleNamespace(st_file_attributes=0x400, st_reparse_tag=0xA0000003, st_mode=0x4000)
            return original(filename)

        with patch.object(Path, "lstat", cloud_stat):
            self.assertEqual(bridge.checked(folder / "file.txt"), folder / "file.txt")
        with patch.object(Path, "lstat", junction_stat), self.assertRaises(bridge.BridgeError):
            bridge.checked(folder / "file.txt")

    def test_codex_teardown_timeout_and_direct_windows_command(self):
        groups = bridge.hook_groups(bridge.console_python(), SCRIPTS / "global_hook.py", "codex")
        self.assertEqual(groups["Interrupt"][0]["hooks"][0]["timeout"], 3)
        self.assertEqual(groups["SessionEnd"][0]["hooks"][0]["timeout"], 3)
        self.assertEqual(groups["PostToolUse"][0]["hooks"][0]["timeout"], 12)
        if os.name == "nt":
            cmd = groups["PostToolUse"][0]["hooks"][0]["command"]
            if bridge._direct_windows_exe(bridge.console_python()) is not None:
                self.assertNotIn("-EncodedCommand", cmd)
                self.assertNotIn("%", cmd)
            self.assertTrue(bridge.owns_command(cmd, "codex"))
            self.assertIsNotNone(bridge._direct_windows_exe(r"C:\Python312\python.exe"))
            self.assertIsNone(bridge._direct_windows_exe(r"C:\Tools,Dev\python.exe"))
            self.assertEqual(bridge._to_console_exe(Path(r"C:\Apps\pythonw.exe")), Path(r"C:\Apps\python.exe"))
            self.assertEqual(bridge._to_console_exe(Path(r"C:\Apps\pythonw3.12.exe")), Path(r"C:\Apps\python3.12.exe"))

    def test_monorepo_subproject_rejects_tracked_private_journal(self):
        self.git("init", "-q")
        sub = self.project / "packages" / "api"
        (sub / ".handoff").mkdir(parents=True)
        (sub / ".handoff" / "journal.md").write_text("leaked", encoding="utf-8")
        self.git("add", "-f", "packages/api/.handoff/journal.md")
        self.script("setup", sub, "--no-hooks", code=1)

    def test_damaged_project_receipt_does_not_block_listing_or_uninstall(self):
        self.script("install", "--tools=codex")
        self.script("setup", self.project, "--no-hooks")
        stray = self.core / "projects" / ".DS_Store"
        stray.write_bytes(b"stray")
        clean_list = self.script("install", "--list-projects", code=1)
        self.assertNotIn(b"Damaged project receipt skipped", clean_list.stderr)
        bad = self.core / "projects" / "corrupt-entry"
        bad.mkdir(parents=True)
        (bad / "receipt.json").write_text("{not valid json", encoding="utf-8")
        listed = self.script("install", "--list-projects", code=1)
        self.assertIn(str(self.project).encode("utf-8"), listed.stdout)
        self.assertIn(b"Damaged project receipt skipped", listed.stderr)
        # Tool-only uninstall (without --projects) must still succeed cleanly.
        self.script("install", "--uninstall", code=0)
        self.assertTrue((self.project / "HANDOFF.md").exists())
        self.script("install", "--tools=codex")
        removed = self.script("install", "--uninstall", "--projects", code=1)
        self.assertFalse((self.project / "HANDOFF.md").exists())
        self.assertIn(b"Damaged project receipt skipped", removed.stdout)

    def test_standalone_hook_approval_is_bound_to_this_project(self):
        self.script("setup", self.project, "--project-hooks")
        config = json.loads((self.project / ".agents" / "hooks.json").read_bytes())
        command = config["AgentBridge"]["SessionStart"][0]["command"]
        payload = {"hookEventName": "SessionStart", "conversationId": "one", "cwd": str(self.project)}

        def run():
            done = subprocess.run(install.host_command(command), input=bridge.json_bytes(payload), cwd=str(self.project),
                                  env=self.env, capture_output=True, timeout=20, **bridge.NO_WINDOW)
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)

        self.assertIn("injectSteps", run())
        (self.project / ".no-handoff").touch()
        self.assertEqual(run(), {})
        (self.project / ".no-handoff").unlink()
        script = self.project / ".handoff" / "agentbridge" / "scripts" / "global_hook.py"
        script.unlink()
        self.assertEqual(run(), {})
        self.script("setup", self.project, "--remove")
        self.assertFalse((self.project / ".agents" / "hooks.json").exists())

    def test_verified_hook_does_not_add_checkout_code_to_python_import_path(self):
        self.script("setup", self.project, "--project-hooks")
        package = self.project / ".handoff" / "agentbridge" / "scripts"
        checks = {file.name: bridge.digest(file.read_bytes()) for file in package.glob("*.py")}
        args = bridge.runtime_command(sys.executable, package / "global_hook.py", "codex", "SessionStart", checks)
        args[5] += ";import sys; print('\\n' + repr(sys.path))"
        payload = {"hook_event_name": "SessionStart", "session_id": "isolated", "cwd": str(self.project)}
        run = subprocess.run(args, input=bridge.json_bytes(payload), env=self.env, cwd=str(self.project),
                             capture_output=True, timeout=20, **bridge.NO_WINDOW)
        self.assertEqual(run.returncode, 0, run.stderr)
        output, imports = run.stdout.splitlines()
        self.assertIn("hookSpecificOutput", json.loads(output))
        self.assertNotIn(b"agentbridge", imports.lower())

    def test_standalone_hook_accepts_a_path_spelled_without_links(self):
        # A mapped drive letter or a short 8.3 name resolves to another spelling but is not a link.
        if os.name != "nt":
            self.skipTest("Windows short names only")
        import ctypes
        folder = self.base / "Long Project Folder"
        folder.mkdir()
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(folder), buffer, len(buffer))
        if not 0 < length < len(buffer) or buffer.value == str(folder):
            self.skipTest("This drive does not create short names")
        short = Path(buffer.value)
        self.script("setup", short, "--project-hooks")
        hooks = json.loads((short / ".codex" / "hooks.json").read_bytes())
        command = hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        payload = {"hook_event_name": "SessionStart", "session_id": "short", "cwd": str(short)}
        done = subprocess.run(install.host_command(command), input=bridge.json_bytes(payload), cwd=str(short),
                              env=self.env, capture_output=True, timeout=20, **bridge.NO_WINDOW)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("additionalContext", json.loads(done.stdout).get("hookSpecificOutput", {}))
        self.script("setup", short, "--remove")
        self.assertEqual(list(folder.iterdir()), [])

    def test_hook_loader_refuses_a_linked_hook_folder(self):
        self.script("setup", self.project, "--project-hooks")
        scripts = self.project / ".handoff" / "agentbridge" / "scripts"
        moved = self.project / ".handoff" / "relocated scripts"
        scripts.rename(moved)
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(moved), str(scripts))
            else:
                scripts.symlink_to(moved, target_is_directory=True)
        except (ImportError, AttributeError, OSError) as error:
            self.skipTest("A folder link cannot be created here: %s" % error)
        self.addCleanup(os.rmdir if os.name == "nt" else os.unlink, str(scripts))
        manifest = json.dumps({"p": str(scripts / "global_hook.py"), "f": None}).encode("utf-8")
        loader = "import base64; exec(%r)" % bridge.HOOK_BOOTSTRAP  # without the catch-all wrapper
        done = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", loader,
                               base64.urlsafe_b64encode(manifest).decode("ascii"), "codex", "SessionStart"],
                              input=b"{}", env=self.env, cwd=str(self.project), capture_output=True, timeout=20,
                              **bridge.NO_WINDOW)
        self.assertIn(b"Hook directory is redirected", done.stderr)

    def test_cleanup_forgets_a_deleted_project_folder(self):
        self.script("install", "--tools=codex")
        self.script("setup", self.project, "--no-hooks")
        shutil.rmtree(self.project)
        removed = self.script("install", "--uninstall", "--projects")
        self.assertIn(b"Forgot", removed.stdout)
        self.assertFalse(self.core.exists())

    def test_project_on_an_unreachable_drive_keeps_its_receipt(self):
        self.script("setup", self.project, "--no-hooks")
        receipt_file = next((self.core / "projects").iterdir()) / "receipt.json"
        recorded = json.loads(receipt_file.read_bytes())
        recorded["project"]["identity"][0] += 1  # as if the folder lived on a drive that is unplugged
        receipt_file.write_bytes(bridge.json_bytes(recorded))
        shutil.rmtree(self.project)
        result = self.script("setup", self.project, "--remove", code=1)
        self.assertIn(b"unavailable", result.stderr)
        self.assertTrue(receipt_file.exists())

    def test_cleanup_skips_a_legacy_project_without_a_receipt(self):
        self.script("install", "--tools=codex")
        (self.core / "install-record.json").write_bytes(bridge.json_bytes({"projects": [str(self.project)]}))
        removed = self.script("install", "--uninstall", "--projects")
        self.assertIn(b"earlier release", removed.stdout)
        self.assertNotIn(b"PROBLEM", removed.stdout)

    def test_damaged_install_receipt_is_reported_without_a_traceback(self):
        self.core.mkdir()
        (self.core / "receipt.json").write_bytes(bridge.json_bytes({"version": 2, "files": {}, "dirs": [], "tools": []}))
        checked = self.script("install", "--check")
        self.assertIn(b"unsupported format", checked.stdout)
        removed = self.script("install", "--uninstall", code=1)
        self.assertIn(b"unsupported format", removed.stderr)
        self.assertNotIn(b"Traceback", removed.stderr)

    def test_install_to_a_disconnected_drive_is_reported(self):
        drive = unused_drive() if os.name == "nt" else None
        if drive is None:
            self.skipTest("Needs a Windows drive letter that is not in use")
        result = self.script("install", "--tools=codex", "--app", SCRIPTS.parents[1] / "AgentBridge.exe",
                             "--app-dir", drive + "Apps", code=1)
        self.assertIn(b"isn't connected", result.stderr)
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse(self.core.exists())

    def test_home_folder_reached_through_a_link_is_accepted(self):
        real = self.base / "real home"
        real.mkdir()
        linked = self.base / "linked home"
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(real), str(linked))
            else:
                linked.symlink_to(real, target_is_directory=True)
        except (ImportError, AttributeError, OSError) as error:
            self.skipTest("A folder link cannot be created here: %s" % error)
        self.addCleanup(os.rmdir if os.name == "nt" else os.unlink, str(linked))
        self.env.update(HOME=str(linked), USERPROFILE=str(linked), APPDATA=str(linked / "AppData" / "Roaming"),
                        LOCALAPPDATA=str(linked / "AppData" / "Local"))
        self.script("install", "--tools=codex")
        self.script("setup", self.project, "--no-hooks")
        hooks = json.loads((linked / ".codex" / "hooks.json").read_bytes())
        command = hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        payload = {"hook_event_name": "SessionStart", "session_id": "linked", "cwd": str(self.project)}
        done = subprocess.run(install.host_command(command), input=bridge.json_bytes(payload), cwd=str(self.project),
                              env=self.env, capture_output=True, timeout=20, **bridge.NO_WINDOW)
        self.assertIn("additionalContext", json.loads(done.stdout).get("hookSpecificOutput", {}))
        self.script("install", "--uninstall", "--projects")
        self.assertFalse((real / ".agentbridge").exists())

    def test_check_reports_a_deleted_project_folder(self):
        self.script("setup", self.project, "--no-hooks")
        shutil.rmtree(self.project)
        checked = self.script("install", "--check", self.project)
        self.assertIn(b"folder missing", checked.stdout)

    def test_desktop_conflicting_destination_does_not_install_hooks(self):
        if os.name != "nt":
            self.skipTest("Windows desktop app only")
        target = self.base / "app [location]" / "AgentBridge"
        target.mkdir(parents=True)
        (target / "notes").write_text("Keep this.", encoding="utf-8")
        self.script("install", "--tools=codex", "--app", SCRIPTS.parents[1] / "AgentBridge.exe",
                    "--app-dir", target.parent, code=1)
        self.assertFalse((self.home / ".codex").exists())
        self.assertEqual((target / "notes").read_text(encoding="utf-8"), "Keep this.")

    def test_windows_app_and_shortcut_install_and_uninstall(self):
        if os.name != "nt":
            self.skipTest("Windows desktop app only")
        base = self.base / "app [with brackets]"
        root = base / "AgentBridge"
        self.script("install", "--tools=antigravity", "--app", SCRIPTS.parents[1] / "AgentBridge.exe",
                    "--app-dir", base)
        self.assertTrue((root / "app" / "launcher" / "AgentBridge.cs").is_file())
        self.assertTrue((root / "AgentBridge.exe").is_file())
        self.assertTrue(next(Path(self.env["APPDATA"]).rglob("AgentBridge.lnk")).is_file())
        self.script("install", "--uninstall")
        self.assertFalse(root.exists())
        self.assertEqual(list(Path(self.env["APPDATA"]).rglob("AgentBridge.lnk")), [])

    def test_turn_baseline_records_delete_without_reporting_prior_changes(self):
        self.git("init", "-q")
        code = self.project / "example.txt"
        code.write_text("original", encoding="utf-8")
        self.git("add", "example.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        code.write_text("existing user change", encoding="utf-8")
        initial = record.snapshot(self.project)
        self.assertFalse(record.changes(self.project, initial, record.snapshot(self.project)))
        code.unlink()
        self.assertTrue(record.changes(self.project, initial, record.snapshot(self.project)))


class RecorderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="AgentBridge unit ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / ".handoff"
        self.folder.mkdir()
        self.area = self.root / "runtime"
        self.area.mkdir()
        self.info = {"data_folder": str(self.folder)}

    def test_failed_transcript_copy_preserves_state_and_repeated_prompts(self):
        event = {"conversationId": "one", "lastUserInput": "continue", "invocationNum": 0}
        with patch.object(record.Runtime, "copy", side_effect=OSError("transcript locked")):
            output = record.run(self.root, self.area, self.info, "antigravity", "Antigravity", event, "SessionStart")
            self.assertIn("injectSteps", output)
            self.assertEqual(record.run(self.root, self.area, self.info, "antigravity", "Antigravity",
                                        event, "SessionStart"), {})
            record.run(self.root, self.area, self.info, "antigravity", "Antigravity", event, "PreInvocation")
            later = dict(event, invocationNum=9)
            record.run(self.root, self.area, self.info, "antigravity", "Antigravity", later, "PreInvocation")
            cutoff = dict(event, terminationReason="MAX_TOKEN_BUDGET_EXCEEDED")
            self.assertEqual(record.run(self.root, self.area, self.info, "antigravity", "Antigravity",
                                        cutoff, "Stop"), {})
            record.run(self.root, self.area, self.info, "antigravity", "Antigravity", event, "PreInvocation")
        journal = (self.folder / "journal.md").read_text(encoding="utf-8")
        self.assertEqual(journal.count("USER:"), 2)
        self.assertIn("MAX_TOKEN_BUDGET_EXCEEDED", journal)
        self.assertNotIn("continue", (self.area / "runtime.json").read_text(encoding="utf-8"))

    def test_journal_failure_still_returns_briefing(self):
        with patch.object(record.Runtime, "log", side_effect=PermissionError("journal locked")):
            output = record.run(self.root, self.area, self.info, "codex", "Codex",
                                {"session_id": "fixture"}, "SessionStart")
        self.assertIn("additionalContext", output["hookSpecificOutput"])
        self.assertIn("journal locked", (self.area / "errors.log").read_text(encoding="utf-8"))

    def test_slow_git_does_not_drop_prompts_or_stop(self):
        self.assertEqual(bridge.git_run(self.root, "init", "-q").returncode, 0)
        real = record.git_run

        def slow(root, *args, **options):
            if args[0] == "status":
                raise subprocess.TimeoutExpired("git status", options.get("timeout", 6))
            return real(root, *args, **options)

        session = {"session_id": "slow"}
        with patch.object(record, "git_run", slow):
            record.run(self.root, self.area, self.info, "codex", "Codex",
                       dict(session, prompt="Keep this prompt"), "UserPromptSubmit")
            record.run(self.root, self.area, self.info, "codex", "Codex",
                       dict(session, tool_name="apply_patch", tool_input={"path": "notes.txt"}), "PostToolUse")
            stop = record.run(self.root, self.area, self.info, "codex", "Codex", session, "Stop")
        journal = (self.folder / "journal.md").read_text(encoding="utf-8")
        self.assertIn("Keep this prompt", journal)
        self.assertIn("apply_patch notes.txt", journal)
        self.assertEqual(stop, {})
        self.assertIn("TimeoutExpired", (self.area / "errors.log").read_text(encoding="utf-8"))

    def test_edited_or_deleted_journal_keeps_recording_in_journal_md(self):
        runtime = record.Runtime(self.root, self.area, self.info)
        journal = self.folder / "journal.md"
        runtime.log("Codex", "s", "USER", "first entry")
        journal.write_text(journal.read_text(encoding="utf-8") + "My own note.\n", encoding="utf-8")
        runtime.log("Codex", "s", "USER", "second entry")
        self.assertIn("second entry", journal.read_text(encoding="utf-8"))
        self.assertNotIn("My own note.", journal.read_text(encoding="utf-8"))
        kept = [item for item in self.folder.glob("journal-*.md") if "My own note." in item.read_text(encoding="utf-8")]
        self.assertEqual(len(kept), 1)
        self.assertNotIn(str(kept[0]), runtime.artifacts)
        journal.unlink()
        runtime.log("Codex", "s", "USER", "third entry")
        self.assertIn("third entry", journal.read_text(encoding="utf-8"))

    def test_locked_journal_keeps_entries_and_merges_them_later(self):
        runtime = record.Runtime(self.root, self.area, self.info)
        journal = self.folder / "journal.md"
        runtime.log("Codex", "s", "USER", "first entry")
        journal.write_text(journal.read_text(encoding="utf-8") + "My own note.\n", encoding="utf-8")
        real = os.replace

        def locked(source, target, *args, **options):
            if str(journal) in (str(source), str(target)):
                raise PermissionError(13, "Access is denied", str(source), None, str(target))
            return real(source, target, *args, **options)

        with patch.object(record.os, "replace", locked):
            runtime.log("Codex", "s", "USER", "second entry")
            runtime.log("Codex", "s", "USER", "third entry")
        self.assertIn("My own note.", journal.read_text(encoding="utf-8"))
        runtime.log("Codex", "s", "USER", "fourth entry")
        text = journal.read_text(encoding="utf-8")
        self.assertLess(text.index("second entry"), text.index("third entry"))
        self.assertLess(text.index("third entry"), text.index("fourth entry"))
        self.assertNotIn("My own note.", text)
        self.assertNotIn("overflow", runtime.state)
        leftovers = list(self.folder.glob("journal-*.md"))
        self.assertEqual(len(leftovers), 1)  # only the user's edited copy
        self.assertIn("My own note.", leftovers[0].read_text(encoding="utf-8"))

    def test_locked_full_journal_does_not_pile_up_archives(self):
        runtime = record.Runtime(self.root, self.area, self.info)
        journal = self.folder / "journal.md"
        real = os.replace

        def locked(source, target, *args, **options):
            if str(journal) in (str(source), str(target)):
                raise PermissionError(13, "Access is denied", str(source), None, str(target))
            return real(source, target, *args, **options)

        with patch.object(record, "JOURNAL_SIZE", 120):
            runtime.log("Codex", "s", "USER", "an entry long enough to fill most of the small journal")
            with patch.object(record.os, "replace", locked):
                for index in range(5):
                    runtime.log("Codex", "s", "USER", "held entry %d" % index)
            self.assertEqual(len(list(self.folder.glob("journal-*.md"))), 1)  # just the side file
            runtime.log("Codex", "s", "USER", "after the lock")
        text = journal.read_text(encoding="utf-8")
        self.assertLess(text.index("held entry 4"), text.index("after the lock"))
        self.assertEqual(list(self.folder.glob("journal-*.md")), [])

    def test_missing_drive_is_reported_instead_of_hanging(self):
        drive = unused_drive() if os.name == "nt" else None
        if drive is None:
            self.skipTest("Needs a Windows drive letter that is not in use")
        done = subprocess.run([sys.executable, "-I", "-B", "-c",
                               "import sys; sys.path.insert(0, sys.argv[1]); import receipt; "
                               "receipt.missing_dirs(sys.argv[2])", str(SCRIPTS), drive + "Apps\\AgentBridge"],
                              capture_output=True, timeout=30, **bridge.NO_WINDOW)
        self.assertIn(b"not available", done.stderr)

    def test_antigravity_reinstall_keeps_user_hooks_in_its_group(self):
        ledger = self.root / "ledger.json"
        settings = self.root / "hooks.json"
        mine = {"type": "command", "command": "echo mine"}
        with patch.object(hook_config, "settings_path", return_value=settings):
            plan = receipt.Plan(ledger)
            hook_config.configure(plan, "antigravity", sys.executable, SCRIPTS / "global_hook.py")
            plan.commit()
            current = json.loads(settings.read_bytes())
            current["AgentBridge"]["SessionStart"].append(mine)
            settings.write_bytes(bridge.json_bytes(current))
            plan = receipt.Plan(ledger)
            hook_config.configure(plan, "antigravity", sys.executable, SCRIPTS / "global_hook.py")
            plan.commit()
        starts = json.loads(settings.read_bytes())["AgentBridge"]["SessionStart"]
        self.assertIn(mine, starts)
        self.assertEqual(sum(hook_config.owned(entry, "antigravity") for entry in starts), 1)
        plan = receipt.Plan(ledger)
        plan.remove(settings, lambda current, original: hook_config.clean_bytes(current, original, settings,
                                                                                "antigravity", False))
        plan.commit()
        self.assertEqual(json.loads(settings.read_bytes()), {"AgentBridge": {"SessionStart": [mine]}})

    def test_rotation_is_bounded_and_foreign_artifacts_are_preserved(self):
        foreign = self.folder / "journal-1.md"
        foreign.write_text("User's old journal.", encoding="utf-8")
        runtime = record.Runtime(self.root, self.area, self.info)
        with patch.object(record, "JOURNAL_SIZE", 60):
            for index in range(15):
                runtime.log("Codex", "test", "USER", "Record entry %s" % index)
        self.assertTrue(foreign.exists())
        self.assertLessEqual(len(list(self.folder.glob("journal-*.md"))), record.KEEP_JOURNALS + 1)

    def test_redacts_reported_formats(self):
        secrets = ["sk_live_example", "rk_live_example", "whsec_example", "github_pat_example",
                   "ASIA1234567890123456", "Authorization: Bearer example-opaque",
                   "postgres://dbuser:abc@localhost/db", "https://user:example@example.invalid",
                   "ya29.example", "xoxb-example", "hf_example", "npm_example", "pypi-example",
                   "-----BEGIN OPENSSH PRIVATE KEY-----\nunredacted\n-----END OPENSSH PRIVATE KEY-----",
                   'password="example words"', "token=x"]
        for secret in secrets:
            with self.subTest(secret=secret):
                cleaned = record.clean(secret, 500)
                self.assertIn("[redacted]", cleaned)
                self.assertNotIn("example", cleaned.replace("example.invalid", ""))
                self.assertNotIn("unredacted", cleaned)

    def test_interrupted_transaction_restores_prior_bytes(self):
        ledger = self.root / "ledger.json"
        original = self.root / "original"
        fault = self.root / "failure"
        original.write_bytes(b"before")
        plan = receipt.Plan(ledger)
        plan.add(original, b"after", edit_existing=True)
        plan.add(fault, b"new")
        atomic = receipt.atomic

        def failing(target, contents):
            if target == fault:
                raise OSError("simulated write failure")
            atomic(target, contents)

        with patch.object(receipt, "atomic", failing), self.assertRaises(OSError):
            plan.commit()
        self.assertEqual(original.read_bytes(), b"before")
        self.assertFalse(ledger.exists())
        self.assertFalse(ledger.with_suffix(".pending.json").exists())

    def test_concurrent_edit_does_not_strand_other_partially_applied_changes(self):
        ledger = self.root / "ledger.json"
        first = self.root / "first"
        second = self.root / "second"
        first.write_bytes(b"old")
        second.write_bytes(b"old")
        plan = receipt.Plan(ledger)
        plan.add(first, b"new", edit_existing=True)
        plan.add(second, b"new", edit_existing=True)
        atomic = receipt.atomic

        def concurrent_edit(target, contents):
            atomic(target, contents)
            if target == first and contents == b"new":
                second.write_bytes(b"user change")

        with patch.object(receipt, "atomic", concurrent_edit), self.assertRaises(bridge.BridgeError):
            plan.commit()
        self.assertEqual(first.read_bytes(), b"old")
        self.assertEqual(second.read_bytes(), b"user change")
        self.assertFalse(ledger.with_suffix(".pending.json").exists())

    def test_pending_recovery_checks_checkout_identity_before_touching_files(self):
        ledger = self.root / "ledger.json"
        filename = self.root / "file"
        filename.write_bytes(b"new bytes")
        project = bridge.registration(self.root)
        previous = dict(project, identity=[0, 0])
        after = bridge.json_bytes({"project": previous})
        pending = ledger.with_suffix(".pending.json")
        pending.write_bytes(bridge.json_bytes({
            "ledger": [None, bridge.encode(after)], "dirs": [],
            "files": {str(filename): [None, bridge.encode(filename.read_bytes())]},
        }))
        with self.assertRaisesRegex(bridge.BridgeError, "folder was replaced"):
            receipt.Plan(ledger, project=project)
        self.assertEqual(filename.read_bytes(), b"new bytes")
        self.assertTrue(pending.exists())

    def test_recovery_keeps_external_deletion_with_unconfirmed_write(self):
        ledger = self.root / "ledger.json"
        first, second = self.root / "first", self.root / "second"
        first.write_bytes(b"previous")
        second.write_bytes(b"original")
        plan = receipt.Plan(ledger)
        plan.add(first, b"updated", edit_existing=True)
        plan.add(second, None, edit_existing=True)
        atomic = receipt.atomic

        def interrupt(target, content):
            if target == second:
                second.unlink()
                raise KeyboardInterrupt
            atomic(target, content)

        with patch.object(receipt, "atomic", interrupt), self.assertRaises(KeyboardInterrupt):
            plan.commit()
        receipt.Plan(ledger)
        self.assertEqual(first.read_bytes(), b"previous")
        self.assertFalse(second.exists())
        self.assertFalse(ledger.with_suffix(".pending.json").exists())

    def test_antigravity_reinstall_preserves_disabled_group(self):
        ledger = self.root / "ledger.json"
        settings = self.root / "hooks.json"
        with patch.object(hook_config, "settings_path", return_value=settings):
            plan = receipt.Plan(ledger)
            hook_config.configure(plan, "antigravity", sys.executable, SCRIPTS / "global_hook.py")
            plan.commit()
            current = json.loads(settings.read_bytes())
            current["AgentBridge"]["enabled"] = False
            settings.write_bytes(bridge.json_bytes(current))
            plan = receipt.Plan(ledger)
            hook_config.configure(plan, "antigravity", sys.executable, SCRIPTS / "global_hook.py")
            plan.commit()
        self.assertIs(json.loads(settings.read_bytes())["AgentBridge"]["enabled"], False)

    def test_action_summary_omits_unapproved_tool_payload_fields(self):
        summary = record.describe("edit_file", {"Path": "example.txt", "Replacement": "private placeholder"})
        self.assertEqual(summary, "edit_file example.txt")
        self.assertEqual(record.describe("other_tool", {"Content": "private placeholder"}), "other_tool")

    def test_provider_reinstall_keeps_changes_since_original_install(self):
        ledger = self.root / "ledger.json"
        settings = self.root / "hooks.json"
        settings.write_bytes(b'{"hooks":{},"existing":true}')
        with patch.object(hook_config, "settings_path", return_value=settings):
            plan = receipt.Plan(ledger)
            hook_config.configure(plan, "codex", sys.executable, SCRIPTS / "global_hook.py")
            plan.commit()
            edited = json.loads(settings.read_bytes())
            edited["existing"] = False
            edited["recent"] = "keep"
            settings.write_bytes(bridge.json_bytes(edited))
            plan = receipt.Plan(ledger)
            hook_config.configure(plan, "codex", sys.executable, SCRIPTS / "global_hook.py")
            plan.commit()
        plan = receipt.Plan(ledger)
        plan.remove(settings, lambda current, original: hook_config.clean_bytes(current, original,
                                                                                settings, "codex", False))
        plan.commit()
        self.assertEqual(json.loads(settings.read_bytes()), {"hooks": {}, "existing": False, "recent": "keep"})

    def test_legacy_upgrade_refreshes_unselected_providers_using_the_old_recorder(self):
        core = self.root / "core"
        core.mkdir()
        ledger = receipt.Plan(core / "receipt.json")
        legacy = {"UserPromptSubmit": 'python "/profile/.agentbridge/scripts/global_hook.py" claude'}

        def configured(config):
            return legacy if config == "claude" else {}

        with patch.multiple(install, CORE=core, DIAGNOSTICS=core / "agentbridge-errors.log"), \
                patch.object(install, "has_legacy_install", return_value=True), \
                patch.object(install, "settings_status", side_effect=configured), \
                patch.object(install, "put_payload"), \
                patch.object(install, "configure", side_effect=lambda plan, config, python, script: core / (config + ".json")), \
                patch.object(install, "selftest") as measured:
            install.install(ledger, ("codex",), [])
        self.assertEqual(set(ledger.record["tools"]), {"claude", "codex"})
        measured.assert_called_once_with(("codex", "claude"))

    def test_copilot_without_session_id_and_antigravity_cancel_and_cutoff(self):
        # Copilot without sessionId must get a sessionStart briefing on every new session.
        first_start = record.run(self.root, self.area, self.info, "copilot", "Copilot",
                                 {"cwd": str(self.root), "timestamp": 1}, "sessionStart")
        second_start = record.run(self.root, self.area, self.info, "copilot", "Copilot",
                                  {"cwd": str(self.root), "timestamp": 2}, "sessionStart")
        self.assertIn("additionalContext", first_start)
        self.assertIn("additionalContext", second_start)
        copilot_event = {"cwd": str(self.root), "timestamp": 3, "prompt": "hello without session"}
        record.run(self.root, self.area, self.info, "copilot", "Copilot", copilot_event, "userPromptSubmitted")
        journal = (self.folder / "journal.md").read_text(encoding="utf-8")
        self.assertIn("Copilot | USER: [default] hello without session", journal)

        # Antigravity TERMINAL_CUSTOM_HOOK logs CUT OFF and returns {}.
        ag_event = {"conversationId": "ag1", "lastUserInput": "first prompt", "invocationNum": 0}
        record.run(self.root, self.area, self.info, "antigravity", "Antigravity", ag_event, "PreInvocation")
        (self.root / "work.txt").write_text("changed", encoding="utf-8")
        record.run(self.root, self.area, self.info, "antigravity", "Antigravity",
                   dict(ag_event, toolCall={"name": "edit_file", "args": {"path": "work.txt"}}), "PostToolUse")
        stop_out = record.run(self.root, self.area, self.info, "antigravity", "Antigravity",
                              dict(ag_event, terminationReason="NO_TOOL_CALL"), "Stop")
        self.assertEqual(stop_out.get("decision"), "continue")
        # Continuation state must store only a hash, never plaintext prompt text.
        self.assertNotIn("first prompt", (self.area / "runtime.json").read_text(encoding="utf-8"))
        # User cancels continuation (USER_CANCELED) and immediately resends the EXACT same prompt text:
        record.run(self.root, self.area, self.info, "antigravity", "Antigravity",
                   {"conversationId": "ag1", "terminationReason": "USER_CANCELED"}, "Stop")
        record.run(self.root, self.area, self.info, "antigravity", "Antigravity", ag_event, "PreInvocation")
        cutoff_out = record.run(self.root, self.area, self.info, "antigravity", "Antigravity",
                                {"conversationId": "ag1", "terminationReason": "TERMINAL_CUSTOM_HOOK"}, "Stop")
        self.assertEqual(cutoff_out, {})
        journal = (self.folder / "journal.md").read_text(encoding="utf-8")
        self.assertEqual(journal.count("first prompt"), 2)
        self.assertIn("TERMINAL_CUSTOM_HOOK", journal)

    def test_clean_text_removes_blank_agents_file(self):
        body = setup.template_body("AGENTS.md", "HANDOFF-PROTOCOL")
        start, end = setup.markers("HANDOFF-PROTOCOL")
        content = start + b"\n" + body + b"\n" + end + b"\n\n## Project instructions\n" + setup.PROJECT_STUB + b"\n"
        self.assertIsNone(setup.clean_text(content, None, "HANDOFF-PROTOCOL"))
        with_user = start + b"\n" + body + b"\n" + end + b"\nUser note.\n\n## Project instructions\n" + setup.PROJECT_STUB + b"\n"
        self.assertEqual(setup.clean_text(with_user, None, "HANDOFF-PROTOCOL"), b"User note.\n")

    def test_change_signature_falls_back_to_stat_when_raw_refuses_link(self):
        sample = self.root / "linked.txt"
        sample.write_text("v1", encoding="utf-8")
        with patch.object(record, "raw", side_effect=bridge.BridgeError("linked ancestor")):
            sig1 = record.change_signature(self.root, "linked.txt")
            sample.write_text("version-2-longer", encoding="utf-8")
            sig2 = record.change_signature(self.root, "linked.txt")
        self.assertNotEqual(sig1, ["unavailable"])
        self.assertNotEqual(sig1, sig2)


if __name__ == "__main__":
    unittest.main()
