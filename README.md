# Vodern_db

A small document database you host yourself. Plain Python 3.9 or newer, nothing to install.

It has collections of JSON documents, unique indexes, API keys with daily limits, sign up and login for your website users, file uploads, live updates, backups and a simple dashboard.

## Start

    python -m vodern --data D:\vodern-data

The first run prints your admin key once. Save it. Then open http://127.0.0.1:8420

## Use from Python

Copy `clients/vodern_client.py` next to your code.

    from vodern_client import Vodern
    db = Vodern("http://127.0.0.1:8420", "YOUR_KEY")
    db.insert("songs", {"title": "Test", "plays": 0})
    db.find("songs", {"title": "Test"})

## Use from JavaScript

Copy `clients/vodern.mjs` next to your code.

    import { Vodern } from "./vodern.mjs";
    const db = new Vodern("http://127.0.0.1:8420", "YOUR_KEY");
    await db.insert("songs", { title: "Test" });

## API

Every `/api` request needs `Authorization: Bearer KEY`. Keys are read, write or admin.

| Request | What it does |
|---|---|
| GET, POST `/api/data/NAME` | list (`where`, `limit`, `offset`) or add |
| GET, PATCH, PUT, DELETE `/api/data/NAME/ID` | one document |
| POST `/api/indexes` | `{"collection", "field", "unique"}` (admin) |
| POST `/api/users/signup`, `/login`, `/logout`, GET `/me` | website users, `X-Session` header |
| POST `/api/files?name=x`, GET, DELETE `/api/files/ID` | files up to 25 MB |
| GET `/api/live?collection=NAME` | live changes (server-sent events) |
| GET, POST `/api/keys`, DELETE `/api/keys/ID` | manage keys (admin) |
| POST `/api/backup`, `/api/compact` | backup now, shrink the log (admin) |

## Backups

One every 6 hours, last 7 kept, in `data/backups`. They sit on the same disk, so copy them elsewhere too.

    python -m vodern --data D:\vodern-restored --restore D:\vodern-data\backups\NAME

## Limits, read before using it for real

- All documents are held in RAM.
- One server, no replication.
- Every write waits for the disk, one at a time.
- Indexes help exact matches only. Other searches read the whole collection.
- Run `/api/compact` now and then, or the log keeps growing.
- No HTTPS built in. On a public server put Caddy or nginx in front.
- Payment records can be stored, but checking payments is up to your app.

## Tests

    python -m unittest discover -s tests
    python benchmark.py
