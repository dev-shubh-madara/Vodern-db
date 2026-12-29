"""Storage engine.

Every change is appended to one log file and synced to disk before it is
applied in memory. On start the log is replayed. A half written record at the
end (power cut, killed process) is cut off; damage anywhere else stops the
start so that nothing is silently thrown away.
"""
import json
import os
import re
import struct
import threading
import uuid
import zlib

HEADER = struct.Struct(">III")  # length, crc of length, crc of body
NAME = re.compile(r"^_?[A-Za-z][A-Za-z0-9_-]{0,63}$")


class Duplicate(ValueError):
    """A unique index already holds this value."""


class Corrupt(RuntimeError):
    """The log is damaged somewhere other than its last record."""


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def index_key(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def pack(ops):
    body = dumps(ops).encode("utf-8")
    size = struct.pack(">I", len(body))
    return HEADER.pack(len(body), zlib.crc32(size), zlib.crc32(body)) + body


def sync_dir(path):
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Database:
    def __init__(self, folder):
        self.folder = os.path.abspath(folder)
        os.makedirs(self.folder, exist_ok=True)
        self.path = os.path.join(self.folder, "vodern.log")
        self.lock = threading.RLock()
        self.data = {}      # collection -> {id: json text}
        self.indexes = {}   # collection -> {field: {"unique": bool, "map": {key: set(ids)}}}
        self.listeners = []
        self.broken = False
        self._lock_file = open(os.path.join(self.folder, "LOCK"), "a+")
        self._take_process_lock()
        try:
            self._replay()
            self.log = open(self.path, "ab")
        except BaseException:
            self._lock_file.close()
            raise

    def _take_process_lock(self):
        try:
            if os.name == "nt":
                import msvcrt
                self._lock_file.seek(0)
                msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock_file.close()
            raise RuntimeError("this data folder is already open by another process")

    def _replay(self):
        if not os.path.exists(self.path):
            return
        total = os.path.getsize(self.path)
        good = 0
        with open(self.path, "rb") as f:
            while True:
                head = f.read(HEADER.size)
                if len(head) < HEADER.size:
                    break
                length, size_crc, body_crc = HEADER.unpack(head)
                if zlib.crc32(head[:4]) != size_crc:
                    if not any(head) and not any(f.read()):
                        break
                    raise Corrupt(f"damaged record header at byte {good}")
                body = f.read(length)
                if len(body) < length:
                    break
                if zlib.crc32(body) != body_crc:
                    if f.tell() == total:
                        break
                    raise Corrupt(f"damaged record at byte {good}")
                for op in json.loads(body):
                    self._apply(op)
                good = f.tell()
        if good < total:
            with open(self.path, "r+b") as f:
                f.truncate(good)
                os.fsync(f.fileno())

    # ---- applying changes in memory

    def _unindex(self, coll, doc_id):
        old = self.data.get(coll, {}).get(doc_id)
        if old is None:
            return
        doc = json.loads(old)
        for field, index in self.indexes.get(coll, {}).items():
            if field in doc:
                key = index_key(doc[field])
                ids = index["map"].get(key)
                if ids:
                    ids.discard(doc_id)
                    if not ids:
                        del index["map"][key]

    def _apply(self, op):
        kind, coll = op[0], op[1]
        if kind == "put":
            doc_id, doc = op[2], op[3]
            self._unindex(coll, doc_id)
            self.data.setdefault(coll, {})[doc_id] = dumps(doc)
            for field, index in self.indexes.get(coll, {}).items():
                if field in doc:
                    index["map"].setdefault(index_key(doc[field]), set()).add(doc_id)
        elif kind == "del":
            self._unindex(coll, op[2])
            self.data.get(coll, {}).pop(op[2], None)
        elif kind == "index":
            field, unique = op[2], op[3]
            index = {"unique": unique, "map": {}}
            for doc_id, text in self.data.get(coll, {}).items():
                doc = json.loads(text)
                if field in doc:
                    index["map"].setdefault(index_key(doc[field]), set()).add(doc_id)
            self.indexes.setdefault(coll, {})[field] = index

    def _commit(self, ops):
        """Write ops to disk, then apply them. Caller holds the lock."""
        if self.broken:
            raise RuntimeError("database stopped after a disk error; restart it")
        record = pack(ops)
        start = self.log.tell()
        try:
            self.log.write(record)
            self.log.flush()
            os.fsync(self.log.fileno())
        except OSError:
            self.broken = True
            try:
                os.truncate(self.path, start)
            except OSError:
                pass
            raise
        for op in ops:
            self._apply(op)
        for listener in list(self.listeners):
            for op in ops:
                if op[0] in ("put", "del"):
                    listener(op[0], op[1], op[2])

    def _check_unique(self, coll, doc_id, doc):
        for field, index in self.indexes.get(coll, {}).items():
            if index["unique"] and field in doc:
                others = index["map"].get(index_key(doc[field]), set()) - {doc_id}
                if others:
                    raise Duplicate(f"{field} already exists")

    # ---- public API

    @staticmethod
    def check_name(name):
        if not isinstance(name, str) or not NAME.match(name):
            raise ValueError("bad name: use letters, numbers, _ or -, starting with a letter")

    def _put(self, coll, doc_id, doc):
        doc = dict(doc, id=doc_id)
        doc = json.loads(dumps(doc))
        self._check_unique(coll, doc_id, doc)
        self._commit([["put", coll, doc_id, doc]])
        return doc

    def insert(self, coll, doc):
        self.check_name(coll)
        if not isinstance(doc, dict):
            raise ValueError("a document must be a JSON object")
        doc_id = doc.get("id", uuid.uuid4().hex)
        self.check_id(doc_id)
        with self.lock:
            if doc_id in self.data.get(coll, {}):
                raise Duplicate("id already exists")
            return self._put(coll, doc_id, doc)

    @staticmethod
    def check_id(doc_id):
        if not isinstance(doc_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", doc_id):
            raise ValueError("bad id")

    def get(self, coll, doc_id):
        with self.lock:
            text = self.data.get(coll, {}).get(doc_id)
        return None if text is None else json.loads(text)

    def update(self, coll, doc_id, changes, replace=False):
        if not isinstance(changes, dict):
            raise ValueError("a document must be a JSON object")
        with self.lock:
            old = self.get(coll, doc_id)
            if old is None:
                return None
            return self._put(coll, doc_id, changes if replace else {**old, **changes})

    def delete(self, coll, doc_id):
        with self.lock:
            if doc_id not in self.data.get(coll, {}):
                return False
            self._commit([["del", coll, doc_id]])
            return True

    def find(self, coll, where=None, limit=100, offset=0):
        where = where or {}
        if not isinstance(where, dict):
            raise ValueError("where must be a JSON object")
        wanted = {k: index_key(v) for k, v in where.items()}
        out, skipped = [], 0
        with self.lock:
            docs = self.data.get(coll, {})
            ids = None
            for field, key in wanted.items():
                index = self.indexes.get(coll, {}).get(field)
                if index:
                    ids = sorted(index["map"].get(key, ()))
                    break
            for doc_id in (docs if ids is None else ids):
                if len(out) >= limit:
                    break
                doc = json.loads(docs[doc_id])
                if all(k in doc and index_key(doc[k]) == v for k, v in wanted.items()):
                    if skipped < offset:
                        skipped += 1
                    else:
                        out.append(doc)
        return out

    def create_index(self, coll, field, unique=False):
        self.check_name(coll)
        if not isinstance(field, str) or not field:
            raise ValueError("field is required")
        with self.lock:
            existing = self.indexes.get(coll, {}).get(field)
            if existing and existing["unique"] == unique:
                return
            if unique:
                seen = set()
                for text in self.data.get(coll, {}).values():
                    doc = json.loads(text)
                    if field in doc:
                        key = index_key(doc[field])
                        if key in seen:
                            raise Duplicate(f"{field} has repeated values already")
                        seen.add(key)
            self._commit([["index", coll, field, bool(unique)]])

    def counts(self):
        with self.lock:
            return {name: len(docs) for name, docs in self.data.items()}

    def dump(self, path):
        """Write the current state as a fresh, compact log file."""
        with self.lock, open(path, "wb") as f:
            for coll, fields in self.indexes.items():
                for field, index in fields.items():
                    f.write(pack([["index", coll, field, index["unique"]]]))
            for coll, docs in self.data.items():
                for doc_id, text in docs.items():
                    f.write(pack([["put", coll, doc_id, json.loads(text)]]))
            f.flush()
            os.fsync(f.fileno())

    def compact(self):
        """Drop old versions from the log."""
        with self.lock:
            temp = self.path + ".new"
            self.dump(temp)
            self.log.close()
            try:
                os.replace(temp, self.path)
                sync_dir(self.folder)
            finally:
                self.log = open(self.path, "ab")

    def close(self):
        with self.lock:
            self.log.close()
            self._lock_file.close()
