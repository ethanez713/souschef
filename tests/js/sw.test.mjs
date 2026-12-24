import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const SOURCE = await readFile(new URL("../../src/souschef/static/sw.js", import.meta.url), "utf8");
const ORIGIN = "https://kitchen.example.test";

// Node's own refuses the relative address a browser resolves against the page.
class BrowserResponse extends Response {
  static redirect(location, status) {
    return new Response(null, { status, headers: { location } });
  }
}

function startWorker(network, cached = {}) {
  const stored = new Map(Object.entries(cached));
  const pathOf = (key) => new URL(typeof key === "string" ? key : key.url, ORIGIN).pathname;
  const cache = {
    match: async (key) => stored.get(pathOf(key))?.clone(),
    put: async (key, response) => void stored.set(pathOf(key), response),
  };
  const listeners = {};
  vm.runInNewContext(SOURCE, {
    URL, Response: BrowserResponse, Promise, Error, clearTimeout,
    setTimeout: (callback) => setTimeout(callback, 20),
    caches: { open: async () => cache },
    fetch: async (request) => network(pathOf(request)),
    self: {
      location: new URL(ORIGIN),
      addEventListener: (type, listener) => { listeners[type] = listener; },
    },
  });
  return {
    stored,
    async open(path, { method = "GET" } = {}) {
      let answer = null;
      listeners.fetch({
        request: { url: ORIGIN + path, method, mode: "navigate" },
        respondWith: (response) => { answer = response; },
      });
      return answer;
    },
    async refreshLists() {
      let done = null;
      listeners.message({ data: { type: "cache-lists" }, waitUntil: (work) => { done = work; } });
      await done;
    },
  };
}

const page = (body, status = 200) => new Response(body, { status });
// What a navigation gets for a redirect to another site: no body and no status to read.
const loginRedirect = () => ({ ok: false, status: 0, type: "opaqueredirect", clone: loginRedirect });
const unreachable = () => { throw new TypeError("Failed to fetch"); };

test("the list is kept each time it loads and shown when the server is unreachable", async () => {
  let network = () => page("milk");
  const worker = startWorker((path) => network(path));
  await worker.open("/shopping");
  network = unreachable;
  assert.equal(await (await worker.open("/shopping")).text(), "milk");
});

test("a proxy answering for a stopped server counts as unreachable", async () => {
  const worker = startWorker(() => page("Bad gateway", 502), { "/pantry": page("rice") });
  assert.equal(await (await worker.open("/pantry")).text(), "rice");
});

test("a server that hangs is abandoned only when there is a copy to show", async () => {
  const worker = startWorker(() => new Promise(() => {}), { "/shopping": page("milk") });
  assert.equal(await (await worker.open("/shopping")).text(), "milk");
});

test("a platform login never replaces the kept list", async () => {
  for (const login of [loginRedirect, () => page("Sign in", 401)]) {
    const worker = startWorker(login, { "/shopping": page("milk") });
    await worker.open("/shopping");
    await worker.refreshLists();
    assert.equal(await worker.stored.get("/shopping").text(), "milk");
  }
});

test("a list opened with a message in its address is not kept", async () => {
  const worker = startWorker(() => page("milk, with a toast"), { "/shopping": page("milk") });
  await worker.open("/shopping?added=1");
  assert.equal(await worker.stored.get("/shopping").text(), "milk");
});

test("any other page goes to the kept list when the server is unreachable", async () => {
  const worker = startWorker(unreachable, { "/shopping": page("milk") });
  const answer = await worker.open("/plan");
  assert.equal(answer.status, 302);
  assert.equal(answer.headers.get("location"), "/shopping");
});

test("pages other than the lists are not kept, and a form is left alone", async () => {
  const worker = startWorker(() => page("settings"));
  await worker.open("/settings");
  assert.equal(worker.stored.size, 0);
  assert.equal(await worker.open("/shopping", { method: "POST" }), null);
});
