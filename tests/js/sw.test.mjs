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
    put: async (key, response) => {
      stored.delete(pathOf(key));
      stored.set(pathOf(key), response);
    },
    keys: async () => [...stored.keys()].map((path) => ({ url: ORIGIN + path })),
    delete: async (key) => stored.delete(pathOf(key)),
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
    async open(path, { method = "GET", mode = "navigate", referrer = "", headers = {} } = {}) {
      let answer = null;
      listeners.fetch({
        request: { url: ORIGIN + path, method, mode, referrer, headers: new Headers(headers) },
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

const OFFLINE = "/static/offline.html";

test("launching the app with no connection opens the kept list", async () => {
  const worker = startWorker(unreachable, { "/shopping": page("milk"), [OFFLINE]: page("no connection") });
  const answer = await worker.open("/");
  assert.equal(answer.status, 302);
  assert.equal(answer.headers.get("location"), "/shopping");
});

test("a page asked for inside the app never turns into the list", async () => {
  const kept = { "/shopping": page("milk"), [OFFLINE]: page("no connection") };
  const worker = startWorker(unreachable, kept);
  for (const path of ["/recipes", "/recipes/3", "/plan", "/"]) {
    const answer = await worker.open(path, { referrer: `${ORIGIN}/shopping` });
    assert.equal(await answer.text(), "no connection");
  }
});

test("the list re-read after a tick is the one kept, and a fragment never is", async () => {
  const worker = startWorker(() => page("milk ticked"), { "/shopping": page("milk") });
  assert.equal(await worker.open("/shopping", { mode: "cors", headers: { "HX-Request": "true" } }), null);
  assert.equal(await worker.stored.get("/shopping").clone().text(), "milk");
  assert.equal(await (await worker.open("/shopping", { mode: "cors" })).text(), "milk ticked");
  assert.equal(await worker.stored.get("/shopping").text(), "milk ticked");
});

test("a recipe opened earlier is readable with no connection, and so is the recipe list", async () => {
  let network = (path) => page(`fresh ${path}`);
  const worker = startWorker((path) => network(path), { [OFFLINE]: page("no connection") });
  await worker.open("/recipes");
  await worker.open("/recipes/7");
  network = unreachable;
  assert.equal(await (await worker.open("/recipes")).text(), "fresh /recipes");
  assert.equal(await (await worker.open("/recipes/7?planned=1")).text(), "fresh /recipes/7");
});

test("only the twenty recipes opened last are kept", async () => {
  const worker = startWorker((path) => page(path));
  await worker.open("/recipes");
  for (let id = 1; id <= 20; id += 1) await worker.open(`/recipes/${id}`);
  await worker.open("/recipes/1");
  await worker.open("/recipes/21");
  assert.equal(worker.stored.size, 21);
  assert.ok(worker.stored.has("/recipes") && worker.stored.has("/recipes/1"));
  assert.ok(!worker.stored.has("/recipes/2"));
});

test("pages other than the lists and recipes are not kept, and a form is left alone", async () => {
  const worker = startWorker(() => page("settings"));
  await worker.open("/settings");
  await worker.open("/recipes/7/edit");
  assert.equal(worker.stored.size, 0);
  assert.equal(await worker.open("/shopping", { method: "POST" }), null);
});
