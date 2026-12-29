"""API keys, daily limits, website users and sessions."""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

ROLES = ("read", "write", "admin")
ITERATIONS = 600_000
SESSION_SECONDS = 7 * 24 * 3600


def digest(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    out = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return salt.hex() + ":" + out.hex()


def check_password(password, stored):
    salt = bytes.fromhex(stored.split(":")[0])
    return hmac.compare_digest(hash_password(password, salt), stored)


class TooMany(RuntimeError):
    pass


class Auth:
    def __init__(self, db):
        self.db = db
        self.lock = threading.Lock()
        self.usage_path = os.path.join(db.folder, "usage.json")
        self.usage = {}
        self.fails = {}
        try:
            with open(self.usage_path, encoding="utf-8") as f:
                self.usage = json.load(f)
        except (OSError, ValueError):
            pass
        db.create_index("_users", "email", unique=True)

    # ---- API keys

    def new_key(self, name, role="read", daily_limit=0):
        if role not in ROLES:
            raise ValueError("role must be read, write or admin")
        if type(daily_limit) is not int or daily_limit < 0:
            raise ValueError("daily_limit must be 0 (no limit) or more")
        secret = "vdb_" + secrets.token_urlsafe(32)
        row = self.db.insert("_keys", {"id": digest(secret), "name": str(name),
                                       "role": role, "daily_limit": daily_limit})
        return secret, row

    def use_key(self, secret):
        """Return the key row, counting this request against its daily limit."""
        row = self.db.get("_keys", digest(secret)) if secret else None
        if row is None:
            return None
        today = time.strftime("%Y-%m-%d", time.gmtime())
        with self.lock:
            day, count = self.usage.get(row["id"], [today, 0])
            if day != today:
                count = 0
            if row["daily_limit"] and count >= row["daily_limit"]:
                raise TooMany("daily limit reached")
            self.usage[row["id"]] = [today, count + 1]
        return row

    def save_usage(self):
        with self.lock:
            text = json.dumps(self.usage)
            temp = self.usage_path + ".new"
            with open(temp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(temp, self.usage_path)

    # ---- website users

    def signup(self, email, password):
        if not isinstance(email, str) or "@" not in email or len(email) > 254:
            raise ValueError("a valid email is required")
        if not isinstance(password, str) or not 8 <= len(password) <= 1024:
            raise ValueError("password must be 8 to 1024 characters")
        row = self.db.insert("_users", {"email": email.strip().lower(),
                                        "password": hash_password(password)})
        return {"id": row["id"], "email": row["email"]}

    def login(self, email, password):
        if not isinstance(email, str) or not isinstance(password, str):
            raise ValueError("email and password are required")
        email = email.strip().lower()
        with self.lock:
            recent = [t for t in self.fails.get(email, []) if time.time() - t < 300]
            if len(recent) >= 5:
                raise TooMany("too many wrong tries, wait 5 minutes")
            # count the try before the slow check so parallel tries cannot slip past
            self.fails[email] = recent + [time.time()]
        rows = self.db.find("_users", {"email": email}, limit=1)
        if not rows:
            hash_password(password)  # keep timing similar for unknown emails
            return None
        if not check_password(password, rows[0]["password"]):
            return None
        with self.lock:
            self.fails.pop(email, None)
        token = secrets.token_urlsafe(32)
        self.db.insert("_sessions", {"id": digest(token), "user": rows[0]["id"],
                                     "expires": time.time() + SESSION_SECONDS})
        return token

    def session_user(self, token):
        row = self.db.get("_sessions", digest(token)) if token else None
        if row is None:
            return None
        if row["expires"] < time.time():
            self.db.delete("_sessions", row["id"])
            return None
        user = self.db.get("_users", row["user"])
        return user and {"id": user["id"], "email": user["email"]}

    def logout(self, token):
        return bool(token) and self.db.delete("_sessions", digest(token))
