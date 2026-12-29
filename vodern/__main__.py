import argparse
import os
import shutil
import threading

from .backup import make_backup
from .server import make_server


def main():
    parser = argparse.ArgumentParser(prog="vodern")
    parser.add_argument("--data", default="data", help="data folder")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8420)
    parser.add_argument("--backup-hours", type=float, default=6, help="0 turns backups off")
    parser.add_argument("--new-admin-key", action="store_true", help="make a new admin key")
    parser.add_argument("--restore", metavar="BACKUP", help="copy a backup into an empty --data folder")
    args = parser.parse_args()

    if args.restore:
        if os.path.exists(args.data) and os.listdir(args.data):
            parser.error("--data must be empty or missing when restoring")
        if not os.path.isfile(os.path.join(args.restore, "vodern.log")):
            parser.error("that folder is not a backup")
        shutil.copytree(args.restore, args.data, dirs_exist_ok=True)
        print("restored into", args.data)
        return

    server = make_server(args.data, args.host, args.port)
    db = server.db
    if args.new_admin_key or not db.find("_keys", {"role": "admin"}, limit=1):
        secret, _ = server.auth.new_key("admin", "admin")
        print("\nAdmin key (shown only once, save it now):\n  " + secret + "\n")

    def housekeeping():
        waited = 0
        while not server.stopping.wait(10):
            waited += 10
            try:
                server.auth.save_usage()
                if args.backup_hours and waited >= args.backup_hours * 3600:
                    make_backup(db)
                    waited = 0
            except Exception as e:
                print("housekeeping failed:", e)

    threading.Thread(target=housekeeping, daemon=True).start()
    print(f"Vodern_db running at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        server.stopping.set()
        server.server_close()
        server.auth.save_usage()
        db.close()


main()
