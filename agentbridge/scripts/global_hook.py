"""Dispatch provider hooks to the recorder for an explicitly enabled project."""
import json
import os
from pathlib import Path
import sys
import time

STARTED = time.monotonic()
# Keep the spelling the hook was registered with, such as a mapped drive letter. Resolving it
# would stop it matching the project paths recorded at setup.
HERE = Path(os.path.abspath(__file__)).parent
sys.dont_write_bytecode = True
if "bridge" not in sys.modules:
    # Older machine-level commands still run this file directly. Checkout-local
    # commands must enter through the verified bootstrap before importing modules.
    if HERE != Path(os.path.abspath(Path.home() / ".agentbridge" / "scripts")):
        sys.stdout.write("{}")
        raise SystemExit(0)
    sys.path.append(str(HERE))
from bridge import (BridgeError, CORE, EVENTS, HOME, TOOLS, checked, hook_timeout, is_git_root, key, lock,
                    project_area, protected, read_json, registered, to_path)
from record import note_machine_error, run


LABELS = {name: label for label, name in TOOLS}
MAX_PAYLOAD = 8 * 1024 * 1024


def nearest(value):
    if value is None or not value.is_dir():
        return None
    folder = checked(value)
    for candidate in (folder, *folder.parents):
        if key(candidate) == key(HOME):
            break
        if is_git_root(candidate) or (project_area(candidate) / "receipt.json").is_file():
            return candidate
    return None


def find_root(config, data):
    cwd = nearest(to_path(data.get("cwd")))
    if cwd is not None:
        return cwd
    workspaces = data.get("workspacePaths") or []
    if not isinstance(workspaces, list):
        raise BridgeError("Unexpected workspace list")
    roots = {root for root in (nearest(to_path(value)) for value in workspaces) if root is not None}
    if len(roots) == 1:
        return next(iter(roots))
    if len(roots) > 1:
        return None  # a multi-root workspace without a project cwd is ambiguous
    claude = nearest(to_path(os.environ.get("CLAUDE_PROJECT_DIR"))) if config == "claude" else None
    return claude or nearest(Path.cwd())


def dispatch(config, expected, data):
    if config not in EVENTS or expected not in EVENTS[config]:
        return {}
    # Copilot can import Claude settings and its compatible payload has a timestamp
    # without Claude Code's permission_mode field. Its native registration is the sole source.
    if config == "claude" and "timestamp" in data and "permission_mode" not in data:
        return {}
    root = find_root(config, data)
    if root is None or protected(root):
        return {}
    area = checked(project_area(root))
    receipt_path = area / "receipt.json"
    if not receipt_path.is_file():
        return {}
    # Finish before the tool gives up on this hook. Until then, wait for another hook that holds the
    # lock while Git checks the project, rather than dropping this event after a fixed few seconds.
    # The clock starts when Python does, so leave 0.7 s for the PowerShell wrapper some installs use.
    deadline = STARTED + 0.8 * hook_timeout(config, expected) - 0.7
    with lock(area / "lock", timeout=max(0.2, deadline - time.monotonic() - 0.5)):
        receipt = read_json(receipt_path)
        if receipt.get("cleanup_pending") or not registered(root, receipt.get("project")) or protected(root):
            return {}
        installed_copy = key(HERE) == key(CORE / "scripts")
        project_configs = receipt.get("hooks", {})
        if installed_copy:
            if config in project_configs:
                return {}
            if config not in read_json(CORE / "receipt.json").get("tools", {}):
                return {}
        else:
            package = checked(Path(receipt["data_folder"]) / "agentbridge" / "scripts")
            if config not in project_configs or key(HERE) != key(package):
                return {}
            # Refuse to record through a standalone hook changed after explicit setup.
            from bridge import digest, raw
            for name in ("global_hook.py", "record.py", "bridge.py", "hook_config.py", "receipt.py"):
                filename = package / name
                entry = receipt["files"].get(key(filename), {})
                if digest(raw(filename)) != entry.get("installed"):
                    raise BridgeError("Standalone hook files changed. Refresh project setup: %s" % filename)
        return run(root, area, receipt, config, LABELS[config], data, expected, deadline)


def main():
    output = {}
    try:
        raw = sys.stdin.buffer.read(MAX_PAYLOAD + 1)
        if len(raw) > MAX_PAYLOAD:
            raise BridgeError("Hook input exceeded the size limit")
        data = json.loads(raw.decode("utf-8-sig") or "{}")
        if not isinstance(data, dict):
            raise BridgeError("Hook input must be a JSON object")
        if len(sys.argv) >= 3:
            output = dispatch(sys.argv[1], sys.argv[2], data)
    except Exception as error:  # every failure returns neutral JSON to the host
        note_machine_error(error)
    sys.stdout.write(json.dumps(output))


if __name__ == "__main__":
    main()
