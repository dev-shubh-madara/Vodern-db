import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "clients")]

from vodern import Database, Duplicate, Corrupt
from vodern.backup import make_backup
from vodern.server import make_server
from vodern_client import Vodern


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.db = Database(self.dir)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def reopen(self):
        self.db.close()
        self.db = Database(self.dir)

    def test_crud_survives_restart(self):
        self.db.insert("songs", {"id": "a", "title": "नमस्ते", "n": 1})
        self.db.update("songs", "a", {"n": 2})
        self.db.insert("songs", {"id": "b"})
        self.db.delete("songs", "b")
        self.reopen()
        self.assertEqual(self.db.find("songs"), [{"id": "a", "title": "नमस्ते", "n": 2}])

    def test_unique_index(self):
        self.db.create_index("u", "email", unique=True)
        self.db.insert("u", {"email": "a@x.com"})
        self.reopen()
        with self.assertRaises(Duplicate):
            self.db.insert("u", {"email": "a@x.com"})
        self.assertEqual(len(self.db.find("u", {"email": "a@x.com"})), 1)

    def test_torn_last_record_is_cut(self):
        self.db.insert("c", {"id": "1"})
        self.db.insert("c", {"id": "2"})
        self.db.close()
        path = os.path.join(self.dir, "vodern.log")
        os.truncate(path, os.path.getsize(path) - 3)
        self.db = Database(self.dir)
        self.db.insert("c", {"id": "3"})
        self.reopen()
        self.assertEqual([d["id"] for d in self.db.find("c")], ["1", "3"])

    def test_damage_in_middle_refuses_to_start(self):
        self.db.insert("c", {"id": "1"})
        self.db.insert("c", {"id": "2"})
        self.db.close()
        path = os.path.join(self.dir, "vodern.log")
        for position in (1, 14):  # header byte, body byte of the first record
            with open(path, "rb") as f:
                good = f.read()
            bad = bytearray(good)
            bad[position] ^= 0xFF
            with open(path, "wb") as f:
                f.write(bad)
            with self.assertRaises(Corrupt):
                Database(self.dir)
            self.assertEqual(os.path.getsize(path), len(good))
            with open(path, "wb") as f:
                f.write(good)
        self.db = Database(self.dir)

    def test_killed_process_keeps_confirmed_writes(self):
        self.db.close()
        code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                "from vodern import Database\n"
                "db = Database(sys.argv[2])\n"
                "i = 0\n"
                "while True:\n"
                "    db.insert('k', {'id': str(i)}); print(i, flush=True); i += 1\n")
        child = subprocess.Popen([sys.executable, "-c", code, ROOT, self.dir],
                                 stdout=subprocess.PIPE, text=True)
        last = -1
        while last < 200:
            last = int(child.stdout.readline())
        child.kill()
        child.wait()
        child.stdout.close()
        self.db = Database(self.dir)
        for i in range(last + 1):
            self.assertIsNotNone(self.db.get("k", str(i)))

    def test_one_process_only(self):
        with self.assertRaises(RuntimeError):
            Database(self.dir)

    def test_compact_and_backup(self):
        self.db.insert("c", {"id": "1", "n": 0})
        for n in range(50):
            self.db.update("c", "1", {"n": n})
        before = os.path.getsize(self.db.path)
        self.db.compact()
        self.assertLess(os.path.getsize(self.db.path), before)
        backup = make_backup(self.db)
        self.db.delete("c", "1")
        restored = Database(backup)
        self.assertEqual(restored.get("c", "1")["n"], 49)
        restored.close()

    def test_bad_values_rejected(self):
        for doc in ({"x": float("nan")}, {"x": "\ud800"}, {"id": "../x"}):
            with self.assertRaises(ValueError):
                self.db.insert("c", doc)
        self.reopen()
        self.assertEqual(self.db.find("c"), [])


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server = make_server(self.tmp.name, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.admin = self.server.auth.new_key("a", "admin")[0]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.db.close()
        self.tmp.cleanup()

    def call(self, method, path, key=None, body=None, raw=None, headers=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        head = {"Authorization": "Bearer " + (self.admin if key is None else key), **(headers or {})}
        try:
            with urlopen(Request(self.url + path, data=data, method=method, headers=head), timeout=10) as r:
                content = r.read()
                status, kind = r.status, r.headers["Content-Type"]
        except HTTPError as e:
            content, status, kind = e.read(), e.code, e.headers["Content-Type"]
        return status, json.loads(content) if kind == "application/json" else content

    def test_client_crud(self):
        db = Vodern(self.url, self.admin)
        doc = db.insert("bots", {"name": "hinata"})
        db.update("bots", doc["id"], {"on": True})
        self.assertEqual(db.find("bots", {"on": True})[0]["name"], "hinata")
        db.delete("bots", doc["id"])
        self.assertEqual(db.find("bots"), [])

    def test_keys_roles_and_limits(self):
        self.assertEqual(self.call("GET", "/api/data/c", key="wrong")[0], 401)
        _, row = self.call("POST", "/api/keys", body={"name": "r", "role": "read", "daily_limit": 2})
        self.assertEqual(self.call("POST", "/api/data/c", key=row["key"], body={})[0], 403)
        self.assertEqual(self.call("GET", "/api/data/c", key=row["key"])[0], 200)
        self.assertEqual(self.call("GET", "/api/data/c", key=row["key"])[0], 429)
        self.assertEqual(self.call("GET", "/api/data/_users")[0], 403)
        self.assertEqual(self.call("GET", "/api/data/_keys")[0], 403)

    def test_website_users(self):
        who = {"email": "A@x.com", "password": "long-enough"}
        self.assertEqual(self.call("POST", "/api/users/signup", body=who)[0], 201)
        self.assertEqual(self.call("POST", "/api/users/signup", body=who)[0], 409)
        status, out = self.call("POST", "/api/users/login", body=who)
        self.assertEqual(status, 200)
        head = {"X-Session": out["session"]}
        self.assertEqual(self.call("GET", "/api/users/me", headers=head)[1]["email"], "a@x.com")
        self.call("POST", "/api/users/logout", headers=head)
        self.assertEqual(self.call("GET", "/api/users/me", headers=head)[0], 401)
        wrong = {"email": "a@x.com", "password": "nope-nope"}
        codes = [self.call("POST", "/api/users/login", body=wrong)[0] for _ in range(6)]
        self.assertEqual(codes, [401] * 5 + [429])

    def test_files(self):
        data = bytes(range(256)) * 100
        status, row = self.call("POST", "/api/files?name=song.mp3", raw=data)
        self.assertEqual((status, row["size"]), (201, len(data)))
        self.assertEqual(self.call("GET", "/api/files/" + row["id"])[1], data)
        self.call("DELETE", "/api/files/" + row["id"])
        self.assertEqual(self.call("GET", "/api/files/" + row["id"])[0], 404)

    def test_live_updates(self):
        request = Request(self.url + "/api/live?collection=c",
                          headers={"Authorization": "Bearer " + self.admin})
        with urlopen(request, timeout=10) as stream:
            stream.readline(), stream.readline()
            self.call("POST", "/api/data/c", body={"id": "z"})
            self.assertEqual(json.loads(stream.readline()[6:])["id"], "z")

    def test_bad_requests(self):
        self.assertEqual(self.call("POST", "/api/data/c", raw=b"{oops")[0], 400)
        self.assertEqual(self.call("GET", "/api/data/c?limit=abc")[0], 400)
        self.assertEqual(self.call("GET", "/nothing")[0], 404)
        self.assertIn(b"Vodern_db", self.call("GET", "/")[1])


if __name__ == "__main__":
    unittest.main()
