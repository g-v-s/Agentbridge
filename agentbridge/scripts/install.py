"""Install, inspect or remove AgentBridge for the current user."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
from bridge import (BridgeError, CORE, DIAGNOSTICS, EVENTS, HOME, NO_WINDOW, REGISTRY, TOOLS, checked,
                    console_python, diagnostic_header, digest, git_run, handlers, hook_groups, json_bytes, key, lock,
                    owns_command, path, raw, read_json, within)
from hook_config import clean_bytes, commands, configure, settings_path, skill_folder
from legacy import OLD_APP, OLD_APP_MARKER, OLD_SKILL, matches, replace_payload
from receipt import Plan, remove_dirs


SKILL = HERE.parent
LEDGER = CORE / "receipt.json"
SCRIPT = CORE / "scripts" / "global_hook.py"
APPS = {"claude.exe": "Claude", "codex.exe": "Codex", "code.exe": "VS Code (Copilot)",
        "github.exe": "GitHub Copilot app", "antigravity.exe": "Antigravity"}
PAYLOAD = ("SKILL.md", "assets/AGENTS.md", "assets/CLAUDE.md", "assets/HANDOFF.md",
           "scripts/bridge.py", "scripts/receipt.py", "scripts/hook_config.py", "scripts/legacy.py",
           "scripts/install.py", "scripts/global_hook.py", "scripts/setup.py", "scripts/record.py")
APP_FILES = ("AgentBridge.exe", "AgentBridge.cmd", "LICENSE", "README.md",
             "app/agentbridge.pyw", "app/agentbridge.ico", "app/logo.png", "app/logo-64.png",
             "app/launcher/build.cmd", "app/launcher/AgentBridge.cs")
OPTIONAL_APP_FILES = (".gitattributes", ".gitignore")


def settings_status(config, filename=None):
    try:
        return commands(config, target=Path(filename) if filename else None)
    except (BridgeError, OSError, ValueError):
        return {}


def validated(record):
    """Refuse an install receipt whose shape would crash the status or removal code."""
    tools, files = record.get("tools", {}), record.get("files", {})
    text = lambda value: value is None or isinstance(value, str)
    texts = lambda values: isinstance(values, list) and all(isinstance(value, str) for value in values)
    if not (isinstance(tools, dict) and isinstance(files, dict)
            and all(isinstance(entry, dict) for entry in files.values())
            and text(record.get("python")) and text(record.get("app")) and text(record.get("diagnostics"))
            and texts(record.get("app_files", [])) and texts(record.get("markers", []))
            and all(isinstance(info, dict) and all(text(info.get(name)) for name in ("settings", "skill", "python"))
                    for info in tools.values())):
        raise BridgeError("Ownership receipt has an unsupported format: %s" % LEDGER)
    return record


def ledger_record():
    return validated(read_json(LEDGER))


def statuses():
    try:
        record = ledger_record()
    except (BridgeError, OSError):
        record = {}
    tools = record.get("tools", {})
    installed_files = record.get("files", {})

    def verified(filename):
        try:
            expected = installed_files.get(key(filename), {}).get("installed")
            return expected is not None and digest(raw(filename)) == expected
        except (BridgeError, OSError):
            return False

    # The hooks run this exact interpreter; if it was moved or uninstalled they record nothing.
    core_ok = all(verified(CORE / relative) for relative in PAYLOAD)
    status = {}
    for _, config in TOOLS:
        info = tools.get(config, {})
        found = settings_status(config, info.get("settings"))
        skill = Path(info["skill"]) if "skill" in info else None
        complete = bool(core_ok and interpreter_present(info.get("python") or record.get("python"))
                        and skill and all(verified(skill / name) for name in PAYLOAD)
                        and set(EVENTS[config]) <= found.keys())
        status[config] = "Installed" if complete else ("Partial install" if found or info else "Not installed")
    return status


def enabled():
    return [config for config, status in statuses().items() if status != "Not installed"]


def installed_command(config, event):
    info = ledger_record().get("tools", {}).get(config, {})
    return settings_status(config, info.get("settings")).get(event)


def python_missing():
    try:
        record = ledger_record()
    except (BridgeError, OSError):
        return False
    return any(not interpreter_present(info.get("python") or record.get("python"))
               for info in record.get("tools", {}).values())


def interpreter_present(filename):
    return not filename or (Path(filename).exists() and not Path(filename).is_dir())


def projects(damaged=None, legacy_only=None):
    result = set()
    try:
        base = checked(CORE / "projects")
    except BridgeError:
        if damaged is not None:
            damaged.append(str(CORE / "projects"))
        base = None
    if base is not None and base.is_dir():
        for area in base.iterdir():
            try:
                checked(area)
            except BridgeError:
                if damaged is not None:
                    damaged.append(str(area))
                continue
            if not area.is_dir():
                continue
            receipt_file = area / "receipt.json"
            try:
                record = read_json(checked(receipt_file))
                project = record.get("project")
                if isinstance(project, dict) and isinstance(project.get("path"), str):
                    result.add(project["path"])
                elif receipt_file.exists() and damaged is not None:
                    damaged.append(str(receipt_file))
            except (BridgeError, OSError, ValueError):
                if damaged is not None:
                    damaged.append(str(receipt_file))
    try:
        legacy = read_json(REGISTRY).get("projects", [])
        for item in legacy if isinstance(legacy, list) else []:
            # The earlier release listed projects here without ownership receipts.
            if not isinstance(item, str) or any(key(item) == key(found) for found in result):
                continue
            if legacy_only is not None:
                legacy_only.append(item)
            result.add(item)
    except (BridgeError, OSError, ValueError):
        if damaged is not None:
            damaged.append(str(REGISTRY))
    return sorted(result, key=str.casefold)


def running_apps():
    if os.name != "nt":
        return []
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
    try:
        done = subprocess.run([str(exe), "/FO", "CSV", "/NH"], capture_output=True, timeout=5, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []
    names = {line.split(",")[0].strip('"').lower() for line in done.stdout.decode("utf-8", "replace").splitlines()}
    return [label for exe, label in APPS.items() if exe in names]


def programs_folder():
    return Path(os.environ.get("LOCALAPPDATA") or HOME / "AppData" / "Local") / "Programs"


def install_location(folder=None):
    base = path(folder) if folder else programs_folder()
    return str(base if base.name.casefold() == "agentbridge" else base / "AgentBridge")


def installed_app():
    try:
        current = ledger_record().get("app")
        if current:
            return current
        legacy = list(legacy_app_folders())
        return str(legacy[-1]) if legacy else None
    except (BridgeError, OSError):
        return None


def shortcut_path():
    appdata = Path(os.environ.get("APPDATA") or HOME / "AppData" / "Roaming")
    return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "AgentBridge.lnk"


def make_shortcut(launcher, source_icon):
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    script = (
        "$ErrorActionPreference='Stop';"
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:AGENTBRIDGE_LINK);"
        "$s.TargetPath=$env:AGENTBRIDGE_TARGET;$s.WorkingDirectory=$env:AGENTBRIDGE_DIR;"
        "if (Test-Path -LiteralPath $env:AGENTBRIDGE_SOURCE_ICON) {$s.IconLocation=$env:AGENTBRIDGE_TARGET+',0'};"
        "$s.Description='AgentBridge';$s.Save()"
    )
    with tempfile.TemporaryDirectory(prefix="agentbridge-shortcut-") as scratch:
        entry = Path(scratch) / "AgentBridge.lnk"
        env = dict(os.environ, AGENTBRIDGE_LINK=str(entry), AGENTBRIDGE_TARGET=str(launcher),
                   AGENTBRIDGE_DIR=str(launcher.parent), AGENTBRIDGE_SOURCE_ICON=str(source_icon))
        done = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script], env=env,
                              capture_output=True, timeout=15, **NO_WINDOW)
        if done.returncode or not entry.is_file():
            raise BridgeError("The Start-menu shortcut could not be created")
        return entry.read_bytes()


def legacy_app_folders():
    for item in read_json(REGISTRY).get("app_home", []):
        if isinstance(item, str):
            folder = checked(item)
            marker = raw(folder / ".agentbridge-app")
            if marker and marker.replace(b"\r\n", b"\n") == OLD_APP_MARKER:
                yield folder


def legacy_shortcut(entry, homes):
    locations = read_json(REGISTRY).get("shortcuts", [])
    if not homes or not any(isinstance(item, str) and key(item) == key(entry) for item in locations) or raw(entry) is None:
        return False
    # WScript opens but does not save the pre-existing shortcut. Verify its actual target.
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    script = ("$ErrorActionPreference='Stop';"
              "(New-Object -ComObject WScript.Shell).CreateShortcut($env:AGENTBRIDGE_LINK).TargetPath")
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                            env=dict(os.environ, AGENTBRIDGE_LINK=str(entry)), timeout=15,
                            capture_output=True, text=True, **NO_WINDOW)
    return result.returncode == 0 and result.stdout.strip() and any(
        key(result.stdout.strip()) == key(folder / name) for folder in homes
        for name in ("AgentBridge.exe", "AgentBridge.cmd"))


def retire_legacy_app(plan, folder, keep=()):
    for name in OLD_APP:
        target = folder / name
        if key(target) not in keep:
            current = raw(target)
            if matches(current, name, OLD_APP):
                plan.add(target, None, edit_existing=True, original=None, expected=current)
    marker = folder / ".agentbridge-app"
    before = raw(marker)
    if before and before.replace(b"\r\n", b"\n") == OLD_APP_MARKER:
        plan.add(marker, None, edit_existing=True, original=None, expected=before)


def install_app(plan, launcher, destination=None):
    if os.name != "nt":
        raise BridgeError("The desktop app installer is available on Windows")
    launcher = checked(launcher)
    source = launcher.parent
    legacy_homes = list(legacy_app_folders())
    home = checked(install_location(destination or plan.record.get("app") or (legacy_homes[-1] if legacy_homes else None)))
    if not Path(home.anchor).exists():
        raise BridgeError("The install location %s is on a drive that isn't connected. Connect it, or "
                          "choose another location." % home)
    if key(home) != key(source) and within(home, source):
        raise BridgeError("Choose an install location outside the downloaded AgentBridge folder")
    previous = plan.record.get("app")
    is_legacy = any(key(home) == key(folder) for folder in legacy_homes)
    if home.is_dir() and any(home.iterdir()) and (not previous or key(home) != key(previous)) and not is_legacy:
        raise BridgeError("The chosen AgentBridge folder already contains files: %s" % home)
    app_files = {}
    for relative in (*APP_FILES, *OPTIONAL_APP_FILES, *("agentbridge/" + name for name in PAYLOAD)):
        contents = raw(source / relative)
        if contents is None:
            if relative in OPTIONAL_APP_FILES:
                continue
            raise BridgeError("The download is missing %s" % relative)
        destination = home / relative
        if is_legacy:
            replace_payload(plan, destination, relative, contents, OLD_APP)
        else:
            plan.add(destination, contents)
        app_files[key(destination)] = str(destination)
    shortcut = shortcut_path()
    contents = make_shortcut(home / "AgentBridge.exe", source / "app" / "agentbridge.ico")
    if plan.entry(shortcut) is None and legacy_shortcut(shortcut, legacy_homes):
        plan.add(shortcut, contents, edit_existing=True, original=None, expected=raw(shortcut))
    else:
        plan.add(shortcut, contents)
    app_files[key(shortcut)] = str(shortcut)
    for filename in plan.record.get("app_files", []):
        if key(filename) not in app_files:
            plan.remove(filename)
    for folder in legacy_homes:
        retire_legacy_app(plan, folder, keep=app_files)
    plan.record["app"] = str(home)
    plan.record["app_files"] = list(app_files.values())


def has_legacy_install():
    return matches(raw(CORE / "scripts" / "global_hook.py"), "scripts/global_hook.py") and (
        REGISTRY.is_file() or any(settings_status(config) for config in EVENTS))


def put_payload(plan, folder, allow_legacy=False):
    for name in PAYLOAD:
        contents = raw(SKILL / name)
        if contents is None:
            raise BridgeError("Incomplete AgentBridge package: %s" % name)
        if allow_legacy:
            replace_payload(plan, folder / name, name, contents)
        else:
            plan.add(folder / name, contents)


def remove_payload(plan, folder, allow_legacy=False):
    for name in OLD_SKILL:
        target = folder / name
        if plan.entry(target) is not None:
            plan.remove(target)
        elif allow_legacy:
            current = raw(target)
            if matches(current, name):
                plan.add(target, None, edit_existing=True, original=None, expected=current)
    for name in set(PAYLOAD) - OLD_SKILL.keys():
        plan.remove(folder / name)


def protection(plan, folder):
    target = checked(folder)
    if not target.is_dir():
        raise BridgeError("Folder not found: %s" % target)
    marker = target / ".no-handoff"
    if raw(marker) is None:
        plan.add(marker, b"")
        plan.record.setdefault("markers", []).append(str(marker))


def host_command(command, config=None):
    if os.name == "nt":
        if config == "copilot":
            ps = (Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" /
                  "WindowsPowerShell" / "v1.0" / "powershell.exe")
            if ps.is_file():
                return [str(ps), "-NoProfile", "-NonInteractive", "-Command", command]
        if config == "claude":
            env_bash = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
            program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            for candidate in (Path(env_bash) if env_bash else None,
                              program_files / "Git" / "bin" / "bash.exe",
                              program_files / "Git" / "usr" / "bin" / "bash.exe"):
                if candidate is not None and candidate.is_file():
                    return [str(candidate), "-c", command]
        shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
        # Pass a raw command string so Python's list2cmdline does not escape quotes for cmd.exe.
        return '"%s" /d /s /c "%s"' % (shell, command)
    return ["/bin/sh", "-c", command]


def selftest(selected):
    """Check every registered command and expected response in a disposable user profile."""
    print("Self-test in an isolated user profile:")
    with tempfile.TemporaryDirectory(prefix="AgentBridge test ") as name:
        # One spelling for every test path, even when TEMP is a short 8.3 name (C:\Users\ADMINI~1\...).
        scratch = Path(name).resolve()
        home, root = scratch / "tester home", scratch / "project"
        fixture_core = home / ".agentbridge"
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        for variable in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "COPILOT_HOME"):
            env.pop(variable, None)
        for item in PAYLOAD:
            target = fixture_core / item
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SKILL / item, target)
        root.mkdir()
        try:
            git_run(root, "init", "-q")
        except (BridgeError, OSError, subprocess.SubprocessError):
            pass  # the hooks can also operate on a non-Git folder
        (fixture_core / "receipt.json").write_bytes(json_bytes({"tools": {tool: {} for tool in selected}}))
        python = console_python()
        result = subprocess.run([python, "-I", "-S", "-B", str(fixture_core / "scripts" / "setup.py"),
                                 str(root), "--no-hooks"], env=env, capture_output=True, timeout=20, **NO_WINDOW)
        if result.returncode:
            raise BridgeError("Fixture setup failed: %s" % result.stderr.decode("utf-8", "replace").strip())
        script = fixture_core / "scripts" / "global_hook.py"
        for label, config in TOOLS:
            if config not in selected:
                continue
            folders = {"claude": ".claude/projects", "codex": ".codex/sessions",
                       "copilot": ".copilot/session-state", "antigravity": ".gemini/antigravity/brain"}
            transcript = home / folders[config] / "fixture.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text('{"selftest": true}\n', encoding="utf-8")
            for event, group in hook_groups(python, script, config).items():
                command = next(handlers(group))["command"]
                payload = fixture_payload(config, event, root, transcript)
                if event.lower() == "posttooluse":
                    (root / ("%s.txt" % config)).write_text("Edited in the prompt's turn.\n", encoding="utf-8")
                result = subprocess.run(host_command(command, config), input=json_bytes(payload), env=env,
                                        cwd=str(root), capture_output=True, timeout=20, **NO_WINDOW)
                try:
                    output = json.loads(result.stdout)
                except ValueError as error:
                    raise BridgeError("%s %s returned invalid hook output" % (label, event)) from error
                if result.returncode or not isinstance(output, dict):
                    raise BridgeError("%s %s failed" % (label, event))
                if event in ("SessionStart", "sessionStart") and "AgentBridge is enabled" not in str(output):
                    raise BridgeError("%s did not return a session briefing" % label)
                if event in ("Stop", "agentStop") and output.get("decision") not in ("block", "continue"):
                    raise BridgeError("%s did not detect the fixture edit" % label)
            journal = raw(root / ".handoff" / "journal.md") or b""
            if (b"%s | USER:" % label.encode()) not in journal or (b"%s | ACTION:" % label.encode()) not in journal:
                raise BridgeError("%s did not record the fixture prompt and action" % label)
            copies = list((root / ".handoff" / "transcripts").glob(config + "-*"))
            if not copies:
                raise BridgeError("%s did not copy the fixture transcript" % label)
            print("  %s OK" % label)


def fixture_payload(config, event, root, transcript):
    if config == "copilot":  # native CLI/VS Code event payloads omit hook_event_name
        payload = {"sessionId": "fixture", "cwd": str(root), "timestamp": 1}
        if event == "userPromptSubmitted":
            payload["prompt"] = "fixture prompt"
        if event in ("postToolUse", "postToolUseFailure"):
            payload.update(toolName="edit", toolArgs='{"path":"copilot.txt"}')
        if event == "agentStop":
            payload["transcriptPath"] = str(transcript)
        return payload
    if config == "antigravity":
        return {"hookEventName": event, "conversationId": "fixture", "cwd": str(root),
                "workspacePaths": [str(root)], "lastUserInput": "fixture prompt", "initialNumSteps": 1,
                "invocationNum": 0, "toolCall": {"name": "edit_file", "args": {"Path": "antigravity.txt"}},
                "terminationReason": "NO_TOOL_CALL", "transcriptPath": str(transcript)}
    return {"session_id": "fixture", "cwd": str(root), "hook_event_name": event, "prompt": "fixture prompt",
            "tool_name": "Write", "tool_input": {"path": config + ".txt"}, "transcript_path": str(transcript)}


def install(plan, selected, excludes, app=None, app_dir=None):
    for folder in excludes:
        protection(plan, folder)
    legacy_install = has_legacy_install()
    if legacy_install:
        added = [config for _, config in TOOLS if config not in selected
                 and any(not owns_command(command, config) for command in settings_status(config).values())]
        if added:
            print("Updating other existing AgentBridge hooks that share the legacy recorder: %s." % ", ".join(added))
            selected = tuple(selected) + tuple(added)
    put_payload(plan, CORE, allow_legacy=legacy_install)
    active = plan.record.setdefault("tools", {})
    python = console_python()
    previous_python = plan.record.pop("python", None)
    if previous_python:
        for info in active.values():
            info.setdefault("python", previous_python)
    for config in selected:
        previous = active.get(config, {})
        filename = configure(plan, config, python, SCRIPT)
        skill = skill_folder(config)
        put_payload(plan, skill, allow_legacy=legacy_install and bool(settings_status(config)))
        if previous.get("settings") and key(previous["settings"]) != key(filename):
            remove_settings(plan, config, Path(previous["settings"]))
        if previous.get("skill") and key(previous["skill"]) != key(skill):
            remove_payload(plan, Path(previous["skill"]))
        active[config] = {"settings": str(filename), "skill": str(skill), "python": python}
    if app:
        install_app(plan, app, app_dir)
    if plan.entry(DIAGNOSTICS) is None and raw(DIAGNOSTICS) is None:
        plan.record["diagnostics"] = uuid4().hex
        plan.add(DIAGNOSTICS, diagnostic_header(plan.record))
    selftest(selected)
    plan.commit()
    remove_dirs(plan.record["dirs"])  # folders a move left empty (app location or settings home)
    print("Installed for %s." % ", ".join(label for label, config in TOOLS if config in selected))
    print("Restart your agents and approve the hooks where asked. Enable AgentBridge in each project you want to record.")


def remove_settings(plan, config, filename):
    current = raw(filename)
    if plan.entry(filename) is not None:
        plan.remove(filename, lambda data, original: clean_bytes(data, original, filename, config, False))
    elif current is not None and settings_status(config, filename):
        # Legacy hook-only cleanup uses a verified backup when one is present.
        backup = raw(Path(str(filename) + ".before-handoff"))
        clean = clean_bytes(current, backup if backup is not None else current, filename, config, False)
        plan.add(filename, clean, edit_existing=True, original=clean, expected=current)


def uninstall(plan, selected, with_projects):
    active = plan.record.setdefault("tools", {})
    legacy_install = has_legacy_install()
    for config in selected:
        info = active.pop(config, {})
        filename = Path(info["settings"]) if "settings" in info else settings_path(config)
        legacy_tool = legacy_install and bool(settings_status(config, filename))
        remove_settings(plan, config, filename)
        skill = Path(info["skill"]) if "skill" in info else skill_folder(config)
        shared_skills = {key(Path(item["skill"])) for item in active.values() if "skill" in item}
        if key(skill) not in shared_skills:
            remove_payload(plan, skill, allow_legacy=legacy_tool)
        if legacy_tool and config == "copilot" and "codex" not in active and not settings_status("codex"):
            remove_payload(plan, skill_folder("codex"), allow_legacy=True)
    still_active = set(active) | {name for name in EVENTS if name not in selected and settings_status(name)}
    if still_active:
        plan.commit()
        remove_dirs(plan.record["dirs"])
        print("Removed the selected tools. Other tools and project data remain enabled.")
        if with_projects:
            print("Project cleanup is available when removing the last tool.")
        return 0
    for filename in plan.record.pop("app_files", []) + plan.record.pop("markers", []):
        plan.remove(filename)
    if os.name == "nt":
        legacy_homes = list(legacy_app_folders())
        shortcut = shortcut_path()
        if legacy_shortcut(shortcut, legacy_homes):
            plan.add(shortcut, None, edit_existing=True, original=None, expected=raw(shortcut))
        for folder in legacy_homes:
            retire_legacy_app(plan, folder)
    remove_payload(plan, CORE, allow_legacy=legacy_install)
    header = diagnostic_header(plan.record)
    if plan.entry(DIAGNOSTICS) is not None:
        def clean_diagnostics(current, original):
            if header and current.startswith(header):
                return original
            plan.retained.append(str(DIAGNOSTICS))
            return current
        plan.remove(DIAGNOSTICS, clean_diagnostics)
    for filename in (CORE / "errors.log", DIAGNOSTICS):
        if filename.exists() and str(filename) not in plan.changes and str(filename) not in plan.retained:
            plan.retained.append(str(filename))
    try:
        legacy = read_json(REGISTRY)
    except (BridgeError, OSError, ValueError):
        legacy = {"damaged": True}
    problems = []
    damaged, legacy_only = [], []
    known_projects = projects(damaged, legacy_only)
    if with_projects is None and (known_projects or damaged) and sys.stdin.isatty():
        try:
            with_projects = input("Also clean up enrolled projects? [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            with_projects = False
    if with_projects:
        for item in damaged:
            problems.append("Damaged project receipt skipped: %s" % item)
        from setup import remove
        for root in known_projects:
            if root in legacy_only:
                continue  # no ownership receipt to clean up with; reported below
            try:
                if str(CORE) in remove(root):
                    plan.record["owns_core"] = True
            except (BridgeError, OSError, ValueError) as error:
                problems.append(str(error))
    plan.commit(remove_ledger=True)
    remove_dirs(plan.record["dirs"], keep=[CORE])
    for filename in plan.retained:
        print("WARNING: Kept a modified or unverified file:", filename)
    if with_projects:
        for root in legacy_only:
            print("WARNING: %s was enabled by an earlier release that kept no ownership receipt, so its files "
                  "were left in place. To clean it, run setup.py on it and then setup.py --remove." % root)
    remaining_damaged = []
    remaining_projects = [root for root in projects(remaining_damaged) if root not in legacy_only]
    if legacy:
        print("Legacy install records, backups, or modified files may remain. They lack verified ownership.")
    if problems:
        for problem in problems:
            print("PROBLEM:", problem)
        print("Tool hooks were removed. Retry project cleanup when those folders are available.")
        return 1
    if remaining_projects or remaining_damaged:
        print("Kept project data and the ownership receipts needed for later removal.")
        if with_projects is None:
            print("Run --uninstall --projects to include project cleanup.")
    print("Removed the AgentBridge app, user hooks and managed skills.")
    return 0


def check(project):
    try:
        ledger_record()
    except (BridgeError, OSError) as error:
        print("PROBLEM:", error)
    for config, status in statuses().items():
        print("%-15s %s" % (config, status))
    if python_missing():
        print("PROBLEM: The Python interpreter recorded at install time was moved or removed. Reinstall to update hooks.")
    if project:
        from bridge import existing, project_area, protected, registered
        root = checked(project)
        area = project_area(root)
        try:
            receipt = read_json(checked(area / "receipt.json"))
        except (BridgeError, OSError, ValueError):
            receipt = {}
        if isinstance(receipt.get("project"), dict) and not root.exists():
            state_label = "folder missing; remove the project (setup.py PROJECT --remove) to forget it"
        else:
            try:
                enrolled = registered(root, receipt.get("project"))
            except (BridgeError, OSError, ValueError):
                enrolled = False
            state_label = ("paused (.no-handoff)" if protected(root) else "enabled") if enrolled else "not enabled"
        print("%-15s %s" % ("project", state_label))
        folder = existing(root, ".handoff")
        aggregate = {}
        if folder.is_dir():
            for journal in folder.glob("journal*.md"):
                if journal.name == "journal.md" or re.fullmatch(r"journal-\d+\.md", journal.name):
                    for line in (raw(journal) or b"").decode("utf-8", "replace").splitlines():
                        match = re.match(r"^\[([^\]]+)\] (.+?) \| [A-Z ]+:", line)
                        if match:
                            when, name = match.groups()
                            count, latest = aggregate.get(name, (0, ""))
                            aggregate[name] = count + 1, max(when, latest)
        for label, _ in TOOLS:
            count, latest = aggregate.get(label, (0, "no entries"))
            print("%-15s recorded %d entries, latest %s" % (label, count, latest))
        log = raw(project_area(root) / "errors.log")
        if log:
            print("\n".join(log.decode("utf-8", "replace").splitlines()[-10:]))
    return 0


def parse_tools(value):
    selected = tuple(dict.fromkeys(name.strip().lower() for name in value.split(",")))
    if not selected or any(name not in EVENTS for name in selected):
        raise argparse.ArgumentTypeError("choose a comma-separated list of claude,codex,copilot,antigravity")
    return selected


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--uninstall", action="store_true")
    actions.add_argument("--check", nargs="?", default=None, const="")
    actions.add_argument("--protect", metavar="FOLDER")
    actions.add_argument("--list-projects", action="store_true")
    parser.add_argument("--tools", type=parse_tools)
    parser.add_argument("--exclude", action="append", default=[], metavar="FOLDER")
    cleanup = parser.add_mutually_exclusive_group()
    cleanup.add_argument("--projects", action="store_true", dest="projects", default=None,
                         help="yes, also remove AgentBridge files from enrolled projects")
    cleanup.add_argument("--keep-projects", action="store_false", dest="projects",
                         help="no, keep projects enrolled and leave their files in place")
    parser.add_argument("--app", metavar="LAUNCHER")
    parser.add_argument("--app-dir", metavar="FOLDER")
    args = parser.parse_args(argv)
    install_only = args.app or args.app_dir or args.exclude
    if args.app_dir and not args.app:
        parser.error("--app-dir requires --app")
    if args.projects is not None and not args.uninstall:
        parser.error("--projects and --keep-projects require --uninstall")
    if install_only and (args.uninstall or args.check is not None or args.protect is not None or args.list_projects):
        parser.error("--app, --app-dir and --exclude apply only to installation")
    if args.tools and (args.check is not None or args.protect is not None or args.list_projects):
        parser.error("--tools applies only to installation or removal")
    try:
        if args.check is not None:
            return check(args.check)
        if args.list_projects:
            damaged = []
            found = projects(damaged)
            for item in damaged:
                print("PROBLEM: Damaged project receipt skipped: %s" % item, file=sys.stderr)
            print("\n".join(found) if found else "No enrolled projects.")
            return 1 if (found or damaged) else 0
        core = checked(CORE)
        if args.uninstall and not core.exists() and not any(settings_status(config) for config in EVENTS):
            print("AgentBridge is already removed.")
            return 0
        core_preexisting = core.exists()
        core.mkdir(exist_ok=True)
        lock_path = core / "install.lock"
        lock_created = not lock_path.exists()
        try:
            with lock(lock_path):
                plan = Plan(LEDGER)
                validated(plan.record)
                plan.record.setdefault("owns_core", not core_preexisting)
                plan.record.setdefault("owns_lock", lock_created or plan.record["owns_core"])
                selected = args.tools or tuple(EVENTS)
                if args.protect:
                    protection(plan, args.protect)
                    plan.commit()
                    print("Protected", args.protect)
                    return 0
                if args.uninstall:
                    return uninstall(plan, selected, args.projects)
                install(plan, selected, args.exclude, args.app, args.app_dir)
                return 0
        finally:
            if not LEDGER.exists() and not LEDGER.with_suffix(".pending.json").exists():
                owns_lock = lock_created or ("plan" in locals() and plan.record.get("owns_lock"))
                if owns_lock and raw(lock_path) == b"":
                    lock_path.unlink(missing_ok=True)
                if not core_preexisting or ("plan" in locals() and plan.record.get("owns_core")):
                    remove_dirs([str(core)])
    except (BridgeError, OSError, ValueError, subprocess.SubprocessError) as error:
        print("PROBLEM:", error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    sys.exit(main())
