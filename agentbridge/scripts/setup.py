"""Enable, refresh or remove AgentBridge in one explicitly selected project."""
import argparse
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bridge import (BridgeError, CORE, EVENTS, HOME, atomic, checked, console_python, decode, digest, encode, json_bytes,
                    existing, git_root, git_run, is_git_root, key, lock, project_area, protected, raw,
                    read_json, registered, registration, vendor_path, within)
from hook_config import clean_bytes, configure, settings_path
from legacy import OLD_SKILL, OLD_STANDALONE, matches, replace_payload
from receipt import Plan, missing_dirs, remove_dirs


HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
ASSETS = SKILL / "assets"
MANAGED_TEXT = {
    "AGENTS.md": "HANDOFF-PROTOCOL", "CLAUDE.md": "HANDOFF-CLAUDE",
    ".github/copilot-instructions.md": "AGENTBRIDGE-COPILOT", ".gitignore": "AGENTBRIDGE-PRIVATE",
}
PREVIOUS_IGNORE = (b"/journal.md", b"/journal-[0-9]*.md", b"/transcripts/", b"/errors.log",
                   b"/state.json*", b"/seen/", b"/__pycache__/")
IGNORE = (*PREVIOUS_IGNORE, b"/.agentbridge-*")
PROJECT_STUB = b"<!-- AGENTBRIDGE: PROJECT INSTRUCTIONS -->"
LEGACY_BLOCKS = {
    "HANDOFF-PROTOCOL": "fb7cb8922292113b4660a30137e33dbabc475d14329507589d26de895db8452a",
    "HANDOFF-CLAUDE": "dea4a1e799a3255b486c5fba9687f2afb61750b43a57eae0ceabe4718801a27c",
}
STANDALONE_SCRIPTS = ("bridge.py", "receipt.py", "hook_config.py", "legacy.py",
                      "global_hook.py", "record.py", "setup.py")
LOCAL_SKILL = b"""---
name: agentbridge
description: Continue or summarize a handoff in this AgentBridge project.
---

Read the AgentBridge skill at `.handoff/agentbridge/SKILL.md` and follow it when the user asks.
"""


def newline(contents):
    return b"\r\n" if b"\r\n" in contents else b"\n"


def markers(tag, gitignore=False):
    if gitignore:
        return (("# %s:START" % tag).encode(), ("# %s:END" % tag).encode())
    return (("<!-- %s:START -->" % tag).encode(), ("<!-- %s:END -->" % tag).encode())


def bounds(contents, start, end):
    if start not in contents and end not in contents:
        return None
    left, sep, tail = contents.partition(start)
    middle, fin, right = tail.partition(end)
    if not sep or not fin or any(mark in leftovers for mark in (start, end)
                                for leftovers in (left, middle, right)):
        raise BridgeError("Damaged or ambiguous AgentBridge block")
    return len(left), len(contents) - len(right)


def append(contents, block, eol):
    bom = b"\xef\xbb\xbf"
    separator = b"" if contents in (b"", bom) else (eol if contents.endswith(eol) else eol * 2)
    return contents + separator + block + eol


def update_text(plan, target, tag, body, gitignore=False):
    before = raw(target)
    contents = before or b""
    start, end = markers(tag, gitignore)
    span = bounds(contents, start, end)
    eol = newline(contents)
    block = start + eol + eol.join(body.strip(b"\r\n").splitlines()) + eol + end
    info = plan.entry(target)
    options = {}
    if span:
        previous = contents[span[0]:span[1]]
        inherited = previous[len(start):-len(end)].replace(b"\r\n", b"\n").strip(b"\n")
        shared = (inherited == body.replace(b"\r\n", b"\n").strip(b"\n") or
                  (gitignore and inherited == b"\n".join(PREVIOUS_IGNORE)))
        legacy = inherited
        if tag == "HANDOFF-CLAUDE":
            legacy = legacy.replace(b"@../AGENTS.md", b"@AGENTS.md", 1)
        if info is None and shared:
            pass  # a teammate's committed instructions predate this checkout's enrollment
        elif info is None and LEGACY_BLOCKS.get(tag) == digest(legacy):
            options["original"] = clean_text(contents, None, tag, gitignore)
        elif info is None or info.get("block") != digest(previous):
            raise BridgeError("Existing handoff instructions were modified and are left alone: %s" % target)
        updated = contents[:span[0]] + block + contents[span[1]:]
    else:
        updated = append(contents, block, eol)
    if info is not None and digest(before) != info["installed"]:
        options["original"] = clean_text(before, decode(info["original"]), tag, gitignore) if before is not None else None
    if tag == "HANDOFF-PROTOCOL" and not re.search(rb"(?im)^\s*#{1,6}\s+Project instructions\s*#*\s*$", updated):
        updated = append(updated, b"## Project instructions" + eol + PROJECT_STUB, eol)
    plan.add(target, updated, edit_existing=True, expected=before, **options)
    entry = plan.entry(target)
    if entry is not None:
        entry["block"] = digest(block)


def clean_text(current, original, tag, gitignore=False):
    span = bounds(current, *markers(tag, gitignore))
    if span is None:
        return current
    left, right = current[:span[0]], current[span[1]:]
    eol = newline(current)
    if right.startswith(eol):
        right = right[len(eol):]
    # Strip the exact separator if the old prefix is still intact.
    old = original or b""
    if left in (old, old + eol, old + eol * 2):
        left = old
    if tag == "HANDOFF-PROTOCOL" and PROJECT_STUB in right:
        stub = b"## Project instructions" + eol + PROJECT_STUB
        # Filled-in project instructions belong to the user.
        before_stub, _, after = right.partition(stub)
        if not after.strip():
            right = (before_stub.rstrip(b"\r\n") + eol) if before_stub.strip() else b""
        else:
            right = right.replace(PROJECT_STUB + eol, b"", 1)
    remaining = left + right
    if not remaining.strip() and original is None:
        return None
    return remaining if remaining or original is not None else None


def template_body(name, tag):
    source = (ASSETS / name).read_bytes().replace(b"\r\n", b"\n")
    start, end = markers(tag)
    span = bounds(source, start, end)
    return source[span[0] + len(start):span[1] - len(end)].strip(b"\n")


def project_path(root, target):
    target = checked(target)
    if not within(target, root) or key(target) == key(root):
        raise BridgeError("Path is outside the AgentBridge project: %s" % target)
    return target


def validate_root(root, cleaning=False):
    root = checked(root)
    if key(root) == key(HOME) or (root == root.parent and not is_git_root(root)):
        raise BridgeError("Select a project folder inside this filesystem: %s" % root)
    if not root.is_dir():
        raise BridgeError("Project folder is unavailable: %s" % root)
    if not cleaning and protected(root):
        raise BridgeError("Project is protected by .no-handoff: %s" % root)
    return root


def check_private_paths(root, folder):
    if git_root(root) is None:
        return
    relative = folder.relative_to(root).as_posix()
    try:
        result = git_run(root, "ls-files", "-z", "--", relative)
    except (OSError, subprocess.SubprocessError) as error:
        raise BridgeError("Cannot verify private paths through Git: %s" % error) from error
    if result.returncode:
        raise BridgeError("Git could not verify private paths in %s. Check repository access." % root)
    private = {"journal.md", "errors.log", "state.json"}
    for entry in result.stdout.decode("utf-8", "surrogateescape").split("\0"):
        _, _, name = entry.partition(relative + "/")
        name = name.casefold()
        if name in private or name.startswith(("transcripts/", "journal-", ".agentbridge-")):
            raise BridgeError("A private AgentBridge path is already tracked by Git: %s" % entry)


def add_project_files(plan, root, folder):
    agents = existing(root, "AGENTS.md")
    update_text(plan, agents, MANAGED_TEXT["AGENTS.md"], template_body("AGENTS.md", MANAGED_TEXT["AGENTS.md"]))
    top, local = existing(root, "CLAUDE.md"), existing(root, ".claude/CLAUDE.md")
    claude = local if not top.exists() and local.exists() else top
    agent_link = ("../" if claude.parent != root else "") + agents.name
    body = template_body("CLAUDE.md", MANAGED_TEXT["CLAUDE.md"])
    contents = raw(claude) or b""
    import_line = ("@" + agent_link).encode()
    span = bounds(contents, *markers(MANAGED_TEXT["CLAUDE.md"]))
    outside = contents if span is None else contents[:span[0]] + contents[span[1]:]
    if any(imports_agents(line, claude, agents, agent_link) for line in outside.splitlines()):
        body = body.replace(b"@AGENTS.md\n\n", b"", 1)
    else:
        body = body.replace(b"@AGENTS.md", import_line, 1)
    update_text(plan, claude, MANAGED_TEXT["CLAUDE.md"], body)
    copilot = vendor_path(root, ".github/copilot-instructions.md")
    update_text(plan, copilot, MANAGED_TEXT[".github/copilot-instructions.md"],
                ("Before work, read `%s` and follow its handoff protocol." % agents.name).encode())
    handoff = existing(root, "HANDOFF.md")
    if raw(handoff) is None:
        plan.add(handoff, (ASSETS / "HANDOFF.md").read_bytes())
    # A .gitignore here works across differently capitalized .handoff folders.
    update_text(plan, folder / ".gitignore", MANAGED_TEXT[".gitignore"], b"\n".join(IGNORE), gitignore=True)


def imports_agents(line, claude, agents, agent_link):
    imported = line.strip().decode("utf-8", "replace")
    if not imported.startswith("@"):
        return False
    relative = imported[1:]
    if relative.startswith("./"):
        relative = relative[2:]
    if relative.casefold() != agent_link.casefold():
        return False
    if relative == agent_link:
        return True
    try:
        return (claude.parent / relative).samefile(agents)
    except OSError:
        return False


def standalone(plan, root, folder):
    package = folder / "agentbridge"
    checks = {}
    for name in STANDALONE_SCRIPTS:
        contents = (HERE / name).read_bytes()
        reuse_payload(plan, package / "scripts" / name, contents, older=OLD_STANDALONE)
        checks[name] = digest(contents)
    for name in ("AGENTS.md", "CLAUDE.md", "HANDOFF.md"):
        reuse_payload(plan, package / "assets" / name, (ASSETS / name).read_bytes())
    reuse_payload(plan, package / "SKILL.md", (SKILL / "SKILL.md").read_bytes())
    for relative in (".claude/skills/agentbridge/SKILL.md", ".agents/skills/agentbridge/SKILL.md"):
        local_contents = LOCAL_SKILL.replace(b".handoff/", (folder.name + "/").encode())
        target = vendor_path(root, relative)
        if raw(target) != local_contents or plan.entry(target) is not None:
            replace_payload(plan, target, "SKILL.md", local_contents)
    return {name: str(configure(plan, name, console_python(), package / "scripts" / "global_hook.py", root, checks))
            for name in EVENTS}


def reuse_payload(plan, target, contents, older=None):
    current = raw(target)
    shipped = current == contents or (older and target.name in older and matches(current, target.name, older))
    if plan.entry(target) is None and shipped:
        # Record its hash for the hook integrity check. Checkout-owned bytes are kept on removal.
        plan.add(target, contents, edit_existing=True, original=current, expected=current)
    else:
        plan.add(target, contents, expected=current)


def drop_project_hooks(plan, problems=None):
    paths = plan.record.get("hooks", {})
    for config, filename in list(paths.items()):
        try:
            plan.remove(filename, lambda current, original: clean_bytes(current, original, filename, config, True))
        except (BridgeError, OSError, ValueError) as error:
            if problems is None:
                raise
            problems.append("%s: %s" % (filename, error))
        else:
            del paths[config]
    if not paths:
        plan.record.pop("hooks", None)


def migrate_old_project(plan, root, folder, keep_hooks):
    old_recorder = folder / "record.py"
    current = raw(old_recorder)
    if not matches(current, "scripts/record.py"):
        return
    plan.add(old_recorder, None, edit_existing=True, original=None, expected=current)
    # Old receipts cannot prove ownership of arbitrary files. Preserve users' notes and
    # diagnostic files and only remove payloads that match the shipped bytes.
    for relative in (".claude/skills/agentbridge", ".agents/skills/agentbridge"):
        for name in OLD_SKILL:
            if name == "SKILL.md" and keep_hooks:
                continue
            target = existing(root, relative + "/" + name)
            contents = raw(target)
            if matches(contents, name):
                plan.add(target, None, edit_existing=True, original=None, expected=contents)
    if not keep_hooks:
        for config in EVENTS:
            target = settings_path(config, root)
            data = raw(target)
            if data is not None:
                cleaned = clean_bytes(data, data, target, config, True)
                if cleaned != data:
                    plan.add(target, cleaned, edit_existing=True, original=cleaned, expected=data)


def setup(root, project_hooks=None, transcripts=None):
    root = validate_root(root)
    folder = existing(root, ".handoff")
    area = checked(project_area(root))
    created = missing_dirs(area)
    shared_dirs = {str(CORE), str(area.parent)}
    if area.parent.is_dir():
        for neighbor in area.parent.iterdir():
            if neighbor != area and neighbor.is_dir():
                try:
                    created.extend(shared_dirs.intersection(read_json(neighbor / "receipt.json").get("metadata_dirs", [])))
                except (BridgeError, OSError, ValueError):
                    continue  # a damaged receipt neither establishes ownership nor blocks other projects
    area.mkdir(parents=True, exist_ok=True)
    try:
        with lock(area / "lock"):
            if not (area / "receipt.json").exists() and not (area / "receipt.pending.json").exists():
                previous = find_moved_receipt(root, area)
                if previous is not None:
                    return relocate_project(root, folder, area, previous, project_hooks, transcripts, created)
            return setup_locked(root, folder, area, project_hooks, transcripts, created)
    finally:
        if str(area) in created and not (area / "receipt.json").exists() and not (area / "receipt.pending.json").exists():
            clear_area(area, created)


def find_moved_receipt(root, area):
    project = registration(root)
    if not project["identity"][1]:
        return None
    matches = []
    for candidate in area.parent.iterdir():
        if candidate == area:
            continue
        try:
            record = read_json(candidate / "receipt.json")
            entry = record.get("project")
            if not isinstance(entry, dict) or entry.get("identity") != project["identity"]:
                continue
            previous = checked(entry["path"])
            if project_area(previous) == candidate and not previous.exists():
                matches.append(candidate)
        except (BridgeError, OSError, KeyError, TypeError, ValueError):
            continue
    if len(matches) > 1:
        raise BridgeError("Multiple ownership receipts match this moved project")
    return matches[0] if matches else None


def relocate_project(root, folder, area, previous, project_hooks, transcripts, created):
    with lock(previous / "lock"):
        old = read_json(previous / "receipt.json")
        entry = old.get("project") or {}
        if not isinstance(entry.get("path"), str):
            raise BridgeError("The previous checkout receipt disappeared")
        old_root = checked(entry["path"])
        if (project_area(old_root) != previous or old_root.exists()
                or entry.get("identity") != registration(root)["identity"]
                or (previous / "receipt.pending.json").exists()):
            raise BridgeError("The previous checkout is available or has an interrupted operation. Its receipt was kept.")

        def moved(filename):
            old_file = project_path(old_root, filename)
            return str(project_path(root, root / old_file.relative_to(old_root)))

        state = read_json(previous / "runtime.json")
        if state:
            pending = state.get("artifact_write")
            if pending:
                pending["path"] = moved(pending["path"])
                pending["dirs"] = [moved(directory) for directory in pending.get("dirs", [])]
            state["artifacts"] = {moved(filename): checksum
                                  for filename, checksum in state.get("artifacts", {}).items()}
            state["dirs"] = [moved(directory) for directory in state.get("dirs", [])]
            for session in state.get("sessions", {}).values():
                if session.get("copy"):
                    session["copy"] = moved(session["copy"])
                session.pop("turn", None)
                session.pop("continuing", None)
            runtime = area / "runtime.json"
            contents = json_bytes(state)
            if raw(runtime) not in (None, contents):
                raise BridgeError("Runtime data already exists at the new location: %s" % runtime)
            atomic(runtime, contents)
        files = {}
        for entry in old["files"].values():
            filename = moved(entry["path"])
            files[key(filename)] = dict(entry, path=filename)
        hooks = {config: moved(filename) for config, filename in old.get("hooks", {}).items()}
        prior = dict(old, files=files, hooks=hooks, dirs=[moved(directory) for directory in old["dirs"]],
                     metadata_dirs=[])
        result = setup_locked(root, folder, area, project_hooks, transcripts, created, prior)
        atomic(previous / "receipt.json", None)
    clear_area(previous, old.get("metadata_dirs", []))
    return result


def setup_locked(root, folder, area, project_hooks, transcripts, created, prior=None):
    validate = lambda target: project_path(root, target)
    project = registration(root)
    plan = Plan(area / "receipt.json", validate, project=project)
    if prior is not None:
        plan.record = prior
    if project_hooks is None:
        project_hooks = bool(plan.record.get("hooks")) or not read_json(CORE / "receipt.json").get("tools")
    check_private_paths(root, folder)
    plan.record["project"] = project
    plan.record["data_folder"] = str(folder)
    plan.record["metadata_dirs"] = list(dict.fromkeys(plan.record.get("metadata_dirs", []) + created))
    plan.record["transcripts"] = plan.record.get("transcripts", True) if transcripts is None else transcripts
    if plan.record.pop("cleanup_pending", None):
        runtime = read_json(area / "runtime.json")
        if runtime.get("artifacts"):
            runtime["artifacts"] = {name: checksum for name, checksum in runtime["artifacts"].items()
                                    if project_path(root, name).exists()}
            atomic(area / "runtime.json", json_bytes(runtime))
    migrate_old_project(plan, root, folder, project_hooks)
    add_project_files(plan, root, folder)
    if project_hooks:
        plan.record["hooks"] = standalone(plan, root, folder)
    else:
        drop_project_hooks(plan)
        for entry in list(plan.record["files"].values()):
            name = Path(entry["path"])
            if within(name, folder / "agentbridge") or name.name.casefold() == "skill.md":
                plan.remove(name)
    plan.commit()
    remove_dirs(plan.record["dirs"], keep=[folder])
    for retained in plan.retained:
        print("Kept a modified file:", retained)
    print("AgentBridge is enabled for", root)
    if project_hooks:
        print("Restart your agents, review and approve the project hooks where required.")
    return plan.record


def clear_area(area, created):
    # Remove only AgentBridge bookkeeping and only after releasing the lock.
    for name in ("runtime.json", "errors.log", "lock"):
        try:
            (area / name).unlink()
        except FileNotFoundError:
            pass
    remove_dirs([str(folder) for folder in (area, area.parent) if str(folder) in created])
    remove_dirs([str(CORE)] if str(CORE) in created else [])


def private_files_remain(folder, plan):
    if not folder.is_dir():
        return False
    deleting = {key(name) for name, (_, after) in plan.changes.items() if after is None}
    for item in folder.iterdir():
        name = item.name.casefold()
        if name == "transcripts":
            try:
                item = checked(item)
                if not item.is_dir() or any(key(child) not in deleting for child in item.iterdir()):
                    return True
            except (BridgeError, OSError):
                return True
        elif (name in ("journal.md", "errors.log", "seen", "__pycache__")
              or name.startswith(("journal-", "state.json", ".agentbridge-"))):
            if key(item) not in deleting:
                return True
    return False


def keep_private_ignore(folder, plan):
    target = checked(folder / ".gitignore")
    original = raw(target)
    current = original or b""
    eol = newline(current)
    start, end = markers(MANAGED_TEXT[".gitignore"], gitignore=True)
    block = eol.join((start, *IGNORE, end))
    rules = b"# AgentBridge recordings retained after cleanup" + eol + eol.join(IGNORE)
    if not current.rstrip().endswith((block, rules)):
        # Protect retained data even if the old block was removed or followed by negations.
        options = {}
        entry = plan.entry(target)
        if entry is not None and digest(original) != entry["installed"]:
            cleaner = project_cleaner(folder.parent, folder, target, entry, plan)
            try:
                options["original"] = cleaner(original, decode(entry["original"])) if original is not None else None
            except BridgeError:
                options["original"] = original  # ambiguous user text is left intact
        plan.add(target, append(current, rules, eol), edit_existing=True, expected=original, **options)


def project_cleaner(root, folder, target, entry, plan):
    name = target.name.casefold()
    if name == "agents.md" and key(target.parent) == key(root):
        tag = MANAGED_TEXT["AGENTS.md"]
    elif name == "claude.md" and (key(target.parent) == key(root)
                                  or (target.parent.name.casefold() == ".claude"
                                      and key(target.parent.parent) == key(root))):
        tag = MANAGED_TEXT["CLAUDE.md"]
    elif (name == "copilot-instructions.md" and target.parent.name.casefold() == ".github"
          and key(target.parent.parent) == key(root)):
        tag = MANAGED_TEXT[".github/copilot-instructions.md"]
    elif name == ".gitignore" and key(target.parent) == key(folder):
        tag = MANAGED_TEXT[".gitignore"]
    else:
        return None

    def cleaner(current, original):
        gitignore = name == ".gitignore"
        span = bounds(current, *markers(tag, gitignore))
        if span and digest(current[span[0]:span[1]]) != entry.get("block"):
            plan.retained.append(str(target))
            return current
        return clean_text(current, original, tag, gitignore)

    return cleaner


def deleted(root, identity):
    """True when the drive that held the project is reachable but the folder itself is gone."""
    if root.exists() or not isinstance(identity, list) or not identity:
        return False
    for ancestor in root.parents:
        try:
            # An unplugged drive or unmounted share leaves no ancestor on the recorded device.
            return ancestor.stat().st_dev == identity[0]
        except OSError:
            continue
    return False


def forget(root):
    """Drop AgentBridge's bookkeeping for a project folder that was deleted."""
    area = checked(project_area(root))
    receipt_file = area / "receipt.json"
    if not receipt_file.is_file():
        raise BridgeError("No verified ownership receipt for %s. Its files are left alone." % root)
    with lock(area / "lock"):
        record = read_json(receipt_file)
        project = record.get("project")
        if not isinstance(project, dict) or not isinstance(project.get("path"), str) or key(project["path"]) != key(root):
            raise BridgeError("The ownership receipt does not match %s. It was kept." % root)
        if not deleted(root, project.get("identity")):
            raise BridgeError("Project folder is unavailable: %s" % root)
        for name in ("receipt.pending.json", "receipt.progress.json", "receipt.json"):
            atomic(area / name, None)
    metadata_dirs = record.get("metadata_dirs", [])
    clear_area(area, metadata_dirs)
    print("Forgot %s: the folder no longer exists. If you moved it, enable AgentBridge there again "
          "before removing it." % root)
    return metadata_dirs


def remove(root):
    if not checked(root).exists():
        return forget(checked(root))
    root = validate_root(root, cleaning=True)
    area = checked(project_area(root))
    if not area.is_dir():
        raise BridgeError("No verified ownership receipt for %s. Its files are left alone." % root)
    problems = []
    with lock(area / "lock"):
        plan = Plan(area / "receipt.json", lambda target: project_path(root, target), project=registration(root))
        if not registered(root, plan.record.get("project")):
            raise BridgeError("Missing ownership receipt or project folder changed. Its files are left alone.")
        drop_project_hooks(plan, problems)
        unremoved_hooks = {key(filename) for filename in plan.record.get("hooks", {}).values()}
        data_folder = project_path(root, plan.record.get("data_folder", root / ".handoff"))
        ignore_path = checked(data_folder / ".gitignore")
        ignore_entry = plan.entry(ignore_path)
        for entry in list(plan.record["files"].values()):
            target = Path(entry["path"])
            if key(target) == key(ignore_path) or key(target) in unremoved_hooks:
                continue
            try:
                plan.remove(target, project_cleaner(root, data_folder, target, entry, plan))
            except (BridgeError, OSError, ValueError) as error:
                problems.append("%s: %s" % (target, error))
        runtime = {}
        try:
            from record import recover_artifact
            runtime = read_json(area / "runtime.json")
            recover_artifact(root, data_folder, area, runtime)
        except (BridgeError, OSError, ValueError) as error:
            problems.append("Runtime ownership data: %s" % error)
        for filename, expected in runtime.get("artifacts", {}).items():
            try:
                target = project_path(root, filename)
                data = raw(target)
                if data is not None and digest(data) == expected:
                    plan.changes[str(target)] = [encode(data), None]
                elif data is not None:
                    plan.retained.append(str(target))
            except (BridgeError, OSError, ValueError) as error:
                problems.append("%s: %s" % (filename, error))
        private_remaining = private_files_remain(data_folder, plan)
        if private_remaining:
            keep_private_ignore(data_folder, plan)
        elif ignore_entry is not None:
            try:
                plan.remove(ignore_path, project_cleaner(root, data_folder, ignore_path, ignore_entry, plan))
            except (BridgeError, OSError, ValueError) as error:
                problems.append("%s: %s" % (ignore_path, error))
        if problems:
            plan.record["cleanup_pending"] = True
        plan.commit(remove_ledger=not problems)
        remove_dirs(plan.record["dirs"] + [str(project_path(root, folder)) for folder in runtime.get("dirs", [])])
    if private_remaining:
        print("WARNING: Kept Git ignore rules for private files remaining in %s." % data_folder)
    for retained in plan.retained:
        print("Kept a modified file:", retained)
    if problems:
        raise BridgeError("Project cleanup needs attention in %s:\n  %s" % (root, "\n  ".join(problems)))
    metadata_dirs = plan.record.get("metadata_dirs", [])
    clear_area(area, metadata_dirs)
    print("Removed AgentBridge from", root)
    return metadata_dirs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("project", nargs="?", default=".")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--remove", action="store_true")
    mode.add_argument("--project-hooks", action="store_true", help="install standalone hooks for this checkout")
    mode.add_argument("--no-hooks", action="store_true", help="use only installed user-level hooks")
    parser.add_argument("--no-transcripts", action="store_false", dest="transcripts", default=None,
                        help="stop saving new transcript copies in this project")
    args = parser.parse_args(argv)
    try:
        if args.remove:
            remove(args.project)
        else:
            mode = True if args.project_hooks else False if args.no_hooks else None
            setup(args.project, mode, args.transcripts)
    except (BridgeError, OSError, ValueError) as error:
        print("PROBLEM:", error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
