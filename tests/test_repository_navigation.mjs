import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";
import test from "node:test";
import {runInNewContext} from "node:vm";

const source = readFileSync(new URL("../zavod/web/app.js", import.meta.url), "utf8");

test("repository actions wait for the latest checkout to render", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const elements = new Map();
  const views = [];
  let click;
  const element = selector => {
    if (!elements.has(selector)) {
      elements.set(selector, {
        inert: false, querySelectorAll: () => [], addEventListener() {},
        classList: {toggle() {}},
      });
    }
    return elements.get(selector);
  };
  const response = data => ({ok: true, json: async () => data});
  runInNewContext(source, {
    document: {
      querySelector: element,
      querySelectorAll: () => [],
      addEventListener: (type, handler) => { if (type === "click") click = handler; },
    },
    sessionStorage: {getItem: () => "test-token", setItem() {}},
    location: {hash: ""},
    AbortController, URLSearchParams,
    fetch(path, {body, signal}) {
      if (path === "/api/repository-status") return Promise.resolve(response({
        connection: "local", remotes: [], branches: [],
      }));
      assert.equal(path, "/api/view");
      return new Promise(resolve => views.push({request: JSON.parse(body), resolve, signal}));
    },
  });
  const selectCheckout = repository => click({target: {closest: () => ({dataset: {repository}})}});
  async function renderView(view) {
    view.resolve(response({
      version: "instance-1", repositories: [first, second], repository_version: 0,
      config: {parallelism: 1}, tasks: [], counts: {queued: 0, waiting: 0}, active: 0,
    }));
    await setImmediate();
  }
  function checkOverview(name, pending) {
    assert.equal(element("#page-title").textContent, name);
    assert.equal(element(".page-tools").inert, pending);
    assert.equal(element("#repo-tools").inert, pending);
    assert.equal(element("#content").inert, pending);
    assert.match(element("#page-actions").innerHTML, /data-action="new"/);
    assert.match(element("#content").innerHTML, /data-action="remove-repo"/);
  }

  await renderView(views[0]);
  await selectCheckout(first);
  await renderView(views.at(-1));
  checkOverview("first", false);

  await selectCheckout(second);
  const delayed = views.at(-1);
  assert.equal(delayed.request.page, "repositories");
  checkOverview("first", true);
  await selectCheckout(first);
  assert.equal(delayed.signal.aborted, true);
  await renderView(delayed);
  checkOverview("first", true);
  await renderView(views.at(-1));
  checkOverview("first", false);

  await selectCheckout(second);
  checkOverview("first", true);
  await renderView(views.at(-1));
  checkOverview("second", false);
});
