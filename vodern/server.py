"""HTTP API."""
import json
import os
import queue
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from .auth import Auth, TooMany, ROLES
from .backup import make_backup
from .engine import Database, Duplicate

MAX_JSON = 1024 * 1024
MAX_FILE = 25 * 1024 * 1024
MAX_LIVE = 100
DASHBOARD = os.path.join(os.path.dirname(__file__), "dashboard.html")


class Fail(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, db):
        self.db = db
        self.auth = Auth(db)
        self.files = os.path.join(db.folder, "files")
        os.makedirs(self.files, exist_ok=True)
        self.live = []
        self.live_lock = threading.Lock()
        self.stopping = threading.Event()
        db.listeners.append(self.publish)
        super().__init__(address, Handler)

    def publish(self, kind, coll, doc_id):
        if coll.startswith("_"):
            return
        with self.live_lock:
            for wanted, box in list(self.live):
                if wanted in ("", coll):
                    try:
                        box.put_nowait({"type": kind, "collection": coll, "id": doc_id})
                    except queue.Full:  # reader is too slow, drop it
                        self.live.remove((wanted, box))

    def shutdown(self):
        self.stopping.set()
        super().shutdown()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 30

    def log_message(self, *args):
        pass

    def send(self, status, body, kind="application/json", extra=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit):
        length = self.headers.get("Content-Length", "0")
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,12}", length):
            raise Fail(400, "send a plain Content-Length")
        if int(length) > limit:
            raise Fail(413, "too large")
        data = self.rfile.read(int(length))
        self.consumed = True
        return data

    def json_body(self):
        try:
            value = json.loads(self.body(MAX_JSON) or b"{}")
        except (ValueError, RecursionError):
            raise Fail(400, "body is not valid JSON")
        if not isinstance(value, dict):
            raise Fail(400, "body must be a JSON object")
        return value

    def need(self, role):
        secret = self.headers.get("Authorization", "").removeprefix("Bearer ")
        key = self.server.auth.use_key(secret)
        if key is None:
            raise Fail(401, "missing or wrong API key")
        if ROLES.index(key["role"]) < ROLES.index(role):
            raise Fail(403, f"this needs a {role} key")

    def handle_any(self):
        self.consumed = False
        try:
            self.route()
        except Fail as e:
            self.error(e.status, str(e))
        except TooMany as e:
            self.error(429, str(e))
        except Duplicate as e:
            self.error(409, str(e))
        except (ValueError, RecursionError) as e:
            self.error(400, str(e))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            print("server error:", repr(e))
            self.error(500, "server error")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

    def error(self, status, message):
        # an unread body would be mistaken for the next request
        pending = self.headers.get("Content-Length", "0") != "0"
        if (pending and not self.consumed) or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        self.send(status, {"error": message})

    def route(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = [unquote(p) for p in url.path.split("/") if p]
        method, db, auth = self.command, self.server.db, self.server.auth

        if method == "GET" and not parts:
            with open(DASHBOARD, "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8",
                                 {"X-Frame-Options": "DENY"})
        if method == "GET" and parts == ["health"]:
            return self.send(200, {"ok": not db.broken})
        if not parts or parts[0] != "api" or len(parts) < 2:
            raise Fail(404, "not found")
        area, rest = parts[1], parts[2:]

        if area == "data" and len(rest) in (1, 2):
            coll = rest[0]
            if coll.startswith("_"):
                raise Fail(403, "that collection is private")
            self.need("read" if method == "GET" else "write")
            if len(rest) == 1 and method == "GET":
                limit = min(max(int(query.get("limit", 100)), 0), 1000)
                offset = max(int(query.get("offset", 0)), 0)
                where = json.loads(query.get("where", "{}"))
                return self.send(200, db.find(coll, where, limit, offset))
            if len(rest) == 1 and method == "POST":
                return self.send(201, db.insert(coll, self.json_body()))
            if len(rest) == 2:
                doc_id = rest[1]
                if method == "GET":
                    doc = db.get(coll, doc_id)
                elif method in ("PATCH", "PUT"):
                    doc = db.update(coll, doc_id, self.json_body(), replace=method == "PUT")
                elif method == "DELETE":
                    doc = {"deleted": True} if db.delete(coll, doc_id) else None
                else:
                    raise Fail(405, "method not allowed")
                if doc is None:
                    raise Fail(404, "no such document")
                return self.send(200, doc)

        if area == "collections" and method == "GET" and not rest:
            self.need("read")
            return self.send(200, {k: v for k, v in db.counts().items() if not k.startswith("_")})

        if area == "indexes" and method == "POST" and not rest:
            self.need("admin")
            body = self.json_body()
            coll = body.get("collection", "")
            db.check_name(coll)
            if coll.startswith("_"):
                raise Fail(403, "that collection is private")
            db.create_index(coll, body.get("field"), body.get("unique") is True)
            return self.send(201, {"ok": True})

        if area == "users" and len(rest) == 1:
            # called by your website's backend with a write key
            self.need("write")
            action = rest[0]
            token = self.headers.get("X-Session", "")
            if action == "signup" and method == "POST":
                body = self.json_body()
                return self.send(201, auth.signup(body.get("email"), body.get("password")))
            if action == "login" and method == "POST":
                body = self.json_body()
                session = auth.login(body.get("email"), body.get("password"))
                if session is None:
                    raise Fail(401, "wrong email or password")
                return self.send(200, {"session": session})
            if action == "me" and method == "GET":
                user = auth.session_user(token)
                if user is None:
                    raise Fail(401, "not signed in")
                return self.send(200, user)
            if action == "logout" and method == "POST":
                return self.send(200, {"ok": auth.logout(token)})

        if area == "keys":
            self.need("admin")
            if method == "GET" and not rest:
                return self.send(200, db.find("_keys", limit=1000))
            if method == "POST" and not rest:
                body = self.json_body()
                secret, row = auth.new_key(body.get("name", ""), body.get("role", "read"),
                                           body.get("daily_limit", 0))
                return self.send(201, {**row, "key": secret})
            if method == "DELETE" and len(rest) == 1:
                if not db.delete("_keys", rest[0]):
                    raise Fail(404, "no such key")
                return self.send(200, {"deleted": True})

        if area == "files":
            return self.files(method, rest, query)

        if area == "backup" and method == "POST" and not rest:
            self.need("admin")
            return self.send(201, {"backup": os.path.basename(make_backup(db))})

        if area == "compact" and method == "POST" and not rest:
            self.need("admin")
            db.compact()
            return self.send(200, {"ok": True})

        if area == "live" and method == "GET" and not rest:
            self.need("read")
            return self.stream(query.get("collection", ""))

        raise Fail(404, "not found")

    def files(self, method, rest, query):
        db = self.server.db
        if method == "POST" and not rest:
            self.need("write")
            data = self.body(MAX_FILE)
            file_id = uuid.uuid4().hex
            path = os.path.join(self.server.files, file_id)
            with db.lock:
                with open(path, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                row = db.insert("_files", {"id": file_id, "size": len(data),
                                           "name": query.get("name", "file")[:200]})
            return self.send(201, row)
        if len(rest) != 1:
            raise Fail(404, "not found")
        self.need("read" if method == "GET" else "write")
        row = db.get("_files", rest[0])
        if row is None:
            raise Fail(404, "no such file")
        path = os.path.join(self.server.files, row["id"])
        if method == "GET":
            with open(path, "rb") as f:
                return self.send(200, f.read(), "application/octet-stream",
                                 {"Content-Disposition": "attachment"})
        if method == "DELETE":
            with db.lock:
                db.delete("_files", row["id"])
                if os.path.exists(path):
                    os.remove(path)
            return self.send(200, {"deleted": True})
        raise Fail(405, "method not allowed")

    def stream(self, collection):
        server = self.server
        entry = (collection, queue.Queue(maxsize=1000))
        with server.live_lock:
            if len(server.live) >= MAX_LIVE:
                raise Fail(503, "too many live listeners")
            server.live.append(entry)
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            idle = 0
            while not server.stopping.is_set() and entry in server.live:
                try:
                    event = entry[1].get(timeout=1)
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                    idle = 0
                except queue.Empty:
                    idle += 1
                    if idle >= 15:
                        self.wfile.write(b": ping\n\n")
                        idle = 0
        except OSError:
            pass
        finally:
            with server.live_lock:
                if entry in server.live:
                    server.live.remove(entry)


def make_server(folder, host="127.0.0.1", port=8420):
    db = Database(folder)
    try:
        return Server((host, port), db)
    except BaseException:
        db.close()
        raise
