import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";
import test from "node:test";
import {runInNewContext} from "node:vm";

const source = readFileSync(new URL("../zavod/web/app.js", import.meta.url), "utf8");

function taskRow(html, id) {
  const row = html.match(new RegExp(`<button\\b[^>]*\\bdata-task="${id}"[^>]*>.*?</button>`, "s"));
  assert.ok(row, `Missing task button #${id}`);
  return row[0];
}

function mockWorkspace(repositories, tasks = [], {
  deferRepositoryStatus = false, repositoryApi, submitWarning, firstSubmitError, submissionGate,
  overview = {connection: "local", remotes: [], branches: []},
  mergeResult, threads = new Map(), jobs = [], retryApi, modelCatalog,
} = {}) {
  const elements = new Map();
  const requests = [];
  const views = [];
  const drafts = [];
  const edits = [];
  const submissions = [];
  const replies = [];
  const retries = [];
  const configWrites = [];
  const overviews = [];
  const repositoryStatuses = [];
  const timers = [];
  const body = {};
  const retryButtonSelector = '[data-action="retry-selected"]';
  const retryFeedbackSelector = "[data-retry-feedback]";
  const retryControls = new Map();
  const focusable = (dataset, {textContent = "", disabled = false} = {}) => ({
    dataset, disabled, textContent,
    focus() { if (!this.disabled) document.activeElement = this; },
  });
  let click;
  const element = selector => {
    if (selector === retryButtonSelector || selector === retryFeedbackSelector) return retryControls.get(selector) ?? null;
    if (!elements.has(selector)) {
      let html = "";
      elements.set(selector, {
        checked: false,
        disabled: false,
        inert: false,
        firstElementChild: null,
        get innerHTML() { return html; },
        set innerHTML(markup) {
          html = markup;
          for (const key of elements.keys()) {
            if (key.startsWith(`${selector} `)) elements.delete(key);
          }
          if (selector === "#page-actions") {
            const action = markup.match(/data-action="([^"]+)"/)?.[1];
            this.firstElementChild = action ? {dataset: {action}} : null;
          }
          if (selector === "#content") {
            if ([...retryControls.values()].includes(document.activeElement)) document.activeElement = body;
            retryControls.clear();
            const button = markup.match(/<button[^>]*data-action="retry-selected"([^>]*)>\s*([^<]+)/);
            if (button) retryControls.set(retryButtonSelector, focusable({action: "retry-selected"}, {
              disabled: /(?:^|\s)disabled(?:\s|$)/.test(button[1]), textContent: button[2],
            }));
            if (markup.includes("data-retry-feedback")) retryControls.set(retryFeedbackSelector, focusable({retryFeedback: ""}));
          }
        },
        querySelector(child) {
          if (child.startsWith("#") && html.includes(`id="${child.slice(1)}"`)) return element(`${selector} ${child}`);
          if (selector === "#content") return retryControls.get(child) ?? null;
          return null;
        },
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
  const failure = error => ({ok: false, status: 400, json: async () => ({error})});
  const document = {
    body,
    activeElement: body,
    querySelector: element,
    querySelectorAll: () => [],
    addEventListener: (type, handler) => { if (type === "click") click = handler; },
  };
  runInNewContext(source, {
    document,
    sessionStorage: {getItem: () => "test-token", setItem() {}},
    location: {hash: ""},
    AbortController, URLSearchParams, performance, setTimeout: callback => timers.push(callback),
    FormData: function (form) {
      assert.equal(element("#fields").inert, false);
      return form;
    },
    fetch(path, {body, signal}) {
      requests.push(path);
      if (path === "/api/provider-quotas") return Promise.resolve(response({providers: []}));
      if (path === "/api/model-catalog") {
        return Promise.resolve(modelCatalog ? response(modelCatalog) : failure("Catalog unavailable"));
      }
      if (path === "/api/config") {
        const request = JSON.parse(body);
        configWrites.push(request);
        return Promise.resolve(response(request));
      }
      if (repositoryApi && ["repository-status", "set-pr-target", "create-pr", "merge-pr", "sync-fork"].includes(path.slice(5))) {
        return Promise.resolve(response(repositoryApi(path.slice(5), JSON.parse(body))));
      }
      if (path === "/api/repository-status") {
        overviews.push(JSON.parse(body).repo);
        const status = response(overview);
        if (deferRepositoryStatus) return new Promise(resolve => repositoryStatuses.push(() => resolve(status)));
        return Promise.resolve(status);
      }
      if (path === "/api/draft") {
        const request = JSON.parse(body);
        return new Promise(resolve => drafts.push({request, save(title = request.title) {
          const draft = {...request, title, id: (tasks.at(-1)?.id ?? 0) + 1, repository: request.repo,
            state: "draft", turns: []};
          tasks.push(draft);
          resolve(response(draft));
          return draft;
        }, reject(error) { resolve(failure(error)); }}));
      }
      if (path === "/api/edit") {
        const request = JSON.parse(body);
        return new Promise(resolve => edits.push({request, save(title) {
          const draft = tasks.find(candidate => candidate.id === request.task);
          draft.title = title;
          resolve(response(draft));
        }}));
      }
      if (path === "/api/submit") {
        const {task: id} = JSON.parse(body);
        submissions.push(id);
        const error = submissions.length === 1 && firstSubmitError;
        return Promise.resolve(submissionGate).then(() => {
          if (error) return failure(error);
          const task = tasks.find(candidate => candidate.id === id);
          task.state = "active";
          return response({...task, warning: submitWarning});
        });
      }
      if (path === "/api/reply") {
        const request = JSON.parse(body);
        replies.push(request);
        const task = tasks.find(candidate => candidate.id === request.task);
        const turn = task.turns.find(candidate => candidate.id === request.job);
        turn.status = "queued";
        turn.input_request = null;
        task.waiting_input = false;
        return Promise.resolve(response(task));
      }
      if (path === "/api/retry") {
        const request = JSON.parse(body);
        retries.push(request);
        return Promise.resolve(retryApi?.(request) ?? {}).then(response);
      }
      if (path === "/api/merge-branch") {
        return Promise.resolve(response(mergeResult));
      }
      if (path === "/api/add-repo") {
        const {path: repository} = JSON.parse(body);
        repositories.push(repository);
        return Promise.resolve(response({repository}));
      }
      if (path === "/api/remove-repo") {
        const {repo} = JSON.parse(body);
        const index = repositories.indexOf(repo);
        assert.notEqual(index, -1);
        repositories.splice(index, 1);
        return Promise.resolve(response({repository: repo}));
      }
      assert.equal(path, "/api/view");
      return new Promise(resolve => views.push({request: JSON.parse(body), resolve, signal}));
    },
  });
  const clickButton = dataset => click({target: {closest: () => ({dataset})}});
  const submitForm = (fields, submitter) => element("#editor").listeners.get("submit")({
    preventDefault() {}, currentTarget: new Map(Object.entries(fields)), submitter,
  });
  async function renderView(view = views.at(-1), registered = repositories, changes = {}) {
    const repo = registered.includes(view.request.repo) ? view.request.repo : null;
    const visibleTasks = tasks.filter(task => (!repo || task.repository === repo) &&
      (view.request.include_merged || task.state !== "merged"));
    const detail = visibleTasks.find(task => task.id === view.request.task) ?? visibleTasks.at(-1);
    view.resolve(response({
      version: `instance-${views.indexOf(view)}`, repositories: [...registered].sort(), repository_version: 0,
      config: {parallelism: 1, repository: registered[0]}, helper: [], repo, detail,
      tasks: visibleTasks.map(({turns, ...task}) => ({turn_summary: [], ...task})),
      thread: view.request.page === "tasks" ? threads.get(detail?.id) ?? [] : [],
      jobs: view.request.page === "turns" ? jobs.filter(turn => !repo || turn.repository === repo) : [],
      counts: {queued: 0, waiting: 0}, active: 0, ...changes,
    }));
    await setImmediate();
  }
  return {element, requests, views, drafts, edits, submissions, replies, retries, configWrites, overviews, repositoryStatuses,
    document, timers, clickButton, submitForm, renderView};
}

test("Opening Scheduler reports server identity without updating settings", async () => {
  const {element, requests, clickButton, configWrites, renderView} = mockWorkspace([]);
  await renderView();
  await clickButton({action: "config"});
  const fields = element("#fields");
  assert.match(fields.querySelector("#server-identity").innerHTML, /This server does not report its start time or revision/);
  await clickButton({action: "close"});

  const started = "2026-03-10T09:30:45.123456+00:00";
  const revision = "1234567890abcdef1234567890abcdef12345678";
  for (const value of [revision, null]) {
    await renderView(undefined, [], {config: {parallelism: 1, server_started_at: started, server_revision: value}});
    await clickButton({action: "config"});
    const identity = fields.querySelector("#server-identity").innerHTML;
    const visibleTime = new Date(started).toLocaleString(undefined, {timeZoneName: "short"});
    assert.ok(identity.includes(`<time datetime="${started}">${visibleTime}</time>`));
    assert.match(identity, /Server revision/);
    assert.ok(identity.includes(value ?? "Unavailable"));
    await clickButton({action: "close"});
  }
  assert.deepEqual(configWrites, []);
  assert.equal(requests.includes("/api/restart"), false);
});

test("Scheduler refreshes the running server after reconnect and preserves an unsaved limit", async () => {
  const {element, views, timers, clickButton, configWrites, submitForm, renderView} = mockWorkspace([]);
  const first = {parallelism: 1, server_started_at: "2026-03-10T09:30:45+00:00", server_revision: "a".repeat(40)};
  const next = {parallelism: 2, server_started_at: "2026-03-11T12:15:00+00:00", server_revision: "b".repeat(40)};
  await renderView(undefined, [], {config: first});
  await clickButton({action: "config"});
  const identity = () => element("#fields").querySelector("#server-identity").innerHTML;
  assert.ok(identity().includes(first.server_revision));
  const limit = () => element('#fields input[name="limit"]');
  limit().value = "7";

  views.at(-1).resolve({ok: false, status: 503, json: async () => ({error: "Restarting"})});
  await setImmediate();
  assert.match(element("#notice").textContent, /Reconnecting/);
  timers.shift()();
  await setImmediate();
  await renderView(undefined, [], {config: next});

  const visibleTime = new Date(next.server_started_at).toLocaleString(undefined, {timeZoneName: "short"});
  assert.ok(identity().includes(`<time datetime="${next.server_started_at}">${visibleTime}</time>`));
  assert.ok(identity().includes(next.server_revision));
  assert.ok(!identity().includes(first.server_revision));
  assert.equal(element("#dialog").open, true);
  assert.equal(limit().value, "7");
  assert.deepEqual(configWrites, []);
  await submitForm({limit: limit().value}, element("#save"));
  assert.deepEqual(configWrites, [{limit: 7}]);
});

test("Scheduler shows server defaults and saves model, effort and fast overrides independently", async () => {
  const modelCatalog = {defaults: {model: "alpha", reasoning_effort: "low", service_tier: "priority"}, models: [
    {id: "alpha", name: "Alpha", description: "Analysis <model>", reasoning_efforts: ["low", "high"],
      default_reasoning_effort: "high", supports_fast_mode: true},
    {id: "beta", name: "Beta", reasoning_efforts: ["medium"], default_reasoning_effort: "medium", supports_fast_mode: false},
  ]};
  const {element, configWrites, clickButton, submitForm, renderView} = mockWorkspace([], [], {modelCatalog});
  const config = {parallelism: 2, models: {author: null, reviewer: "private/review"},
    reasoning_efforts: {author: "high", reviewer: "high"}, fast_modes: {author: false, reviewer: null}};
  await renderView(undefined, [], {config});
  await clickButton({action: "config"});
  await setImmediate();
  const roles = element("#role-models");
  assert.match(roles.innerHTML, /name="model-author"[^>]*><option value="" selected>Codex default \(alpha\)/);
  assert.match(roles.innerHTML, /value="beta">Beta \(beta\)/);
  assert.match(roles.innerHTML, /Analysis &lt;model&gt;/);
  assert.match(roles.innerHTML, /name="effort-author" value="high" placeholder="Codex default \(low\)"/);
  assert.match(roles.innerHTML, /name="fast-author"><option value="">Codex default \(On\).*?value="off" selected/s);
  assert.match(roles.innerHTML, /name="custom-reviewer" value="private\/review" required/);

  const choice = {value: "beta"};
  const customInput = {value: ""};
  const overrides = {};
  const roleControls = {"[data-model-choice]": choice, "[data-custom-model]": {querySelector: () => customInput},
    '[name="effort-author"]': {value: "high"}, '[name="fast-author"]': {value: "on"}, ".model-options": overrides};
  const row = {dataset: {role: "author"}, querySelector: key => roleControls[key]};
  roles.listeners.get("change")({target: {matches: () => true, closest: () => row}});
  assert.match(overrides.innerHTML, /name="effort-author"><option value="">Codex default<\/option>/);
  assert.match(overrides.innerHTML, /name="fast-author"><option value="" selected>Codex default<\/option>/);
  assert.match(overrides.innerHTML, /<option value="medium">/);
  assert.doesNotMatch(overrides.innerHTML, /value="high"/);
  assert.match(overrides.innerHTML, /value="on" disabled>On \(unavailable\)/);
  assert.equal(customInput.required, false);

  // The dialog stays open during live updates. Keep untouched overrides from the newer configuration.
  await renderView(undefined, [], {config: {...config, models: {author: null, reviewer: "new-reviewer"}}});
  await submitForm({limit: "2", "model-author": "beta", "effort-author": "medium", "fast-author": "",
    "model-reviewer": "custom model", "custom-reviewer": "private/review", "effort-reviewer": "high",
    "fast-reviewer": "off"}, element("#save"));
  assert.deepEqual(configWrites, [{models: {author: "beta"}, reasoning_efforts: {author: "medium"},
    fast_modes: {author: null, reviewer: false}}]);
});

test("Scheduler suggests independent efforts and fast mode for inherited models", async () => {
  const modelCatalog = {defaults: {model: "standard"}, reasoning_efforts: ["low", "high", "xhigh"], models: [
    {id: "standard", reasoning_efforts: ["low"], supports_fast_mode: false},
    {id: "fast", reasoning_efforts: ["high"], supports_fast_mode: true},
  ]};
  const {element, configWrites, clickButton, submitForm, renderView} = mockWorkspace([], [], {modelCatalog});
  await renderView(undefined, [], {config: {parallelism: 1, models: {helper: null},
    reasoning_efforts: {helper: null}, fast_modes: {helper: null}}});
  await clickButton({action: "config"});
  await setImmediate();
  const roles = element("#role-models").innerHTML;
  assert.match(roles, /<input name="effort-helper"[^>]+list="catalog-efforts"/);
  assert.match(roles, /<datalist id="catalog-efforts">.*<option value="xhigh">/);
  assert.match(roles, /value="on">On<\/option>/);
  await submitForm({limit: "1", "model-helper": "", "effort-helper": "xhigh", "fast-helper": "on"},
    element("#save"));
  assert.deepEqual(configWrites, [{reasoning_efforts: {helper: "xhigh"}, fast_modes: {helper: true}}]);
});

test("Scheduler retains custom model settings when the catalog is unavailable", async () => {
  const {element, configWrites, clickButton, submitForm, renderView} = mockWorkspace([]);
  await renderView(undefined, [], {config: {parallelism: 1, models: {helper: "custom/helper"},
    reasoning_efforts: {helper: "future"}, fast_modes: {helper: true}}});
  await clickButton({action: "config"});
  await setImmediate();
  const roles = element("#role-models");
  assert.match(roles.innerHTML, /Model list unavailable/);
  assert.match(roles.innerHTML, /name="custom-helper" value="custom\/helper" required/);
  assert.match(roles.innerHTML, /name="effort-helper" value="future"/);
  assert.match(roles.innerHTML, /value="on" selected>On</);
  await submitForm({limit: "1", "model-helper": "custom model", "custom-helper": "custom/helper",
    "effort-helper": "future", "fast-helper": "on"}, element("#save"));
  assert.deepEqual(configWrites, []);
});

test("Build Hosts changes local build permission and Turns shows how to resume experiments", async () => {
  const repository = "/checkouts/source";
  const jobs = [{id: 3, repository, stage: "experiment", status: "queued"}];
  const {element, configWrites, clickButton, submitForm, renderView} = mockWorkspace([repository], [], {jobs});
  const renderPolicy = (allowed, slots = 2) => renderView(undefined, [repository], {
    config: {allow_local_builds: allowed}, build_slots: slots,
    active_experiments: 0, queued_experiments: 1,
  });
  const content = element("#content");
  await renderView();
  await clickButton({page: "build-hosts"});
  await renderPolicy(true);
  assert.match(content.innerHTML, /Local builds and tests allowed/);
  await clickButton({action: "local-build-settings"});
  assert.match(element("#fields").innerHTML, /name="allow_local_builds" checked/);
  await submitForm({}, element("#save"));
  await renderPolicy(false);
  assert.deepEqual(configWrites, [{allow_local_builds: false}]);
  assert.match(content.innerHTML, /1 queued · 2 configured slots/);
  assert.match(content.innerHTML, /Local experiment scheduling paused/);
  assert.match(content.innerHTML, /New author and helper turns are instructed to skip local builds and tests/);
  assert.match(content.innerHTML, /Git hooks can still run local checks/);

  await clickButton({page: "turns"});
  await renderPolicy(false);
  assert.match(content.innerHTML, /Allow local builds and tests in Build Hosts/);
  await renderPolicy(false, 0);
  assert.match(content.innerHTML, /Allow local builds and tests in Build Hosts\. Start the server with --build-slots/);
  await renderPolicy(true, 0);
  assert.match(content.innerHTML, /Start the server with --build-slots/);
});

test("saving untouched local build settings preserves a concurrent change", async () => {
  const repositories = ["/checkouts/source"];
  const {element, configWrites, clickButton, submitForm, renderView} = mockWorkspace(repositories);
  const renderPolicy = allowed => renderView(undefined, repositories, {
    config: {allow_local_builds: allowed}, build_slots: 1,
  });
  await renderView();
  await clickButton({page: "build-hosts"});
  await renderPolicy(true);
  await clickButton({action: "local-build-settings"});
  assert.match(element("#fields").innerHTML, /name="allow_local_builds" checked/);

  await renderPolicy(false);
  assert.match(element("#content").innerHTML, /Local experiment scheduling paused/);
  assert.match(element("#fields").innerHTML, /name="allow_local_builds" checked/);

  await submitForm({allow_local_builds: "on"}, element("#save"));
  assert.deepEqual(configWrites, []);
  assert.equal(element("#dialog").open, false);
});

test("Discussion, Issues and Turns default to newest first and retain sort choices during live refreshes", async () => {
  const repository = "/checkouts/source";
  const other = "/checkouts/other";
  const message = (id, body) => ({id, body, speaker: "user", created: "2026-12-10 10:00:00"});
  const messages = [message(2, "First message"), message(9, "Second message")];
  const turn = (id, path) => ({id, repository: path, stage: "implement", status: "failed"});
  const turns = [turn(12, repository), turn(18, repository)];
  const issues = [4, 8].map(id => ({id, body: `Finding ${id}`, opener: "user", state: "open"}));
  const task = {id: 1, title: "Sort task history", repository, state: "active", issues, turns};
  const {element, views, clickButton, renderView} = mockWorkspace([repository, other], [task], {
    threads: new Map([[task.id, messages]]), jobs: [...turns, turn(23, other)],
  });
  const content = element("#content");
  function checkOrder(...entries) {
    let previous = -1;
    for (const entry of entries) {
      const position = content.innerHTML.indexOf(entry);
      assert.ok(position > previous, `Expected ${entry} in order ${entries.join(", ")}`);
      previous = position;
    }
  }
  function checkSort(kind, value, ...entries) {
    assert.match(content.innerHTML, new RegExp(`<select data-sort-order="${kind}">.*?<option value="${value}" selected>`, "s"));
    checkOrder(...entries);
  }
  function changeSort(kind, value) {
    const requests = views.length;
    content.listeners.get("change")({target: {dataset: {sortOrder: kind}, value}});
    assert.equal(views.length, requests);
  }

  await renderView();
  await clickButton({tab: "discussion"});
  checkSort("discussion", "newest", "Second message", "First message");
  changeSort("discussion", "oldest");
  checkSort("discussion", "oldest", "First message", "Second message");
  assert.match(content.innerHTML, /data-action="reply"/);

  await clickButton({tab: "issues"});
  checkSort("issues", "newest", "Issue #8", "Issue #4");
  changeSort("issues", "oldest");
  checkSort("issues", "oldest", "Issue #4", "Issue #8");
  assert.match(content.innerHTML, /data-issue="8" data-decision="resolve"/);

  await clickButton({tab: "turns"});
  checkSort("turns", "newest", "Turn #18", "Turn #12");
  changeSort("turns", "oldest");
  checkSort("turns", "oldest", "Turn #12", "Turn #18");

  await clickButton({tab: "overview"});
  assert.doesNotMatch(content.innerHTML, /data-sort-order/);
  checkOrder("Turn #18", "Turn #12");

  await clickButton({tab: "discussion"});
  messages.push(message(11, "Third message"));
  await renderView();
  checkSort("discussion", "oldest", "First message", "Second message", "Third message");
  changeSort("discussion", "newest");
  checkSort("discussion", "newest", "Third message", "Second message", "First message");
  await clickButton({tab: "issues"});
  checkSort("issues", "oldest", "Issue #4", "Issue #8");

  await clickButton({page: "turns"});
  await renderView();
  checkSort("turns", "oldest", "Turn #12", "Turn #18", "Turn #23");
  element("#repo-filter").listeners.get("change")({target: {value: repository}});
  await renderView();
  checkSort("turns", "oldest", "Turn #12", "Turn #18");
  assert.doesNotMatch(content.innerHTML, /Turn #23/);
});

test("Turns retries the selected attempts once and reports each result after live changes", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const jobs = [1, 2, 3, 4, 5, 6, 7, 8].map(id => ({
    id, attempts: 1, repository: id === 7 ? second : first, stage: "implement", status: id === 6 ? "done" : "failed",
  }));
  const requests = [];
  let finish;
  const {element, clickButton, renderView, document} = mockWorkspace([first, second], [], {jobs, retryApi(request) {
    requests.push(request);
    return new Promise(resolve => { finish = resolve; });
  }});
  const content = element("#content");
  const select = (id, checked = true, choice = null) => content.listeners.get("change")({
    target: {dataset: {selectTurn: String(id)}, checked, closest: selector => selector === "label" ? choice : null},
  });
  const retryButton = () => element('[data-action="retry-selected"]');
  const retry = () => clickButton({action: "retry-selected"});
  await renderView();
  await clickButton({page: "turns"});
  await renderView();
  assert.match(content.innerHTML, /data-action="retry-selected" disabled/);
  assert.doesNotMatch(content.innerHTML, /data-select-turn="6"/);
  await select(7);
  element("#repo-filter").listeners.get("change")({target: {value: first}});
  await retry();
  await renderView();
  assert.doesNotMatch(content.innerHTML, /data-select-turn="7"/);
  assert.match(content.innerHTML, /Retry selected \(0\)/);
  await retry();
  assert.deepEqual(requests, []);

  const unchangedMarkup = content.innerHTML;
  const button = retryButton();
  for (const id of [1, 2, 3, 4, 5]) await select(id);
  await select(5, false);
  assert.equal(content.innerHTML, unchangedMarkup);
  assert.equal(retryButton(), button);
  assert.equal(button.textContent, "Retry selected (4)");
  assert.equal(button.disabled, false);
  await select(8);
  jobs[1].status = "queued";
  jobs[2].attempts = 2;
  jobs.pop();
  jobs.splice(3, 1);
  await renderView();
  assert.match(content.innerHTML, /Turn #4 is no longer listed/);
  assert.match(content.innerHTML, /Turn #8 is no longer listed/);
  assert.match(content.innerHTML, /data-retry="3" data-attempt="2"/);
  assert.match(content.innerHTML, /Retry selected \(5\)/);
  let removed = false;
  await select(8, false, {closest: () => null, remove() { removed = true; }});
  assert.equal(removed, true);
  assert.equal(retryButton().textContent, "Retry selected (4)");
  retryButton().focus();
  const submitted = retry();
  assert.equal(document.activeElement, retryButton());
  await renderView();
  assert.equal(document.activeElement, retryButton());
  await retry();
  await select(5);
  assert.match(content.innerHTML, /data-action="retry-selected" aria-disabled="true"/);
  assert.deepEqual(requests, [{jobs: [1, 2, 3, 4].map(id => ({id, attempt: 1})), repo: first}]);
  const outcomes = ["queued", "not_failed", "turn_changed", "not_found"];
  finish({results: outcomes.map((outcome, index) => ({id: index + 1, outcome}))});
  await submitted;
  assert.equal(document.activeElement, element("[data-retry-feedback]"));
  await retry();
  assert.equal(requests.length, 1);
  await renderView();
  assert.equal(document.activeElement, element("[data-retry-feedback]"));
  assert.match(content.innerHTML, /Retry selected \(0\)/);
  assert.match(content.innerHTML, /Turn #1 · Queued<\/li>/);
  assert.match(content.innerHTML, /Turn #2 · Skipped · no longer failed<\/li>/);
  assert.match(content.innerHTML, /Turn #3 · Skipped · turn changed since selection<\/li>/);
  assert.match(content.innerHTML, /Turn #4 · Skipped · turn no longer exists<\/li>/);
  assert.doesNotMatch(content.innerHTML, /Turn #4 is no longer listed/);
  await select(3);
  const retryCurrentAttempt = retry();
  assert.deepEqual(requests[1], {jobs: [{id: 3, attempt: 2}], repo: first});
  finish({results: [{id: 3, outcome: "queued"}]});
  await retryCurrentAttempt;
  const singleRetry = clickButton({retry: "5", attempt: "1"});
  assert.deepEqual(requests[2], {job: 5, attempt: 1});
  finish({id: 5, status: "queued"});
  await singleRetry;
});

test("a failed retry request keeps its selection and a late response stays in its own scope", async () => {
  const repository = "/checkouts/source";
  const jobs = [{id: 3, attempts: 4, repository, stage: "implement", status: "failed"}];
  const requests = [];
  let finish;
  const {element, clickButton, renderView, document} = mockWorkspace([repository], [], {jobs, retryApi(request) {
    requests.push(request);
    if (requests.length === 1) return Promise.reject(new Error("Connection interrupted"));
    return new Promise(resolve => { finish = resolve; });
  }});
  const content = element("#content");
  await renderView();
  await clickButton({page: "turns"});
  await renderView();
  await content.listeners.get("change")({target: {dataset: {selectTurn: "3"}, checked: true}});
  element('[data-action="retry-selected"]').focus();
  await clickButton({action: "retry-selected"});
  assert.match(content.innerHTML, /role="alert">Connection interrupted/);
  assert.match(content.innerHTML, /Retry selected \(1\)/);
  assert.equal(document.activeElement, element("[data-retry-feedback]"));
  const retried = clickButton({action: "retry-selected"});
  element("#repo-filter").listeners.get("change")({target: {value: repository}});
  await renderView();
  finish({results: [{id: 3, outcome: "queued"}]});
  await retried;
  const expected = {jobs: [{id: 3, attempt: 4}], repo: null};
  assert.deepEqual(requests, [expected, expected]);
  assert.match(content.innerHTML, /Retry selected \(0\)/);
  assert.doesNotMatch(content.innerHTML, /Connection interrupted|Retry results/);
});

test("Turns and Discussion show the model settings recorded for each run", async () => {
  const repository = "/checkouts/source";
  const initial = {model: null, effective_model: "provider/<first>", reasoning_effort: "high", fast_mode: true,
    effective_reasoning_effort: "high", effective_fast_mode: false};
  const resumed = {model: "provider/second", reasoning_effort: "low", fast_mode: false, effective_fast_mode: false};
  const inherited = {model: null, effective_model: "provider/reviewer", reasoning_effort: null, fast_mode: null,
    effective_reasoning_effort: "medium", effective_fast_mode: true};
  const legacy = {model: null, reasoning_effort: null, fast_mode: null};
  const turns = [
    {id: 4, repository, stage: "implement", status: "done", model_info: resumed},
    {id: 5, repository, stage: "code_review", status: "running", model_info: inherited},
    {id: 6, repository, stage: "help", status: "queued", model_info: null},
    {id: 7, repository, stage: "implement", status: "done", model_info: legacy},
  ];
  const created = "2026-12-10 10:00:00";
  const messages = [
    {id: 10, job: 4, speaker: "author", body: "[input] Which option?", model_info: initial, created},
    {id: 11, job: 4, speaker: "user", body: "Option two", created},
    {id: 12, job: 4, speaker: "author", body: "[submit] Applied", model_info: resumed, created},
    {id: 13, job: 7, speaker: "author", body: "[submit] Older run", model_info: legacy, created},
  ];
  const task = {id: 1, title: "Record options", repository, state: "active", issues: [], turns};
  const {element, clickButton, renderView} = mockWorkspace([repository], [task], {
    threads: new Map([[task.id, messages]]), jobs: turns,
  });
  const content = element("#content");
  await renderView();
  await clickButton({tab: "discussion"});
  const entries = [...content.innerHTML.matchAll(/<article\b[^>]*id="message-(\d+)"[^>]*>(.*?)<\/article>/gs)];
  const discussion = new Map(entries.map(([, id, html]) => [id, html]));
  assert.match(discussion.get("10"), /Model Codex default \(provider\/&lt;first&gt;\) · Reasoning high · Fast mode off \(on requested\)/);
  assert.doesNotMatch(discussion.get("11"), /Model|Fast mode/);
  assert.match(discussion.get("12"), /Model provider\/second · Reasoning low · Fast mode off/);
  assert.match(discussion.get("13"), /Model Codex default · Reasoning Codex default · Fast mode default/);
  function checkTurns() {
    assert.match(content.innerHTML, /Model provider\/second · Reasoning low · Fast mode off/);
    assert.match(content.innerHTML, /Model Codex default \(provider\/reviewer\) · Reasoning Codex default \(medium\) · Fast mode Codex default \(on\)/);
    assert.match(content.innerHTML, /Model Codex default · Reasoning Codex default · Fast mode default/);
    assert.equal(content.innerHTML.match(/Fast mode/g).length, 3);
  }
  await clickButton({tab: "turns"});
  checkTurns();
  await clickButton({page: "turns"});
  await renderView();
  checkTurns();
});

test("Issues shows each decision maker and opens the exact review or human reason in Discussion", async () => {
  const repository = "/checkouts/source";
  const issues = [
    {id: 1, body: "First finding", opener: "user", state: "resolved", decision_message: 12},
    {id: 2, body: "Second finding", opener: "reviewer", state: "dismissed", decision_message: 12},
    {id: 3, body: "Third finding", opener: "user", state: "dismissed", decision_message: 15},
    {id: 4, body: "Old finding", opener: "reviewer", state: "resolved", decision_message: null},
  ];
  const task = {id: 1, title: "Verify decisions", repository, state: "delivered", issues, turns: []};
  const created = "2026-12-10 10:00:00";
  const messages = [
    {id: 8, job: 6, speaker: "reviewer", body: "Issue #4 resolved: Historical reason", created},
    {id: 11, job: 9, speaker: "reviewer", body: "[input] Earlier question", created},
    {id: 12, job: 9, speaker: "reviewer", body: "[approve] Both findings verified", created},
    {id: 15, speaker: "user", body: "Issue #3 dismissed:   Keep <old> & new.\n  Signed.  ", created},
  ];
  const {element, clickButton, renderView} = mockWorkspace([repository], [task], {threads: new Map([[task.id, messages]])});
  const content = element("#content");
  await renderView();
  await clickButton({tab: "issues"});
  const cards = new Map([...content.innerHTML.matchAll(/<article class="entry"><div class="item-head"><strong>Issue #(\d+)<\/strong>([\s\S]*?)<\/article>/g)]
    .map(([, id, body]) => [id, body]));
  assert.match(cards.get("1"), /Opened by user · Resolved by reviewer/);
  assert.match(cards.get("2"), /Opened by reviewer · Dismissed by reviewer/);
  for (const id of ["1", "2"]) {
    assert.match(cards.get(id), /data-tab="discussion" data-message="12">View review from turn #9</);
  }
  assert.match(cards.get("3"), /Dismissed by user/);
  assert.ok(cards.get("3").includes("<p>Issue #3 dismissed:   Keep &lt;old&gt; &amp; new.\n  Signed.  </p>"));
  assert.match(cards.get("3"), /data-tab="discussion" data-message="15"/);
  assert.doesNotMatch(cards.get("4"), /Resolved by|data-message/);
  assert.doesNotMatch(content.innerHTML, /Both findings verified/);

  for (const id of [12, 15]) {
    let focused = false;
    let scrolled = false;
    const target = element(`#message-${id}`);
    target.focus = () => { focused = true; };
    target.scrollIntoView = () => { scrolled = true; };
    await clickButton({tab: "discussion", message: String(id)});
    assert.match(content.innerHTML, /data-tab="discussion" aria-current="true"/);
    assert.ok(content.innerHTML.includes(`id="message-${id}" tabindex="-1"`));
    assert.ok(content.innerHTML.includes(`Message #${id} ·`));
    assert.ok(content.innerHTML.includes("Issue #4 resolved: Historical reason"));
    assert.equal(focused, true);
    assert.equal(scrolled, true);
    await clickButton({tab: "issues"});
  }
});

test("the task details show a deferred remote branch check after submission", async () => {
  const repository = "/checkouts/source";
  const task = {id: 1, title: "TRIM", repository, state: "draft", turns: []};
  const warning = "Remote branch availability could not be checked.";
  const {element, clickButton, renderView} = mockWorkspace([repository], [task], {submitWarning: warning});
  await renderView();
  await clickButton({action: "submit"});
  await renderView();
  assert.ok(element("#content").innerHTML.includes(`<p class="hint" role="status">${warning}</p>`));
  assert.doesNotMatch(element("#content").innerHTML, /data-action="submit"/);
});

test("the work order targets each blocked turn and Turns also accepts custom answers", async () => {
  const repository = "/checkouts/source";
  const question = {question: "Keep the <old> interface?\nIt works with existing callers.",
    options: ["Keep <old>", "Adopt the new interface"]};
  const task = {id: 4, title: "Update interface", repository, state: "active", waiting_input: true, turns: [],
    turn_summary: [{stage: "implement", status: "waiting_input", count: 1}, {stage: "help", status: "failed", count: 1}]};
  const turn = {id: 7, task: task.id, attempts: 2, repository, stage: "implement", status: "waiting_input",
    input_request: question};
  const failed = {id: 8, task: task.id, attempts: 1, repository, stage: "help", status: "failed"};
  task.turns.push(turn, failed);
  const {element, views, replies, retries, clickButton, renderView} = mockWorkspace([repository], [task], {
    jobs: [turn, failed],
  });
  const content = element("#content");
  await renderView();
  assert.match(taskRow(content.innerHTML, task.id), /Implementation · Waiting for input/);
  assert.match(content.innerHTML, /Needs attention.*?Keep the &lt;old&gt; interface\?.*?existing callers/s);
  assert.match(content.innerHTML, /data-answer="7" data-choice="0">Keep &lt;old&gt;<\/button>/);
  assert.match(content.innerHTML, /data-answer="7" data-choice="1">Adopt the new interface<\/button>/);
  assert.match(content.innerHTML, /data-answer="7">Write a custom answer<\/button>/);
  assert.match(content.innerHTML, /data-retry="8" data-attempt="1"/);
  assert.doesNotMatch(content.innerHTML, /data-retry="7"|data-answer="8"/);
  await clickButton({retry: "8", attempt: "1"});
  assert.deepEqual(retries, [{job: 8, attempt: 1}]);
  assert.equal(replies.length, 0);
  const pendingView = views.at(-1);
  await clickButton({answer: "7", choice: "1"});
  assert.deepEqual(replies, [{task: 4, job: 7, attempt: 2, message: "Adopt the new interface"}]);
  assert.equal(views.at(-1), pendingView);
  assert.equal(content.inert, false);
  failed.status = "queued";
  task.turn_summary = [{stage: "implement", status: "queued", count: 1}, {stage: "help", status: "queued", count: 1}];
  await renderView(pendingView);
  assert.match(taskRow(content.innerHTML, task.id), /Implementation · Queued/);
  assert.doesNotMatch(content.innerHTML, /data-answer|data-retry/);
  assert.match(content.innerHTML, /data-tab="overview" aria-current="true"/);

  turn.status = "waiting_input";
  turn.attempts = 3;
  turn.input_request = question;
  await clickButton({page: "turns"});
  await renderView();
  assert.match(content.innerHTML, /Keep the &lt;old&gt; interface/);
  await clickButton({answer: "7"});
  assert.equal(element("#dialog-title").textContent, "Answer the agent");
  assert.match(element("#fields").innerHTML, /Keep the &lt;old&gt; interface.*?<textarea name="message" required>/s);
  assert.equal(replies.length, 1);
  await element("#editor").listeners.get("submit")({preventDefault() {},
    currentTarget: new Map([["message", "Keep both interfaces for one release"]])});
  assert.deepEqual(replies.at(-1), {task: 4, job: 7, attempt: 3, message: "Keep both interfaces for one release"});
  assert.equal(element("#dialog").open, false);
  assert.equal(views.at(-1).request.page, "turns");
});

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

test("Overview refreshes only for changes to its selected checkout", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const repos = [first, second];
  const {overviews, clickButton, renderView} = mockWorkspace(repos);

  await renderView();
  await clickButton({repository: first});
  await renderView(undefined, repos, {repository_versions: {}});
  assert.deepEqual(overviews, [first]);

  await renderView(undefined, repos, {repository_version: 1, repository_versions: {[second]: 1}});
  assert.deepEqual(overviews, [first]);

  await renderView(undefined, repos, {repository_version: 2, repository_versions: {[first]: 2, [second]: 1}});
  assert.deepEqual(overviews, [first, first]);
});

test("Overview displays a post-merge hook failure alongside the landed merge", async () => {
  const repository = "/checkouts/source";
  const branch = {id: 1, title: "Ready branch", branch: "feature", revision: "approved-sha"};
  const {element, clickButton, renderView} = mockWorkspace([repository], [], {
    overview: {connection: "local", remotes: [], base: "main", project: null, branches: [branch]},
    mergeResult: {revision: branch.revision, hook_error: "Notification failed <hook>"},
  });
  await renderView();
  await clickButton({repository});
  await renderView();
  await clickButton({integrate: String(branch.id)});
  await element("#editor").listeners.get("submit")({preventDefault() {}, currentTarget: new Map()});
  await renderView();
  assert.match(element("#content").innerHTML,
    /Merged feature into local main\. The post-merge hook reported an error\. Notification failed &lt;hook&gt;/);
});

test("repository status refresh preserves the New task button for a registered checkout", async () => {
  const repositories = [];
  const {element, repositoryStatuses, clickButton, renderView} = mockWorkspace(repositories, [], {
    deferRepositoryStatus: true,
  });
  await renderView();
  await clickButton({page: "repositories"});
  await renderView();
  const actions = element("#page-actions");
  assert.equal(actions.firstElementChild, null);
  assert.match(element("#content").innerHTML, /No repositories yet/);

  repositories.push("/checkouts/first");
  await renderView();
  assert.match(element("#content").innerHTML, /Loading repository/);
  const newTask = actions.firstElementChild;
  assert.equal(newTask.dataset.action, "new");
  repositoryStatuses[0]();
  await setImmediate();
  assert.match(element("#content").innerHTML, /Local only/);
  assert.equal(actions.firstElementChild, newTask);
});

test("fork controls change the PR target and sync the fork independently", async () => {
  const repo = "/checkouts/fork";
  const fork = "github.com/team/fork";
  const original = "github.com/team/project";
  const branch = {id: 1, title: "Reviewed branch", branch: "task-1", revision: "abc123"};
  const actions = [];
  let project = fork;
  const repositoryApi = (command, request) => {
    if (command === "repository-status") {
      return {connection: "network", remotes: ["origin", "upstream", "stale"], remote: "origin", project,
        source_project: fork, upstream_project: original, base: project === fork ? "fork-main" : "stable",
        discovery_warning: "Could not verify these GitHub remotes (stale).",
        branches: [branch], pulls: [{number: 7, title: "Open PR", base: "stable", head: "topic"}]};
    }
    actions.push({command, request});
    if (command === "set-pr-target") project = request.project;
    if (command === "create-pr") return {number: 8};
    if (command === "sync-fork") return {base: "fork-main", updated: true};
    return {project};
  };
  const {element, clickButton, renderView} = mockWorkspace([repo], [], {repositoryApi});
  const content = element("#content");
  const submit = () => element("#editor").listeners.get("submit")({preventDefault() {}, currentTarget: new Map()});

  await renderView();
  await clickButton({repository: repo});
  await renderView();
  assert.match(content.innerHTML, /<option value="github.com\/team\/fork" selected>/);
  assert.match(content.innerHTML, /Could not verify these GitHub remotes \(stale\)/);
  assert.match(content.innerHTML, /data-action="sync-fork"/);
  await content.listeners.get("change")({target: {id: "pr-target", value: original}});
  await setImmediate();
  assert.match(content.innerHTML, /<option value="github.com\/team\/project" selected>/);
  assert.match(content.innerHTML, /href="https:\/\/github.com\/team\/project\/pull\/7"/);
  await clickButton({integrate: "1"});
  assert.match(element("#fields").innerHTML, /<code>stable<\/code>/);
  await submit();
  await renderView();
  await clickButton({action: "sync-fork"});
  assert.equal(element("#dialog-title").textContent, "Sync fork?");
  await submit();
  await renderView();
  assert.match(content.innerHTML, /Synced the fork’s fork-main branch/);
  assert.match(content.innerHTML, /<option value="github.com\/team\/project" selected>/);
  assert.deepEqual(actions, [
    {command: "set-pr-target", request: {repo, project: original, source_project: fork}},
    {command: "create-pr", request: {repo, task: 1, revision: branch.revision, project: original, base: "stable",
      source_project: fork}},
    {command: "sync-fork", request: {repo, source_project: fork, upstream_project: original}},
  ]);
});

test("an unavailable saved PR target keeps checkout details and allows a verified fork reset", async () => {
  const repo = "/checkouts/fork";
  const fork = "github.com/team/fork";
  const actions = [];
  let canReset = false;
  let unavailable = true;
  const repositoryApi = (command, request) => {
    if (command === "set-pr-target") {
      actions.push(request);
      unavailable = false;
      return {project: fork};
    }
    assert.equal(command, "repository-status");
    return {connection: "network", remotes: ["fork"], remote: "fork", source_project: fork,
      project: unavailable ? null : fork, base: unavailable ? null : "fork-main", checkout_branch: "personal",
      dirty: true, destination_error: unavailable ? "Original unavailable" : null,
      can_reset_to_fork: canReset, branches: [], pulls: []};
  };
  const {element, clickButton, renderView} = mockWorkspace([repo], [], {repositoryApi});
  await renderView();
  await clickButton({repository: repo});
  await renderView();
  const content = element("#content");
  const {innerHTML} = content;
  assert.match(innerHTML, /Network remote/);
  assert.match(innerHTML, /personal/);
  assert.match(innerHTML, /Uncommitted changes/);
  assert.match(innerHTML, /Original unavailable/);
  assert.match(innerHTML, /data-action="refresh-repository"/);
  assert.doesNotMatch(innerHTML, /id="pr-target"|data-action="(sync-fork|reset-pr-target)"|data-integrate|data-merge-pr/);

  canReset = true;
  await clickButton({action: "refresh-repository"});
  await setImmediate();
  assert.match(content.innerHTML, /data-action="reset-pr-target"/);
  assert.doesNotMatch(content.innerHTML, /data-action="sync-fork"|data-integrate|data-merge-pr/);
  await clickButton({action: "reset-pr-target"});
  await setImmediate();
  assert.deepEqual(actions, [{repo, project: fork, source_project: fork}]);
  assert.match(content.innerHTML, /fork-main/);
  assert.doesNotMatch(content.innerHTML, /Original unavailable|data-action="reset-pr-target"/);
});

test("an unverified secondary remote keeps origin PRs visible and confirms origin in action dialogs", async () => {
  const repo = "/checkouts/project";
  const project = "github.com/team/project";
  const confirmation = "github.com/1";
  const branch = {id: 1, title: "Reviewed branch", branch: "task-1", revision: "abc123"};
  const pull = {number: 7, title: "Open PR", base: "stable", head: "topic", revision: "def456"};
  const actions = [];
  const confirmedRefreshes = [];
  let mergeConfirmationRequired = false;
  const repositoryApi = (command, request) => {
    if (command === "repository-status") {
      if (request.origin_confirmation) {
        confirmedRefreshes.push(request);
        mergeConfirmationRequired = false;
      }
      return {connection: "network", remotes: ["origin", "stale"], remote: "origin", project,
        source_project: project, base: "stable", origin_confirmation: confirmation,
        merge_confirmation_required: mergeConfirmationRequired,
        discovery_warning: "Could not verify these GitHub remotes (stale).", branches: [branch], pulls: [pull]};
    }
    actions.push({command, request});
    return {number: 8};
  };
  const {element, clickButton, renderView} = mockWorkspace([repo], [], {repositoryApi});
  const submit = () => element("#editor").listeners.get("submit")({preventDefault() {}, currentTarget: new Map()});

  await renderView();
  await clickButton({repository: repo});
  await renderView();
  assert.match(element("#content").innerHTML, /href="https:\/\/github.com\/team\/project\/pull\/7"/);
  await clickButton({integrate: "1"});
  assert.match(element("#fields").innerHTML, /verified <code>origin<\/code>/);
  assert.equal(actions.length, 0);
  await submit();
  await renderView();
  await clickButton({mergePr: "7"});
  assert.match(element("#fields").innerHTML, /verified <code>origin<\/code>/);
  assert.equal(actions.length, 1);
  await submit();
  const destination = {repo, project, source_project: project, base: "stable", origin_confirmation: confirmation};
  assert.deepEqual(actions, [
    {command: "create-pr", request: {...destination, task: 1, revision: branch.revision}},
    {command: "merge-pr", request: {...destination, number: 7, revision: pull.revision}},
  ]);

  await renderView();
  mergeConfirmationRequired = true;
  await clickButton({action: "refresh-repository"});
  await setImmediate();
  assert.match(element("#content").innerHTML, /data-action="confirm-merged-tasks"/);
  await clickButton({action: "confirm-merged-tasks"});
  assert.match(element("#fields").innerHTML, /<code>github\.com\/team\/project<\/code>/);
  assert.deepEqual(confirmedRefreshes, []);
  await submit();
  await renderView();
  assert.deepEqual(confirmedRefreshes, [{repo, origin_confirmation: confirmation}]);
  assert.doesNotMatch(element("#content").innerHTML, /data-action="confirm-merged-tasks"/);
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

  await clickButton({page: "turns"});
  await renderView();
  element("#repo-filter").listeners.get("change")({target: {value: defaultRepository}});
  await renderView();
  await clickButton({repository: other});
  await renderView();
  await clickButton({repositoryPage: "tasks"});
  await renderView();
  await clickButton({page: "turns"});
  assert.equal(views.at(-1).request.repo, other);
  await renderView();
  await clickButton({page: "helper"});
  await renderView();
  await checkHelperCheckout(other);
});

test("registering and removing a checkout from its Overview preserves its task history", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const history = {id: 1, title: "Saved checkout history", repository: second, state: "draft", turns: []};
  const {element, clickButton, renderView} = mockWorkspace([first], [history]);
  function submitDialog(fields) {
    return element("#editor").listeners.get("submit")({preventDefault() {}, currentTarget: new Map(fields)});
  }

  await renderView();
  await clickButton({action: "add-repo"});
  await submitDialog([["path", second]]);
  await renderView();
  assert.equal(element("#page-title").textContent, "second");
  assert.match(element("#repository-list").innerHTML, /data-repository="\/checkouts\/second"/);

  await clickButton({action: "remove-repo"});
  assert.equal(element("#dialog-title").textContent, "Remove repository?");
  assert.match(element("#fields").innerHTML, /<p class="mono">\/checkouts\/second<\/p>/);
  await submitDialog([]);
  await renderView();
  assert.equal(element("#page-title").textContent, "first");
  assert.match(element("#repository-list").innerHTML, /data-repository="\/checkouts\/first"/);
  assert.doesNotMatch(element("#repository-list").innerHTML, /data-repository="\/checkouts\/second"/);

  await clickButton({action: "all-tasks"});
  await renderView();
  assert.match(element("#content").innerHTML, /<h2>Saved checkout history<\/h2>/);
});

test("All tasks and repository Tasks show current work and concurrent problems on the corresponding rows", async () => {
  const repository = "/checkouts/first";
  const other = "/checkouts/second";
  const mixed = {id: 1, title: "Improve error reporting", repository, state: "active", turns: [],
    turn_summary: [{stage: "design_review", status: "waiting_input", count: 1},
      {stage: "help", status: "failed", count: 1}, {stage: "help", status: "running", count: 1}]};
  const queued = {id: 2, title: "Update logging", repository, state: "active", turns: [],
    turn_summary: [{stage: "implement", status: "queued", count: 1}]};
  const delivered = {id: 3, title: "Fix timestamps", repository: other, state: "delivered", turns: [],
    turn_summary: [{stage: "auto_merge", status: "queued", count: 1}, {stage: "experiment", status: "queued", count: 2}]};
  const {element, requests, views, renderView, clickButton} = mockWorkspace([repository, other],
    [mixed, queued, delivered]);
  const content = element("#content");
  function checkMixed() {
    const row = taskRow(content.innerHTML, mixed.id);
    assert.match(row, />Active</);
    assert.match(row, /Design review · Waiting for input/);
    assert.match(row, /Helper · Failed/);
    assert.match(row, /Helper · Running/);
    assert.doesNotMatch(row, /Automatic merge|Implementation/);
  }

  await renderView();
  checkMixed();
  assert.match(taskRow(content.innerHTML, queued.id), /Implementation · Queued/);
  const deliveredRow = taskRow(content.innerHTML, delivered.id);
  assert.match(deliveredRow, />Delivered</);
  assert.match(deliveredRow, /Automatic merge · Queued/);
  assert.match(deliveredRow, /Experiment · Queued ×2/);
  // The initial view and its long poll serve every row.
  assert.deepEqual(requests.filter(path => path !== "/api/provider-quotas"), ["/api/view", "/api/view"]);

  await clickButton({repository});
  await renderView();
  await clickButton({repositoryPage: "tasks"});
  await renderView();
  checkMixed();
  assert.doesNotMatch(content.innerHTML, /Fix timestamps|Automatic merge · Queued/);
  assert.match(taskRow(content.innerHTML, mixed.id), /aria-pressed="false"/);
  await clickButton({task: String(mixed.id)});
  assert.equal(views.at(-1).request.task, mixed.id);
  await renderView();
  assert.match(content.innerHTML, /<h2>Improve error reporting<\/h2>/);
  assert.match(taskRow(content.innerHTML, mixed.id), /aria-pressed="true"/);

  queued.turn_summary[0].status = "running";
  const requestCount = requests.length;
  await renderView();
  const refreshed = taskRow(content.innerHTML, queued.id);
  assert.match(refreshed, /Implementation · Running/);
  assert.doesNotMatch(refreshed, /Queued/);
  assert.match(taskRow(content.innerHTML, mixed.id), /aria-pressed="true"/);
  assert.deepEqual(requests.slice(requestCount), ["/api/view"]);
});

test("empty task queues keep their scope-specific guidance", async () => {
  const repository = "/checkouts/empty";
  const {element, clickButton, renderView} = mockWorkspace([repository], [
    {id: 1, title: "Already merged", repository, state: "merged", turns: []},
  ]);
  const content = element("#content");
  function checkEmpty() {
    assert.match(content.innerHTML, /No tasks in this view\./);
    assert.doesNotMatch(content.innerHTML, /data-task=|Already merged/);
  }

  await renderView();
  checkEmpty();
  assert.match(content.innerHTML, /Select a repository to draft a task/);
  assert.doesNotMatch(content.innerHTML, /data-action="new"/);
  await clickButton({repository});
  await renderView();
  await clickButton({repositoryPage: "tasks"});
  await renderView();
  checkEmpty();
  assert.match(content.innerHTML, /Create a task/);
  assert.match(content.innerHTML, /data-action="new"/);
  await clickButton({action: "new"});
  assert.equal(element("#dialog-title").textContent, "New task");
  assert.match(element("#fields").innerHTML, /value="\/checkouts\/empty"[^>]* selected>/);
});

test("refreshing the scoped queue keeps keyboard focus on New task", async () => {
  const repository = "/checkouts/first";
  const {document, element, clickButton, renderView} = mockWorkspace([repository]);
  await renderView();
  await clickButton({repository});
  await renderView();
  await clickButton({repositoryPage: "tasks"});
  await renderView();

  const content = element("#content");
  assert.match(content.innerHTML, /data-action="new"/);
  const queue = {dataset: {scope: repository}, scrollTop: 0};
  const replacement = {dataset: {action: "new"}, focus() { document.activeElement = this; }};
  content.querySelector = selector => {
    if (selector === ".queue") return queue;
    if (selector === '[data-action="new"]') return replacement;
    return null;
  };
  document.activeElement = {dataset: {action: "new"}};
  await renderView();
  assert.equal(document.activeElement, replacement);

  const filter = element("#merged-filter");
  document.activeElement = filter;
  await renderView();
  assert.equal(document.activeElement, filter);
});

test("Show merged works in All tasks and keeps the selected checkout on Tasks", async () => {
  const first = "/checkouts/first";
  const removed = "/checkouts/removed";
  const tasks = [
    {id: 1, repository: first, title: "First draft", state: "draft", turns: []},
    {id: 2, repository: first, title: "First merged task", state: "merged", turns: []},
    {id: 3, repository: removed, title: "Removed checkout history", state: "merged", turns: []},
  ];
  const {element, views, clickButton, renderView} = mockWorkspace([first], tasks);
  const toggleMerged = checked => {
    const checkbox = element("#merged-filter");
    checkbox.checked = checked;
    checkbox.listeners.get("change")();
  };

  assert.equal(views.at(-1).request.include_merged, false);
  await renderView();
  assert.equal(element("#repo-tools").hidden, false);
  assert.equal(element("#merged-label").hidden, false);
  assert.equal(element("#scope-label").hidden, true);
  assert.doesNotMatch(element("#content").innerHTML, /First merged task|Removed checkout history/);

  toggleMerged(true);
  assert.equal(views.at(-1).request.include_merged, true);
  assert.equal(views.at(-1).request.repo, null);
  await renderView();
  assert.match(element("#content").innerHTML, /Removed checkout history/);

  await clickButton({repository: first});
  assert.equal(views.at(-1).request.include_merged, false);
  await renderView();
  assert.equal(element("#repo-tools").hidden, true);
  await clickButton({repositoryPage: "tasks"});
  assert.equal(views.at(-1).request.include_merged, true);
  assert.equal(views.at(-1).request.repo, first);
  await renderView();
  assert.match(element("#content").innerHTML, /First merged task/);
  assert.doesNotMatch(element("#content").innerHTML, /Removed checkout history/);

  toggleMerged(false);
  assert.equal(views.at(-1).request.include_merged, false);
  assert.equal(views.at(-1).request.repo, first);
  await renderView();
  assert.match(element("#content").innerHTML, /First draft/);
  assert.doesNotMatch(element("#content").innerHTML, /First merged task/);

  await clickButton({page: "turns"});
  await renderView();
  assert.equal(element("#repo-tools").hidden, false);
  assert.equal(element("#merged-label").hidden, true);
  assert.equal(element("#scope-label").hidden, false);
});

test("saving a new draft opens its chosen checkout when the Overview poll resolves at the same time", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const otherDraft = {id: 1, title: "Other draft", repository: second, state: "draft", experiments: 1, turns: []};
  const tasks = [otherDraft];
  const {element, views, drafts, submissions, clickButton, submitForm, renderView} = mockWorkspace([first, second], tasks);

  await renderView();
  await clickButton({repository: second});
  await renderView();
  const overviewPoll = views.at(-1);
  assert.equal(overviewPoll.request.page, "repositories");
  await clickButton({action: "new"});
  assert.match(element("#fields").innerHTML, /<option value="\/checkouts\/second"[^>]* selected>/);
  assert.match(element("#fields").innerHTML, /name="experiments" checked>/);
  assert.match(element("#fields").innerHTML, /name="auto_merge"\s*>/);
  assert.match(element("#fields").innerHTML, /can land it on the new target branch/);
  assert.match(element("#fields").innerHTML, /name="branch"/);
  assert.match(element("#fields").innerHTML, /<input name="title" type="text" value="">/);
  // Choose another checkout and leave Allow experiments unchecked.
  const saved = submitForm({title: "", description: "New draft\nDetails for the task", repo: first, priority: "", revision: "",
    branch: " storage/disk/improve-trim-admission ", auto_merge: "on"}, element("#save"));
  const {request, save} = drafts[0];
  assert.equal(request.repo, first);
  assert.equal(request.title, "");
  assert.equal(request.description, "New draft\nDetails for the task");
  assert.equal(request.experiments, false);
  assert.equal(request.auto_merge, true);
  assert.equal(request.branch, "storage/disk/improve-trim-admission");
  const newDraft = save("New draft");
  // Let the save response start processing, then deliver the outgoing poll's response.
  await Promise.resolve();
  await renderView(overviewPoll);
  await saved;

  assert.deepEqual(submissions, []);
  assert.equal(views.at(-1).request.page, "tasks");
  assert.equal(views.at(-1).request.task, newDraft.id);
  assert.equal(views.at(-1).request.repo, first);
  await renderView();
  assert.equal(element("#page-title").textContent, "first");
  assert.match(element("#content").innerHTML, /<h2>New draft<\/h2>/);
  assert.match(element("#content").innerHTML, /<dt>Experiments<\/dt><dd class="mono">Disabled<\/dd>/);
  assert.match(element("#content").innerHTML, /<dt>Branch<\/dt><dd class="mono">storage\/disk\/improve-trim-admission<\/dd>/);
  assert.match(element("#content").innerHTML, /<dt>Automatic merge<\/dt><dd class="mono">Enabled<\/dd>/);
  await clickButton({action: "edit"});
  assert.match(element("#fields").innerHTML, /name="auto_merge" checked>/);
});

test("clearing a saved draft title sends the empty title and displays the generated one", async () => {
  const repository = "/checkouts/source";
  const draft = {id: 1, repository, title: "Original title", description: "Generated title\nMore details",
    state: "draft", priority: 0, revision: null, branch: null, criteria: "", experiments: 1, turns: []};
  const {element, edits, clickButton, submitForm, renderView} = mockWorkspace([repository], [draft]);

  await renderView();
  await clickButton({action: "edit"});
  assert.match(element("#fields").innerHTML, /<input name="title" type="text" value="Original title">/);
  const saved = submitForm({title: "", description: draft.description, priority: "0", revision: "", branch: "",
    criteria: "", experiments: "on"}, element("#save"));

  assert.equal(edits.length, 1);
  assert.deepEqual(edits[0].request, {task: draft.id, title: ""});
  edits[0].save("Generated title");
  await saved;
  await renderView();
  assert.match(element("#content").innerHTML, /<h2>Generated title<\/h2>/);
});

test("submitting a new task with a generated title queues it in the chosen checkout", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const warning = "Remote branch availability could not be checked.";
  let finishSubmission;
  const submissionGate = new Promise(resolve => { finishSubmission = resolve; });
  const {element, views, drafts, submissions, clickButton, submitForm, renderView} =
    mockWorkspace([first, second], [], {submitWarning: warning, submissionGate});
  await renderView();
  await clickButton({repository: first});
  await renderView();
  await clickButton({action: "new"});
  assert.equal(element("#save").textContent, "Save draft");
  assert.equal(element("#submit-task").hidden, false);
  const dialog = element("#dialog");
  const close = element(".dialog-foot [data-action=close]");

  const fields = {title: "", repo: second, description: "Submit immediately\nImplement the change",
    criteria: "A turn is queued", priority: "7", revision: " main ", branch: "", design: "on", experiments: "on",
    auto_merge: "on"};
  const queued = submitForm(fields, element("#submit-task"));
  assert.equal(element("#fields").inert, true);
  assert.equal(element("#save").disabled, true);
  assert.equal(element("#submit-task").disabled, true);
  assert.equal(close.disabled, false);
  assert.equal(close.textContent, "Close");
  assert.equal(element("#form-status").hidden, false);
  await submitForm(fields, element("#save"));
  assert.equal(drafts.length, 1);
  assert.deepEqual(submissions, []);
  assert.deepEqual(drafts[0].request, {...fields, priority: 7, revision: "main", branch: null,
    design: true, experiments: true, auto_merge: true});
  const draft = drafts[0].save("Submit immediately");
  await setImmediate();
  assert.deepEqual(submissions, [draft.id]);
  assert.equal(element("#fields").inert, true);
  finishSubmission();
  await queued;

  assert.equal(dialog.open, false);
  assert.equal(element("#fields").inert, false);
  assert.equal(close.textContent, "Cancel");
  assert.equal(element("#form-status").hidden, true);
  assert.equal(views.at(-1).request.task, draft.id);
  assert.equal(views.at(-1).request.repo, second);
  await renderView();
  assert.match(element("#content").innerHTML, /<h2>Submit immediately<\/h2>/);
  assert.match(element("#content").innerHTML, /class="badge active"/);
  assert.match(element("#content").innerHTML, /<dt>Automatic merge<\/dt><dd class="mono">Enabled<\/dd>/);
  assert.ok(element("#content").innerHTML.includes(warning));
});

test("a failed new task save restores editing and allows a corrected draft to be saved", async () => {
  const repository = "/checkouts/source";
  const {element, drafts, submissions, clickButton, submitForm, renderView} = mockWorkspace([repository]);
  await renderView();
  await clickButton({repository});
  await renderView();
  await clickButton({action: "new"});
  const fields = {title: "Correct the branch", repo: repository, priority: "", revision: "", branch: "feature"};
  const queued = submitForm(fields, element("#submit-task"));
  const error = "Enter a branch name in the form area/component/feature";
  drafts[0].reject(error);
  await queued;

  assert.equal(element("#dialog").open, true);
  assert.equal(element("#fields").inert, false);
  assert.equal(element("#save").disabled, false);
  assert.equal(element("#submit-task").disabled, false);
  assert.equal(element("#form-error").textContent, error);
  const saved = submitForm({...fields, branch: "area/component/feature"}, element("#save"));
  assert.equal(drafts[1].request.branch, "area/component/feature");
  drafts[1].save();
  await saved;
  assert.equal(element("#dialog").open, false);
  assert.deepEqual(submissions, []);
});

test("a failed new task submission opens the saved draft and can be retried", async () => {
  const repository = "/checkouts/source";
  const error = "Another submission is in progress in this checkout. Retry shortly.";
  const {element, drafts, submissions, clickButton, submitForm, renderView} =
    mockWorkspace([repository], [], {firstSubmitError: error});
  await renderView();
  await clickButton({repository});
  await renderView();
  await clickButton({action: "new"});
  const queued = submitForm({title: "Retry submission", repo: repository, priority: "", revision: "", branch: ""},
    element("#submit-task"));
  const draft = drafts[0].save();
  await queued;
  await renderView();

  assert.equal(element("#dialog").open, false);
  assert.match(element("#content").innerHTML, /<h2>Retry submission<\/h2>/);
  assert.ok(element("#content").innerHTML.includes(`<p class="error" role="alert">${error}</p>`));
  assert.match(element("#content").innerHTML, /class="badge draft"/);
  await clickButton({action: "edit"});
  assert.equal(element("#submit-task").hidden, true);
  await clickButton({action: "close"});
  await clickButton({action: "submit"});
  await renderView();
  assert.equal(drafts.length, 1);
  assert.deepEqual(submissions, [draft.id, draft.id]);
  assert.match(element("#content").innerHTML, /class="badge active"/);
});

test("closing a pending draft save leaves the next editor usable", async () => {
  const repository = "/checkouts/source";
  const {element, views, drafts, submissions, clickButton, submitForm, renderView} = mockWorkspace([repository]);
  await renderView();
  await clickButton({repository});
  await renderView();
  await clickButton({action: "new"});
  const fields = {title: "Background draft", repo: repository, priority: "", revision: "", branch: ""};
  const backgroundSave = submitForm(fields, element("#save"));
  await clickButton({action: "close"});
  assert.equal(element("#dialog").open, false);

  await clickButton({action: "new"});
  const nextSave = submitForm({...fields, title: "Next draft"}, element("#save"));
  const overviewPoll = views.at(-1);
  drafts[0].save();
  await backgroundSave;
  assert.equal(element("#dialog").open, true);
  assert.equal(element("#fields").inert, true);
  assert.equal(element("#save").disabled, true);
  assert.equal(views.at(-1), overviewPoll);
  assert.deepEqual(submissions, []);

  const nextDraft = drafts[1].save();
  await nextSave;
  assert.equal(views.at(-1).request.task, nextDraft.id);
  await renderView();
  assert.match(element("#content").innerHTML, /Background draft/);
  assert.match(element("#content").innerHTML, /<h2>Next draft<\/h2>/);
});

test("closing a pending submission lets the user inspect and retry the saved draft", async () => {
  const repository = "/checkouts/source";
  const error = "Another submission is in progress in this checkout. Retry shortly.";
  let finishSubmission;
  const submissionGate = new Promise(resolve => { finishSubmission = resolve; });
  const {element, drafts, submissions, clickButton, submitForm, renderView} =
    mockWorkspace([repository], [], {firstSubmitError: error, submissionGate});
  await renderView();
  await clickButton({repository});
  await renderView();
  await clickButton({action: "new"});
  const queued = submitForm({title: "Background submission", repo: repository, priority: "", revision: "", branch: ""},
    element("#submit-task"));
  const draft = drafts[0].save();
  await setImmediate();
  await clickButton({action: "close"});
  assert.equal(element("#dialog").open, false);

  await clickButton({repositoryPage: "tasks"});
  await renderView();
  const content = element("#content");
  assert.match(content.innerHTML, /<h2>Background submission<\/h2>/);
  assert.match(content.innerHTML, /disabled>Submitting…<\/button>/);
  await clickButton({action: "submit"});
  assert.deepEqual(submissions, [draft.id]);

  finishSubmission();
  await queued;
  assert.ok(content.innerHTML.includes(`<p class="error" role="alert">${error}</p>`));
  await clickButton({action: "submit"});
  await renderView();
  assert.deepEqual(submissions, [draft.id, draft.id]);
  assert.match(content.innerHTML, /class="badge active"/);
});
