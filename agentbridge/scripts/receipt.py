"""Track exact originals and recover interrupted filesystem transactions."""
from pathlib import Path
import sys
from uuid import uuid4

from bridge import BridgeError, atomic, checked, decode, digest, encode, json_bytes, json_object, key, raw, read_json


VERSION = 2
ORIGINAL_UNSET = object()


def missing_dirs(folder):
    folder = checked(folder)
    requested = folder
    missing = []
    while not folder.exists():
        if folder.parent == folder:  # the root of a drive or network share that is not connected
            raise BridgeError("The drive or share for %s is not available" % requested)
        missing.append(str(folder))
        folder = folder.parent
    if not folder.is_dir():
        raise BridgeError("Expected a directory: %s" % folder)
    return list(reversed(missing))


def remove_dirs(dirs, keep=()):
    keep = {key(folder) for folder in keep}
    for folder in sorted(set(dirs), key=lambda item: len(Path(item).parts), reverse=True):
        if key(folder) in keep:
            continue
        try:
            checked(folder).rmdir()
        except OSError:
            pass  # user content or an open handle can keep a directory in place


class Plan:
    def __init__(self, ledger, validate=checked, created=(), project=None):
        self.ledger = checked(ledger)
        self.pending = self.ledger.with_suffix(".pending.json")
        self.progress = self.ledger.with_suffix(".progress.json")
        self.validate = validate
        self.created = list(created)
        self.changes = {}
        self.retained = []
        self.project = project
        self.verify_project(raw(self.ledger))
        self.recover()
        self.original_ledger = raw(self.ledger)
        self.record = read_json(self.ledger) if self.original_ledger is not None else {
            "version": VERSION, "files": {}, "dirs": [],
        }
        try:
            valid = (self.record.get("version") == VERSION and isinstance(self.record.get("files"), dict)
                     and isinstance(self.record.setdefault("dirs", []), list))
            if valid:
                for entry in self.record["files"].values():
                    self.validate(entry["path"])
                    decode(entry["original"])
                    valid = valid and "installed" in entry
                for folder in self.record["dirs"]:
                    self.validate(folder)
        except (KeyError, TypeError, AttributeError, ValueError):  # a damaged entry, not a link refusal
            valid = False
        if not valid:
            raise BridgeError("Ownership receipt has an unsupported format: %s" % self.ledger)

    def verify_project(self, contents):
        if self.project is not None and contents is not None:
            recorded = json_object(contents, self.ledger).get("project")
            if (not isinstance(recorded, dict) or not isinstance(recorded.get("path"), str)
                    or key(recorded["path"]) != key(self.project["path"])
                    or recorded.get("identity") != self.project["identity"]):
                raise BridgeError("The recorded project folder was replaced. Its files are left alone.")

    def entry(self, target):
        return self.record["files"].get(key(target))

    def add(self, target, contents, edit_existing=False, original=ORIGINAL_UNSET, expected=ORIGINAL_UNSET):
        target = self.validate(target)
        current = raw(target)
        if expected is not ORIGINAL_UNSET and current != expected:
            raise BridgeError("File changed during the operation: %s" % target)
        entry = self.entry(target)
        if not edit_existing and current is not None:
            if entry is None or digest(current) != entry["installed"]:
                raise BridgeError("Existing or modified file is left alone: %s" % target)
        if current == contents and entry is None and original is ORIGINAL_UNSET:
            return
        if entry is None:
            entry = {"path": str(target), "original": encode(current if original is ORIGINAL_UNSET else original)}
            self.record["files"][key(target)] = entry
        elif original is not ORIGINAL_UNSET:
            entry["original"] = encode(original)
        entry["installed"] = digest(contents)
        if contents is not None:
            self.created.extend(missing_dirs(target.parent))
        if current != contents:
            self.changes[str(target)] = [encode(current), encode(contents)]

    def remove(self, target, clean=None, keep_original=False):
        target = self.validate(target)
        entry = self.entry(target)
        if entry is None:
            return
        original = decode(entry["original"])
        current = raw(target)
        if digest(current) == entry["installed"]:
            result = original
        elif clean is not None and current is not None:
            result = clean(current, original)
        else:
            if current is not None or (keep_original and original is not None):
                self.retained.append(str(target))
            result = current
        if current != result:
            self.changes[str(target)] = [encode(current), encode(result)]
        del self.record["files"][key(target)]

    def recover(self, applied=None, made_dirs=None):
        if raw(self.pending) is None:
            return
        transaction = read_json(self.pending)
        before, after = (decode(value) for value in transaction["ledger"])
        self.verify_project(before)
        self.verify_project(after)
        current = raw(self.ledger)
        self.verify_project(current)
        if current == after:  # the commit reached the ledger write
            self.clear_pending(transaction)
            if transaction.get("tombstone"):
                atomic(self.ledger, None)
            return
        if current != before:
            raise BridgeError("Ownership receipt changed during an interrupted operation: %s" % self.ledger)
        saved = read_json(self.progress) if transaction.get("id") else {}
        if transaction.get("id") != saved.get("id"):
            saved = {}
        files = transaction["files"]
        proven = set(saved.get("files", [])) if applied is None else applied
        uncertain = set(files) if "id" not in transaction else {saved.get("in_flight")}
        for filename in (uncertain & files.keys()) - proven:
            if raw(self.validate(filename)) != decode(files[filename][0]):
                print("WARNING: Could not verify a write to %s. Kept the file as found." % filename, file=sys.stderr)
        failures = []
        for filename, values in reversed(list(files.items())):
            if filename not in proven:
                continue
            try:
                target = self.validate(filename)
                old, new = (decode(value) for value in values)
                current = raw(target)
                if current == old:
                    continue
                if current != new:
                    print("WARNING: Kept a file changed during the interrupted operation: %s" % target,
                          file=sys.stderr)
                    continue
                atomic(target, old)
            except (BridgeError, OSError) as error:
                failures.append(str(error))
        if failures:
            raise BridgeError("Could not finish transaction recovery: %s" % "; ".join(failures))
        dirs = saved.get("dirs", []) if made_dirs is None else made_dirs
        remove_dirs([str(self.validate(folder)) for folder in dirs], keep=[self.ledger.parent])
        self.clear_pending(transaction)

    def clear_pending(self, transaction):
        if transaction.get("id") and read_json(self.progress).get("id") == transaction["id"]:
            atomic(self.progress, None)
        atomic(self.pending, None)

    def commit(self, remove_ledger=False):
        self.record["dirs"] = list(dict.fromkeys(self.record["dirs"] + self.created))
        after = None if remove_ledger else json_bytes(self.record)
        if not self.changes and after == self.original_ledger:
            return
        tombstone = remove_ledger and after == self.original_ledger
        if after == self.original_ledger:
            # Give recovery an unambiguous commit point even for an otherwise identical reinstall.
            self.record["generation"] = self.record.get("generation", 0) + 1
            after = json_bytes(self.record)
        payload = {"id": uuid4().hex, "ledger": [encode(self.original_ledger), encode(after)], "tombstone": tombstone,
                   "dirs": list(dict.fromkeys(self.created)), "files": self.changes}
        for filename, (before, _) in self.changes.items():
            if raw(self.validate(filename)) != decode(before):
                raise BridgeError("File changed during the operation: %s" % filename)
        if raw(self.ledger) != self.original_ledger:
            raise BridgeError("Ownership receipt changed during the operation: %s" % self.ledger)
        if raw(self.progress) is not None:
            raise BridgeError("Unexpected transaction progress file: %s" % self.progress)
        atomic(self.pending, json_bytes(payload))
        progress = {"id": payload["id"], "files": [], "dirs": [], "in_flight": None}
        try:
            for folder in payload["dirs"]:
                self.validate(folder).mkdir()
                progress["dirs"].append(folder)
                atomic(self.progress, json_bytes(progress))
            for filename, (before, new) in self.changes.items():
                target = self.validate(filename)
                if raw(target) != decode(before):
                    raise BridgeError("File changed during the operation: %s" % target)
                progress["in_flight"] = filename
                atomic(self.progress, json_bytes(progress))
                atomic(target, decode(new))
                progress["files"].append(filename)
                progress["in_flight"] = None
                atomic(self.progress, json_bytes(progress))
            if raw(self.ledger) != self.original_ledger:
                raise BridgeError("Ownership receipt changed during the operation: %s" % self.ledger)
            atomic(self.ledger, after)
        except (BridgeError, OSError):
            self.recover(applied=set(progress["files"]), made_dirs=progress["dirs"])
            raise
        self.clear_pending(payload)
        if tombstone:
            atomic(self.ledger, None)
