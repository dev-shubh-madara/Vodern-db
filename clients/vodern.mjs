// JavaScript client for Node 18+. Keep the key on your server, not in web pages.
export class Vodern {
  constructor(url, key) {
    this.url = url.replace(/\/$/, "");
    this.key = key;
  }
  async call(method, path, body) {
    const res = await fetch(this.url + path, {
      method,
      headers: { Authorization: "Bearer " + this.key },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const out = await res.json();
    if (!res.ok) throw new Error(out.error);
    return out;
  }
  path(coll, id) {
    return "/api/data/" + encodeURIComponent(coll) + (id ? "/" + encodeURIComponent(id) : "");
  }
  insert(coll, doc) { return this.call("POST", this.path(coll), doc); }
  get(coll, id) { return this.call("GET", this.path(coll, id)); }
  find(coll, where = {}, limit = 100) {
    const q = new URLSearchParams({ where: JSON.stringify(where), limit });
    return this.call("GET", this.path(coll) + "?" + q);
  }
  update(coll, id, changes) { return this.call("PATCH", this.path(coll, id), changes); }
  delete(coll, id) { return this.call("DELETE", this.path(coll, id)); }
}
