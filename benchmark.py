"""Run: python benchmark.py   (uses a temporary folder)"""
import http.client, json, tempfile, threading, time
from vodern import Database
from vodern.server import make_server

with tempfile.TemporaryDirectory() as folder:
    server = make_server(folder, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    key = server.auth.new_key("bench", "admin")[0]
    server.db.create_index("users", "email", unique=True)

    def run(label, total, clients, request):
        def worker(start):
            con = http.client.HTTPConnection(*server.server_address)
            for i in range(start, total, clients):
                method, path, body = request(i)
                con.request(method, path, body, {"Authorization": "Bearer " + key})
                response = con.getresponse()
                response.read()
                assert response.status < 300, response.status
            con.close()
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(clients)]
        began = time.perf_counter()
        for t in threads: t.start()
        for t in threads: t.join()
        print(f"{label}: {total / (time.perf_counter() - began):,.0f} per second")

    for clients in (1, 50):
        base = 0 if clients == 1 else 5000
        run(f"writes, {clients} client(s)", 5000, clients, lambda i: (
            "POST", "/api/data/users", json.dumps({"id": str(base + i), "email": f"u{base + i}@x.com"})))
        run(f"reads,  {clients} client(s)", 5000, clients, lambda i: ("GET", f"/api/data/users/{base + i}", None))

    for i in range(10000, 100000):  # fill to 100,000 directly in the log, without one sync per row
        server.db._apply(["put", "users", str(i), {"id": str(i), "email": f"u{i}@x.com"}])
    server.db.compact()
    server.shutdown(); server.server_close(); server.db.close()
    began = time.perf_counter()
    db = Database(folder)
    print(f"restart with {db.counts()['users']:,} documents: {time.perf_counter() - began:.1f} s")
    db.close()
