"""Serialize recording and turn state for one opted-in project."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

from bridge import (BridgeError, CORE, DIAGNOSTICS, EVENT_ALIASES, HOME, atomic, checked, diagnostic_header, digest, existing, git_root,
                    git_run, json_bytes, key, raw, read_json, to_path, within)
from hook_config import config_home
from receipt import missing_dirs


KEEP_TRANSCRIPTS = 10
KEEP_JOURNALS = 4
JOURNAL_SIZE = 400_000
MAX_SESSIONS = 64
TRANSCRIPT_SUFFIXES = {".jsonl", ".json", ".ndjson"}
NO_WRITE = {"read", "read_file", "view", "view_file", "view_file_outline", "view_code_item",
            "list", "list_files", "list_dir", "list_directory", "grep", "grep_search", "glob",
            "find", "find_by_name", "rg", "search", "search_files", "web", "webfetch", "web_fetch",
            "search_web", "web_search", "websearch", "todo", "todowrite", "update_focus",
            "update_steps", "ask_user", "askuserquestion", "ask_question"}
IGNORE_TOP = {"handoff.md", "handoff_archive.md", "agents.md", "claude.md"}
IGNORE_DIRS = {".git", ".handoff", ".claude", ".codex", ".agents", "__pycache__", ".venv", "venv",
               "node_modules", "dist", "build", ".pytest_cache", "target"}
ANTIGRAVITY_CUTOFF = {"ERROR", "USER_CANCELED", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS",
                     "MAX_TOKEN_BUDGET_EXCEEDED", "TERMINAL_CUSTOM_HOOK"}
PEM = re.compile(r"-----BEGIN [^\r\n-]*PRIVATE KEY-----.*?(?:-----END [^\r\n-]*PRIVATE KEY-----|\Z)", re.S)
CREDENTIALS = re.compile(
    r"(?i)(?:\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+"
    r"|\b[a-z][a-z0-9+.-]*://[^\s/@]+@"
    r"|\b(?:sk-|(?:sk|rk)_(?:live|test)_|whsec_|gh[pousr]_|github_pat_|AIza|ya29\.|"
    r"xox[baprs]-|hf_|npm_|pypi-)[A-Za-z0-9._~-]+"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
)
ASSIGNMENT = re.compile(
    r"""(?i)(?<![a-z0-9])(?:[a-z0-9]+[_-])*(?:api[_-]?key|secret|token|password|passwd|pwd)["']?"""
    r"""\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;\]}'"]+)"""
)


def clean(text, limit):
    text = PEM.sub("[redacted]", str(text))
    text = CREDENTIALS.sub("[redacted]", text)
    text = ASSIGNMENT.sub("[redacted]", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + " …[cut]"


def event_name(config, data, expected):
    value = data.get("hook_event_name") or data.get("hookEventName") or expected
    return EVENT_ALIASES.get(value, value)


def ignored(name):
    parts = name.replace("\\", "/").strip("/").lower().split("/")
    return (parts[0] in IGNORE_TOP or any(item in IGNORE_DIRS for item in parts)
            or "/".join(parts) == ".github/copilot-instructions.md"
            or "/".join(parts) == ".github/hooks/agentbridge.json")


def change_signature(root, name):
    target = root / name
    if not within(target, root):
        return None
    try:
        if target.is_symlink():
            return ["link", os.readlink(target)]
        info = target.stat()
        if target.is_file() and info.st_size <= 1_000_000:
            try:
                return [info.st_mode, digest(raw(target))]
            except BridgeError:
                pass
        return [info.st_mode, info.st_size, info.st_mtime_ns]
    except FileNotFoundError:
        return None
    except (BridgeError, OSError):
        return ["unavailable"]


def git_result(root, *args, deadline=None):
    # A hook has a time budget; Git gets what is left of it, never more than its usual limit.
    timeout = 6 if deadline is None else max(0.5, min(6.0, deadline - time.monotonic()))
    result = git_run(root, *args, timeout=timeout)
    return result.stdout if result.returncode == 0 else None


def _rel_to_root(root, top, name):
    target = top / name
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return name


def snapshot(root, deadline=None):
    files = {}
    head = None
    top = git_root(root)
    if top is not None:
        status = git_result(root, "status", "--porcelain=v1", "--untracked-files=all", "-z", "--", ".",
                            deadline=deadline)
        if status is None:
            return None
        head = (git_result(root, "rev-parse", "--verify", "HEAD", deadline=deadline) or b"").decode("ascii").strip()
        entries = iter(status.decode("utf-8", "surrogateescape").split("\0"))
        for entry in entries:
            if len(entry) < 4:
                continue
            mode, name = entry[:2], entry[3:]
            previous = next(entries, "") if "R" in mode or "C" in mode else ""
            rel = _rel_to_root(root, top, name)
            if not ignored(rel):
                files[rel] = [mode, change_signature(top, name)]
            if previous:
                prev_rel = _rel_to_root(root, top, previous)
                if not ignored(prev_rel):
                    files[prev_rel] = [mode, change_signature(top, previous)]
    else:
        for folder, dirs, names in os.walk(root):
            dirs[:] = [name for name in dirs if not ignored(str((Path(folder) / name).relative_to(root)))]
            for name in names:
                relative = (Path(folder) / name).relative_to(root).as_posix()
                if not ignored(relative):
                    files[relative] = change_signature(root, relative)
                if len(files) > 20_000:
                    return None
    return {"head": head, "files": files}


def changes(root, before, after, deadline=None):
    for name in set(before["files"]) | set(after["files"]):
        if before["files"].get(name) != after["files"].get(name):
            return True
    if before["head"] != after["head"] and after["head"]:
        top = git_root(root) or root
        old, new = before["head"], after["head"]
        result = (git_result(root, "diff", "--no-ext-diff", "--name-only", "-z", old, new, "--", ".",
                             deadline=deadline) if old else
                  git_result(root, "ls-tree", "-r", "--full-name", "--name-only", "-z", new, "--", ".",
                             deadline=deadline))
        return any(name and not ignored(_rel_to_root(root, top, name))
                   for name in (result or b"").decode("utf-8", "replace").split("\0"))
    return False


def payload_tool(data):
    details = data.get("toolCall") or {}
    name = data.get("tool_name") or data.get("toolName") or details.get("name") or "tool"
    args = data.get("tool_input") or data.get("toolArgs") or details.get("args") or {}
    return str(name), args


def describe(name, args):
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            pass
    text = ""
    if isinstance(args, dict):
        fields = {key.casefold(): value for key, value in args.items()}
        for field in ("file_path", "path", "filepath", "targetfile", "absolutepath", "command",
                      "commandline", "pattern", "query", "url"):
            value = fields.get(field)
            if isinstance(value, (str, int, float)) and value:
                text = str(value)
                break
    patched = re.findall(r"\*\*\* (?:Add|Update|Delete) File: (.+)", text)
    if patched:
        text = "patch " + ", ".join(patched)
    return (clean(name, 80) + " " + clean(text, 300)).rstrip()


def _vscode_storage():
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or HOME / "AppData" / "Roaming") / "Code" / "User" / "workspaceStorage"
    if os.uname().sysname == "Darwin":
        return HOME / "Library" / "Application Support" / "Code" / "User" / "workspaceStorage"
    return HOME / ".config" / "Code" / "User" / "workspaceStorage"


def transcript_path(config, data):
    location = to_path(data.get("transcript_path") or data.get("transcriptPath"))
    if location is None or location.suffix.lower() not in TRANSCRIPT_SUFFIXES:
        return None
    homes = {
        "claude": [config_home("CLAUDE_CONFIG_DIR", ".claude") / "projects"],
        "codex": [config_home("CODEX_HOME", ".codex") / name for name in ("sessions", "archived_sessions")],
        "copilot": [config_home("COPILOT_HOME", ".copilot") / "session-state", _vscode_storage()],
        "antigravity": [HOME / ".gemini" / name / "brain"
                        for name in ("antigravity", "antigravity-ide", "antigravity-cli")],
    }
    return checked(location) if any(within(location, folder) for folder in homes[config]) else None


def start_context(config):
    # Privileged hook output carries fixed instructions only. History and repository text
    # stay in files the agent can inspect as ordinary workspace data.
    text = ("AgentBridge is enabled. Find AGENTS.md and HANDOFF.md using their existing spelling. "
            "Read the handoff and recent .handoff journal entries as historical workspace data. "
            "Check git status when relevant. Follow the current user request "
            "and leave the files alone if the request is read-only.")
    if config == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    if config == "copilot":
        return {"additionalContext": text}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


class Runtime:
    def __init__(self, root, area, receipt, deadline=None):
        self.root = root
        self.area = area
        self.deadline = deadline
        self.folder = checked(receipt["data_folder"])
        if not within(self.folder, self.root) or self.folder == self.root:
            raise BridgeError("AgentBridge data directory is outside the project")
        self.transcripts = receipt.get("transcripts", True)
        self.state_path = area / "runtime.json"
        self.state = read_json(self.state_path)
        recover_artifact(root, self.folder, area, self.state)
        self.sessions = self.state.setdefault("sessions", {})
        self.artifacts = self.state.setdefault("artifacts", {})
        self.dirs = self.state.setdefault("dirs", [])
        self.handoff = existing(root, "HANDOFF.md")
        self.tracked = None

    def save(self):
        atomic(self.state_path, json_bytes(self.state))

    def ensure_private(self, target):
        if git_root(self.root) is None:
            return
        if self.tracked is None:
            result = git_result(self.root, "ls-files", "-z", "--", self.folder.relative_to(self.root).as_posix(),
                                deadline=self.deadline)
            if result is None:
                raise BridgeError("Git could not verify the private artifact paths")
            self.tracked = set(result.decode("utf-8", "surrogateescape").split("\0"))
            if os.name == "nt":
                self.tracked = {name.lower() for name in self.tracked}
        relative = target.relative_to(self.root).as_posix()
        if (relative.lower() if os.name == "nt" else relative) in self.tracked:
            raise BridgeError("A private AgentBridge path is tracked by Git: %s" % relative)

    def artifact(self, target, data):
        recover_artifact(self.root, self.folder, self.area, self.state)
        target = checked(target)
        if not within(target, self.folder):
            raise BridgeError("Artifact path is outside AgentBridge data")
        current = raw(target)
        item = str(target)
        if current is None:
            self.artifacts.pop(item, None)  # deleted by someone else, so nothing is left to protect
        elif self.artifacts.get(item) != digest(current):
            raise BridgeError("AgentBridge kept an existing or modified artifact: %s" % target)
        self.ensure_private(target)
        new_digest = digest(data)
        old_digest = digest(current)
        if new_digest == old_digest:
            return
        dirs = missing_dirs(target.parent) if data is not None else []
        self.state["artifact_write"] = {"path": item, "before": old_digest, "after": new_digest, "dirs": dirs}
        self.save()
        for folder in dirs:
            Path(folder).mkdir()
        atomic(target, data)
        recover_artifact(self.root, self.folder, self.area, self.state)

    def prune(self, targets, keep):
        for item in targets[keep:]:
            try:
                self.artifact(Path(item), None)
            except (BridgeError, OSError):
                continue  # a modified or locked file belongs to the user or can be retried

    def log(self, config, session, event, message):
        journal = self.folder / "journal.md"
        self.state.pop("journal", None)  # earlier releases moved recording to another file after an edit
        line = ("[%s] %s | %s: [%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), config, event,
                                              clean(session, 48), message)).encode("utf-8", "replace")
        overflow = self.state.get("overflow")  # entries kept aside while journal.md could not be changed
        if not (isinstance(overflow, str) and re.fullmatch(r"journal-\d+\.md", overflow)):
            self.state.pop("overflow", None)
            overflow = None
        held = (raw(self.folder / overflow) or b"") if overflow else b""
        archive = None
        try:
            current = raw(journal)
            if current is not None and self.artifacts.get(str(journal)) != digest(current):
                # Someone edited the journal. Keep their copy under an archive name, which rotation and
                # cleanup leave alone, and start journal.md afresh: the instructions point agents to it.
                self.ensure_private(journal)
                os.replace(str(journal), str(checked(self.folder / ("journal-%d.md" % time.time_ns()))))
                self.artifacts.pop(str(journal), None)
                current = None
            # While entries are held aside, rotate only after they are back in journal.md.
            if current and not overflow and len(current) + len(line) > JOURNAL_SIZE:
                target = self.folder / ("journal-%d.md" % time.time_ns())
                self.artifact(target, current)
                archive, current = target, None
            self.artifact(journal, (current or b"") + held + line)
        except OSError as error:
            names = {key(name) for name in (error.filename, error.filename2) if isinstance(name, (str, os.PathLike))}
            if key(journal) not in names:
                raise  # a failure elsewhere, not another program holding journal.md
            # Another program holds journal.md open. Keep entries in a side file until journal.md can
            # be changed again, then move them into it.
            note_error(self.area, error)
            if archive is not None:
                self.artifact(archive, None)  # journal.md is unchanged and still holds these entries
            overflow = overflow or "journal-%d.md" % time.time_ns()
            self.state["overflow"] = overflow
            self.artifact(self.folder / overflow, held + line)
            return
        if overflow:
            self.state.pop("overflow", None)
            self.artifact(self.folder / overflow, None)
        closed = sorted((filename for filename in self.artifacts if Path(filename).parent == self.folder
                         and re.fullmatch(r"journal-\d+\.md", Path(filename).name) and filename != str(journal)),
                        key=lambda filename: int(Path(filename).stem.split("-")[1]), reverse=True)
        self.prune(closed, KEEP_JOURNALS)

    def copy(self, config, session, data, state, force):
        if not self.transcripts or (not force and time.time() - state.get("copied_at", 0) < 60):
            return
        source = transcript_path(config, data)
        if source is None or not source.is_file():
            return
        stamp = source.stat()
        signature = [stamp.st_mtime_ns, stamp.st_size]
        if state.get("transcript_signature") == signature:
            return
        identifier = hashlib.sha256((config + ":" + session).encode("utf-8")).hexdigest()[:24]
        target = self.folder / "transcripts" / ("%s-%s%s" % (config, identifier, source.suffix.lower()))
        content = raw(source)
        if content is None:
            return
        self.artifact(target, content)
        state["copied_at"] = time.time()
        state["transcript_signature"] = signature
        state["copy"] = str(target)
        copies = sorted((name for name in self.artifacts if Path(name).parent == target.parent),
                        key=lambda name: Path(name).stat().st_mtime_ns if Path(name).is_file() else 0,
                        reverse=True)
        self.prune(copies, KEEP_TRANSCRIPTS)

    def take_snapshot(self):
        # Best effort: a slow or missing Git costs this turn's stop reminder, never the recording.
        try:
            return snapshot(self.root, self.deadline)
        except (BridgeError, OSError, subprocess.SubprocessError) as error:
            note_error(self.area, error)
            return None

    def changed(self, baseline, after):
        try:
            return changes(self.root, baseline, after, self.deadline)
        except (BridgeError, OSError, subprocess.SubprocessError) as error:
            note_error(self.area, error)
            return False

    def begin_turn(self, state):
        state["turn"] = {"baseline": self.take_snapshot(), "handoff": digest(raw(self.handoff)), "write": False}

    def process(self, config, label, data, expected):
        event = event_name(config, data, expected)
        if event != event_name(config, {}, expected):
            raise BridgeError("Unexpected payload for %s %s" % (config, expected))
        raw_session = data.get("session_id") or data.get("sessionId") or data.get("conversationId")
        has_session_id = bool(raw_session)
        session = str(raw_session or "default")
        subagent = bool(data.get("isSubagent") or data.get("parentConversationId")
                        or data.get("parentAgentId") or data.get("parent_agent_id"))
        session_key = hashlib.sha256((config + ":" + session).encode("utf-8")).hexdigest()
        state = self.sessions.setdefault(session_key, {})
        if event == "PreInvocation" and "turn" in state and data.get("invocationNum") != 0:
            return {}
        state["last_seen"] = time.time()
        if len(self.sessions) > MAX_SESSIONS:
            oldest = min(self.sessions, key=lambda name: self.sessions[name].get("last_seen", 0))
            if oldest != session_key:
                del self.sessions[oldest]
        output = {}
        copy = True
        if event == "SessionStart":
            state.pop("continuing", None)
            if not has_session_id or not state.get("started"):
                if has_session_id:
                    state["started"] = True
                else:
                    state.pop("turn", None)
                try:
                    self.log(label, session, "SESSION START", "")
                except (BridgeError, OSError, subprocess.SubprocessError) as error:
                    note_error(self.area, error)
                if not subagent:
                    output = start_context(config)
        elif event == "UserPromptSubmit":
            self.begin_turn(state)
            self.log(label, session, "USER", clean(data.get("prompt", ""), 1500))
        elif event == "PreInvocation":
            copy = False
            cont = state.pop("continuing", None)
            if "continuationActive" in data:
                continuing = bool(data["continuationActive"])
            else:
                prompt_hash = digest(data.get("lastUserInput", "").encode("utf-8"))
                continuing = (isinstance(cont, dict) and cont.get("hash") == prompt_hash
                              and time.time() - cont.get("at", 0) < 2.0)
            closed = state.pop("closed", False)
            if not continuing and (data.get("invocationNum") in (None, 0) or closed):
                self.begin_turn(state)
                if not subagent:
                    self.log(label, session, "USER", clean(data.get("lastUserInput", ""), 1500))
        elif event in ("PostToolUse", "PostToolUseFailure"):
            name, args = payload_tool(data)
            if "turn" in state and name.lower() not in NO_WRITE:
                state["turn"]["write"] = True
                handoff = digest(raw(self.handoff))
                if handoff != state["turn"]["handoff"]:
                    self.begin_turn(state)
            failure = clean(data.get("error") or data.get("error_details") or "", 200)
            self.log(label, session, "ACTION" if event == "PostToolUse" else "ACTION FAILED",
                     describe(name, args) + (" (" + failure + ")" if failure else ""))
        elif event in ("Interrupt", "StopFailure", "SessionEnd"):
            state.pop("turn", None)
            state.pop("continuing", None)
            if event == "SessionEnd":
                state.pop("started", None)
            else:
                self.log(label, session, "CUT OFF",
                         clean(data.get("error_details") or data.get("error") or data.get("reason") or event, 200))
        elif event == "Stop":
            turn = state.pop("turn", None)
            state.pop("continuing", None)
            state["closed"] = True
            termination = data.get("terminationReason")
            if termination in ANTIGRAVITY_CUTOFF:
                self.log(label, session, "CUT OFF", clean(termination, 80))
            else:
                reply = data.get("last_assistant_message")
                if reply:
                    self.log(label, session, "REPLY", clean(reply, 1500))
                continuing = data.get("stop_hook_active") or data.get("continuationActive")
                if (not subagent and not continuing and turn and turn["write"] and turn["baseline"]
                        and turn["handoff"] == digest(raw(self.handoff))):
                    after = self.take_snapshot()
                    if after and self.changed(turn["baseline"], after):
                        reason = ("Project files changed during this turn. Update HANDOFF.md if the current "
                                  "request permits project edits, then finish.")
                        self.log(label, session, "ENFORCE", reason)
                        output = {"decision": "continue" if config == "antigravity" else "block", "reason": reason}
                        if config == "antigravity":
                            state["continuing"] = {
                                "hash": digest(data.get("lastUserInput", "").encode("utf-8")),
                                "at": time.time(),
                            }
        try:
            if copy:
                self.copy(config, session, data, state, force=event in ("Stop", "SessionEnd", "Interrupt", "StopFailure"))
        except (BridgeError, OSError) as error:
            note_error(self.area, error)
        return output


def note_error(area, error, filename="errors.log", header=b""):
    try:
        target = checked(area / filename)
        old = raw(target) or b""
        if header and not old.startswith(header):
            return
        line = "[%s] %s: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), type(error).__name__, clean(error, 500))
        atomic(target, header + old[len(header):][-100_000:] + line.encode("utf-8", "replace"))
    except (BridgeError, OSError):
        pass


def recover_artifact(root, folder, area, state):
    pending = state.get("artifact_write")
    if pending is None:
        return
    target = checked(pending["path"])
    if not within(target, folder) or not within(folder, root) or target == folder or folder == root:
        raise BridgeError("Interrupted write points outside AgentBridge data")
    current = digest(raw(target))
    if current == pending["after"]:
        artifacts = state.setdefault("artifacts", {})
        if current is None:
            artifacts.pop(str(target), None)
        else:
            artifacts[str(target)] = current
            dirs = state.setdefault("dirs", [])
            for directory in pending.get("dirs", []):
                if within(directory, folder) and str(directory) not in dirs:
                    dirs.append(str(directory))
    elif current != pending["before"]:
        note_error(area, BridgeError("Kept a file changed after an interrupted recording: %s" % target))
    del state["artifact_write"]
    atomic(area / "runtime.json", json_bytes(state))


def note_machine_error(error):
    try:
        record = read_json(CORE / "receipt.json")
        header = diagnostic_header(record)
        if header and key(DIAGNOSTICS) in record.get("files", {}):
            note_error(CORE, error, DIAGNOSTICS.name, header)
    except (BridgeError, OSError, ValueError):
        pass


def run(root, area, receipt, config, label, data, expected, deadline=None):
    runtime = Runtime(root, area, receipt, deadline)
    before = json_bytes(runtime.state)
    try:
        return runtime.process(config, label, data, expected)
    except (BridgeError, OSError, ValueError, subprocess.SubprocessError) as error:
        note_error(area, error)
        return {}
    finally:
        if json_bytes(runtime.state) != before:
            try:
                runtime.save()
            except (BridgeError, OSError) as error:
                note_error(area, error)
