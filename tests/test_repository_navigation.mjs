import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";
import test from "node:test";
import {runInNewContext} from "node:vm";

const source = readFileSync(new URL("../zavod/web/app.js", import.meta.url), "utf8");

function mockWorkspace(repositories) {
  const elements = new Map();
  const views = [];
  let click;
  const element = selector => {
    if (!elements.has(selector)) {
      elements.set(selector, {
        inert: false,
        querySelector: () => null,
        querySelectorAll: () => [],
        listeners: new Map(),
        addEventListener(type, handler) { this.listeners.set(type, handler); },
        classList: {toggle() {}},
        showModal() { this.open = true; },
        close() { this.open = false; },
        focus() {},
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
    AbortController, URLSearchParams, performance,
    fetch(path, {body, signal}) {
      if (path === "/api/provider-quotas") return Promise.resolve(response({providers: []}));
      if (path === "/api/repository-status") return Promise.resolve(response({
        connection: "local", remotes: [], branches: [],
      }));
      assert.equal(path, "/api/view");
      return new Promise(resolve => views.push({request: JSON.parse(body), resolve, signal}));
    },
  });
  const clickButton = dataset => click({target: {closest: () => ({dataset})}});
  async function renderView(view = views.at(-1), registered = repositories) {
    view.resolve(response({
      version: `instance-${views.indexOf(view)}`, repositories: [...registered].sort(), repository_version: 0,
      config: {parallelism: 1, repository: registered[0]}, tasks: [], jobs: [], helper: [],
      repo: registered.includes(view.request.repo) ? view.request.repo : null,
      counts: {queued: 0, waiting: 0}, active: 0,
    }));
    await setImmediate();
  }
  return {element, views, clickButton, renderView};
}

test("repository actions wait for the latest checkout to render", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const {element, views, clickButton, renderView} = mockWorkspace([first, second]);
  const selectCheckout = repository => clickButton({repository});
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

test("standalone Helper preselects the checkout in context or the configured default", async () => {
  const defaultRepository = "/checkouts/z-default";
  const other = "/checkouts/a-other";
  const remaining = "/checkouts/b-remaining";
  const {element, views, clickButton, renderView} = mockWorkspace([defaultRepository, other, remaining]);
  async function checkHelperCheckout(repository) {
    await clickButton({action: "helper"});
    assert.equal(element("#dialog").open, true);
    const selected = element("#fields").innerHTML.match(/<option value="([^"]*)"[^>]* selected>/)?.[1];
    assert.equal(selected, repository);
    await clickButton({action: "close"});
  }

  await renderView();
  await clickButton({page: "turns"});
  await renderView();
  element("#repo-filter").listeners.get("change")({target: {value: other}});
  assert.equal(views.at(-1).request.repo, other);
  await renderView();
  await clickButton({page: "helper"});
  assert.equal(views.at(-1).request.repo, null);
  await renderView();
  await checkHelperCheckout(other);

  await clickButton({action: "all-tasks"});
  await renderView();
  await clickButton({page: "helper"});
  await renderView();
  await checkHelperCheckout(defaultRepository);

  await clickButton({repository: other});
  await renderView();
  await clickButton({repositoryPage: "tasks"});
  await renderView();
  await clickButton({page: "helper"});
  await renderView();
  await checkHelperCheckout(other);

  await renderView(views.at(-1), [defaultRepository, remaining]);
  await checkHelperCheckout(defaultRepository);
});
