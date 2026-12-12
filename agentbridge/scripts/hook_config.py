"""Provider-specific hook files and precise merging of AgentBridge handlers."""
import os
from pathlib import Path
import re

from bridge import (BridgeError, CORE, HOME, checked, decode, digest, handlers, hook_groups,
                    json_bytes, json_object, owns_command, path, raw, vendor_path)


def config_home(variable, default):
    return path(os.environ.get(variable) or HOME / default)


def skill_folder(config):
    return {
        "claude": config_home("CLAUDE_CONFIG_DIR", ".claude"),
        "codex": HOME / ".agents",
        "copilot": config_home("COPILOT_HOME", ".copilot"),
        "antigravity": HOME / ".gemini" / "config",
    }[config] / "skills" / "agentbridge"


def settings_path(config, root=None):
    if root is not None:
        return vendor_path(root, {
            "claude": ".claude/settings.json", "codex": ".codex/hooks.json",
            "copilot": ".github/hooks/agentbridge.json", "antigravity": ".agents/hooks.json",
        }[config])
    return checked({
        "claude": config_home("CLAUDE_CONFIG_DIR", ".claude") / "settings.json",
        "codex": config_home("CODEX_HOME", ".codex") / "hooks.json",
        "copilot": config_home("COPILOT_HOME", ".copilot") / "hooks" / "agentbridge.json",
        "antigravity": HOME / ".gemini" / "config" / "hooks.json",
    }[config])


def command_of(entry):
    return entry.get("command") or entry.get("powershell") or entry.get("bash")


def owned(entry, config, project=False):
    command = command_of(entry)
    if owns_command(command, config):
        return True
    if not isinstance(command, str):
        return False
    if project:
        return ("p=pathlib.Path(" in command and "d/'.handoff'/'record.py'" in command
                and 'runpy.run_path(str(f),run_name=' in command
                and re.search(r" " + re.escape(config) + r"(?: [A-Za-z]+)?$", command) is not None)
    # Match the old install's exact script and argv, rather than a filename substring.
    script = (CORE / "scripts" / "global_hook.py").as_posix()
    return re.fullmatch(r'(?:python|py|"[^"\r\n]+") "' + re.escape(script) + r'" '
                        + re.escape(config) + r'(?: [A-Za-z]+)?', command) is not None


def remove_entries(entries, config, project):
    if not isinstance(entries, list):
        raise BridgeError("Expected a list of hooks")
    kept = []
    changed = False
    for entry in entries:
        if not isinstance(entry, dict):
            raise BridgeError("Expected a hook object")
        if "hooks" in entry:
            children, removed = remove_entries(entry["hooks"], config, project)
            changed |= removed
            if children or not removed:
                kept.append(dict(entry, hooks=children))
        elif owned(entry, config, project):
            changed = True
        else:
            kept.append(entry)
    return kept, changed


def strip_groups(group, config, project):
    if not isinstance(group, dict):
        raise BridgeError("Expected an object containing hook events")
    changed = False
    for event, entries in list(group.items()):
        if config == "antigravity" and event == "enabled":
            continue
        kept, removed = remove_entries(entries, config, project)
        if removed:
            changed = True
            if kept:
                group[event] = kept
            else:
                del group[event]
    return changed


def owns_group(group, config, project):
    """True when an Antigravity hook group holds at least one AgentBridge handler."""
    if not isinstance(group, dict):
        return False
    return any(owned(entry, config, project) for event, entries in group.items()
               if event != "enabled" and isinstance(entries, list) for entry in handlers(entries))


def clean_data(data, config, project):
    if config == "antigravity":
        changed = False
        for name in ("AgentBridge", "handoff"):
            group = data.get(name)
            if isinstance(group, dict) and strip_groups(group, config, project):
                changed = True
                if group.keys() <= {"enabled"}:
                    del data[name]
        return changed
    if "hooks" not in data:
        return False
    result = strip_groups(data["hooks"], config, project)
    if result and not data["hooks"]:
        del data["hooks"]
    return result


def clean_bytes(current, original, target, config, project):
    data = json_object(current, target)
    if not clean_data(data, config, project):
        return current
    if original is not None:
        original_data = json_object(original, target)
        if config != "antigravity" and isinstance(original_data.get("hooks"), dict):
            for event, group in original_data["hooks"].items():
                if group == []:
                    data.setdefault("hooks", {}).setdefault(event, [])
            if not original_data["hooks"]:
                data.setdefault("hooks", {})
        if original_data == data:
            return original
    elif not data or (config == "copilot" and data == {"version": 1}):
        return None
    return json_bytes(data)


def configure(plan, config, python, script, root=None, checks=None):
    target = settings_path(config, root)
    current = raw(target)
    data = json_object(current, target)
    project = root is not None
    entry = plan.entry(target)
    previous_group = data.get("AgentBridge", data.get("handoff", {}))
    enabled = previous_group.get("enabled") if isinstance(previous_group, dict) else None
    ours = config == "antigravity" and owns_group(data.get("AgentBridge"), config, project)
    recognized = clean_data(data, config, project)
    if config == "antigravity":
        # Hooks a user added to AgentBridge's own group stay beside the refreshed handlers.
        if "AgentBridge" in data and not ours:
            raise BridgeError("User hook group AgentBridge already exists in %s" % target)
        group = data.setdefault("AgentBridge", {})
        for event, entries in hook_groups(python, script, config, checks).items():
            group.setdefault(event, []).extend(entries)
        if recognized and isinstance(enabled, bool):
            group.setdefault("enabled", enabled)
    else:
        if config == "copilot":
            if current is not None and entry is None and not recognized:
                raise BridgeError("Existing Copilot hook file is left alone: %s" % target)
            if data.get("version", 1) != 1:
                raise BridgeError("Unsupported Copilot hook version in %s" % target)
            data["version"] = 1
        group = data.setdefault("hooks", {})
        for event, entries in hook_groups(python, script, config, checks).items():
            group.setdefault(event, []).extend(entries)
    if entry is not None and digest(current) != entry["installed"]:
        baseline = clean_bytes(current, decode(entry["original"]), target, config, project) if current is not None else None
        plan.add(target, json_bytes(data), edit_existing=True, original=baseline, expected=current)
    elif recognized and entry is None:
        baseline = clean_bytes(current, current, target, config, project)
        backup = raw(Path(str(target) + ".before-handoff")) if not project else None
        if backup is not None:
            try:
                expected = json_object(backup, target)
                actual = json_object(baseline, target)
                if expected == actual or expected == dict(actual, hooks={}):
                    baseline = backup  # use the old exact bytes while preserving the sidecar
            except BridgeError:
                pass  # an unrelated or damaged sidecar is left alone
        plan.add(target, json_bytes(data), edit_existing=True, original=baseline, expected=current)
    else:
        plan.add(target, json_bytes(data), edit_existing=True, expected=current)
    return target


def commands(config, root=None, target=None):
    target = target or settings_path(config, root)
    data = json_object(raw(target), target)
    sources = [data.get("hooks", {})] if config != "antigravity" else [
        data[name] for name in ("AgentBridge", "handoff") if name in data
    ]
    found = {}
    for group in sources:
        if not isinstance(group, dict):
            raise BridgeError("Expected a hook event map in %s" % target)
        for event, entries in group.items():
            if config == "antigravity" and event == "enabled":
                continue
            if not isinstance(entries, list):
                raise BridgeError("Expected a list of hooks in %s" % target)
            for entry in handlers(entries):
                if owned(entry, config, root is not None):
                    found[event] = command_of(entry)
    return found
