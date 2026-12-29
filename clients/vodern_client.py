"""Python client. No packages needed."""
import json
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class Vodern:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def _call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = Request(self.url + path, data=data, method=method,
                          headers={"Authorization": "Bearer " + self.key})
        with urlopen(request, timeout=30) as response:
            return json.load(response)

    def insert(self, coll, doc):
        return self._call("POST", f"/api/data/{quote(coll)}", doc)

    def get(self, coll, doc_id):
        return self._call("GET", f"/api/data/{quote(coll)}/{quote(doc_id)}")

    def find(self, coll, where=None, limit=100):
        query = urlencode({"where": json.dumps(where or {}), "limit": limit})
        return self._call("GET", f"/api/data/{quote(coll)}?{query}")

    def update(self, coll, doc_id, changes):
        return self._call("PATCH", f"/api/data/{quote(coll)}/{quote(doc_id)}", changes)

    def delete(self, coll, doc_id):
        return self._call("DELETE", f"/api/data/{quote(coll)}/{quote(doc_id)}")
