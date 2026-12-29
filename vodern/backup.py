"""Backups: a compact copy of the log plus the uploaded files."""
import os
import shutil
import time
import uuid


def make_backup(db, keep=7):
    root = os.path.join(db.folder, "backups")
    os.makedirs(root, exist_ok=True)
    name = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:4]
    temp = os.path.join(root, "." + name)
    with db.lock:  # no changes while we copy, so records and files match
        os.makedirs(temp)
        db.dump(os.path.join(temp, "vodern.log"))
        files = os.path.join(db.folder, "files")
        if os.path.isdir(files):
            shutil.copytree(files, os.path.join(temp, "files"))
    final = os.path.join(root, name)
    os.rename(temp, final)
    done = sorted(d for d in os.listdir(root) if not d.startswith("."))
    for old in done[:-keep]:
        shutil.rmtree(os.path.join(root, old))
    return final
