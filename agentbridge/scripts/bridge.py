"""Shared filesystem, locking and hook protocol helpers (Python 3.8+)."""
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlparse
import zlib


NAME = "agentbridge"
HOME = Path.home()
CORE = HOME / ".agentbridge"
REGISTRY = CORE / "install-record.json"
DIAGNOSTICS = CORE / "agentbridge-errors.log"
NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}
TOOLS = (("Claude Code", "claude"), ("Codex", "codex"), ("Copilot", "copilot"),
         ("Antigravity", "antigravity"))
EVENTS = {
    "claude": ("SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop", "StopFailure", "SessionEnd"),
    "codex": ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "Interrupt", "SessionEnd"),
    "copilot": ("sessionStart", "userPromptSubmitted", "postToolUse", "postToolUseFailure", "agentStop",
                "errorOccurred", "sessionEnd"),
    "antigravity": ("SessionStart", "PreInvocation", "PostToolUse", "Stop"),
}
EVENT_ALIASES = {
    "sessionStart": "SessionStart", "userPromptSubmitted": "UserPromptSubmit", "postToolUse": "PostToolUse",
    "postToolUseFailure": "PostToolUseFailure", "agentStop": "Stop", "errorOccurred": "StopFailure",
    "sessionEnd": "SessionEnd",
}
INSTALL_ID = "agentbridge-managed-hook-v2"
HOOK_MODULES = ("bridge", "hook_config", "receipt", "record", "global_hook")


class BridgeError(Exception):
    """An operation refused to change files because its assumptions no longer hold."""


def path(value):
    return Path(os.path.abspath(os.fspath(value)))


def key(value):
    return os.path.normcase(str(path(value)))


def within(value, root):
    try:
        return os.path.commonpath([key(value), key(root)]) == key(root)
    except ValueError:
        return False


def _is_unsafe_reparse(info):
    attrs = getattr(info, "st_file_attributes", 0)
    if not (attrs & 0x400):
        return False
    # Only reject name-surrogate reparse points (symlinks, junctions, mount points: bit 29)
    # or untagged/mocked reparse points. Allow Windows Cloud Files (OneDrive), Dedup, CompactOS.
    tag = getattr(info, "st_reparse_tag", None)
    return tag is None or tag == 0 or bool(tag & 0x20000000)


def trusted_folders():
    """Folders whose links only the user or an administrator can make: the home folder, the folders
    above it and the user-level tool folders. A moved profile or a linked tool folder is accepted."""
    folders = [HOME, *HOME.parents, CORE, HOME / ".agents", HOME / ".gemini"]
    for variable, default in (("CLAUDE_CONFIG_DIR", ".claude"), ("CODEX_HOME", ".codex"), ("COPILOT_HOME", ".copilot")):
        folders.append(os.environ.get(variable) or HOME / default)
    return {key(folder) for folder in folders}


def checked(value):
    """Reject links and name-surrogate Windows reparse points, including linked ancestors.
    Project folders and files are always checked; trusted_folders() lists the exceptions."""
    target = path(value)
    trusted = trusted_folders()
    for component in (*reversed(target.parents), target):
        if key(component) in trusted or (sys.platform == "darwin" and str(component) in ("/tmp", "/var", "/etc")):
            continue
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if component.is_symlink() or _is_unsafe_reparse(info):
            raise BridgeError("Refusing to follow a link or reparse point: %s" % component)
    return target


def existing(root, relative):
    """Resolve every component using its actual spelling, refusing ambiguous casing."""
    location = checked(root)
    for part in Path(relative).parts:
        if part in (".", "..") or Path(part).anchor:
            raise BridgeError("Invalid relative path: %s" % relative)
        if location.is_dir():
            matches = [entry for entry in location.iterdir() if entry.name.casefold() == part.casefold()]
            if len(matches) > 1:
                raise BridgeError("Ambiguous spelling for %s in %s" % (part, location))
            if matches:
                part = matches[0].name
        location = checked(location / part)
    return location


def vendor_path(root, relative):
    """Keep the on-disk spelling only when the provider's literal path can resolve it."""
    location = checked(root)
    for part in Path(relative).parts:
        if part in (".", "..") or Path(part).anchor:
            raise BridgeError("Invalid relative path: %s" % relative)
        target = checked(location / part)
        if target.exists():
            for entry in location.iterdir():
                if entry.name == part:
                    break
            else:
                entry = next((item for item in location.iterdir()
                              if item.name.casefold() == part.casefold() and item.samefile(target)), target)
            target = checked(entry)
        location = target
    return location


def raw(value):
    target = checked(value)
    try:
        if target.exists() and not target.is_file():
            raise BridgeError("Expected a regular file: %s" % target)
        return target.read_bytes()
    except FileNotFoundError:
        return None


def atomic(value, data):
    target = checked(value)
    if data is None:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return
    handle, name = tempfile.mkstemp(prefix=".agentbridge-", dir=str(target.parent))
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if target.exists():
            os.chmod(name, target.stat().st_mode & 0o777)
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def encode(data):
    return base64.b64encode(data).decode("ascii") if data is not None else None


def decode(data):
    return base64.b64decode(data, validate=True) if data is not None else None


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def json_bytes(data):
    return (json.dumps(data, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


def json_object(data, description):
    try:
        result = json.loads(data.decode("utf-8-sig")) if data and data.strip() else {}
        if not isinstance(result, dict):
            raise ValueError("expected an object")
        return result
    except (UnicodeError, ValueError) as error:
        raise BridgeError("Invalid JSON in %s: %s" % (description, error)) from error


def read_json(value):
    return json_object(raw(value), value)


def diagnostic_header(record):
    identifier = record.get("diagnostics")
    return ("AgentBridge diagnostics %s\n" % identifier).encode("ascii") if identifier else b""


@contextlib.contextmanager
def lock(value, timeout=8):
    target = checked(value)
    with target.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            def acquire():
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(stream, fcntl.LOCK_UN)

        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise BridgeError("AgentBridge is busy: %s" % target)
                time.sleep(0.05)
        try:
            yield
        finally:
            release()


def identity(root):
    info = checked(root).stat()
    return [info.st_dev, info.st_ino]


def registration(root):
    return {"path": str(path(root)), "identity": identity(root)}


def registered(root, entry):
    return (isinstance(entry, dict) and isinstance(entry.get("path"), str)
            and key(entry["path"]) == key(root) and identity(root) == entry.get("identity"))


def project_area(root):
    project_id = hashlib.sha256(key(root).encode("utf-8")).hexdigest()
    return CORE / "projects" / project_id


def to_path(value):
    if not isinstance(value, str) or not value:
        return None
    if value.lower().startswith("file:"):
        parts = urlparse(value)
        value = unquote(parts.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", value):
            value = value[1:]
        if parts.netloc and parts.netloc.lower() != "localhost":
            value = "//" + parts.netloc + value
    return path(value) if os.path.isabs(value) else None


def protected(root):
    return any((folder / ".no-handoff").exists() for folder in (root, *root.parents))


def is_git_root(folder):
    marker = folder / ".git"
    return marker.is_dir() or marker.is_file()


def git_root(folder):
    folder = path(folder)
    for candidate in (folder, *folder.parents):
        if is_git_root(candidate):
            return candidate
    return None


def git_run(root, *args, timeout=6):
    # On Windows the normal executable search also considers the working directory.
    name = "git.exe" if os.name == "nt" else "git"
    command = next((Path(folder) / name for folder in os.environ.get("PATH", "").split(os.pathsep)
                    if os.path.isabs(folder) and key(folder) != key(root)
                    and (root == root.parent or not within(folder, root))
                    and (Path(folder) / name).is_file()), None)
    if command is None:
        raise BridgeError("Git was not found outside the project")
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run([str(command), "-c", "core.fsmonitor=false", "-C", str(root), *args],
                          capture_output=True, timeout=timeout, env=env, **NO_WINDOW)


def _store_alias(exe):
    if os.name != "nt":
        return None
    parts = [part.lower() for part in exe.parts]
    if "windowsapps" not in parts or "program files" not in parts:
        return None
    aliases = Path(os.environ.get("LOCALAPPDATA") or HOME / "AppData" / "Local") / "Microsoft" / "WindowsApps"
    versioned = "python%d.%d.exe" % sys.version_info[:2]
    for name in (versioned, "python.exe", "python3.exe"):
        candidate = aliases / name
        if candidate.exists():
            return candidate
    return None


def _to_console_exe(exe):
    match = re.fullmatch(r"pythonw(\d+(?:\.\d+)?)?\.exe", exe.name, re.I)
    if match:
        return exe.with_name("python%s.exe" % (match.group(1) or ""))
    return exe


def console_python():
    exe = Path(sys.executable)
    if sys.prefix != sys.base_prefix:
        base = getattr(sys, "_base_executable", None)
        if base:
            candidate = _to_console_exe(Path(base))
            if candidate.exists() and not candidate.is_dir():
                exe = candidate
    exe = _to_console_exe(exe)
    alias = _store_alias(exe)
    if alias is not None:
        return str(alias)
    if not exe.exists() or exe.is_dir():
        raise BridgeError("Python's console interpreter is missing: %s" % exe)
    return str(exe)


def command_args(command):
    if os.name == "nt":
        return subprocess.list2cmdline(command)
    return " ".join(shlex.quote(arg) for arg in command)


def _windows_short_path(value):
    if os.name != "nt":
        return value
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(value), buf, len(buf))
        if 0 < length < len(buf):
            return buf.value
    except (AttributeError, OSError):
        pass
    return str(value)


def _direct_windows_exe(python):
    candidate = Path(python).as_posix()
    unsafe = set(" \t&|<>^%\"'`$;()[]!{},=#@*?")
    if not any(ch in unsafe for ch in candidate):
        return candidate
    short = Path(_windows_short_path(python)).as_posix()
    if not any(ch in unsafe for ch in short):
        return short
    return None


# The bootstrap checks every folder on the way to the hook with the rule checked() uses, trusting the
# home folder, the folders above it and ~/.agentbridge. Comparing the path with its resolved form
# would also reject mapped drive letters and short 8.3 names.
HOOK_BOOTSTRAP = """\
import hashlib, json, os, pathlib, stat, sys, types

m = json.loads(base64.urlsafe_b64decode(sys.argv.pop(1)))
p = pathlib.Path(m['p'])
files = m['f']
if p.name != 'global_hook.py' or not p.is_absolute() or '..' in p.parts:
    raise ValueError('Unexpected hook entry point')
def linked(info):
    tag = getattr(info, 'st_reparse_tag', None)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400
                                               and (not tag or tag & 0x20000000))
directory = p.parent
home = pathlib.Path(os.path.abspath(pathlib.Path.home()))
trusted = {os.path.normcase(str(folder)) for folder in (home, *home.parents, home / '.agentbridge')}
for component in (*reversed(directory.parents), directory):
    if os.path.normcase(str(component)) in trusted or (
            sys.platform == 'darwin' and str(component) in ('/tmp', '/var', '/etc')):
        continue
    if linked(os.lstat(component)):
        raise ValueError('Hook directory is redirected')
modules = ('bridge', 'hook_config', 'receipt', 'record', 'global_hook')
approved = {}
for name in modules:
    file = directory / (name + '.py')
    info = os.lstat(file)
    if linked(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError('Hook module is redirected')
    source = file.read_bytes()
    if files is not None and hashlib.sha256(source).hexdigest() != files.get(file.name):
        raise ValueError('Hook module changed')
    approved[name] = (file, source)
for name, (file, source) in approved.items():
    module = types.ModuleType(name)
    module.__file__ = str(file)
    exec(compile(source, str(file), 'exec'), module.__dict__)
    sys.modules[name] = module
sys.modules['global_hook'].main()
"""


def runtime_command(python, script, config, event, checks=None):
    # The isolated interpreter keeps its normal import path. Load only the named
    # modules from the bytes just verified, without adding the checkout to sys.path.
    approved = None if checks is None else {name + ".py": checks.get(name + ".py") for name in HOOK_MODULES}
    manifest = json.dumps({"p": str(script), "f": approved}, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(manifest).decode("ascii")
    # Compress the fixed program to leave room for the manifest within Windows shell limits.
    failure_safe = "try:\n" + "\n".join("    " + line for line in HOOK_BOOTSTRAP.splitlines())
    failure_safe += "\nexcept Exception:\n    print('{}')"
    bootstrap = base64.b64encode(zlib.compress(failure_safe.encode("ascii"))).decode("ascii")
    code = "import base64,zlib;exec(zlib.decompress(base64.b64decode('" + bootstrap + "')))"
    return [python, "-I", "-S", "-B", "-c", code, encoded, config, event]


def windows_command(args):
    """Fallback Windows wrapper when Python's path cannot be invoked unquoted across shells."""
    quote = lambda value: "'" + value.replace("'", "''") + "'"
    script = (
        "$ErrorActionPreference='Stop';try{"
        "$p=New-Object System.Diagnostics.ProcessStartInfo;"
        "$p.FileName=" + quote(args[0]) + ";"
        "$p.Arguments=" + quote(subprocess.list2cmdline(args[1:])) + ";"
        "$p.UseShellExecute=$false;$p.CreateNoWindow=$true;"
        "$p.RedirectStandardInput=$true;$p.RedirectStandardOutput=$true;"
        "$a=[System.Diagnostics.Process]::Start($p);"
        "$out=$a.StandardOutput.ReadToEndAsync();"
        "try{[Console]::OpenStandardInput().CopyTo($a.StandardInput.BaseStream)}"
        "finally{$a.StandardInput.Close()};"
        "$a.WaitForExit();if($a.ExitCode -eq 0 -and $out.Result.Trim()){[Console]::Write($out.Result)}"
        "else{[Console]::Write('{}')}}catch{[Console]::Write('{}')};exit 0"
    )
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    shell = (Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" /
             "WindowsPowerShell" / "v1.0" / "powershell.exe").as_posix()
    if " " in shell:
        raise BridgeError("Cannot safely invoke Windows PowerShell at %s" % shell)
    return shell + " -NoProfile -NonInteractive -EncodedCommand " + encoded


def owns_command(command, config=None):
    if not isinstance(command, str):
        return False
    if " -EncodedCommand " in command:
        try:
            command = base64.b64decode(command.rsplit(" -EncodedCommand ", 1)[1], validate=True).decode("utf-16le")
        except (UnicodeError, ValueError):
            return False
    bootstrap = "runpy.run_path(str(p),run_name=" in command or "exec(zlib.decompress(" in command
    return (bootstrap and "-I -S -B -c " in command and INSTALL_ID in command
            and (config is None or (" " + config + " ") in command))


def hook_timeout(config, event):
    """Seconds a tool allows each AgentBridge hook. Codex caps its teardown hooks at 3."""
    return 3 if (config == "codex" and event in ("Interrupt", "SessionEnd")) else 12


def handler(python, script, config, event, checks=None):
    # The stable receipt marker is a separate argv value, never interpreted by a shell.
    args = runtime_command(python, script, config, event, checks)
    args.append(INSTALL_ID)
    if os.name == "nt":
        direct = _direct_windows_exe(args[0])
        if direct is not None:
            # Direct Python invocation works identically in cmd, PowerShell, and Git Bash
            # without PowerShell CLR startup overhead (~3x faster per tool call).
            command = direct + ' -I -S -B -c "' + args[5] + '" ' + " ".join(args[6:])
        else:
            command = windows_command(args)
    else:
        command = command_args(args) + " || printf '{}'"
    return {"type": "command", "command": command,
            "timeoutSec" if config == "copilot" else "timeout": hook_timeout(config, event)}


def hook_groups(python, script, config, checks=None):
    groups = {}
    for event in EVENTS[config]:
        entry = handler(python, script, config, event, checks)
        if config == "copilot" or (config == "antigravity" and event != "PostToolUse"):
            groups[event] = [entry]
        else:
            group = {"hooks": [entry]}
            if event in ("PostToolUse", "PostToolUseFailure"):
                group["matcher"] = ".*" if config == "codex" else "*"
            groups[event] = [group]
    return groups


def handlers(entries):
    for entry in entries:
        if not isinstance(entry, dict):
            raise BridgeError("Expected a hook object")
        if "hooks" in entry:
            if not isinstance(entry["hooks"], list):
                raise BridgeError("Expected a list of hook handlers")
            yield from handlers(entry["hooks"])
        else:
            yield entry
