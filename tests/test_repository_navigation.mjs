import assert from "node:assert/strict";
import {webcrypto as crypto} from "node:crypto";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";
import test from "node:test";
import {runInNewContext} from "node:vm";

const source = ["highlight.min.js", "app.js"].map(file =>
  readFileSync(new URL("../zavod/web/" + file, import.meta.url), "utf8")).join("\n");

function browserHistory(initialUrl) {
  const location = new URL(initialUrl);
  const entries = [{url: location.href, state: null}];
  const listeners = new Map();
  let index = 0;
  const move = offset => {
    assert.ok(entries[index + offset], "No history entry in that direction");
    index += offset;
    location.href = entries[index].url;
    listeners.get("popstate")?.({state: entries[index].state});
  };
  const history = {
    get length() { return entries.length; },
    get state() { return entries[index].state; },
    replaceState(state, title, url = location.href) {
      location.href = new URL(url, location).href;
      entries[index] = {state: structuredClone(state), url: location.href};
    },
    pushState(state, title, url) {
      entries.splice(++index);
      this.replaceState(state, title, url);
    },
    back: () => move(-1),
    forward: () => move(1),
  };
  function followFragment(hash) {
    history.pushState(null, "", hash);
    listeners.get("hashchange")?.();
  }
  function unload() {
    listeners.get("pagehide")?.({persisted: false});
    listeners.clear();
  }
  return {location, history, followFragment, unload, matchMedia: () => ({matches: false, addEventListener() {}}),
    addEventListener: (type, handler) => listeners.set(type, handler)};
}

function taskRow(html, id) {
  const row = html.match(new RegExp(`<button\\b[^>]*\\bdata-task="${id}"[^>]*>.*?</button>`, "s"));
  assert.ok(row, `Missing task button #${id}`);
  return row[0];
}

function mockWorkspace(repositories, tasks = [], {
  deferRepositoryStatus = false, repositoryApi, submitWarning, firstSubmitError, submissionGate, reviewGate,
  overview = {connection: "local", remotes: [], branches: []},
  mergeResult, threads = new Map(), jobs = [], retryApi, prorabApi, modelCatalog, hostError, buildApi,
  url = "http://localhost/", storedToken = "test-token", legacyTaskLookup = false,
  browser = browserHistory(url), storage = new Map([["zavod.token", storedToken]]), viewedStorage = {},
} = {}) {
  const elements = new Map();
  const requests = [];
  const views = [];
  const drafts = [];
  const edits = [];
  const deletions = [];
  const submissions = [];
  const diffs = [];
  const imports = [];
  const lineReviews = [];
  const codeReviews = [];
  const replies = [];
  const designDecisions = [];
  const retries = [];
  const skips = [];
  const configWrites = [];
  const prorabWrites = [];
  const clusterWrites = [];
  const hostWrites = [];
  const scheduleChanges = [];
  const restarts = [];
  const overviews = [];
  const repositoryStatuses = [];
  const checkoutStatuses = [];
  const timers = [];
  const retryButtonSelector = '[data-action="retry-selected"]';
  const retryFeedbackSelector = "[data-retry-feedback]";
  const retryControls = new Map();
  const focusable = (dataset, {textContent = "", disabled = false} = {}) => ({
    dataset, disabled, textContent,
    focus(options) {
      this.focusOptions = options;
      if (!this.disabled) document.activeElement = this;
    },
  });
  let click;
  const element = selector => {
    if (selector === retryButtonSelector || selector === retryFeedbackSelector) return retryControls.get(selector) ?? null;
    if (!elements.has(selector)) {
      let html = "";
      elements.set(selector, {
        value: "",
        style: {},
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
          if (selector === "#fields") {
            for (const id of ["#history-query", "#history-search", "#history-results"]) elements.delete(id);
          }
          if (selector === "#content") {
            const {activeElement} = document;
            if (activeElement?.dataset?.taskLink !== undefined || activeElement?.dataset?.answer ||
                [...retryControls.values()].includes(activeElement)) {
              document.activeElement = document.body;
            }
            retryControls.clear();
            const button = markup.match(/<button[^>]*data-action="retry-selected"([^>]*)>\s*([^<]+)/);
            if (button) retryControls.set(retryButtonSelector, focusable({action: "retry-selected"}, {
              disabled: /(?:^|\s)disabled(?:\s|$)/.test(button[1]), textContent: button[2],
            }));
            if (markup.includes("data-retry-feedback")) retryControls.set(retryFeedbackSelector, focusable({retryFeedback: ""}));
          }
        },
        querySelector(child) {
          if (selector === "#fields" && child === "input,textarea,select,button" && html.includes('id="history-query"')) {
            const query = element("#history-query");
            query.value = "";
            return query;
          }
          if (child.startsWith("#") && html.includes(`id="${child.slice(1)}"`)) return element(`${selector} ${child}`);
          if (selector === "#content") return retryControls.get(child) ?? null;
          return null;
        },
        querySelectorAll(query) {
          const answer = query.match(/^\[data-answer="(\d+)"\]$/)?.[1];
          if (selector === "#content" && answer) {
            const entry = html.match(new RegExp(`id="turn-${answer}">(.*?)</article>`, "s"))?.[1];
            const group = entry?.match(/data-answer-task="([^"]*)" data-attempt="([^"]*)"/);
            if (!group) return [];
            const question = entry.match(/<p class="turn-question">(.*?)<\/p>/s)?.[1];
            const buttons = entry.matchAll(/<button type="button" data-answer="\d+"(?: data-choice="(\d+)")?>(.*?)<\/button>/gs);
            return Array.from(buttons, ([, choice, textContent]) => ({
              ...focusable({answer, choice}, {textContent}),
              closest: parent => parent === ".input-answers"
                ? {dataset: {answerTask: group[1], attempt: group[2]}}
                : {querySelector: () => question && {textContent: question}},
            }));
          }
          if (selector !== "#content" || query !== "a[data-task-link]") return [];
          return taskAnchors(html, browser.location).map(anchor => ({
            ...anchor, focus(options) {
              this.focusOptions = options;
              document.activeElement = this;
            },
          }));
        },
        listeners: new Map(),
        addEventListener(type, handler) { this.listeners.set(type, handler); },
        classList: {toggle() {}},
        showModal() { this.open = true; },
        close() {
          this.open = false;
          this.listeners.get("close")?.();
          this.listeners.delete("close");
        },
        focus() { document.activeElement = this; },
        scrollIntoView() {},
      });
    }
    return elements.get(selector);
  };
  const response = data => ({ok: true, json: async () => data});
  const failure = error => ({ok: false, status: 400, json: async () => ({error})});
  element("#connect").hidden = false;
  element("#shell").hidden = true;
  const login = element("#login");
  login.elements = {token: {value: "", focus() {}}};
  login.reset = () => { login.elements.token.value = ""; };
  const document = {
    body: {},
    querySelector: element,
    querySelectorAll: () => [],
    addEventListener: (type, handler) => { if (type === "click") click = handler; },
  };
  document.activeElement = document.body;
  runInNewContext(source, {
    document,
    sessionStorage: {get length() { return storage.size; }, key: index => [...storage.keys()][index],
      getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)},
    localStorage: {
      ...viewedStorage,
      getItem(key) { return this[key] ?? null; },
      setItem(key, value) { this[key] = value; },
      removeItem(key) { delete this[key]; },
    },
    window: browser, ...browser,
    AbortController, URL, URLSearchParams, TextDecoder, TextEncoder, crypto, performance,
    setTimeout(callback, delay) {
      const timer = {callback, delay};
      timers.push(timer);
      return timer;
    },
    clearTimeout(timer) {
      const index = timers.indexOf(timer);
      if (index !== -1) timers.splice(index, 1);
    },
    FormData: function (form) {
      assert.equal(element("#fields").inert, false);
      return form;
    },
    fetch(path, {body, signal, headers}) {
      requests.push(path);
      if (path === "/api/task-diff" || path === "/api/review-pr-comments") {
        const calls = path === "/api/task-diff" ? diffs : imports;
        return new Promise(resolve => calls.push({request: JSON.parse(body),
          finish: result => resolve(response(result)), reject: error => resolve(failure(error))}));
      }
      if (path === "/api/review-line" || path === "/api/review-code") {
        const request = JSON.parse(body);
        (path === "/api/review-code" ? codeReviews : lineReviews).push(request);
        const task = tasks.find(candidate => candidate.id === request.task);
        return Promise.resolve(reviewGate).then(() => task.base === request.base && task.revision === request.revision &&
          (path === "/api/review-line" || task.delivery_version === request.delivery_version)
          ? response({}) : failure("Comparison changed"));
      }
      if (path === "/api/provider-quotas") return Promise.resolve(response({providers: []}));
      if (path === "/api/model-catalog") {
        return Promise.resolve(modelCatalog ? response(modelCatalog) : failure("Catalog unavailable"));
      }
      if (path === "/api/build" || path === "/api/retry-build") {
        const request = JSON.parse(body);
        hostWrites.push([path, request]);
        return buildApi ? buildApi() : Response.json({build: 6, request: 9, revision: request.revision});
      }
      if (path.endsWith("-host") || ["/api/cancel-build", "/api/build-environment"].includes(path)) {
        const request = JSON.parse(body);
        hostWrites.push([path, request]);
        const error = hostError?.(request);
        return Promise.resolve(error ? failure(error) : response({}));
      }
      if (["add-cluster", "edit-cluster", "remove-cluster", "confirm-cluster-cleanup", "experiment", "cluster-experiment"].includes(path.slice(5))) {
        const request = JSON.parse(body);
        clusterWrites.push([path, request]);
        if (request.task) {
          const task = tasks.find(item => item.id === request.task);
          if (task.revision !== request.revision) return Promise.resolve(failure("The delivered revision changed. Reopen the experiment form."));
          return Promise.resolve(Response.json(task));
        }
        return Promise.resolve(response({}));
      }
      if (path === "/api/prorab") {
        const request = JSON.parse(body);
        prorabWrites.push(request);
        return Promise.resolve(prorabApi?.(request) ?? {}).then(response);
      }
      if (path === "/api/config") {
        const request = JSON.parse(body);
        configWrites.push(request);
        return Promise.resolve(response(request));
      }
      if (path === "/api/halt" || path === "/api/resume") {
        return new Promise(resolve => scheduleChanges.push({command: path.slice(5),
          finish: () => resolve(response({}))}));
      }
      if (path === "/api/update-server" || path === "/api/restart") {
        return new Promise(resolve => restarts.push({path, request: JSON.parse(body),
          finish: error => resolve(error ? failure(error) : response({restarting: true}))}));
      }
      if (repositoryApi && ["repository-status", "set-pr-target", "create-pr", "update-pr", "merge-pr",
        "merge-branch", "resolve-conflicts", "sync-fork"].includes(path.slice(5))) {
        return Promise.resolve(response(repositoryApi(path.slice(5), JSON.parse(body))));
      }
      if (path === "/api/checkout-status") {
        return new Promise(resolve => checkoutStatuses.push({repo: JSON.parse(body).repo,
          finish: result => resolve(result instanceof Error ? failure(result.message) : response(result))}));
      }
      if (path === "/api/repository-status") {
        overviews.push(JSON.parse(body).repo);
        if (deferRepositoryStatus) return new Promise(resolve => repositoryStatuses.push((result = overview) => {
          resolve(result instanceof Error ? failure(result.message) : response(result));
        }));
        return Promise.resolve(response(overview));
      }
      if (path === "/api/draft") {
        const request = JSON.parse(body);
        return new Promise(resolve => drafts.push({request, save(title = request.title, overrides = {}) {
          const draft = {...request, title, id: (tasks.at(-1)?.id ?? 0) + 1, repository: request.repo,
            state: "draft", turns: [], ...overrides};
          tasks.push(draft);
          resolve(Response.json(draft));
          return draft;
        }, reject(error) { resolve(failure(error)); }}));
      }
      if (path === "/api/edit-draft") {
        const request = JSON.parse(body);
        return new Promise(resolve => edits.push({request, save(title, changes = {}) {
          const draft = tasks.find(candidate => candidate.id === request.task);
          Object.assign(draft, {title}, changes);
          resolve(response(draft));
        }, conflict(conflicts, draft_guards) {
          resolve({ok: false, status: 409, json: async () => ({error: "Draft changed", conflicts, draft_guards})});
        }}));
      }
      if (path === "/api/delete") {
        const request = JSON.parse(body);
        return new Promise(resolve => deletions.push({request,
          finish: () => resolve(response({id: request.task})), reject: error => resolve(failure(error))}));
      }
      if (path === "/api/enable-auto-merge") {
        const {task: id} = JSON.parse(body);
        const task = tasks.find(candidate => candidate.id === id);
        if (task?.state !== "active") return Promise.resolve(failure("Task is no longer active"));
        task.auto_merge = 1;
        return Promise.resolve(response(task));
      }
      if (path === "/api/submit") {
        const request = JSON.parse(body);
        const {task: id, human_design_review: expected, expected_auto_merge} = request;
        submissions.push(request);
        const error = submissions.length === 1 && firstSubmitError;
        return Promise.resolve(submissionGate).then(() => {
          if (error) return failure(error);
          const task = tasks.find(candidate => candidate.id === id);
          if (expected !== undefined) assert.equal(expected, Boolean(task.human_design_review));
          if (expected_auto_merge !== undefined && expected_auto_merge !== Boolean(task.auto_merge)) {
            return failure("Automatic merge changed. Refresh and review the draft.");
          }
          task.state = "active";
          return response({...task, warning: submitWarning});
        });
      }
      if (path === "/api/reply") {
        const request = JSON.parse(body);
        replies.push(request);
        const task = tasks.find(candidate => candidate.id === request.task);
        if (!request.job) {
          const waiting = task.turns.filter(turn => turn.stage === "implement" && turn.status === "waiting_input");
          return Promise.resolve(request.waiting.length === waiting.length ? response(task) : failure("Question changed"));
        }
        const turn = task.turns.find(candidate => candidate.id === request.job);
        if (turn?.status !== "waiting_input" || turn.attempts !== request.attempt) {
          return Promise.resolve(failure("Question changed"));
        }
        turn.status = "queued";
        turn.input_request = null;
        task.waiting_input = false;
        return Promise.resolve(response(task));
      }
      if (path === "/api/review-design") {
        designDecisions.push(JSON.parse(body));
        return Promise.resolve(response({}));
      }
      if (path === "/api/retry") {
        const request = JSON.parse(body);
        retries.push(request);
        return Promise.resolve(retryApi?.(request) ?? {}).then(response);
      }
      if (path === "/api/skip-experiment") {
        return new Promise(resolve => skips.push({request: JSON.parse(body),
          finish: () => resolve(response({})), reject: error => resolve(failure(error))}));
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
      return new Promise((resolve, reject) => views.push({request: JSON.parse(body), resolve, reject, signal, headers}));
    },
  });
  const clickButton = dataset => click({button: 0, target: {
    closest: selector => selector.includes("button") ? {dataset, tagName: "BUTTON"} : null,
  }});
  const submitForm = (fields, submitter) => element("#editor").listeners.get("submit")({
    preventDefault() {}, currentTarget: new Map(Object.entries(fields)), submitter,
  });
  async function renderView(view = views.at(-1), registered = repositories, changes = {}) {
    const repo = registered.includes(view.request.repo) ? view.request.repo : null;
    const visibleTasks = tasks.filter(task => (!repo || task.repository === repo) &&
      (view.request.include_merged || task.state !== "merged"));
    const exactTask = !legacyTaskLookup && view.request.page === "tasks" && view.request.exact_task;
    const detail = exactTask ? tasks.find(task => task.id === view.request.task) ?? null :
      visibleTasks.find(task => task.id === view.request.task) ?? visibleTasks.at(-1) ?? null;
    view.resolve(response({
      version: `instance-${views.indexOf(view)}`, repositories: [...registered].sort(), repository_version: 0,
      config: {parallelism: 1, repository: registered[0]}, helper: [], repo, detail,
      tasks: visibleTasks.map(({turns, ...task}) => ({turn_summary: [], ...task})),
      ...(legacyTaskLookup ? {} : {missing_task: exactTask && !detail ? view.request.task : null}),
      thread: view.request.page === "tasks" ? threads.get(detail?.id) ?? [] : [],
      jobs: view.request.page === "turns" ? jobs.filter(turn => !repo || turn.repository === repo) : [],
      counts: {queued: 0, waiting: 0}, active: 0, ...changes,
    }));
    await setImmediate();
  }
  return {element, requests, views, drafts, edits, submissions, diffs, imports, replies, designDecisions, retries, configWrites, prorabWrites, scheduleChanges,
    lineReviews, codeReviews, clusterWrites, hostWrites, overviews, repositoryStatuses, checkoutStatuses, timers, skips, deletions,
    document, clickButton, submitForm, renderView, click, storage, restarts, location: browser.location, history: browser.history,
    followFragment: browser.followFragment};
}

function taskAnchors(html, location) {
  const links = [];
  for (const [, attributes, label] of html.matchAll(/<a\b([^>]*)>(.*?)<\/a>/gs)) {
    const taskLink = attributes.match(/\sdata-task-link="([^"]+)"/)?.[1];
    const href = attributes.match(/\bhref="([^"]+)"/)?.[1]?.replaceAll("&amp;", "&");
    if (!taskLink || !href) continue;
    const url = new URL(href, location);
    links.push({href: url.href, search: url.search, label, dataset: {taskLink}, tagName: "A"});
  }
  return links;
}

function taskLink(workspace, taskId) {
  const links = workspace.element("#content").querySelectorAll("a[data-task-link]");
  const link = links.find(anchor => new URL(anchor.href).searchParams.get("task") === String(taskId));
  assert.ok(link, `No task link to #${taskId}`);
  assert.equal(new URL(link.href).origin, workspace.location.origin);
  return link;
}

async function clickLink(workspace, anchor, options = {}) {
  const event = {button: 0, defaultPrevented: false, ...options,
    preventDefault() { this.defaultPrevented = true; },
    target: {closest(selector) {
      const matches = selector.split(",").some(part => part.trim() === "a[data-task-link]" &&
        Object.hasOwn(anchor.dataset, "taskLink"));
      return matches ? anchor : null;
    }}};
  await workspace.click(event);
  return event.defaultPrevented;
}

function isTaskTabSelected(html, tab) {
  const buttons = html.match(/<button\b[^>]*>/g) ?? [];
  return buttons.some(button => button.includes(` data-tab="${tab}"`) && button.includes(' aria-current="true"'));
}

function assertTaskDetail(workspace, title, tab) {
  const html = workspace.element("#content").innerHTML;
  assert.ok(html.includes(`<h2>${title}</h2>`));
  assert.ok(isTaskTabSelected(html, tab), `Expected the selected tab to be ${tab}`);
}

test("Turn links open the task’s Turns only view and Back and Forward restore both detail and source", async () => {
  const repository = "/checkouts/source";
  const task = {id: 4, title: "Repair storage", state: "active", repository, turns: [], issues: []};
  const other = {id: 5, title: "Different draft", state: "draft", repository, turns: []};
  const turn = {id: 20, task: task.id, stage: "implement", status: "failed", attempts: 1, repository,
    model_info: {model: "provider/model", reasoning_effort: "high", fast_mode: false, effective_fast_mode: false}};
  task.turns.push(turn);
  const helper = {id: 21, task: null, stage: "help", status: "running", repository};
  const workspace = mockWorkspace([repository], [task, other], {jobs: [turn, helper]});
  await workspace.renderView();
  await workspace.clickButton({page: "turns"});
  await workspace.renderView();
  workspace.element("#repo-filter").listeners.get("change")({target: {value: repository}});
  await workspace.renderView();
  const link = taskLink(workspace, task.id);
  assert.match(link.label, /Task #4/);
  assert.equal(new URL(link.href).search, "?task=4&tab=activity&view=turns");
  const entries = workspace.element("#content").innerHTML.match(/<article\b.*?<\/article>/gs);
  const taskEntry = entries.find(entry => entry.includes("Turn #20"));
  assert.match(taskEntry, /data-task-link="turn-20"/);
  assert.match(taskEntry, /Model provider\/model · Reasoning high · Fast mode off/);
  const helperEntry = entries.find(entry => entry.includes("Turn #21"));
  assert.doesNotMatch(helperEntry, /<a\b/);
  const tabFocus = [];
  const content = workspace.element("#content");
  assert.match(taskEntry, /data-select-turn="20"/);
  await content.listeners.get("change")({target: {dataset: {selectTurn: "20"}, checked: true}});
  const retryButton = () => workspace.element('[data-action="retry-selected"]');
  assert.equal(retryButton().textContent, "Retry selected (1)");
  const activityTab = {dataset: {tab: "activity"}, focus(options) {
    workspace.document.activeElement = this;
    tabFocus.push(options?.preventScroll ?? false);
  }};
  content.querySelector = selector => selector === '[data-tab][aria-current="true"]' &&
    isTaskTabSelected(content.innerHTML, "activity") ? activityTab : null;

  const sourcePoll = workspace.views.at(-1);
  for (const modifiedClick of [{metaKey: true}, {ctrlKey: true}, {shiftKey: true}, {altKey: true}, {button: 1}]) {
    assert.equal(await clickLink(workspace, link, modifiedClick), false);
    assert.equal(workspace.views.at(-1), sourcePoll);
  }
  assert.equal(await clickLink(workspace, link), true);
  assert.equal(sourcePoll.signal.aborted, true);
  await workspace.renderView(sourcePoll);
  assert.deepEqual(tabFocus, []);
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "activity");
  assert.match(content.innerHTML, /value="turns" selected>Turns only/);
  assert.match(taskRow(content.innerHTML, task.id), /aria-pressed="true"/);
  assert.match(taskRow(content.innerHTML, other.id), /aria-pressed="false"/);
  assert.equal(workspace.location.href, link.href);
  assert.deepEqual(tabFocus, [false]);
  await workspace.renderView();
  assert.deepEqual(tabFocus, [false, true]);

  await content.listeners.get("change")({target: {dataset: {activityFilter: "type"}, value: "messages"}});
  await workspace.renderView();
  assert.equal(workspace.location.search, "?task=4&tab=activity&view=messages");
  const activityUrl = workspace.location.href;
  assertTaskDetail(workspace, task.title, "activity");
  const reload = mockWorkspace([repository], [task, other], {url: activityUrl});
  await reload.renderView();
  assertTaskDetail(reload, task.title, "activity");
  assert.match(reload.element("#content").innerHTML, /value="messages" selected>Messages/);

  workspace.history.back();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "activity");
  assert.match(content.innerHTML, /value="turns" selected>Turns only/);
  workspace.history.back();
  assert.equal(workspace.views.at(-1).request.repo, repository);
  await workspace.renderView();
  assert.equal(workspace.element("#page-title").textContent, "Turns");
  assert.equal(retryButton().disabled, true);
  assert.match(workspace.element("#content").innerHTML, /Turn #21/);
  workspace.history.forward();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "activity");
  assert.match(content.innerHTML, /value="turns" selected>Turns only/);
  workspace.history.forward();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "activity");
  assert.equal(workspace.location.href, activityUrl);
  await workspace.clickButton({task: String(other.id)});
  await workspace.renderView();
  assertTaskDetail(workspace, other.title, "overview");
  assert.equal(workspace.location.searchParams.get("task"), String(other.id));
  workspace.history.back();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "activity");
});

test("a draft edit finishing after Back preserves the earlier task and its Forward entry", async () => {
  const repository = "/checkouts/source";
  const earlier = {id: 1, title: "Earlier task", repository, state: "active", turns: []};
  const draft = {id: 2, title: "Editable draft", repository, state: "draft", turns: [],
    revision: null, priority: 0};
  const url = "http://localhost/?task=1&tab=activity";
  const workspace = mockWorkspace([repository], [earlier, draft], {url});
  await workspace.renderView();
  await workspace.clickButton({task: String(draft.id)});
  await workspace.renderView();
  const draftUrl = workspace.location.href;
  await workspace.clickButton({action: "edit"});
  const updatedTitle = "Renamed draft";
  const saving = workspace.submitForm({title: updatedTitle, revision: "", branch: "", priority: "0"},
    workspace.element("#save"));
  const [edit] = workspace.edits;
  assert.deepEqual(edit.request, {task: draft.id, title: updatedTitle, expected: {title: draft.title}});

  workspace.history.back();
  await workspace.renderView();
  assert.equal(workspace.element("#dialog").open, false);
  assertTaskDetail(workspace, earlier.title, "activity");
  edit.save(updatedTitle);
  await saving;
  await workspace.renderView();
  assert.equal(workspace.location.href, url);
  assertTaskDetail(workspace, earlier.title, "activity");

  workspace.history.forward();
  await workspace.renderView();
  assert.equal(workspace.location.href, draftUrl);
  assertTaskDetail(workspace, updatedTitle, "overview");
});

test("a draft edit finishing during a redundant All tasks refresh keeps Forward available", async () => {
  const repository = "/checkouts/source";
  const draft = {id: 1, title: "Editable draft", repository, state: "draft", turns: [], priority: 0};
  const workspace = mockWorkspace([repository], [draft]);
  await workspace.renderView();
  const overviewUrl = workspace.location.href;
  await workspace.clickButton({tab: "activity"});
  const activityUrl = workspace.location.href;
  await workspace.clickButton({action: "edit"});
  const updatedTitle = "Renamed draft";
  const saving = workspace.submitForm({title: updatedTitle, revision: "", branch: "", priority: "0"},
    workspace.element("#save"));

  workspace.history.back();
  await workspace.renderView();
  await workspace.clickButton({action: "all-tasks"});
  const refreshing = workspace.views.at(-1);
  assert.equal(workspace.location.href, overviewUrl);
  assert.equal(refreshing.request.exact_task, false);

  workspace.edits[0].save(updatedTitle);
  await saving;
  assert.equal(refreshing.signal.aborted, true);
  assert.equal(workspace.location.href, overviewUrl);
  await workspace.renderView();
  assertTaskDetail(workspace, updatedTitle, "overview");

  workspace.history.forward();
  await workspace.renderView();
  assert.equal(workspace.location.href, activityUrl);
  assertTaskDetail(workspace, updatedTitle, "activity");
});

test("Halt finishing after Back keeps the replacement draft editor open", async () => {
  const repository = "/checkouts/source";
  const task = {id: 1, title: "Editable draft", repository, state: "draft", turns: [], priority: 0};
  const workspace = mockWorkspace([repository], [task]);
  await workspace.renderView();
  await workspace.clickButton({tab: "activity"});
  await workspace.clickButton({action: "config"});
  const halting = workspace.clickButton({schedule: "halt"});
  const [change] = workspace.scheduleChanges;
  assert.equal(change.command, "halt");

  workspace.history.back();
  await workspace.renderView();
  await workspace.clickButton({action: "edit"});
  change.finish();
  await halting;
  await workspace.renderView();

  assert.equal(workspace.element("#dialog").open, true);
  assert.equal(workspace.element("#dialog-title").textContent, "Edit draft");
  const saving = workspace.submitForm({title: "Unsaved changes", revision: "", branch: "", priority: "0"},
    workspace.element("#save"));
  assert.equal(workspace.edits[0].request.title, "Unsaved changes");
  workspace.edits[0].save("Unsaved changes");
  await saving;
});

test("ready and conflicted branch links open the associated task Overview in a new tab", async () => {
  const repository = "/checkouts/source";
  const branch = id => ({id, title: `Change ${id}`, branch: `topic-${id}`, revision: `abc${id}`});
  const ready = branch(2);
  const conflict = branch(3);
  const tasks = [ready, conflict].map(task => ({...task, state: "delivered", repository, turns: []}));
  const overview = {connection: "local", base: "main", remotes: [], branches: [ready], conflicts: [conflict]};
  const workspace = mockWorkspace([repository], tasks, {overview, url: "http://localhost/#token=handoff-secret"});
  await workspace.renderView();
  await workspace.clickButton({repository});
  await workspace.renderView();
  for (const task of tasks) {
    const link = taskLink(workspace, task.id);
    assert.ok(link.label.includes(task.title));
    assert.equal(new URL(link.href).searchParams.get("tab"), "overview");
    assert.doesNotMatch(link.href, /token|handoff-secret/);
    const opened = mockWorkspace([repository], tasks, {url: link.href});
    await opened.renderView();
    assertTaskDetail(opened, task.title, "overview");
  }
  await clickLink(workspace, taskLink(workspace, ready.id));
  await workspace.renderView();
  workspace.history.back();
  await workspace.renderView();
  assert.equal(workspace.element("#page-title").textContent, "source");
  assert.match(workspace.element("#content").innerHTML, /data-integrate="2"/);
  assert.match(workspace.element("#content").innerHTML, /data-resolve-conflicts="3"/);
});

test("live Turns and Overview refreshes restore focus to the same task link", async () => {
  const repository = "/checkouts/source";
  const branch = {id: 4, title: "Ready branch", branch: "topic", revision: "approved-sha"};
  const jobs = [20, 21].map(id => ({id, task: branch.id, stage: "implement", status: "running", repository}));
  const overview = {connection: "local", base: "main", remotes: [], branches: [branch]};
  const workspace = mockWorkspace([repository], [], {jobs, overview, deferRepositoryStatus: true});
  const {document, element, clickButton, renderView, repositoryStatuses} = workspace;
  const content = element("#content");
  await renderView();
  await clickButton({page: "turns"});
  await renderView();
  const turnLink = content.querySelectorAll("a[data-task-link]").at(-1);
  assert.equal(turnLink.dataset.taskLink, "turn-20");
  turnLink.focus();
  jobs[0].status = "done";
  await renderView();
  assert.notEqual(document.activeElement, turnLink);
  assert.equal(document.activeElement.dataset.taskLink, "turn-20");
  assert.equal(document.activeElement.focusOptions.preventScroll, true);

  await clickButton({repository});
  await renderView();
  repositoryStatuses.at(-1)();
  await setImmediate();
  const branchLink = taskLink(workspace, branch.id);
  branchLink.focus();
  await renderView(undefined, [repository], {repository_version: 1});
  assert.equal(document.activeElement, document.body);
  const superseded = repositoryStatuses.at(-1);
  await renderView(undefined, [repository], {repository_version: 2});
  superseded();
  await setImmediate();
  assert.equal(document.activeElement, document.body);
  repositoryStatuses.at(-1)();
  await setImmediate();
  assert.notEqual(document.activeElement, branchLink);
  assert.equal(document.activeElement.dataset.taskLink, "branch-4");
  assert.equal(document.activeElement.focusOptions.preventScroll, true);

  await renderView(undefined, [repository], {repository_version: 3});
  const actions = element("#page-actions");
  document.activeElement = actions;
  repositoryStatuses.at(-1)();
  await setImmediate();
  assert.equal(document.activeElement, actions);
});

test("startup retries only the bookmarked view after a network failure and 503", async () => {
  const repository = "/checkouts/source";
  const task = {id: 4, title: "Repair storage", state: "active", repository, turns: [], issues: []};
  const other = {...task, id: 5, title: "Default task"};
  const url = "http://localhost/?task=4&tab=issues";
  const workspace = mockWorkspace([repository], [task, other], {url});
  const {element, views, storage, timers, requests, history, location} = workspace;
  async function retryAfterFailure(attempt) {
    await setImmediate();
    assert.equal(storage.get("zavod.token"), "test-token");
    assert.equal(element("#connect").hidden, false);
    assert.equal(element("#shell").hidden, true);
    assert.equal(element("#login").hidden, true);
    assert.equal(element("#connecting").hidden, false);
    assert.match(element("#connection-status").textContent, /Reconnecting/);
    assert.equal(views.length, attempt);
    assert.equal(timers.length, 1);
    assert.equal(timers[0].delay, 2000);
    timers.shift().callback();
    await setImmediate();
    assert.equal(views.length, attempt + 1);
  }
  views[0].reject(new TypeError("Network unavailable"));
  await retryAfterFailure(1);
  views[1].resolve({ok: false, status: 503, json: async () => ({error: "Restarting"})});
  await retryAfterFailure(2);
  for (const {request, headers} of views) {
    assert.equal(headers.Authorization, "Bearer test-token");
    assert.deepEqual(request, {page: "tasks", task: 4, exact_task: true, repo: null, include_merged: false, prefer_attention: false});
  }
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "issues");
  assert.equal(element("#connect").hidden, true);
  assert.equal(element("#shell").hidden, false);
  assert.equal(location.href, url);
  assert.equal(history.length, 1);
  assert.equal(timers.length, 0);
  assert.deepEqual(requests, ["/api/view", "/api/view", "/api/view", "/api/provider-quotas", "/api/view"]);
  assert.equal(views.at(-1).request.after, "instance-2");
});

test("a 401 during startup recovery clears the saved sign-in even without a JSON body", async () => {
  const {views, timers, element, storage} = mockWorkspace([]);
  views[0].resolve({ok: false, status: 408, json: async () => ({})});
  await setImmediate();
  timers.shift().callback();
  await setImmediate();
  views[1].resolve({ok: false, status: 401, json: async () => { throw new SyntaxError(); }});
  await setImmediate();
  assert.equal(storage.has("zavod.token"), false);
  assert.equal(element("#connect").hidden, false);
  assert.equal(element("#login").hidden, false);
  assert.equal(element("#connecting").hidden, true);
  assert.equal(timers.length, 0);
});

test("history navigation cancels a startup retry and ignores a late authentication failure", async () => {
  const {views, timers, history, storage, renderView, location} = mockWorkspace([], [], {
    url: "http://localhost/?task=4&tab=issues",
  });
  history.pushState(null, "", "?task=5&tab=turns");
  history.back();
  views.at(-1).resolve({ok: false, status: 429, json: async () => ({})});
  await setImmediate();
  assert.equal(timers.length, 1);
  history.forward();
  assert.equal(timers.length, 0);
  assert.equal(views.at(-1).request.task, 5);
  views[0].resolve({ok: false, status: 401, json: async () => ({error: "Unauthorized"})});
  await renderView();
  assert.equal(storage.get("zavod.token"), "test-token");
  assert.equal(location.search, "?task=5&tab=activity&view=turns");
  assert.equal(history.length, 2);
  assert.equal(views.length, 4);
});

test("disconnect cancels startup both during the delay and during the retry request", async () => {
  for (const inFlight of [false, true]) {
    const {views, timers, clickButton, element, storage, renderView} = mockWorkspace([]);
    views[0].reject(new TypeError("Offline"));
    await setImmediate();
    assert.equal(timers.length, 1);
    if (inFlight) {
      timers.shift().callback();
      await setImmediate();
    }
    await clickButton({action: "disconnect"});
    assert.equal(views.at(-1).signal.aborted, true);
    assert.equal(timers.length, 0);
    if (inFlight) await renderView();
    assert.equal(storage.has("zavod.token"), false);
    assert.equal(element("#connect").hidden, false);
    assert.equal(element("#login").hidden, false);
    assert.equal(views.length, inFlight ? 2 : 1);
  }
});

test("auth handoff preserves linked discussion for a merged task from a removed repository", async () => {
  const repository = "/checkouts/current";
  const current = {id: 6, title: "Current draft", state: "draft", repository, turns: []};
  const merged = {id: 3, title: "Archived change", state: "merged", repository: "/checkouts/removed", turns: []};
  const target = "http://localhost/?task=3&tab=activity";
  const workspace = mockWorkspace([repository], [merged, current], {
    url: "http://localhost/?task=3&tab=discussion&view=reviews#token=handoff-secret", storedToken: null,
    threads: new Map([[merged.id, [{id: 1, body: "Historical message", speaker: "user", created: "2026-12-10"}]]]),
  });
  assert.equal(workspace.location.href, target);
  assert.equal(workspace.views[0].headers.Authorization, "Bearer handoff-secret");
  await workspace.renderView();
  assertTaskDetail(workspace, merged.title, "activity");
  assert.match(workspace.element("#content").innerHTML, /Historical message/);
  assert.match(workspace.element("#content").innerHTML, /Repository removed/);
  assert.equal(workspace.storage.get("zavod.token"), "handoff-secret");
  assert.doesNotMatch(JSON.stringify(workspace.history.state), /handoff-secret/);

  const opened = mockWorkspace([repository], [merged, current], {url: workspace.location.href, storedToken: null});
  assert.equal(opened.views.length, 0);
  const login = opened.element("#login");
  const connect = token => {
    login.elements.token.value = token;
    login.listeners.get("submit")({preventDefault() {}, currentTarget: login});
  };
  connect("   ");
  assert.equal(opened.views.length, 0);
  assert.equal(login.elements.token.value, "   ");
  assert.match(opened.element("#login-error").textContent, /Enter a token/);
  connect("expired-token");
  opened.views[0].resolve({ok: false, status: 401, json: async () => ({error: "Valid bearer token required"})});
  await setImmediate();
  assert.equal(opened.element("#connect").hidden, false);
  connect("manually-entered-secret");
  assert.equal(opened.views.at(-1).headers.Authorization, "Bearer manually-entered-secret");
  await opened.renderView();
  assertTaskDetail(opened, merged.title, "activity");
  assert.equal(opened.location.href, target);

  opened.followFragment("#token=replacement-secret");
  assert.equal(opened.location.href, target);
  assert.equal(opened.views.at(-1).headers.Authorization, "Bearer replacement-secret");
  await opened.renderView();
  assertTaskDetail(opened, merged.title, "activity");
});

test("missing and malformed task links show unavailable while other tasks exist", async () => {
  const repository = "/checkouts/source";
  const other = {id: 9, title: "Another draft", state: "draft", repository, turns: []};
  const target = {id: 4, title: "Temporary draft", state: "draft", repository, turns: [], issues: []};
  const tasks = [other, target];
  const url = "http://localhost/?task=4&tab=issues";
  const workspace = mockWorkspace([repository], tasks, {url});
  await workspace.renderView();
  assertTaskDetail(workspace, target.title, "issues");
  tasks.pop();
  await workspace.renderView();
  const reload = mockWorkspace([repository], tasks, {url});
  await reload.renderView();
  const malformed = mockWorkspace([repository], tasks, {url: "http://localhost/?task=9oops&tab=issues"});
  await malformed.renderView();
  for (const client of [workspace, reload]) {
    const html = client.element("#content").innerHTML;
    assert.match(html, /Task #4 is unavailable/);
    assert.match(html, /No task with this ID exists/);
    assert.doesNotMatch(html, /<h2>Another draft<\/h2>|data-action="delete"/);
    assert.equal(client.location.href, url);
  }
  assert.match(malformed.element("#content").innerHTML, /invalid task link/i);
  assert.doesNotMatch(malformed.element("#content").innerHTML, /<h2>Another draft<\/h2>|data-action="delete"/);
});

test("a bookmark shows a restart hint when a legacy server substitutes a task or returns no detail", async () => {
  const repository = "/checkouts/source";
  const hidden = {id: 4, title: "Merged change", state: "merged", repository, turns: []};
  const other = {id: 9, title: "Another draft", state: "draft", repository, turns: []};
  const tasks = [hidden, other];
  const url = "http://localhost/?task=4&tab=activity";
  const workspace = mockWorkspace([repository], tasks, {url, legacyTaskLookup: true,
    threads: new Map([[other.id, [{id: 1, body: "Message for another draft", speaker: "user", created: "2026-12-10"}]]])});
  const content = workspace.element("#content");
  function checkUnavailable() {
    assert.match(content.innerHTML, /Task #4 is unavailable/);
    assert.match(content.innerHTML, /Restart the Zavod server/);
    assert.doesNotMatch(content.innerHTML, /No task with this ID exists|<h2>Another draft<\/h2>|Message for another draft/);
    assert.doesNotMatch(content.innerHTML, /data-action="(?:edit|submit|delete|reply|task-helper)"/);
    assert.equal(workspace.location.href, url);
  }
  await workspace.renderView();
  assert.match(content.innerHTML, /data-task="9"/);
  checkUnavailable();

  await workspace.clickButton({action: "config"});
  const config = {parallelism: 1, server_started_at: "2026-03-10T09:30:45+00:00", server_revision: "a".repeat(40)};
  await workspace.renderView(undefined, [repository], {config});
  assert.ok(workspace.element("#fields").querySelector("#server-identity").innerHTML.includes(config.server_revision));
  checkUnavailable();
  await workspace.clickButton({action: "close"});

  tasks.pop();
  await workspace.renderView();
  assert.match(content.innerHTML, /No tasks in this view/);
  checkUnavailable();
});

test("previous and next wrap through visible tasks and never substitute for a filtered bookmark", async () => {
  const repository = "/checkouts/source";
  const tasks = [1, 3, 5, 8].map(id => ({id, title: `Task ${id}`, repository, state: "active", turns: []}));
  tasks[1].state = "merged";
  const workspace = mockWorkspace([repository], tasks, {url: "http://localhost/?task=3&tab=overview"});
  await workspace.renderView();
  assertTaskDetail(workspace, "Task 3", "overview");
  const content = workspace.element("#content");
  for (const action of ["previous-task", "next-task"]) {
    assert.match(content.innerHTML, new RegExp(`data-action="${action}"[^>]*disabled`));
  }
  await workspace.clickButton({task: "8"});
  await workspace.renderView();
  for (const [action, expected] of [["previous-task", 1], ["previous-task", 5], ["next-task", 1], ["next-task", 8]]) {
    await workspace.clickButton({action});
    assert.equal(workspace.views.at(-1).request.task, expected);
    await workspace.renderView();
    assertTaskDetail(workspace, `Task ${expected}`, "overview");
  }
});

test("All tasks selects from the current queue after the last rendered task is deleted", async () => {
  const repository = "/checkouts/source";
  const remaining = {id: 1, title: "Remaining draft", state: "draft", repository, turns: []};
  const deleted = {id: 2, title: "Deleted draft", state: "draft", repository, turns: []};
  const tasks = [remaining, deleted];
  const workspace = mockWorkspace([repository], tasks);
  await workspace.renderView();
  assertTaskDetail(workspace, deleted.title, "overview");
  const deletedUrl = workspace.location.href;

  tasks.pop();
  await workspace.clickButton({action: "all-tasks"});
  await workspace.renderView();
  assertTaskDetail(workspace, remaining.title, "overview");
  assert.equal(workspace.location.searchParams.get("task"), String(remaining.id));

  await workspace.clickButton({action: "all-tasks"});
  await workspace.clickButton({action: "all-tasks"});
  await workspace.renderView();
  workspace.history.back();
  await workspace.renderView();
  assert.equal(workspace.location.href, deletedUrl);
  assert.match(workspace.element("#content").innerHTML, /Task #2 is unavailable/);
  workspace.history.forward();
  await workspace.renderView();
  assertTaskDetail(workspace, remaining.title, "overview");
});

test("Back during All tasks navigation restores the source tab and Forward retries the queue", async () => {
  const repository = "/checkouts/source";
  const older = {id: 1, title: "Earlier task", repository, state: "active", turns: []};
  const newer = {id: 2, title: "Latest draft", repository, state: "draft", turns: []};
  const workspace = mockWorkspace([repository], [older, newer]);
  await workspace.renderView();
  await workspace.clickButton({task: String(older.id)});
  await workspace.renderView();
  await workspace.clickButton({tab: "activity"});
  const sourceUrl = workspace.location.href;

  await workspace.clickButton({action: "all-tasks"});
  const pending = workspace.views.at(-1);
  workspace.history.back();
  assert.equal(pending.signal.aborted, true);
  await workspace.renderView(pending);
  await workspace.renderView();
  assert.equal(workspace.location.href, sourceUrl);
  assertTaskDetail(workspace, older.title, "activity");
  workspace.history.forward();
  await workspace.renderView();
  assertTaskDetail(workspace, newer.title, "overview");
});

test("returning through Turns and Repositories restores the selected repository task and tab", async () => {
  const repository = "/checkouts/source";
  const secondRepository = "/checkouts/second";
  const older = {id: 1, title: "Earlier task", state: "active", repository, turns: []};
  const newer = {id: 2, title: "Latest draft", state: "draft", repository, turns: []};
  const second = {id: 3, title: "Other checkout", state: "draft", repository: secondRepository, turns: []};
  const workspace = mockWorkspace([repository, secondRepository], [older, newer, second]);
  async function navigate(dataset) {
    await workspace.clickButton(dataset);
    await workspace.renderView();
  }
  await workspace.renderView();
  await navigate({repository});
  await navigate({repositoryPage: "tasks"});
  await navigate({task: String(older.id)});
  await workspace.clickButton({tab: "activity"});
  assertTaskDetail(workspace, older.title, "activity");
  const activityUrl = workspace.location.href;

  await navigate({page: "turns"});
  await navigate({page: "repositories"});
  await navigate({repositoryPage: "tasks"});
  assertTaskDetail(workspace, older.title, "activity");
  assert.equal(workspace.location.href, activityUrl);

  workspace.history.back();
  await workspace.renderView();
  await navigate({repository: secondRepository});
  await navigate({repositoryPage: "tasks"});
  assertTaskDetail(workspace, second.title, "overview");
  workspace.history.back();
  await workspace.renderView();
  workspace.history.back();
  await workspace.renderView();
  assert.equal(workspace.element("#page-title").textContent, "source");
  await navigate({repositoryPage: "tasks"});
  assertTaskDetail(workspace, older.title, "activity");
  assert.equal(workspace.location.href, activityUrl);
});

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
  assert.equal(requests.includes("/api/update-server"), false);
});

test("Scheduler confirms the displayed GitHub update and keeps plain restart independent", async () => {
  const {element, clickButton, submitForm, renderView, restarts} = mockWorkspace([]);
  const config = {parallelism: 1, server_started_at: "2026-03-10T09:30:45+00:00", server_update_project: null};
  await renderView(undefined, [], {config});
  await clickButton({action: "config"});
  const identity = () => element("#fields").querySelector("#server-identity").innerHTML;
  assert.doesNotMatch(identity(), /Update server/);
  assert.match(identity(), /Restart server/);
  const started = "2026-03-11T09:30:45+00:00";
  await renderView(undefined, [], {config: {...config, server_started_at: started, server_update_project: "github.com/example/Zavod"}});
  assert.match(identity(), /data-action="update-server".*>Update server/);
  await clickButton({action: "update-server"});
  assert.match(element("#fields").innerHTML, /github.com\/example\/Zavod/);
  assert.match(element("#fields").innerHTML, /interrupts active turns/);
  assert.match(element("#fields").innerHTML, /retries local turns/);
  assert.match(element("#fields").innerHTML, /YDB runs require manual recovery/);
  assert.equal(restarts.length, 0);
  await renderView(undefined, [], {config});
  const update = submitForm({}, element("#save"));
  assert.equal(restarts[0].path, "/api/update-server");
  assert.deepEqual(restarts[0].request, {server_started_at: started});
  restarts[0].finish("Server changed");
  await update;
  assert.equal(element("#form-error").textContent, "Server changed");
  await clickButton({action: "close"});
  await clickButton({action: "config"});
  await clickButton({action: "restart"});
  const restart = submitForm({}, element("#save"));
  assert.equal(restarts[1].path, "/api/restart");
  assert.deepEqual(restarts[1].request, {});
  restarts[1].finish();
  await restart;
  assert.match(element("#notice").textContent, /Reconnecting/);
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
  timers.shift().callback();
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

test("Build Hosts and Clusters keep SSH connections and controls separate even when host IDs overlap", async () => {
  const {element, clickButton, submitForm, renderView, views, hostWrites} = mockWorkspace([]);
  await renderView();
  const shared = {id: 1, name: "Shared builder", hostname: "builder", status: "connected", ssh_user: null, port: null};
  const dedicated = {...shared, name: "Dedicated node", hostname: "node", member_key: "key"};
  const inventory = {build_hosts: [shared], cluster_hosts: [dedicated], clusters: [], active_distributed: 2,
    queued_distributed: 3, active_experiments: 1, queued_experiments: 4, build_slots: 1};
  const content = element("#content");
  for (const [page, kind, host] of [["build-hosts", "build", shared], ["clusters", "cluster", dedicated]]) {
    await clickButton({page});
    assert.equal(views.at(-1).request.page, page);
    await renderView(undefined, [], inventory);
    if (kind === "build") {
      assert.match(content.innerHTML, /1 active · 4 queued · 1 configured slot</);
      assert.match(content.innerHTML, /Shared builder/);
      assert.doesNotMatch(content.innerHTML, /Dedicated node|add-cluster|Dedicated to/);
    } else {
      assert.match(content.innerHTML, /2 active · 3 queued/);
      assert.match(content.innerHTML, /Dedicated node/);
      assert.doesNotMatch(content.innerHTML, /Shared builder|Server build slots/);
      await clickButton({action: "add-cluster"});
      assert.match(element("#fields").innerHTML, /Dedicated node/);
      assert.doesNotMatch(element("#fields").innerHTML, /Shared builder/);
      await clickButton({action: "close"});
    }
    assert.equal(element("#page-actions").firstElementChild.dataset.action, `add-${kind}-host`);
    await clickButton({action: `add-${kind}-host`});
    assert.equal(element("#dialog-title").textContent, `Add ${kind} host`);
    const fields = {name: host.name, hostname: host.hostname, ssh_user: "", port: ""};
    await submitForm(fields, element("#save"));
    await renderView(undefined, [], inventory);
    await clickButton({host: "1", hostAction: "check"});
    await clickButton({host: "1", hostAction: "edit"});
    assert.match(element("#fields").innerHTML, new RegExp(host.name));
    await submitForm({...fields, port: "2222"}, element("#save"));
    await renderView(undefined, [], inventory);
    await clickButton({host: "1", hostAction: "remove"});
    assert.equal(element("#dialog-title").textContent, `Remove ${kind} host?`);
    await submitForm({}, element("#save"));
    assert.deepEqual(hostWrites.splice(0), [
      [`/api/add-${kind}-host`, {...fields, ssh_user: null, port: null}],
      [`/api/check-${kind}-host`, {host: 1}],
      [`/api/edit-${kind}-host`, {host: 1, port: 2222}],
      [`/api/remove-${kind}-host`, {host: 1}],
    ]);
  }
});

test("cluster host edits and removals keep the original version until the dialog is reopened", async () => {
  let host = {id: 4, name: "Node", hostname: "node", ssh_user: null, port: 2200, version: 3, status: "pending"};
  const conflict = "Cluster host changed. Close this dialog and reopen it to review the current connection.";
  const {element, clickButton, submitForm, renderView, hostWrites} = mockWorkspace([], [], {
    hostError: request => request.version !== host.version ? conflict : null,
  });
  const refresh = () => renderView(undefined, [], {cluster_hosts: [host], clusters: []});
  await renderView();
  await clickButton({page: "clusters"});
  await refresh();
  for (const hostAction of ["edit", "remove"]) {
    const open = () => clickButton({host: "4", hostAction});
    const submit = connection => submitForm(hostAction === "edit" ?
      {name: "New name", hostname: "node", ssh_user: "", port: String(connection.port)} : {}, element("#save"));
    const original = host;
    await open();
    const fields = element("#fields").innerHTML;
    host = {...host, version: host.version + 1, port: host.port + 1};
    await refresh();
    assert.match(element("#content").innerHTML, new RegExp("node:" + host.port));
    assert.equal(element("#fields").innerHTML, fields);
    const path = `/api/${hostAction}-cluster-host`;
    const changes = hostAction === "edit" ? {name: "New name"} : {};
    for (let attempt = 0; attempt < 2; attempt++) {
      await submit(original);
      assert.deepEqual(hostWrites.shift(), [path, {host: 4, version: original.version, ...changes}]);
      assert.equal(element("#form-error").textContent, conflict);
      assert.equal(element("#dialog").open, true);
    }
    await clickButton({action: "close"});
    await open();
    assert.equal(element("#form-error").textContent, "");
    const destination = hostAction === "edit" ? `value="${host.port}"` : `node:${host.port}`;
    assert.ok(element("#fields").innerHTML.includes(destination));
    await submit(host);
    assert.deepEqual(hostWrites.shift(), [path, {host: 4, version: host.version, ...changes}]);
    assert.equal(element("#dialog").open, false);
    await refresh();
  }
});

test("resource edits keep the repository paths and version shown when the form opened", async () => {
  const {element, clickButton, submitForm, renderView, hostWrites, clusterWrites} = mockWorkspace([]);
  await renderView();
  const host = {id: 4, version: 2, name: "Builder", hostname: "builder", status: "connected",
    ssh_user: null, port: null, repositories: ["/old/<project>"]};
  const cluster = {id: 7, version: 1, name: "Lab", slice: "lab", labels: [], hosts: [4],
    repositories: ["/ydb"], status: "available"};
  const inventory = {build_hosts: [host], clusters: [cluster], cluster_hosts: [{...host, member_key: "key"}]};
  await clickButton({page: "build-hosts"});
  await renderView(undefined, ["/ydb", "/zavod"], inventory);
  assert.match(element("#content").innerHTML, /Repositories · \/old\/&lt;project&gt;/);
  await clickButton({host: "4", hostAction: "edit"});
  assert.match(element("#fields").innerHTML, /repository-2"\s+checked>\/old\/&lt;project&gt; \(removed\)/);
  await renderView(undefined, ["/new", "/ydb"], {build_hosts: [{...host, version: 3}]});
  await submitForm({name: "Builder", hostname: "builder", ssh_user: "", port: "", "repository-0": "on"},
    element("#save"));
  assert.deepEqual(hostWrites, [["/api/edit-build-host", {host: 4, version: 2, repositories: ["/ydb"]}]]);

  await clickButton({page: "clusters"});
  await renderView(undefined, ["/ydb", "/zavod"], inventory);
  assert.match(element("#content").innerHTML, /Repositories · \/ydb/);
  await clickButton({cluster: "7", clusterAction: "edit"});
  assert.match(element("#fields").innerHTML, /repository-0"\s+checked>\/ydb/);
  await submitForm({name: "Lab", slice: "lab", labels: "", "member-4": "on"}, element("#save"));
  assert.deepEqual(clusterWrites[0][1].repositories, []);
});

test("manual cleanup confirmation pins the displayed run and blocks cluster edits while reserved", async () => {
  const {element, clickButton, submitForm, renderView, clusterWrites} = mockWorkspace([]);
  await renderView();
  await clickButton({page: "clusters"});
  const cluster = {id: 7, name: "Old pair", deployment: null, slice: null, hosts: [], labels: [], status: "manual cleanup",
    job: 17, manual_cleanup: {run: "previous", hosts: ["<one>", "two"]}};
  await renderView(undefined, [], {clusters: [cluster], cluster_hosts: []});
  const content = element("#content");
  assert.match(content.innerHTML, /previous.*&lt;one&gt;, two.*Confirm manual cleanup/s);
  assert.doesNotMatch(content.innerHTML, /data-cluster-action="(edit|remove)"/);
  await clickButton({cluster: "7", clusterAction: "confirm-cleanup"});
  assert.match(element("#fields").innerHTML, /previous.*&lt;one&gt;, two/s);
  assert.deepEqual(clusterWrites, []);
  await renderView(undefined, [], {clusters: [{...cluster, manual_cleanup: {...cluster.manual_cleanup, run: "later"}}]});
  await submitForm({}, element("#save"));
  assert.deepEqual(clusterWrites, [["/api/confirm-cluster-cleanup", {cluster: 7, run: "previous"}]]);
  await renderView(undefined, [], {clusters: [{...cluster, manual_cleanup: null, job: null, status: "needs YDB configuration"}]});
  assert.match(content.innerHTML, /Needs YDB configuration.*set its YDB slice and assign dedicated hosts.*data-cluster-action="edit"/s);
  assert.doesNotMatch(content.innerHTML, /Confirm manual cleanup/);
});

test("recovery guidance for an interrupted YDB update keeps the installation and data", async () => {
  const {element, clickButton, submitForm, renderView, clusterWrites} = mockWorkspace([]);
  await renderView();
  await clickButton({page: "clusters"});
  const cluster = {id: 3, name: "Lab", deployment: "ydb", slice: "lab", labels: [], hosts: [1], job: 17,
    status: "manual recovery required", manual_cleanup: {run: "abc", hosts: ["node"]}};
  const host = {id: 1, name: "Node", hostname: "node", status: "connected", ydb_ready: false};
  await renderView(undefined, [], {clusters: [cluster], cluster_hosts: [host]});
  const content = element("#content").innerHTML;
  assert.match(content, /YDB installation.*Unavailable/s);
  assert.match(content, /Confirm recovery/);
  assert.doesNotMatch(content, /data-cluster-action="(edit|remove)"|resources have been removed/);
  await clickButton({cluster: "3", clusterAction: "confirm-cleanup"});
  assert.match(element("#fields").innerHTML, /interrupted update.*database health.*Data changes persist/s);
  await submitForm({}, element("#save"));
  assert.deepEqual(clusterWrites, [["/api/confirm-cluster-cleanup", {cluster: 3, run: "abc"}]]);
});

test("cluster editing pins the displayed version and host identities across refreshes", async () => {
  const {element, clickButton, submitForm, renderView, clusterWrites} = mockWorkspace([]);
  await renderView();
  await clickButton({page: "clusters"});
  const hosts = [1, 2].map(id => ({id, name: "Node " + id, hostname: "ssh" + id, status: "connected", member_key: "k" + id}));
  const cluster = {id: 3, version: 4, name: "<pair>", deployment: "ydb", slice: "pair-1",
    hosts: [1, 2], labels: ["ssd"], status: "available"};
  await renderView(undefined, [], {cluster_hosts: hosts, clusters: [cluster]});
  assert.match(element("#content").innerHTML, /Dedicated to &lt;pair&gt;/);
  assert.match(element("#content").innerHTML, /YDB slice · <code>pair-1<\/code>/);
  await clickButton({cluster: "3", clusterAction: "edit"});
  assert.match(element("#fields").innerHTML, /member-2"\s+checked/);
  assert.match(element("#fields").innerHTML, /name="slice".*value="pair-1" required/);
  await renderView(undefined, [], {cluster_hosts: hosts.map(host => ({...host, member_key: "changed"})),
    clusters: [{...cluster, version: 5, job: 17, status: "reserved"}]});
  assert.match(element("#content").innerHTML, /Reserved.*Turn #17/s);
  await submitForm({name: "Pair", slice: "pair-1", labels: "ssd, linux", "member-1": "on", "member-2": "on"}, element("#save"));
  assert.deepEqual(clusterWrites, [["/api/edit-cluster", {cluster: 3, version: 4, name: "Pair", deployment: "ydb", slice: "pair-1",
    labels: ["ssd", "linux"], members: [{host: 1, key: "k1"}, {host: 2, key: "k2"}]}]]);
});

test("Clusters edits and clears the server-wide YDB controller directory across live refreshes", async () => {
  const {element, clickButton, submitForm, renderView, configWrites} = mockWorkspace([]);
  const renderRoot = ydb_root => renderView(undefined, [], {config: {ydb_root}});
  await renderView();
  await clickButton({page: "clusters"});
  await renderRoot("");
  assert.match(element("#content").innerHTML, /Not configured.*Controller settings/s);
  await clickButton({action: "ydb-settings"});
  await submitForm({ydb_root: "  /srv/YDB <lab>  "}, element("#save"));
  await renderRoot("/srv/YDB <lab>");
  assert.match(element("#content").innerHTML, /\/srv\/YDB &lt;lab&gt;/);
  await clickButton({action: "ydb-settings"});
  assert.match(element("#fields").innerHTML, /value="\/srv\/YDB &lt;lab&gt;"/);
  await renderRoot("/other");
  await submitForm({ydb_root: "/srv/YDB <lab>"}, element("#save"));
  assert.deepEqual(configWrites, [{ydb_root: "/srv/YDB <lab>"}]);
  await clickButton({action: "ydb-settings"});
  await submitForm({ydb_root: ""}, element("#save"));
  assert.deepEqual(configWrites.at(-1), {ydb_root: ""});
});

test("YDB clusters accept one dedicated machine and a provisioned slice name", async () => {
  const {element, clickButton, submitForm, renderView, clusterWrites} = mockWorkspace([]);
  await renderView();
  await clickButton({page: "clusters"});
  const host = {id: 1, name: "Node", hostname: "node", status: "connected", ydb_ready: true, member_key: "k1"};
  await renderView(undefined, [], {cluster_hosts: [host], clusters: []});
  assert.match(element("#content").innerHTML, /YDB installation.*Ready/s);
  await clickButton({action: "add-cluster"});
  assert.match(element("#fields").innerHTML, /YDB slice name/);
  assert.doesNotMatch(element("#fields").innerHTML, /image|bare-metal|Podman/i);
  const fields = {name: "Lab", labels: "", "member-1": "on"};
  for (const slice of ["", "../lab", "-lab", "lab.yaml", "a".repeat(65)]) {
    await submitForm({...fields, slice}, element("#save"));
    assert.match(element("#form-error").textContent, /slice name/);
  }
  await submitForm({name: "Lab", slice: "lab", labels: ""}, element("#save"));
  assert.match(element("#form-error").textContent, /at least one/);
  await submitForm({...fields, slice: "lab_1-a"}, element("#save"));
  assert.deepEqual(clusterWrites, [["/api/add-cluster", {name: "Lab", deployment: "ydb", slice: "lab_1-a", labels: [],
    members: [{host: 1, key: "k1"}]}]]);
});

test("experiment target defaults to local and YDB takes literal YQL on one or more hosts", async () => {
  const repository = "/source";
  const task = {id: 5, title: "Test", repository, revision: "pinned", state: "delivered", experiments: 1, turns: []};
  const {element, clickButton, submitForm, renderView, clusterWrites} = mockWorkspace([repository], [task]);
  await renderView();
  await clickButton({action: "experiment"});
  const fields = element("#fields").innerHTML;
  assert.match(fields, /value="local">Local.*value="ydb">YDB cluster/);
  assert.match(fields, /id="ydb-experiment" hidden disabled.*ydbd_slice.*YQL query.*min="1" name="min_hosts" value="1"/s);
  assert.doesNotMatch(fields, /bare-metal|Podman|\.zavod\/experiment/i);
  await submitForm({deployment: "local", scenario: "Run tests", pass_condition: "pass"}, element("#save"));
  assert.equal(element("#dialog").open, false);
  await renderView();
  await clickButton({action: "experiment"});
  const change = element("#fields #experiment-target").listeners.get("change");
  for (const value of ["ydb", "local", "ydb"]) {
    change({target: {value}});
    for (const target of ["ydb", "local"]) {
      const section = element("#fields #" + target + "-experiment");
      assert.equal(section.disabled, value !== target);
      assert.equal(section.hidden, value !== target);
    }
  }
  const scenario = 'SELECT "one";\nSELECT "two";';
  await submitForm({deployment: "ydb", slice: "pair", scenario, pass_condition: "two results", min_hosts: "1", labels: ""}, element("#save"));
  assert.equal(element("#dialog").open, false);
  assert.deepEqual(clusterWrites, [
    ["/api/experiment", {task: 5, revision: "pinned", scenario: "Run tests", pass_condition: "pass"}],
    ["/api/cluster-experiment", {task: 5, revision: "pinned", scenario, pass_condition: "two results",
      cluster: {deployment: "ydb", slice: "pair", min_hosts: 1, labels: []}}],
  ]);
});

test("distributed requests retain the displayed commit and show cluster waits without local slot advice", async () => {
  const repository = "/source";
  const task = {id: 5, title: "Test", repository, revision: "pinned", state: "delivered", experiments: 1, turns: []};
  const jobs = [{id: 7, stage: "experiment", repository, status: "queued", cluster: {deployment: "ydb", min_hosts: 3, labels: ["ssd"]},
    waiting: "Waiting for lab (reserved)"}];
  const {element, clickButton, submitForm, renderView, clusterWrites} = mockWorkspace([repository], [task], {jobs});
  await renderView();
  await clickButton({action: "experiment"});
  task.revision = "later";
  await renderView();
  await submitForm({deployment: "ydb", scenario: "SELECT 1;", pass_condition: "one", min_hosts: "3", labels: " ssd "}, element("#save"));
  assert.equal(element("#form-error").textContent, "The delivered revision changed. Reopen the experiment form.");
  await clickButton({action: "close"});
  assert.deepEqual(clusterWrites, [["/api/cluster-experiment", {task: 5, revision: "pinned", scenario: "SELECT 1;",
    pass_condition: "one", cluster: {deployment: "ydb", min_hosts: 3, labels: ["ssd"]}}]]);
  await clickButton({page: "turns"});
  await renderView();
  assert.match(element("#content").innerHTML, /YDB cluster · 3\+ hosts · ssd/);
  assert.match(element("#content").innerHTML, /Waiting for lab \(reserved\)/);
  assert.doesNotMatch(element("#content").innerHTML, /build slot/);
  const assignment = {name: "Lab <west>", hosts: 3, attempt: 2};
  await renderView(undefined, [repository], {jobs: [{...jobs[0], status: "running", assignment}]});
  assert.match(element("#content").innerHTML, /YDB cluster · 3\+ hosts · ssd · Lab &lt;west&gt; · 3 hosts · attempt 2/);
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

test("Turns confirms the pinned local follow-up and keeps the selection across live updates", async () => {
  const repository = "/checkouts/source";
  const revision = "a".repeat(40);
  const selected = {id: 17, task: 8, repository, revision, request: "Read <old> & new", stage: "experiment",
    status: "queued", attempts: 0, can_skip: true};
  const jobs = [selected, {...selected, id: 18, can_skip: false, resume_stage: "implement"}];
  const task = {id: 8, repository, title: "Merged", state: "merged", revision: "b".repeat(40), turns: jobs};
  const {element, clickButton, submitForm, renderView, skips, views} = mockWorkspace([repository], [task], {
    jobs, url: "http://localhost/?task=8&tab=turns",
  });
  const content = element("#content");
  await renderView();
  assert.match(content.innerHTML, /data-skip="17">Skip/);
  await clickButton({skip: "17"});
  await clickButton({action: "close"});
  assert.deepEqual(skips, []);

  await clickButton({page: "turns"});
  await renderView();
  assert.deepEqual(content.innerHTML.match(/data-skip="\d+"/g), ['data-skip="17"']);
  await clickButton({skip: "17"});
  const confirmation = element("#fields").innerHTML;
  assert.match(confirmation, /Task #8 · Turn #17/);
  assert.ok(confirmation.includes(revision));
  assert.match(confirmation, /Read &lt;old&gt; &amp; new/);
  assert.equal(skips.length, 0);

  jobs[0] = {...selected, status: "running", attempts: 1, can_skip: false};
  await renderView();
  assert.doesNotMatch(content.innerHTML, /data-skip=/);
  const stale = submitForm({});
  assert.deepEqual(skips[0].request, {task: 8, job: 17, revision});
  skips[0].reject("Turn already started");
  await stale;
  assert.equal(element("#form-error").textContent, "Turn already started");
  await clickButton({action: "close"});

  jobs.push({...selected, id: 19});
  await renderView();
  await clickButton({skip: "19"});
  const pending = submitForm({});
  await submitForm({});
  assert.equal(skips.length, 2);
  assert.deepEqual(skips[1].request, {task: 8, job: 19, revision});
  const poll = views.at(-1);
  skips[1].finish();
  await pending;
  assert.equal(element("#dialog").open, false);
  assert.ok(poll.signal.aborted);
  jobs[2] = {...jobs[2], status: "done", outcome: "skipped", can_skip: false};
  await renderView();
  assert.match(content.innerHTML, /badge skipped">Skipped/);
  assert.doesNotMatch(content.innerHTML, /data-skip=|Passed|badge done/);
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

test("Activity, Issues and Turns default to newest first and retain sort choices during live refreshes", async () => {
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
    const attribute = kind === "activity" ? 'data-activity-filter="order"' : `data-sort-order="${kind}"`;
    assert.match(content.innerHTML, new RegExp(`<select [^>]*${attribute}>.*?<option value="${value}" selected>`, "s"));
    checkOrder(...entries);
  }
  function changeSort(kind, value) {
    const requests = views.length;
    const dataset = kind === "activity" ? {activityFilter: "order"} : {sortOrder: kind};
    content.listeners.get("change")({target: {dataset, value}});
    assert.equal(views.length, requests);
  }

  await renderView();
  await clickButton({tab: "activity"});
  checkSort("activity", "newest", "Second message", "First message");
  changeSort("activity", "oldest");
  checkSort("activity", "oldest", "First message", "Second message");
  assert.match(content.innerHTML, /data-action="reply"/);

  await clickButton({tab: "issues"});
  checkSort("issues", "newest", "Issue #8", "Issue #4");
  changeSort("issues", "oldest");
  checkSort("issues", "oldest", "Issue #4", "Issue #8");
  assert.match(content.innerHTML, /data-issue="8" data-decision="resolve"/);

  await clickButton({tab: "overview"});
  assert.doesNotMatch(content.innerHTML, /data-sort-order/);
  checkOrder("Turn #18", "Turn #12");

  await clickButton({tab: "activity"});
  messages.push(message(11, "Third message"));
  await renderView();
  checkSort("activity", "oldest", "First message", "Second message", "Third message");
  changeSort("activity", "newest");
  checkSort("activity", "newest", "Third message", "Second message", "First message");
  await clickButton({tab: "issues"});
  checkSort("issues", "oldest", "Issue #4", "Issue #8");

  await clickButton({page: "turns"});
  await renderView();
  checkSort("turns", "newest", "Turn #23", "Turn #18", "Turn #12");
  changeSort("turns", "oldest");
  checkSort("turns", "oldest", "Turn #12", "Turn #18", "Turn #23");
  element("#repo-filter").listeners.get("change")({target: {value: repository}});
  await renderView();
  checkSort("turns", "oldest", "Turn #12", "Turn #18");
  assert.doesNotMatch(content.innerHTML, /Turn #23/);
});

test("Overview shows only checks reported by the author for the exact revision", async () => {
  const repository = "/checkouts/source";
  const revision = "a".repeat(40);
  const task = {id: 4, title: "Verify changes", repository, revision, state: "delivered", experiments: true,
    turns: [{id: 7, stage: "implement", status: "done", outcome: "submit", result_revision: revision},
      {id: 9, stage: "experiment", status: "done", outcome: "pass", revision}]};
  const messages = [{id: 1, job: 7, speaker: "author", body: "[submit] Tests passed", created: "2026-12-10"},
    {id: 2, job: 9, speaker: "experimenter", body: "[pass] Experiment result", created: "2026-12-10"}];
  const {renderView, element, clickButton} = mockWorkspace([repository], [task], {threads: new Map([[4, messages]])});
  const overview = () => element("#content").innerHTML.split('<aside class="discussion-panel"')[0];
  await renderView();
  assert.match(overview(), /No author report for this revision/);
  assert.doesNotMatch(overview(), /Author-reported checks|Tests passed|Experiment result/);

  const blocked = {check: "Build <test>", outcome: "blocked", detail: "Missing <lib> & headers"};
  task.author_report = {turn: 7, revision, checks: [{check: "Unit tests", outcome: "passed", detail: ""}, blocked,
    {check: "Full suite", outcome: "omitted", detail: "No build"}, {check: "Lint", outcome: "failed", detail: "2 errors"}]};
  await renderView();
  assert.match(overview(), /Author-reported checks.*Turn #7.*aaaaaaaaaaaa.*Passed.*Unit tests/s);
  assert.match(overview(), /Blocked.*Build &lt;test&gt; — Missing &lt;lib&gt; &amp; headers/s);
  assert.match(overview(), /Omitted.*Full suite — No build.*Failed.*Lint — 2 errors/s);
  assert.doesNotMatch(overview(), /<test>|<lib>|Experiment result/);
  task.author_report.checks = [blocked];
  await renderView();
  assert.match(overview(), /Blocked.*Missing/s);
  assert.doesNotMatch(overview(), /Passed|Unit tests/);
  task.author_report.checks = [{check: "No outcome", detail: "Pass mentioned in prose"}];
  await renderView();
  assert.match(overview(), /Unknown.*No outcome/s);
  assert.doesNotMatch(overview(), /Passed/);

  task.author_report.checks = [blocked];
  task.revision = revision.slice(0, -1) + "b";
  await renderView();
  assert.match(overview(), /No author report for this revision/);
  assert.doesNotMatch(overview(), /Blocked|Missing|Author-reported checks/);
  await clickButton({tab: "activity"});
  assert.match(element("#content").innerHTML, /Experiment result.*Tests passed/s);
});

test("Code review dedicates the tab to the branch diff and follows the displayed commits", async () => {
  const repository = "/checkouts/source";
  const task = {id: 4, title: "Review changes", repository, state: "active", branch: "topic/<fix>", base: "a".repeat(40),
    revision: "b".repeat(40), turns: [
      {id: 1, stage: "design_review", status: "done", outcome: "changes"},
      {id: 2, stage: "sceptic", review_batch: {stage: "design_review"}, status: "done", outcome: "assess"},
      {id: 3, stage: "code_review", status: "done", outcome: "changes", revision: "b".repeat(40)},
      {id: 4, stage: "sceptic", review_batch: {stage: "code_review"}, status: "done", outcome: "assess"},
    ]};
  const messages = task.turns.map(({id, stage, outcome}) => ({id, job: id, created: "2026-12-10 10:00:00",
    speaker: stage === "sceptic" ? "sceptic" : "reviewer", body: `[${outcome}] Feedback <${id}>`}));
  const workspace = mockWorkspace([repository], [task], {threads: new Map([[task.id, messages]])});
  const {renderView, clickButton, diffs, element} = workspace;
  const main = () => element("#content").innerHTML;
  await renderView();
  assert.equal(diffs.length, 0);
  assert.match(main(), /data-tab="code_review"[^>]*>Code review/);
  await clickButton({tab: "code_review"});
  assertTaskDetail(workspace, task.title, "code_review");
  assert.equal(workspace.location.search, "?task=4&tab=code_review");
  assert.match(main(), /Branch diff.*topic\/&lt;fix&gt;.*aaaaaaaaaaaa → bbbbbbbbbbbb.*Loading changes/s);
  assert.doesNotMatch(main(), /Review history|Feedback|data-sort-order|discussion-panel|toggle-discussion/);
  assert.deepEqual(diffs[0].request, {task: 4, base: task.base, revision: task.revision, structured: true});
  await renderView();
  assert.equal(diffs.length, 1);
  task.revision = "c".repeat(40);
  await renderView();
  assert.equal(diffs[1].request.revision, task.revision);
  diffs[1].finish({diff: "diff --git a/x b/x\n@@ -1 +1 @@\n-removed\n+<script>\n", truncated: true});
  await setImmediate();
  diffs[0].finish({diff: "+stale"});
  await setImmediate();
  assert.match(main(), /aaaaaaaaaaaa → cccccccccccc.*partial diff.*class="removed">removed.*class="added">&lt;script&gt;/s);
  assert.doesNotMatch(main(), /stale|<script>/);
  assert.match(main(), /id="review-context".*?data-tab="activity" data-message="4".*?Feedback &lt;4&gt;/s);
  await clickButton({tab: "activity", allActivity: ""});
  assert.match(main(), /Sceptic.*Turn #4.*Feedback &lt;4&gt;.*Turn #3.*Changes requested.*Feedback &lt;3&gt;.*Turn #2.*Turn #1/s);
  workspace.history.back();
  await renderView();
  assertTaskDetail(workspace, task.title, "code_review");
  diffs[2].reject("Missing <commit>");
  await setImmediate();
  assert.match(main(), /Missing &lt;commit&gt;.*retry-diff/s);
  await clickButton({action: "retry-diff"});
  diffs[3].finish({diff: ""});
  await setImmediate();
  assert.match(main(), /No committed changes/);
  await clickButton({tab: "overview"});
  assert.match(main(), /<aside class="discussion-panel"/);
});

test("Code review searches by path, tracks viewed files and shows only current checks and open blockers", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: [],
    author_report: {revision: "b", turn: 8, checks: [{check: "Compile <client>", outcome: "passed"}]},
    issues: [{id: 1, state: "open", body: "Handle <input>"}, {id: 2, state: "resolved", body: "Former blocker"}]};
  const messages = [{speaker: "scheduler", body: "Scheduled"}, {speaker: "author", body: "Please review <new>"}];
  const {renderView, diffs, element} = mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review",
    threads: new Map([[task.id, messages]])});
  const diff = ["src/<file>.js", "test/file.js"].map(path =>
    `diff --git a/${path} b/${path}\n--- a/${path}\n+++ b/${path}\n@@ -1 +1 @@\n-old\n+new\n`).join("");
  element(".task-main").clientWidth = 1000;
  await renderView();
  diffs[0].finish({diff});
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /class="diff-tools".*0 of 2 viewed.*Context.*1 open.*Handle &lt;input&gt;.*Compile &lt;client&gt;.*Please review &lt;new&gt;/s);
  assert.doesNotMatch(content.innerHTML, /Former blocker|Scheduled/);
  assert.match(content.innerHTML, /id="filter-files".*<summary>src\/<\/summary>.*data-jump-file="0".*&lt;file&gt;\.js/s);
  const buttons = ["0", "1"].map(jumpFile => ({dataset: {jumpFile}}));
  const hint = {};
  const folder = {querySelector: () => !buttons[0].hidden};
  const tree = {querySelector: () => hint, querySelectorAll: selector => selector === "details" ? [folder] : buttons};
  const filter = value => content.listeners.get("input")({target: {id: "filter-files", value, closest: () => tree}});
  filter(" TEST/ ");
  assert.deepEqual(buttons.map(button => button.hidden), [true, false]);
  assert.equal(folder.hidden, true);
  filter("missing");
  assert.equal(hint.hidden, false);
  filter("");
  assert.equal(hint.hidden, true);
  assert.equal(folder.hidden, false);
  const viewed = {checked: true, dataset: {viewed: "0"}, closest: () => ({})};
  await content.listeners.get("change")({target: viewed});
  assert.match(element(".diff-progress").innerHTML, /1 of 2 viewed/);
  assert.equal(element('[data-jump-file="0"] .file-mark').hidden, false);
  task.revision = "c";
  await renderView();
  diffs[1].finish({diff});
  await setImmediate();
  assert.doesNotMatch(content.innerHTML, /Compile &lt;client&gt;/);
  assert.match(content.innerHTML, /No author report for this revision/);
});

test("Review order, marks and comments survive new annotations at the same checkpoint and scope changes", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, submitForm, diffs, element, codeReviews} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  const content = element("#content");
  const file = (path, kind = "production") => ({kind,
    diff: `diff --git a/${path} b/${path}\n--- a/${path}\n+++ b/${path}\n@@ -1 +1 @@\n-old\n+new\n`});
  const all = {files: 5, added: 5, removed: 5};
  const files = [file("a/api"), file("b/core"), file("a/wiring"), file("runner", "test_support"), file("tests/x", "test")];
  await renderView();
  diffs[0].finish({files: [files[4], ...files.slice(0, 4)], totals: {all, production: all}});
  await setImmediate();
  await clickButton({reviewLine: "1"});
  await submitForm({action: "review", message: "Review this test"});
  await renderView();
  await content.listeners.get("change")({target: {dataset: {viewed: "0"}, checked: true, closest: () => ({})}});
  content.querySelector = selector => [".diff-tools", ".tabs", ".detail-head"].includes(selector)
    && content.innerHTML.includes('class="diff-tools"') ? element(selector) : null;
  task.author_report = {revision: "b", turn: 8, checks: [{check: "Build", outcome: "passed"}]};
  await renderView();
  assert.equal(diffs.length, 2);
  assert.deepEqual(diffs[1].request, diffs[0].request);
  diffs[1].finish({files, totals: {all, production: {files: 3, added: 3, removed: 3}}});
  await setImmediate();
  const html = () => content.innerHTML;
  assert.match(html(), /All changes.*5 files.*\+5<.*−5<.*Production only.*3 files.*\+3<.*−3</s);
  assert.match(html(), /class="file-list".*?title="a\/api".*?title="b\/core".*?title="a\/wiring".*?<\/nav>/s);
  assert.match(html(), /id="diff-jump".*?a\/api.*?b\/core.*?a\/wiring.*?<\/select>/s);
  assert.match(html(), /1 of 5 viewed.*Test support<.*Test<.*Viewed tests\/x" checked/s);
  await clickButton({action: "diff-production"});
  assert.match(html(), /diff-production" aria-pressed="true".*0 of 3 viewed.*1 pending/s);
  assert.doesNotMatch(html(), /runner|data-viewed="3"|title="tests\/x"/);
  await clickButton({action: "diff-all"});
  assert.match(html(), /1 of 5 viewed.*Viewed tests\/x" checked/s);
  await clickButton({action: "diff-production"});
  await clickButton({action: "review-code"});
  assert.match(element("#fields").innerHTML, /all changes.*tests\/x:1.*Review this test/s);
  await submitForm({decision: "changes", message: ""});
  assert.deepEqual(codeReviews[0].comments, [{path: "tests/x", side: "revision", line: 1, message: "Review this test"}]);
  assert.equal(diffs.length, 2);
});

test("Review totals cover hidden lines and distinguish test-only changes from unavailable classification", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, diffs, element} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  await renderView();
  const diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -0,0 +1,10001 @@\n";
  const totals = {all: {files: 1, added: 10001, removed: 0}, production: {files: 0, added: 0, removed: 0}};
  diffs[0].finish({files: [{kind: "test", diff: diff + "+x\n".repeat(10000) + "+invisible\n"}], totals});
  await setImmediate();
  const html = () => element("#content").innerHTML;
  assert.match(html(), /\+10001<.*0 files.*partial diff.*Counts may be incomplete/s);
  assert.doesNotMatch(html(), /invisible/);
  await clickButton({action: "diff-production"});
  assert.match(html(), /No production changes/);
  assert.doesNotMatch(html(), /partial diff|data-viewed|diff-jump/);
  task.revision = "c";
  await renderView();
  diffs[1].finish({diff: diff + "+visible", unclassified: true});
  await setImmediate();
  assert.match(html(), /original Git diff without filtering.*visible/s);
  assert.doesNotMatch(html(), /Production only/);
});

test("Unmatched patches show complete path totals without offering a production filter", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, diffs, element} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  const deletion = "diff --git a/file b/file\n--- a/file\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n";
  const link = "diff --git a/file b/file\n--- /dev/null\n+++ b/file\n@@ -0,0 +1 @@\n+target\n";
  const testFile = "diff --git a/test_api.py b/test_api.py\n--- a/test_api.py\n+++ b/test_api.py\n@@ -1 +1,2 @@\n-before\n+after\n+more\n";
  const totals = {all: {files: 2, added: 3, removed: 2}, production: {files: 1, added: 1, removed: 1}};
  for (const [revision, diff, truncated, label] of [
    ["b", deletion + link + testFile, false, "3 sections"],
    ["c", deletion, true, "1 section shown"],
    ["d", deletion + link + "metadata\n".repeat(10000) + testFile, false, "2 sections shown"],
  ]) {
    task.revision = revision;
    await renderView();
    diffs.at(-1).finish({diff, totals, truncated, unclassified: true});
    await setImmediate();
    const html = element("#content").innerHTML;
    assert.match(html, /All changes.*2 files.*\+3<.*−2<.*Production only.*1 file.*\+1<.*−1</s);
    assert.doesNotMatch(html, /data-action="diff-production"|3 files/);
    assert.ok(html.includes(`<strong>${label}</strong>`));
    assert.match(html, /original Git diff.*old/s);
    assert.equal(html.includes("Showing a partial diff"), revision !== "b");
    assert.equal(html.includes("Viewed test_api.py"), revision === "b");
  }
});

function viewedComparison({legacy = [], current = []} = {}) {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const scope = [null, task.repository, task.id];
  const viewedStorage = {};
  for (const [prefix, versions] of [[[...scope, task.base], legacy], [scope, current]]) {
    for (const version of versions) {
      const [header] = version.split("\n");
      viewedStorage["zavod.viewed." + JSON.stringify(prefix) + header] = version.trimEnd();
    }
  }
  const {renderView, clickButton, diffs, element} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review", viewedStorage});
  const content = element("#content");
  async function show(result, sectionCount = result.files?.length ?? result.diff.match(/^diff --git /gm)?.length ?? 0) {
    await renderView();
    diffs.at(-1).finish(result);
    await setImmediate();
    assert.equal(content.innerHTML.match(/data-viewed="/g)?.length ?? 0, sectionCount);
    const checked = [...content.innerHTML.matchAll(/data-viewed="(\d+)"[^>]* checked>/g)].map(match => match[1]);
    const collapsed = [...content.innerHTML.matchAll(/<details class="diff-file" id="diff-file-(\d+)">/g)];
    assert.deepEqual(collapsed.map(match => match[1]), checked);
    return checked;
  }
  async function revisit(result) {
    await clickButton({tab: "overview"});
    await clickButton({tab: "code_review"});
    return show(result);
  }
  async function toggle(viewed, checked) {
    await content.listeners.get("change")({target: {dataset: {viewed}, checked, closest: () => ({})}});
  }
  return {task, show, revisit, toggle};
}

test("Viewed marks survive conflict resolution independently for both sections of a type change", async () => {
  const header = "diff --git a/file b/file";
  const deletion = header + "\ndeleted file mode 100644\nindex aaa..000\nBinary files a/file and /dev/null differ\n";
  const link = header + "\nnew file mode 120000\nindex 000..bbb\n--- /dev/null\n+++ b/file\n@@ -0,0 +1 @@\n+target\n";
  const {task, show, toggle} = viewedComparison({legacy: [deletion]});
  const patches = {diff: deletion + link, unclassified: true};
  assert.deepEqual(await show(patches), ["0"]);
  await toggle("0", false);
  await toggle("0", true);
  await toggle("1", true);
  task.base = "c";
  task.revision = "d";
  assert.deepEqual(await show(patches), ["0", "1"]);
  task.revision = "e";
  const changed = link.replace("bbb", "ccc").replace("+target", "+other");
  assert.deepEqual(await show({diff: deletion + changed, unclassified: true}), ["0"]);
});

test("Viewed survives conflict resolution when the next raw section starts on line 10,001", async () => {
  const header = "diff --git a/file b/file\n";
  const deletion = header + "deleted file mode 100644\nindex aaa..000\n--- a/file\n+++ /dev/null\n" +
    "@@ -1,9994 +0,0 @@\n" + "-x\n".repeat(9994);
  const link = header + "new file mode 120000\nindex 000..bbb\n--- /dev/null\n+++ b/file\n@@ -0,0 +1 @@\n+target\n";
  const {task, show, toggle} = viewedComparison();
  assert.deepEqual(await show({diff: link}), []);
  await toggle("0", true);
  task.base = "c";
  const patches = {diff: deletion + link, unclassified: true};
  assert.deepEqual(await show(patches, 1), []);
  await toggle("0", true);
  task.base = "d";
  task.revision = "e";
  assert.deepEqual(await show(patches, 1), ["0"]);
  // An earlier change pushes the deletion's last lines out of view.
  const mode = "diff --git a/bin b/bin\nold mode 100644\nnew mode 100755\n";
  task.revision = "shifted";
  assert.deepEqual(await show({diff: mode + deletion + link, unclassified: true}, 2), []);
  // Even a server-truncated response can prove the deletion ended at the browser limit.
  task.revision = "f";
  assert.deepEqual(await show({diff: deletion + header, truncated: true}, 1), ["0"]);
  task.base = "a";
  assert.deepEqual(await show({diff: link}), ["0"]);
});

test("Viewed marks distinguish renames and copies with identical Git headers across base changes", async t => {
  for (const operation of ["rename", "copy"]) {
    await t.test(operation, async () => {
      const header = "diff --git a/old b/dir b/new";
      const patch = (from, to) => `${header}\nsimilarity index 100%\n${operation} from ${from}\n${operation} to ${to}\n`;
      const first = patch("old", "dir b/new");
      const second = patch("old b/dir", "new");
      const {task, show, toggle} = viewedComparison({legacy: [first]});
      const files = [first, second].map(diff => ({kind: "production", diff}));
      assert.deepEqual(await show({files}), ["0"]);
      await toggle("1", true);
      task.base = "c";
      task.revision = "d";
      assert.deepEqual(await show({files}), ["0", "1"]);
      await toggle("0", false);
      task.revision = "e";
      assert.deepEqual(await show({diff: second + first, unclassified: true}), ["0"]);
    });
  }
});

test("A clipped rename cannot erase or overwrite a complete Viewed mark with the same header", async t => {
  const header = "diff --git a/x b/y b/x b/y";
  const change = header + "\nindex aaa..bbb 100644\n--- a/x b/y\n+++ b/x b/y\n";
  const rename = header + "\nsimilarity index 100%\nrename from x\nrename to y b/x b/y\n";
  // 9,999 lines leave room for only the rename header in the browser.
  const large = change + "@@ -1 +1,9993 @@\n-old\n" + "+x\n".repeat(9993);
  const small = change + "@@ -1 +1 @@\n-old\n+new\n";
  const structured = (diff, tail, clipped) => ({files: [
    {kind: "production", diff}, {kind: "production", diff: tail, clipped},
  ], truncated: clipped});
  for (const [name, result] of [
    ["browser line limit", structured(large, rename, false)],
    ["server byte limit", structured(small, header, true)],
    ["raw fallback", {diff: small + header, unclassified: true, truncated: true}],
  ]) {
    for (const both of [false, true]) {
      await t.test(`${name}, mark ${both ? "both" : "only the complete file"}`, async () => {
        const {task, show, revisit, toggle} = viewedComparison();
        assert.deepEqual(await show(result), []);
        await toggle("0", true);
        if (both) {
          await toggle("1", true);
          assert.deepEqual(await revisit(result), ["0", "1"]);
        }
        task.base = "c";
        task.revision = "d";
        assert.deepEqual(await show(result), ["0"]);
        assert.deepEqual(await revisit(result), ["0"]);
        if (both) {
          await toggle("1", true);
          await toggle("1", false);
          assert.deepEqual(await revisit(result), ["0"]);
        }
      });
    }
  }
});

test("Viewed previews track the visible extent and never replace a complete rename mark", async () => {
  const rename = "diff --git a/old b/new\nsimilarity index 100%\nrename from old\nrename to new\n";
  const complete = {files: [{kind: "production", diff: rename}]};
  const clipped = {files: [{kind: "production", diff: rename.slice(0, -2), clipped: true}], truncated: true};
  const {task, show, revisit, toggle} = viewedComparison();
  assert.deepEqual(await show(clipped), []);
  await toggle("0", true);
  assert.deepEqual(await revisit(clipped), ["0"]);
  assert.deepEqual(await revisit({diff: rename.slice(0, -3), truncated: true}), []);
  await toggle("0", true);
  assert.deepEqual(await revisit(complete), []);
  await toggle("0", true);
  // The paths are now visible, but even a cut just before the final LF is still partial.
  const partial = {diff: rename.trimEnd(), truncated: true};
  assert.deepEqual(await revisit(partial), []);
  await toggle("0", true);
  task.author_report = {revision: "b", turn: 8, checks: []};
  assert.deepEqual(await show(partial), []);
  await toggle("0", true);
  assert.deepEqual(await revisit({diff: "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n" + partial.diff,
    truncated: true}), []);
  assert.deepEqual(await revisit(complete), ["0"]);
});

test("Viewed migration skips absent files in a complete nonempty comparison", async () => {
  const added = "diff --git a/new b/new\nnew file mode 100644\nindex 000..abc\n";
  const other = "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n";
  const {task, show} = viewedComparison({legacy: [added, other]});
  assert.deepEqual(await show({diff: other}), ["0"]);
  task.revision = "c";
  assert.deepEqual(await show({diff: added + other}), ["1"]);
});

test("Viewed migration restores only matching historical previews alongside complete marks", async () => {
  const mode = "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n";
  const metadata = "diff --git a/x b/x\nindex aaa..bbb 100644\n--- a/x\n+++ b/x";
  const preview = {diff: mode + metadata + "\n@@ -1 +1,2 @@\n-old\n+n", truncated: true};
  for (const storage of [
    {legacy: [mode, metadata + "\npartial b 7 2"]},
    {current: [mode, metadata + "\npartial a b 7 2"]},
  ]) {
    const {show, revisit, toggle} = viewedComparison(storage);
    assert.deepEqual(await show(preview), ["0", "1"]);
    assert.deepEqual(await revisit(preview), ["0", "1"]);
    assert.deepEqual(await revisit({...preview, diff: preview.diff + "e"}), ["0"]);
    await toggle("1", true);
    assert.deepEqual(await revisit({...preview, diff: preview.diff + "ew\n+ne"}), ["0"]);
    assert.deepEqual(await revisit({diff: preview.diff + "ew\n+next\n"}), ["0"]);
  }
  const header = "diff --git a/x b/y b/x b/y";
  const modification = header + "\nindex aaa..bbb 100644\n--- a/x b/y\n+++ b/x b/y";
  const ambiguous = {diff: modification + "\n@@ -1 +1 @@\n-old\n+new\n" + header, truncated: true};
  for (const storage of [
    {current: [modification], legacy: [header + `\npartial b 1 ${header.length}`]},
    {legacy: [modification], current: [header + `\npartial a b 1 ${header.length}`]},
  ]) {
    const {show, revisit} = viewedComparison(storage);
    assert.deepEqual(await show(ambiguous), ["0"]);
    assert.deepEqual(await revisit(ambiguous), ["0"]);
  }
});

test("Syntax tokens respect each side of the hunk and leave escaped raw text for comments and fallback", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, diffs, element, document} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  const files = [["x.cpp", "-/* open\n+int value = 2;\n return 1;\n-*/\n+return \"<script>&\";"],
    ["x.proto", "+message Hello {}"], ["x.unknown", "+return <script>"], ["x.py", "+return " + "x".repeat(2001)]]
    .map(([path, body]) => ({kind: "production",
      diff: `diff --git a/${path} b/${path}\n--- a/${path}\n+++ b/${path}\n@@ -1 +1 @@\n${body}\n`}));
  await renderView();
  const all = {files: 4, added: 5, removed: 2};
  diffs[0].finish({files, totals: {all, production: all}});
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /syntax-keyword">return<.*syntax-string">&quot;&lt;script&gt;&amp;&quot;<.*syntax-keyword">message</s);
  assert.match(content.innerHTML, /class="added">return &lt;script&gt;.*class="added">return x{2001}/s);
  assert.doesNotMatch(content.innerHTML, /<script>/);
  const body = element("#cpp");
  document.querySelectorAll = selector => selector === ".task-diff" ? [body] : [];
  await content.listeners.get("change")({target: {id: "diff-layout", value: "split"}});
  assert.match(body.innerHTML, /class="base".*syntax-comment">return 1;.*class="revision".*syntax-keyword">return</s);
  await clickButton({reviewLine: "4"});
  assert.match(element("#fields").innerHTML, /class="review-snippet">return &quot;&lt;script&gt;&amp;&quot;;<\/pre>/);
});

test("Code review switches layouts without mixing source text, line actions or hunks", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, diffs, element, document} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  const diff = [
    "diff --git a/x b/x", "--- a/x", "+++ b/x", "@@ -8,4 +10,3 @@",
    "   start\r", "---old\r", "-\tmore", "+++new\r", "", "@@ -42 +52 @@", "-gone", "\\ No newline at end of file", "+last",
    "diff --git a/y b/y", "--- /dev/null", "+++ b/y", "@@ -0,0 +1,2 @@", "+", "+  <tag>",
  ].join("\n");
  await renderView();
  diffs[0].finish({diff});
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /id="diff-layout".*>Unified<.*>Split</s);
  assert.doesNotMatch(content.innerHTML, /diff-split/);
  const bodies = [element("#first"), element("#second")];
  document.querySelectorAll = selector => selector === ".task-diff" ? bodies : [];
  const layout = value => content.listeners.get("change")({target: {id: "diff-layout", value}});
  const code = html => [...html.matchAll(/<span class="(?:context|added|removed)">([^<]*)<\/span>/g)].map(match => match[1]);
  await layout("split");
  const [first, second] = bodies[0].innerHTML.split('class="diff-split"').slice(1);
  const [base, revision] = first.split('class="revision"');
  assert.deepEqual(code(base), ["  start", "--old", "\tmore", ""]);
  assert.deepEqual(code(revision), ["  start", "++new", ""]);
  assert.match(revision, /<div><\/div><div class="diff-row context">/);
  assert.match(base, /data-review-line="1" aria-label="Review base line 9"/);
  assert.match(revision, /data-review-line="3" aria-label="Review revision line 11"/);
  assert.match(second, /gone.*No newline at end of file.*class="revision".*last/s);
  assert.match(bodies[1].innerHTML, /class="base"><\/div><div class="revision">/);
  assert.deepEqual(code(bodies[1].innerHTML), ["", "  &lt;tag&gt;"]);
  await clickButton({reviewLine: "3"});
  assert.match(element("#fields").innerHTML, /x:11 · revision b.*max="12".*class="review-snippet">\+\+new</s);
  element("#review-end").listeners.get("input")({target: {valueAsNumber: 12}});
  assert.equal(element(".review-snippet").textContent, "++new\n");
  await clickButton({action: "close"});
  await layout("unified");
  assert.deepEqual(code(bodies[0].innerHTML), ["  start", "--old", "\tmore", "++new", "", "gone", "last"]);
  assert.doesNotMatch(bodies[0].innerHTML, /diff-split/);
  assert.equal(diffs.length, 1);
  await layout("split");
  task.revision = "c";
  await renderView();
  diffs[1].reject("Unavailable");
  await setImmediate();
  await clickButton({action: "retry-diff"});
  diffs[2].finish({diff});
  await setImmediate();
  assert.match(content.innerHTML, /value="split" selected.*diff-split/s);
});

test("Code review expands gaps in both directions and keeps revision comments across layouts and scopes", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, diffs, element, document, submitForm, lineReviews} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  const blob = "b".repeat(40);
  const diff = ["diff --git a/old b/new", `index ${"a".repeat(40)}..${blob} 100644`, "--- a/old", "+++ b/new",
    "@@ -3 +3,2 @@", " three", "+inserted", "@@ -70 +71 @@ handle<T>()", "-old", "+new"].join("\n");
  const stats = {files: 1, added: 2, removed: 1};
  await renderView();
  diffs[0].finish({files: [{kind: "production", diff}], totals: {all: stats, production: stats}, line_counts: {[blob]: 72}});
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /2 unchanged lines hidden.*three.*66 unchanged lines hidden.*new.*1 unchanged line hidden/s);
  const expand = (expandGap, direction) => clickButton({expandGap, direction});
  await expand("1", "up");
  await expand("1", "down");
  assert.equal(diffs.length, 2);
  assert.deepEqual(diffs[1].request, {task: 4, base: "a", revision: "b", context: {blob, start: 41, count: 30}});
  const body = element("#body");
  document.querySelectorAll = selector => selector === ".task-diff" ? [body] : [];
  const layout = value => content.listeners.get("change")({target: {id: "diff-layout", value}});
  await layout("split");
  assert.match(body.innerHTML, /Loading….*@@ -70 \+71 @@ handle&lt;T&gt;\(\)/s);
  const lines = Array.from({length: 30}, (_, index) => `row ${41 + index}`);
  lines[0] = "<tag>&";
  diffs[1].finish({lines});
  await setImmediate();
  const gap = element("#diff-gap-1");
  assert.match(gap.outerHTML, /36 unchanged lines hidden.*@@ -70.*class="base".*gutter">40<.*&lt;tag&gt;&amp;.*class="revision".*gutter">41<.*&lt;tag&gt;&amp;/s);
  await expand("1", "down");
  assert.deepEqual(diffs[2].request.context, {blob, start: 5, count: 30});
  diffs[2].finish({lines: Array.from({length: 30}, (_, index) => `row ${5 + index}`)});
  await setImmediate();
  await expand("1", "down");
  assert.deepEqual(diffs[3].request.context, {blob, start: 35, count: 6});
  diffs[3].reject("Unavailable");
  await setImmediate();
  assert.match(gap.outerHTML, /Show lines.*Unavailable.*@@ -70/s);
  await expand("1", "down");
  assert.deepEqual(diffs[4].request, diffs[3].request);
  diffs[4].finish({lines: ["35", "36", "37", "38", "39", "40"]});
  await setImmediate();
  assert.doesNotMatch(gap.outerHTML, /diff-gap-1|class="hunk"/);
  await layout("unified");
  assert.match(body.innerHTML, /@@ -3.*inserted.*row 5<.*row 34<.*35<.*40<.*&lt;tag&gt;&amp;.*row 70<.*old<.*new</s);
  assert.doesNotMatch(body.innerHTML, /diff-gap-1|@@ -70|<tag>/);
  await expand("0", "up");
  assert.deepEqual(diffs[5].request.context, {blob, start: 1, count: 2});
  diffs[5].finish({lines: ["one", "two"]});
  await setImmediate();
  await expand("2", "down");
  assert.deepEqual(diffs[6].request.context, {blob, start: 72, count: 1});
  diffs[6].finish({lines: ["last"]});
  await setImmediate();
  await clickButton({action: "diff-production"});
  assert.match(content.innerHTML, /one<.*two<.*three<.*row 70<.*gutter">71<.*gutter">72<.*last</s);
  assert.doesNotMatch(content.innerHTML, /data-expand-gap|@@ -70/);
  await clickButton({reviewLine: "4"});
  assert.match(element("#fields").innerHTML, /new:41 · revision b.*&lt;tag&gt;&amp;/s);
  await submitForm({action: "issue", message: "Check context"});
  assert.deepEqual(lineReviews[0], {task: 4, base: "a", revision: "b", path: "new", side: "revision",
    line: 41, message: "Check context", action: "issue"});
});

test("Code review retries context, ignores stale replies and never expands past a clipped hunk", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, diffs, element} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  const diff = "diff --git a/x b/x\nindex abc..def 100644\n--- a/x\n+++ b/x\n@@ -3,0 +4 @@\n+new\n";
  await renderView();
  diffs[0].finish({diff, unclassified: true, truncated: true, line_counts: {def: 12}});
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /partial diff.*3 unchanged lines hidden/s);
  assert.doesNotMatch(content.innerHTML, /diff-gap-1/);
  const expand = () => clickButton({expandGap: "0", direction: "up"});
  await expand();
  diffs[1].reject("Unavailable <blob>");
  await setImmediate();
  const gap = element("#diff-gap-0");
  assert.match(gap.outerHTML, /Show lines.*Unavailable &lt;blob&gt;/s);
  await expand();
  assert.deepEqual(diffs[2].request, diffs[1].request);
  task.revision = "c";
  await renderView();
  diffs[3].finish({diff, line_counts: {def: 4}});
  await setImmediate();
  gap.outerHTML = "current";
  diffs[2].finish({lines: ["stale", "two", "three"]});
  await setImmediate();
  assert.equal(gap.outerHTML, "current");
  assert.doesNotMatch(content.innerHTML, /stale|diff-gap-1/);
});

test("Code review keeps collapsed files across live polls and opens a jump target", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, diffs, element, document} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  await renderView();
  diffs[0].finish({diff: "diff --git a/x b/x\nold mode 100644\nnew mode 100755\ndiff --git a/y b/y\nnew file mode 100644\n"});
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /old mode 100644.*new mode 100755.*new file mode 100644/s);
  const files = [...content.innerHTML.matchAll(/<details class="diff-file" id="([^"]+)" open>/g)]
    .map(([, id]) => element(`#${id}`));
  assert.equal(files.length, 2);
  document.querySelectorAll = selector => selector === ".diff-file" ? files : [];
  content.querySelector = selector => [".diff-tools", ".tabs", ".detail-head"].includes(selector) ? element(selector) : null;
  await clickButton({action: "collapse-files"});
  assert.deepEqual(files.map(file => file.open), [false, false]);
  task.title = "Updated";
  await renderView();
  assert.match(element(".detail-head").innerHTML, /Updated/);
  assert.equal(diffs.length, 1);
  let scrolled = false;
  files[1].querySelector = () => ({focus() {}});
  files[1].scrollIntoView = () => { scrolled = true; };
  const target = {id: "diff-jump", value: "1"};
  await content.listeners.get("change")({target});
  assert.equal(target.value, "");
  assert.ok(scrolled);
  assert.deepEqual(files.map(file => file.open), [false, true]);
  await clickButton({action: "expand-files"});
  assert.deepEqual(files.map(file => file.open), [true, true]);
});

test("Code review warns only on the last visible file when a diff limit hides changes", async t => {
  const first = "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n";
  const last = "diff --git a/<last> b/<last>\n@@ -1 +1 @@\n-old\n+new\n";
  const fileLines = (first + last).trimEnd().split("\n").length;
  const atLimit = first + "metadata\n".repeat(10000 - fileLines) + last;
  for (const [name, result, partial] of [
    ["server byte limit", {diff: first + last, truncated: true}, true],
    ["browser line limit", {diff: atLimit + "diff --git a/hidden b/hidden\n"}, true],
    ["complete at the line limit", {diff: atLimit}, false],
  ]) {
    await t.test(name, async () => {
      const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
      const {renderView, diffs, element} =
        mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
      await renderView();
      diffs[0].finish(result);
      await setImmediate();
      const html = element("#content").innerHTML;
      assert.equal(html.includes("Showing a partial diff"), partial);
      const [, selector] = html.match(/<select id="diff-jump"[^>]*>(.*?)<\/select>/s);
      assert.match(selector, /<option value="0">run \(\+0 −0\)<\/option>/);
      assert.doesNotMatch(selector, /hidden/);
      if (partial) {
        assert.match(selector, /<optgroup label="Counts may be incomplete"><option value="1">&lt;last&gt; \(\+1 −1 shown\)<\/option><\/optgroup>/);
      } else {
        assert.doesNotMatch(selector, /Counts may be incomplete/);
        assert.match(selector, /<option value="1">&lt;last&gt; \(\+1 −1\)<\/option>/);
      }
      const summaries = [...html.matchAll(/<details class="diff-file"[^>]*>\s*<summary.*?<\/summary>/gs)].map(([summary]) => summary);
      assert.equal(summaries.length, 2);
      assert.doesNotMatch(summaries[0], /Counts may be incomplete/);
      assert.equal(summaries[1].includes(">Counts may be incomplete<"), partial);
      assert.match(summaries[1], /&lt;last&gt;.*\+1<.*−1<.*data-viewed="1"/s);
    });
  }
});

test("Viewed files follow their Git changes across iterations and tab visits", async () => {
  const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
  const {renderView, clickButton, diffs, element} =
    mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
  const content = element("#content");
  const mode = "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n";
  const image = blob => `diff --git a/icon b/icon\nindex aaa..${blob} 100644\nBinary files a/icon and b/icon differ\n`;
  async function show(diff, truncated = false) {
    diffs.at(-1).finish({diff, truncated});
    await setImmediate();
    return [...content.innerHTML.matchAll(/<details class="diff-file"[^>]*>.*?<\/summary>/gs)].map(([header]) => {
      assert.match(header, /type="checkbox"[^>]*>Viewed/);
      return {open: header.includes(" open>"), viewed: header.includes(" checked>")};
    });
  }
  async function toggle(index, checked) {
    const file = {open: checked};
    const target = {dataset: {viewed: String(index)}, checked, closest: () => file};
    await content.listeners.get("change")({target});
    assert.equal(file.open, !checked);
  }
  const unread = {open: true, viewed: false};
  const read = {open: false, viewed: true};
  await renderView();
  assert.deepEqual(await show(mode + image("bbb")), [unread, unread]);
  await toggle(0, true);
  await toggle(1, true);
  task.revision = "pending";
  await renderView();
  const pending = diffs.at(-1);
  task.base = "new-base";
  task.revision = "c";
  await renderView();
  assert.deepEqual(await show(image("ccc") + mode), [unread, read]);
  await toggle(1, false);
  await toggle(0, true);
  pending.finish({diff: image("bbb") + mode});
  await setImmediate();
  await clickButton({tab: "overview"});
  await clickButton({tab: "code_review"});
  assert.deepEqual(await show(image("ccc") + mode), [read, unread]);
  await toggle(1, true);
  task.revision = "reverted";
  await renderView();
  assert.deepEqual(await show(image("bbb") + mode), [unread, read]);

  // Even an unchecked intermediate version invalidates the previous mark.
  task.revision = "restored";
  await renderView();
  assert.deepEqual(await show(image("ccc") + mode), [unread, read]);
  await toggle(0, true);

  const text = "diff --git a/x b/x\nindex aaa..ddd 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new";
  task.revision = "d";
  await renderView();
  assert.deepEqual(await show(image("ccc") + text.slice(0, -2), true), [read, unread]);
  await toggle(1, true);
  await clickButton({tab: "overview"});
  await clickButton({tab: "code_review"});
  assert.deepEqual(await show(image("ccc") + text.slice(0, -2), true), [read, read]);
  assert.match(content.innerHTML, /id="diff-file-1">\s*<summary[^>]*>.*?Counts may be incomplete.*?Viewed x" checked>/s);
  task.base = "another-base";
  await renderView();
  assert.deepEqual(await show(image("ccc") + text.slice(0, -2), true), [read, unread]);
  await toggle(1, true);
  task.revision = "e";
  await renderView();
  assert.deepEqual(await show(text), [unread]);
  assert.doesNotMatch(content.innerHTML, /Counts may be incomplete/);
});

test("Conflict resolution keeps Viewed only for unchanged file comparisons", async () => {
  const file = (path, before, after) => ({kind: "production",
    diff: `diff --git a/${path} b/${path}\nindex ${before}..${after} 100644\n--- a/${path}\n+++ b/${path}\n@@ -1 +1 @@\n-old\n+new\n`});
  const unchanged = file("unchanged", "aaa", "bbb");
  const {task, show, toggle} = viewedComparison({legacy: [unchanged.diff.split("\n@@")[0]]});
  const files = [unchanged, file("resolved", "aaa", "bbb"), file("upstream", "aaa", "bbb")];
  assert.deepEqual(await show({files}), ["0"]);
  await toggle("1", true);
  await toggle("2", true);
  task.base = "c";
  task.revision = "d";
  assert.deepEqual(await show({files: [file("resolved", "aaa", "ccc"), unchanged, file("upstream", "ccc", "bbb")]}), ["1"]);
});

test("Viewed marks expire when a complete comparison omits a file", async t => {
  const added = "diff --git a/new b/new\nnew file mode 100644\nindex 000..abc\n";
  const other = "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n";
  for (const [name, result, keep] of [
    ["another file remains", {diff: other}, false],
    ["missing diff data", {}, true],
    ["empty diff", {diff: ""}, false],
    ["back at base", null, false],
    ["server truncation", {diff: other, truncated: true}, true],
    ["line limit", {diff: other + "metadata\n".repeat(10000) + added}, true],
  ]) {
    await t.test(name, async () => {
      const task = {id: 4, title: "Changes", repository: "/repo", state: "active", base: "a", revision: "b", turns: []};
      const {renderView, diffs, element} =
        mockWorkspace(["/repo"], [task], {url: "http://localhost/?task=4&tab=code_review"});
      const content = element("#content");
      await renderView();
      diffs.at(-1).finish({diff: other + added});
      await setImmediate();
      const [, viewed] = content.innerHTML.match(/data-viewed="(\d+)" aria-label="Viewed new"/);
      await content.listeners.get("change")({target: {dataset: {viewed}, checked: true, closest: () => ({})}});

      task.base = "new-base";
      task.revision = result ? "c" : task.base;
      await renderView();
      if (result) {
        diffs.at(-1).finish(result);
        await setImmediate();
      }
      task.base = "a";
      task.revision = "b";
      await renderView();
      diffs.at(-1).finish({diff: other + added});
      await setImmediate();
      const html = content.innerHTML;
      assert.equal(html.includes('aria-label="Viewed new" checked'), keep);
      assert.equal(html.includes('id="diff-file-1" open'), !keep);
    });
  }
});

async function reviewWorkspace({paths = ["one", "two"], hosted = false, ...options} = {}) {
  const task = {id: 4, title: "Changes", repository: "/source", state: "active", base: "aaa", revision: "bbb", turns: []};
  const workspace = mockWorkspace([task.repository], [{...task, id: 3}, task], options);
  const {renderView, clickButton, diffs, element, history} = workspace;
  async function loadDiff() {
    const diff = paths.map(path =>
      `diff --git a/${path} b/${path}\nindex ${"a".repeat(40)}..${"b".repeat(40)} 100644\n--- a/${path}\n+++ b/${path}\n@@ -1 +1,2 @@\n-old\n+new\n+next`).join("\n");
    diffs.at(-1).finish({diff, hosted});
    await setImmediate();
  }
  async function roundTrip() {
    history.back();
    assert.equal(element("#dialog").open, false);
    await renderView();
    history.forward();
    await renderView();
    await loadDiff();
  }
  async function open(control, expected = "") {
    await clickButton(control);
    assert.equal(element("#dialog").open, true);
    assert.equal(element("#fields textarea").value ?? "", expected);
  }
  function type(message) {
    const field = element("#fields textarea");
    field.value = message;
    field.listeners.get("input")?.({target: field});
  }
  function through(valueAsNumber) {
    element("#review-end").listeners.get("input")({target: {valueAsNumber}});
  }
  await renderView();
  if (workspace.location.searchParams.get("tab") !== "code_review") await clickButton({tab: "code_review"});
  await loadDiff();
  return {...workspace, task, loadDiff, roundTrip, open, type, through};
}

const prSource = {key: "github.com/1/7/inline/1", label: "#7 · @ana · one:1–2 RIGHT",
  url: "https://github.com/team/project/pull/7#discussion_r1"};
const commentPicker = {action: "import-comments"};
const pull = {number: 7, title: "Handle <input>", revision: "bbb", repository_id: 1, host: "github.com"};
const rightComment = {path: "one", side: "RIGHT", line: 1, end_line: 2, message: "PR <note>",
  source: prSource, blob: "b".repeat(40)};

test("import selects verified ranges, keeps edited sources across reloads and permits reimport after removal", async () => {
  const {element, clickButton, submitForm, renderView, storage, imports, codeReviews} = await reviewWorkspace({hosted: true});
  const fields = () => element("#fields").innerHTML;
  const content = () => element("#content").innerHTML;
  assert.match(content(), /Import PR comments/);
  assert.equal(imports.length, 0);
  await clickButton({reviewLine: "1"});
  await submitForm({action: "review", message: "Handwritten", end_line: "2"});
  await renderView();
  await clickButton({editComment: "0"});
  assert.match(fields(), /Handwritten/);
  await submitForm({message: "  "});
  assert.match(element("#form-error").textContent, /Enter a comment/);
  await clickButton({action: "close"});
  await clickButton({editComment: "0"});
  await submitForm({message: "New local text"});
  await renderView();
  assert.match(content(), /one:1–2 · revision.*New local text/s);
  await clickButton(commentPicker);
  assert.deepEqual(imports[0].request, {task: 4, base: "aaa", revision: "bbb"});
  const other = {...pull, number: 8};
  imports[0].finish({pulls: [other, pull]});
  await setImmediate();
  assert.match(fields(), /#8.*#7 · Handle &lt;input&gt;/s);
  element("#choose-pr").listeners.get("change")({target: {value: "1"}});
  assert.deepEqual(imports[1].request.pull, pull);
  const items = [rightComment, {side: "LEFT", blob: "a".repeat(40), end_line: 1},
    {blob: "c".repeat(40)}, {end_line: 4}, {path: "missing"}, {blob: null}].map((changes, index) => ({
      ...rightComment, ...changes, source: {...prSource, key: "source-" + index},
    }));
  imports[1].finish({pull, comments: items});
  await setImmediate();
  assert.match(fields(), /#7 · Handle &lt;input&gt;.*PR &lt;note&gt;/s);
  assert.equal(fields().match(/Inline comment/g).length, 2);
  assert.equal(fields().match(/General comment/g).length, 4);
  await submitForm({"comment-0": "on", "comment-1": "on", "comment-2": "on"});
  await renderView();
  assert.match(content(), /4 pending.*one:1–2 · revision.*@ana.*one:1 · base.*General/s);
  await clickButton({editComment: "1"});
  assert.match(fields(), /@ana.*PR &lt;note&gt;/s);
  await submitForm({message: "My revision"});
  await renderView();
  assert.equal(codeReviews.length, 0);

  const next = await reviewWorkspace({hosted: true, storage});
  await next.clickButton(commentPicker);
  next.imports[0].finish({pull, comments: items});
  await setImmediate();
  assert.equal(next.element("#fields").innerHTML.match(/Already imported/g).length, 3);
  await next.submitForm({"comment-0": "on"});
  assert.match(next.element("#form-error").textContent, /Select at least/);
  await next.clickButton({action: "close"});
  await next.clickButton({removeComment: "2"});
  await next.clickButton(commentPicker);
  next.imports[1].finish({pull, comments: items});
  await setImmediate();
  assert.equal(next.element("#fields").innerHTML.match(/Already imported/g).length, 2);
  await next.submitForm({"comment-1": "on"});
  await next.renderView();
  await next.clickButton({action: "review-code"});
  await next.submitForm({decision: "changes", message: ""});
  const [local, right, general, left] = next.codeReviews[0].comments;
  assert.deepEqual(local, {path: "one", side: "revision", line: 1, end_line: 2, message: "New local text"});
  assert.deepEqual(right, {...local, message: "My revision", source: items[0].source});
  assert.deepEqual(general, {general: true, source: items[2].source, message: "PR <note>"});
  assert.deepEqual(left, {path: "one", side: "base", line: 1, source: items[1].source, message: "PR <note>"});
});

test("PR picker retries failures, distinguishes empty states and ignores late or stale responses", async () => {
  const local = await reviewWorkspace();
  assert.doesNotMatch(local.element("#content").innerHTML, /Import PR comments/);
  const {task, element, clickButton, renderView, submitForm, storage, imports} = await reviewWorkspace({hosted: true});
  const fields = () => element("#fields").innerHTML;
  const before = [...storage];
  await clickButton(commentPicker);
  imports[0].reject("GitHub <failed>");
  await setImmediate();
  assert.match(fields(), /GitHub &lt;failed&gt;.*Retry/s);
  element("#retry-comments").listeners.get("click")();
  imports[1].finish({pulls: []});
  await setImmediate();
  assert.match(fields(), /No matching open pull request/);
  await clickButton({action: "close"});
  await clickButton(commentPicker);
  imports[2].finish({pull, comments: []});
  await setImmediate();
  assert.match(fields(), /No comments on this pull request/);
  await clickButton({action: "close"});
  await clickButton(commentPicker);
  await clickButton({action: "close"});
  await clickButton({reviewLine: "1"});
  imports[3].finish({pull, comments: [rightComment]});
  await setImmediate();
  assert.match(fields(), /Add to pending review/);
  assert.doesNotMatch(fields(), /PR &lt;note&gt;/);
  await clickButton({action: "close"});
  Object.assign(task, {state: "delivered", delivery_version: 12});
  await renderView();
  await clickButton(commentPicker);
  task.delivery_version++;
  await renderView();
  imports[4].finish({pull, comments: [rightComment]});
  await setImmediate();
  assert.match(fields(), /review changed/);
  assert.equal(element("#save").disabled, true);
  await clickButton({action: "close"});
  await clickButton(commentPicker);
  imports[5].finish({pull, comments: [rightComment]});
  await setImmediate();
  task.delivery_version++;
  await renderView();
  await submitForm({"comment-0": "on"});
  assert.match(element("#form-error").textContent, /review changed/);
  assert.deepEqual([...storage], before);
});

test("select all imports new feedback only and ranges cannot cross a hunk boundary", async () => {
  const {task, clickButton, submitForm, renderView, imports, diffs, element, codeReviews} =
    await reviewWorkspace({hosted: true});
  task.revision = "ccc";
  await renderView();
  diffs.at(-1).finish({hosted: true, line_counts: {[rightComment.blob]: 10}, diff: `diff --git a/one b/one
index ${"a".repeat(40)}..${"b".repeat(40)} 100644
--- a/one
+++ b/one
@@ -1 +1 @@
-old
+new
@@ -10 +10 @@
-was
+now`});
  await setImmediate();
  await clickButton({expandGap: "0", direction: "down"});
  diffs.at(-1).finish({lines: Array.from({length: 8}, (_, index) => String(index + 2))});
  await setImmediate();
  const comments = [{...rightComment, end_line: 10}, {...rightComment, line: 10, end_line: 10,
    source: {...prSource, key: "other"}},
    {...rightComment, line: 2, end_line: 9, source: {...prSource, key: "expanded-right"}},
    {...rightComment, line: 2, end_line: 9, side: "LEFT", blob: "a".repeat(40),
      source: {...prSource, key: "expanded-left"}}];
  const boxes = comments.map(() => ({checked: false}));
  const fields = element("#fields");
  fields.querySelectorAll = selector => {
    assert.equal(selector, 'input[name^="comment-"]:enabled');
    return boxes;
  };
  await clickButton(commentPicker);
  imports[0].finish({pull, comments});
  await setImmediate();
  const select = element("#select-comments");
  select.checked = true;
  select.listeners.get("change")();
  assert.ok(boxes.every(box => box.checked));
  await submitForm(Object.fromEntries(boxes.map((box, index) => [`comment-${index}`, box.checked])));
  await renderView();
  await clickButton({action: "review-code"});
  await submitForm({decision: "approve", message: ""});
  const [range, single, right, left] = codeReviews[0].comments;
  assert.equal(range.general, true);
  assert.equal(single.line, 10);
  assert.deepEqual([right.side, right.line, right.end_line], ["revision", 2, 9]);
  assert.deepEqual([left.side, left.line, left.end_line], ["base", 2, 9]);
});

test("editing cannot overwrite a replaced draft and an oversized UTF-8 review leaves comments intact", async () => {
  const first = await reviewWorkspace();
  await first.clickButton({reviewLine: "1"});
  await first.submitForm({action: "review", message: "First"});
  await first.renderView();
  await first.clickButton({editComment: "0"});
  const next = await reviewWorkspace({storage: first.storage});
  await next.clickButton({editComment: "0"});
  await next.submitForm({message: "Another edit"});
  await first.submitForm({message: "Stale edit"});
  assert.match(first.element("#form-error").textContent, /review changed/);
  await next.renderView();
  await next.clickButton({action: "review-code"});
  await next.submitForm({decision: "approve", message: "é".repeat(524288)});
  assert.match(next.element("#form-error").textContent, /1 MiB.*remove/s);
  assert.equal(next.codeReviews.length, 0);
  await next.submitForm({decision: "approve", message: "Shorter"});
  assert.equal(next.codeReviews[0].comments[0].message, "Another edit");
});

test("a late review submission retains a different pending draft at the same target", async () => {
  let resolve;
  const reviewGate = new Promise(finish => { resolve = finish; });
  const first = await reviewWorkspace({reviewGate});
  await first.clickButton({reviewLine: "1"});
  await first.submitForm({action: "review", message: "Submitted text"});
  await first.renderView();
  await first.clickButton({action: "review-code"});
  const pending = first.submitForm({decision: "approve", message: ""});
  const next = await reviewWorkspace({storage: first.storage});
  await next.clickButton({editComment: "0"});
  await next.submitForm({message: "Keep pending"});
  resolve();
  await pending;
  await next.renderView();
  assert.equal(first.codeReviews[0].comments[0].message, "Submitted text");
  assert.match(next.element("#content").innerHTML, /Keep pending/);
});

test("bookmarked review editors survive Back and Forward with fresh documents in the same tab", async () => {
  const browser = browserHistory("http://localhost/?task=4&tab=overview");
  browser.history.pushState(null, "", "/?task=4&tab=code_review");
  let review = await reviewWorkspace({browser});
  const {storage} = review;
  async function traverse() {
    browser.unload();
    assert.equal(review.element("#dialog").open, false);
    browser.history.back();
    const back = mockWorkspace(["/source"], [review.task], {browser, storage});
    await back.renderView();
    assertTaskDetail(back, review.task.title, "overview");
    browser.unload();
    browser.history.forward();
    review = await reviewWorkspace({browser, storage});
    assertTaskDetail(review, review.task.title, "code_review");
  }

  const line = {reviewLine: "1"};
  const summary = {action: "review-code"};
  const comment = "\nCheck\nthis path  ";
  const message = "Overall\nlooks good";
  await review.open(line);
  review.type(comment);
  const {lineReviews} = review;
  await traverse();
  assert.deepEqual(lineReviews, []);
  await review.open({reviewLine: "4"});
  await review.clickButton({action: "close"});
  await review.open(summary);
  review.type(message);
  const {codeReviews} = review;
  await traverse();
  assert.deepEqual(codeReviews, []);
  await review.open(line, comment);
  await review.clickButton({action: "close"});
  await review.open(summary, message);
  review.task.revision = "changed";
  await review.submitForm({decision: "approve", message});
  assert.equal(review.element("#dialog").open, true);
  await traverse();
  await review.open(line);
  await review.clickButton({action: "close"});
  await review.open(summary, message);
  await review.submitForm({decision: "approve", message});
  assert.deepEqual(review.codeReviews, [{task: 4, base: "aaa", revision: "bbb", decision: "approve", comments: [], message}]);
  browser.unload();
  const reopened = await reviewWorkspace({storage, url: "http://localhost/?task=4&tab=code_review"});
  await reopened.open(summary);
});

class LimitedReviewStorage extends Map {
  constructor() {
    super([["zavod.token", "test-token"]]);
  }

  set(key, value) {
    let size = key.length + value.length;
    for (const [other, saved] of this) {
      if (other !== key) size += other.length + saved.length;
    }
    if (size > 1800) throw new DOMException("Storage full", "QuotaExceededError");
    return super.set(key, value);
  }
}

test("freeing space before cross-document Back and Forward saves the latest review edit", async () => {
  for (const control of [{reviewLine: "1"}, {action: "review-code"}]) {
    const browser = browserHistory("http://localhost/?task=4&tab=overview");
    browser.history.pushState(null, "", "/?task=4&tab=code_review");
    const storage = new LimitedReviewStorage();
    const review = await reviewWorkspace({browser, storage});
    const other = {reviewLine: "4"};
    const filler = "x".repeat(1000);
    const message = "Latest edit\n" + "y".repeat(1000);
    await review.open(other);
    review.type(filler);
    await review.roundTrip();
    await review.open(control);
    review.type("Older edit");
    review.type(message);
    assert.equal(review.element("#review-storage-warning").hidden, false);
    await review.roundTrip();
    await review.open(other, filler);
    await review.clickButton({action: "close"});
    assert.equal(browser.onbeforeunload, null);
    browser.unload();
    browser.history.back();
    const back = mockWorkspace(["/source"], [review.task], {browser, storage});
    await back.renderView();
    browser.unload();
    browser.history.forward();
    const reopened = await reviewWorkspace({browser, storage});
    await reopened.open(control, message);
    assert.deepEqual(review.lineReviews, []);
    assert.deepEqual(review.codeReviews, []);
  }
});

test("a full tab warns before leaving and retries review drafts even on pagehide alone", async () => {
  const browser = browserHistory("http://localhost/?task=4&tab=code_review");
  const storage = new LimitedReviewStorage();
  storage.set("other", "x".repeat(1000));
  const review = await reviewWorkspace({browser, storage});
  const summary = {action: "review-code"};
  const message = "Summary\n" + "y".repeat(1000);
  await review.open(summary);
  review.type(message);
  assert.equal(review.element("#review-storage-warning").hidden, false);
  const leave = new Event("beforeunload", {cancelable: true});
  browser.onbeforeunload(leave);
  assert.equal(leave.defaultPrevented, true);
  storage.delete("other");
  browser.unload();
  const reopened = await reviewWorkspace({browser, storage});
  await reopened.open(summary, message);
  assert.equal(reopened.element("#review-storage-warning").hidden, true);
});

test("a late submission preserves a newer line edit saved on retry", async () => {
  const browser = browserHistory("http://localhost/");
  const storage = new LimitedReviewStorage();
  storage.set("other", "x".repeat(1000));
  let finish;
  const reviewGate = new Promise(resolve => { finish = resolve; });
  const review = await reviewWorkspace({browser, storage, reviewGate});
  const line = {reviewLine: "1"};
  const message = "Follow up\n" + "y".repeat(1000);
  await review.open(line);
  review.type("First");
  const pending = review.submitForm({action: "helper", message: "First"});
  await review.roundTrip();
  await review.open(line, "First");
  review.type(message);
  storage.delete("other");
  const leave = new Event("beforeunload", {cancelable: true});
  browser.onbeforeunload(leave);
  assert.equal(leave.defaultPrevented, false);
  assert.equal(review.element("#review-storage-warning").hidden, true);
  finish();
  await pending;
  assert.deepEqual(review.lineReviews, [{task: 4, base: "aaa", revision: "bbb", action: "helper",
    path: "one", side: "revision", line: 1, message: "First"}]);
  browser.unload();
  const reopened = await reviewWorkspace({browser, storage});
  await reopened.open(line, message);
});

test("a line reply resolving before the next task loads must not navigate back to the old review", async () => {
  for (const action of ["helper", "issue"]) {
    let finish;
    const reviewGate = new Promise(resolve => { finish = resolve; });
    const review = await reviewWorkspace({reviewGate});
    await review.open({reviewLine: "1"});
    const pending = review.submitForm({action, message: "Check this path"});
    await review.clickButton({task: "3"});
    finish();
    await pending;
    assert.equal(review.lineReviews[0].task, 4);
    assert.equal(review.views.at(-1).request.task, 3);
    await review.renderView();
    assert.equal(review.location.search, "?task=3&tab=overview");
  }
});

test("a late line submission leaves an identical new edit from another document intact", async () => {
  const url = "http://localhost/?task=4&tab=code_review";
  let finish;
  const reviewGate = new Promise(resolve => { finish = resolve; });
  const first = await reviewWorkspace({url, reviewGate});
  const line = {reviewLine: "1"};
  const message = "Check\nagain";
  await first.open(line);
  first.type(message);
  const pending = first.submitForm({action: "helper", message});
  const second = await reviewWorkspace({url, storage: first.storage});
  await second.open(line, message);
  second.type("");
  second.type(message);
  finish();
  await pending;
  assert.deepEqual(first.lineReviews, [{task: 4, base: "aaa", revision: "bbb", action: "helper",
    path: "one", side: "revision", line: 1, message}]);
  const reopened = await reviewWorkspace({url, storage: first.storage});
  await reopened.open(line, message);
});

test("Back and Forward restore only the matching line or summary without submitting", async () => {
  const {open, type, roundTrip, clickButton, task, renderView, loadDiff, lineReviews, codeReviews, storage} =
    await reviewWorkspace();
  const line = {reviewLine: "1"};
  const summary = {action: "review-code"};
  const comment = "\n  First line\n</textarea> & more  ";
  const message = "Overall\nlooks good";
  await open(line);
  type(comment);
  await roundTrip();
  for (const reviewLine of ["0", "2", "4"]) { // Other side, line, file.
    await open({reviewLine});
    await clickButton({action: "close"});
  }
  await open(summary);
  type(message);
  await roundTrip();
  await open(line, comment);
  await roundTrip();
  await open(summary, message);
  await roundTrip();
  assert.deepEqual(lineReviews, []);
  assert.deepEqual(codeReviews, []);
  assert.ok(![...storage.keys()].some(key => key.startsWith("zavod.review.")));

  for (const change of [{base: "other"}, {revision: "other"},
    {turns: [{id: 12, stage: "human_code_review", status: "waiting_input"}]}]) {
    const original = {...task};
    Object.assign(task, change);
    await renderView();
    await loadDiff();
    for (const control of [line, summary]) {
      await open(control);
      await clickButton({action: "close"});
    }
    Object.assign(task, original);
  }
  await clickButton({task: "3"});
  await renderView();
  await clickButton({tab: "code_review"});
  await loadDiff();
  for (const control of [line, summary]) {
    await open(control);
    await clickButton({action: "close"});
  }
});

test("cancelling a draft on another escaped Git path leaves the original comment intact", async () => {
  const paths = ["file\\xfe", "file\\xff"];
  const {open, type, roundTrip, clickButton, submitForm, lineReviews} = await reviewWorkspace({paths});
  const first = {reviewLine: "1"};
  const second = {reviewLine: "4"};
  const message = "First file\nonly";
  await open(first);
  type(message);
  await roundTrip();
  await open(second);
  type("Discard this");
  await clickButton({action: "close"});
  await open(first, message);
  await submitForm({action: "helper", message});
  assert.deepEqual(lineReviews, [{task: 4, base: "aaa", revision: "bbb", action: "helper",
    path: paths[0], side: "revision", line: 1, message}]);
});

test("review drafts survive rejection and clear separately on adding a comment and submitting the review", async () => {
  const {task, open, type, through, roundTrip, submitForm, renderView, clickButton, loadDiff, codeReviews, element} =
    await reviewWorkspace();
  const comment = "Check\nthis";
  const message = "Please\nrevise";
  const line = {reviewLine: "1"};
  const summary = {action: "review-code"};
  await open(line);
  through(2);
  type(comment);
  through(3);
  await submitForm({action: "review", message: comment, end_line: "3"});
  await roundTrip();
  await open(line);
  through(2);
  assert.equal(element("#fields textarea").value, comment);
  await submitForm({action: "review", message: comment, end_line: "2"});
  await renderView();
  await open(line);
  through(2);
  assert.equal(element("#fields textarea").value, "");
  await clickButton({action: "close"});
  await open(summary);
  type(message);
  task.revision = "ccc";
  await submitForm({decision: "changes", message});
  assert.equal(element("#dialog").open, true);
  task.revision = "bbb";
  await roundTrip();
  await open(summary, message);
  await submitForm({decision: "changes", message});
  assert.deepEqual(codeReviews[1], {task: 4, base: "aaa", revision: "bbb", decision: "changes", message,
    comments: [{path: "one", side: "revision", line: 1, end_line: 2, message: comment}]});
  await renderView();
  await clickButton({tab: "code_review"});
  await loadDiff();
  await open(summary);
  type("Discard this");
  element("#dialog").listeners.get("cancel")();
  element("#dialog").close();
  await open(summary);
});

test("a late line submission clears only the range selected when sending", async () => {
  let finish;
  const reviewGate = new Promise(resolve => { finish = resolve; });
  const {open, type, through, roundTrip, submitForm, lineReviews, element} = await reviewWorkspace({reviewGate});
  const line = {reviewLine: "1"};
  await open(line);
  type("Only line one");
  through(2);
  assert.equal(element("#fields textarea").value, "");
  const message = "Both\nlines";
  type(message);
  const pending = submitForm({action: "helper", message, end_line: "2"});
  through(1);
  assert.equal(element("#fields textarea").value, "Only line one");
  type("Updated line one");
  await roundTrip();
  finish();
  await pending;
  assert.deepEqual(lineReviews, [{task: 4, base: "aaa", revision: "bbb", action: "helper",
    path: "one", side: "revision", line: 1, end_line: 2, message}]);
  await open(line, "Updated line one");
  through(2);
  assert.equal(element("#fields textarea").value, "");
});

test("a late line submission clears only the submitted text in a reopened editor", async () => {
  for (const action of ["helper", "issue"]) {
    let finish;
    const reviewGate = new Promise(resolve => { finish = resolve; });
    const {open, type, roundTrip, submitForm, lineReviews, clickButton, element} = await reviewWorkspace({reviewGate});
    const line = {reviewLine: "1"};
    await open(line);
    type("First");
    const pending = submitForm({action, message: "First"});
    await roundTrip();
    await open(line, "First");
    const replacement = action === "helper" ? "Second" : "";
    if (replacement) type(replacement);
    finish();
    await pending;
    assert.deepEqual(lineReviews, [{task: 4, base: "aaa", revision: "bbb", action,
      path: "one", side: "revision", line: 1, message: "First"}]);
    assert.equal(element("#dialog").open, true);
    assert.equal(element("#fields textarea").value, replacement);
    await roundTrip();
    await open(line, replacement);
    await clickButton({action: "close"});
    await open(line);
  }
});

test("disconnect forgets interrupted review editors", async () => {
  const {open, type, roundTrip, clickButton, element, renderView, loadDiff} = await reviewWorkspace();
  const controls = [{reviewLine: "1"}, {action: "review-code"}];
  for (const control of controls) {
    await open(control);
    type("Private\nnotes");
    await roundTrip();
  }
  await clickButton({action: "disconnect"});
  const login = element("#login");
  login.elements.token.value = "test-token";
  login.listeners.get("submit")({preventDefault() {}, currentTarget: login});
  await renderView();
  await loadDiff();
  for (const control of controls) {
    await open(control);
    await clickButton({action: "close"});
  }
});

test("Code review counts only hunk lines and binds feedback to the displayed file, side and commits", async () => {
  const repository = "/source";
  const task = {id: 4, title: "Changes", repository, state: "active", base: "aaa", revision: "bbb", turns: [], issues: []};
  const {renderView, clickButton, submitForm, diffs, element, lineReviews} =
    mockWorkspace([repository], [task], {url: "http://localhost/?task=4&tab=code_review"});
  await renderView();
  const diff = [
    "diff --git a/old file b/<new>", "rename from old file", "rename to <new>",
    "--- a/old file\t", "+++ b/<new>", "@@ -8,2 +10,3 @@", " context", "--- old", "+++ new", "+<script>",
    "@@ -42 +52 @@", "-gone", "\\ No newline at end of file", "+last",
    "diff --git a/image b/image", "Binary files a/image and b/image differ",
  ].join("\n");
  diffs[0].finish({diff});
  await setImmediate();
  const html = element("#content").innerHTML;
  assert.match(html, /2 files.*\+3<.*−2</s);
  assert.match(html, /old file → &lt;new&gt; \(\+3 −2\)/);
  assert.match(html, /image \(\+0 −0\).*Binary files a\/image and b\/image differ/s);
  assert.equal((html.match(/data-review-line=/g) ?? []).length, 6);
  assert.match(html, /class="gutter">8<.*class="gutter">10</s);
  assert.doesNotMatch(html, /<script>|<new>/);
  await clickButton({reviewLine: "1"});
  assert.match(element("#fields").innerHTML, /old file:9 · base aaa.*class="review-snippet">-- old.*Open issue/s);
  task.revision = "ccc";
  await renderView();
  diffs[1].finish({diff});
  await setImmediate();
  await submitForm({action: "issue", message: "Keep it"});
  assert.deepEqual(lineReviews[0], {task: 4, base: "aaa", revision: "bbb", path: "old file",
    side: "base", line: 9, action: "issue", message: "Keep it"});
  assert.equal(element("#dialog").open, true);
  assert.equal(element("#form-error").textContent, "Comparison changed");
  await clickButton({action: "close"});
  await clickButton({reviewLine: "3"});
  assert.match(element("#fields").innerHTML, /&lt;new&gt;:12 · revision ccc.*class="review-snippet">&lt;script&gt;/s);
  await submitForm({action: "issue", message: "Escape this"});
  await renderView();
  assert.ok(isTaskTabSelected(element("#content").innerHTML, "issues"));
  task.state = "delivered";
  await clickButton({tab: "code_review"});
  diffs[2].finish({diff});
  await setImmediate();
  await clickButton({reviewLine: "5"});
  assert.doesNotMatch(element("#fields").innerHTML, /Open issue/);
  await submitForm({message: "Explain"});
  assert.deepEqual(lineReviews[2], {task: 4, base: "aaa", revision: "ccc", path: "<new>",
    side: "revision", line: 52, action: "helper", message: "Explain"});
  await renderView();
  assert.ok(isTaskTabSelected(element("#content").innerHTML, "activity"));
});

test("Dragging + previews and submits only the selected side of the displayed hunk", async () => {
  const task = {id: 4, title: "Changes", repository: "/source", state: "active", base: "aaa", revision: "bbb",
    turns: [], issues: []};
  const {renderView, clickButton, submitForm, diffs, element, document, lineReviews, history} =
    mockWorkspace([task.repository], [task], {url: "http://localhost/?task=4&tab=overview"});
  const diff = ["diff --git a/old b/new", "--- a/old", "+++ b/new", "@@ -8,3 +10,4 @@",
    " before", "-gone", "+<one>", "+two", " after", "@@ -40,0 +50 @@", "+next",
    "diff --git a/file b/file", "--- a/file", "+++ b/file", "@@ -0,0 +1 @@", "+other"].join("\n");
  await renderView();
  await clickButton({tab: "code_review"});
  diffs[0].finish({diff});
  await setImmediate();

  const content = element("#content");
  const file = new EventTarget();
  file.setPointerCapture = id => assert.equal(id, 1);
  const selected = new Set();
  const rows = [...content.innerHTML.matchAll(/class="diff-row (\w+)".*?data-review-line="(\d+)"/gs)]
    .map(([, kind, reviewLine], index) => {
      const button = {dataset: {reviewLine}, closest: selector => {
        if (selector === ".task-diff") return file;
        if (selector === ".diff-row") return rows[index];
        if (selector === "[data-review-line]") return button;
      }};
      return {
        closest: selector => selector === ".diff-row" ? rows[index] : null,
        querySelector: selector => selector === "[data-review-line]" ? button : null,
        get nextElementSibling() { return rows[index + 1]; },
        matches: selector => selector.includes("." + kind),
        classList: {add: () => selected.add(index), remove: () => selected.delete(index)},
      };
    });
  document.elementFromPoint = (x, y) => rows[y];
  const press = index => content.listeners.get("pointerdown")({pointerType: "mouse", button: 0, pointerId: 1,
    clientY: index, target: rows[index].querySelector("[data-review-line]")});
  const send = (type, index) => file.dispatchEvent(Object.assign(new Event(type), {pointerId: 1, clientY: index}));
  const fields = () => element("#fields").innerHTML;
  const end = () => fields().match(/name="end_line"[^>]+value="(\d+)"/)[1];
  const through = valueAsNumber => element("#review-end").listeners.get("input")({target: {valueAsNumber}});

  press(2);
  send("pointerup", 2);
  assert.equal(end(), "11");
  assert.match(fields(), />&lt;one&gt;<\/pre>/);
  await clickButton({action: "close"});

  press(3);
  send("pointermove", 0);
  assert.deepEqual([...selected], [0, 2, 3]);
  send("pointerup", 0);
  assert.equal(selected.size, 0);
  assert.match(fields(), /new:10 · revision bbb.*>before\n&lt;one&gt;\ntwo<\/pre>/s);
  await clickButton({action: "close"});

  press(0);
  send("pointerup", 2);
  assert.equal(end(), "11");
  through(12);
  assert.equal(element(".review-snippet").textContent, "before\n<one>\ntwo");
  const message = "Check\nthis range";
  const field = element("#fields textarea");
  field.value = message;
  field.listeners.get("input")({target: field});
  history.back();
  assert.equal(element("#dialog").open, false);
  await renderView();
  history.forward();
  await renderView();
  diffs.at(-1).finish({diff});
  await setImmediate();
  press(0);
  send("pointerup", 2);
  assert.equal(element("#fields textarea").value, "");
  through(12);
  assert.equal(element("#fields textarea").value, message);
  through(11);
  assert.equal(element("#fields textarea").value, "");
  await clickButton({action: "close"});
  press(0);
  send("pointerup", 3);
  assert.equal(element("#fields textarea").value, message);
  assert.equal(end(), "12");
  await submitForm({action: "review", message, end_line: end()});
  await renderView();
  assert.match(content.innerHTML, /new:10–12 · revision/);
  press(0);
  send("pointerup", 3);
  assert.equal(element("#fields textarea").value, "");
  await clickButton({action: "close"});

  for (const index of [1, 5, 6, 99]) {
    press(2);
    send("pointermove", 3);
    send("pointerup", index);
    assert.equal(element("#dialog").open, false);
    assert.equal(selected.size, 0);
  }
  for (const cancel of ["lostpointercapture", "pointercancel"]) {
    press(0);
    send(cancel, 2);
    send("pointerup", 2);
    assert.equal(element("#dialog").open, false);
    assert.equal(selected.size, 0);
  }

  press(1);
  task.revision = "ccc";
  await renderView();
  diffs.at(-1).finish({diff});
  await setImmediate();
  send("pointerup", 4);
  assert.equal(element("#dialog").open, false);
  await clickButton({removeComment: "0"});

  // Split view renders context on both sides, with the single-line + only on the revision.
  rows[1].parentElement = {};
  rows[4].parentElement = {};
  press(1);
  send("pointerup", 4);
  assert.equal(element("#dialog").open, false);
  rows[4].parentElement = rows[1].parentElement;
  rows[4].querySelector = selector => selector === "[data-base-line]" ? {dataset: {baseLine: "4"}} : null;
  press(1);
  send("pointerup", 4);
  assert.match(fields(), /old:9 · base aaa.*>gone\nafter<\/pre>/s);
  assert.equal(end(), "10");
  await submitForm({action: "helper", message: "Why?", end_line: end()});
  assert.deepEqual(lineReviews, [{task: 4, base: "aaa", revision: "ccc", path: "old",
    side: "base", line: 9, end_line: 10, action: "helper", message: "Why?"}]);
});

test("Activity asks the helper during human review and pins the questions shown in the editor", async () => {
  const task = {id: 4, title: "Changes", repository: "/source", state: "active", issues: [],
    turns: [{id: 11, task: 4, stage: "human_code_review", repository: "/source", status: "waiting_input"}]};
  const {renderView, clickButton, submitForm, element, replies} = mockWorkspace(["/source"], [task]);
  await renderView();
  await clickButton({tab: "activity"});
  assert.match(element("#content").innerHTML, /tab=code_review.*Review code/);
  assert.doesNotMatch(element("#content").innerHTML, /Write a custom answer/);
  await clickButton({action: "reply"});
  assert.match(element("#fields").innerHTML, /helper/);
  task.turns = [{...task.turns[0], stage: "implement", attempts: 2}];
  await renderView();
  await submitForm({message: "Explain the change"});
  assert.deepEqual(replies, [{task: 4, message: "Explain the change", waiting: []}]);
  assert.equal(element("#dialog").open, true);
  assert.match(element("#reply-hint").textContent, /resumes turn #11/);
  await submitForm({message: "Continue"});
  assert.deepEqual(replies[1].waiting, [{id: 11, attempts: 2}]);
});

test("manual deliveries offer both review decisions and helper requests without standalone issues", async () => {
  for (const [human_code_review, decision] of [[0, "approve"], [1, "changes"]]) {
    const {task, renderView, open, element, submitForm, codeReviews} = await reviewWorkspace();
    Object.assign(task, {state: "delivered", auto_merge: 0, human_code_review, delivery_version: 0});
    await renderView();
    assert.match(element("#content").innerHTML, /Delivered for manual merge.*Submit review \(0\)/s);
    await open({reviewLine: "1"});
    assert.match(element("#fields").innerHTML, /Add to pending review.*Ask helper/s);
    assert.doesNotMatch(element("#fields").innerHTML, /Open issue/);
    await submitForm({action: "review", message: "Line feedback"});
    await renderView();
    await open({action: "review-code"});
    assert.match(element("#fields").innerHTML, /Line feedback.*ready for manual merge.*Withdraw this delivery/s);
    await submitForm({decision, message: "Summary"});
    assert.deepEqual(codeReviews, [{task: 4, base: "aaa", revision: "bbb", delivery_version: 0, decision,
      comments: [{path: "one", side: "revision", line: 1, message: "Line feedback"}], message: "Summary"}]);
  }
});

test("delivery versions isolate open editors and pending comments across unchanged commits", async () => {
  const {task, renderView, open, type, submitForm, clickButton, codeReviews, element} = await reviewWorkspace();
  Object.assign(task, {state: "delivered", delivery_version: 10});
  await renderView();
  await open({reviewLine: "1"});
  type("Stale line");
  task.delivery_version++;
  await renderView();
  await submitForm({action: "review", message: "Stale line"});
  assert.match(element("#form-error").textContent, /review changed/);
  element("#dialog").close();
  await open({reviewLine: "1"});
  await submitForm({action: "review", message: "Pending"});
  await renderView();
  await open({action: "review-code"});
  type("Stale summary");
  task.delivery_version++;
  await renderView();
  await submitForm({decision: "changes", message: "Stale summary"});
  assert.equal(codeReviews[0].delivery_version, 11);
  assert.equal(element("#dialog").open, true);
  assert.match(element("#content").innerHTML, /earlier review.*Pending/s);
  element("#dialog").close();
  await clickButton({removeComment: "0"});
  await open({action: "review-code"});
  await submitForm({decision: "approve", message: ""});
  assert.equal(codeReviews[1].delivery_version, 12);
  assert.deepEqual(codeReviews[1].comments, []);
});

test("a late approval cannot clear pending comments on the next delivery version", async () => {
  let finish;
  const reviewGate = new Promise(resolve => { finish = resolve; });
  const first = await reviewWorkspace({reviewGate});
  Object.assign(first.task, {state: "delivered", delivery_version: 10});
  await first.renderView();
  await first.open({action: "review-code"});
  const pending = first.submitForm({decision: "approve", message: ""});
  await first.submitForm({decision: "approve", message: ""});
  assert.equal(first.codeReviews.length, 1);
  const next = await reviewWorkspace({storage: first.storage});
  Object.assign(next.task, {state: "delivered", delivery_version: 11});
  await next.renderView();
  await next.open({reviewLine: "1"});
  await next.submitForm({action: "review", message: "New feedback"});
  finish();
  await pending;
  await next.renderView();
  assert.match(next.element("#content").innerHTML, /1 pending.*New feedback/s);
});

test("merged, automatic, unregistered and unversioned deliveries cannot submit reviews", async () => {
  for (const change of [{state: "merged"}, {auto_merge: 1}, {delivery_version: undefined}, {removed: true}]) {
    const {task, renderView, element} = await reviewWorkspace({url: "http://localhost/?task=4&tab=code_review"});
    Object.assign(task, {state: "delivered", delivery_version: 5}, change);
    await renderView(undefined, change.removed ? [] : [task.repository]);
    assert.doesNotMatch(element("#content").innerHTML, /Submit review/);
  }
});

test("Human review batches same-side ranges and keeps stale comments off a newer comparison", async () => {
  const repository = "/source";
  const turn = {id: 20, task: 4, stage: "human_code_review", repository, status: "waiting_input"};
  const task = {id: 4, title: "Changes", repository, state: "active", base: "aaa", revision: "bbb",
    turns: [turn], human_code_review: 1, issues: []};
  const {renderView, clickButton, submitForm, diffs, element, lineReviews, codeReviews} =
    mockWorkspace([repository], [task], {url: "http://localhost/?task=4&tab=code_review"});
  await renderView();
  const diff = ["diff --git a/old b/new", "--- a/old", "+++ b/new", "@@ -8,2 +10,2 @@",
    "-first", "-second", "+one", "+two", "@@ -40 +50 @@", "-old", "+new"].join("\n");
  diffs[0].finish({diff});
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /Waiting for your review/);
  const first = {action: "review", message: "Restore <fallback>", end_line: "9"};
  await clickButton({reviewLine: "0"});
  assert.match(element("#fields").innerHTML, /min="8" max="9".*Add to pending review/s);
  await submitForm({...first, end_line: "40"});
  assert.equal(element("#dialog").open, true);
  await submitForm(first);
  await renderView();
  await clickButton({reviewLine: "2"});
  await submitForm({action: "review", message: "Review both", end_line: "11"});
  await renderView();
  assert.match(content.innerHTML, /Submit review \(2\).*old:8–9.*Restore &lt;fallback&gt;.*new:10–11/s);
  assert.deepEqual(lineReviews, []);
  assert.deepEqual(codeReviews, []);
  await clickButton({action: "review-code"});
  task.revision = "ccc";
  await renderView();
  await submitForm({decision: "changes", message: "Please revise"});
  assert.deepEqual(codeReviews, [{task: 4, base: "aaa", revision: "bbb", job: 20, decision: "changes",
    message: "Please revise", comments: [
      {path: "old", side: "base", line: 8, end_line: 9, message: first.message},
      {path: "new", side: "revision", line: 10, end_line: 11, message: "Review both"},
    ]}]);
  assert.equal(element("#dialog").open, true);
  assert.match(content.innerHTML, /earlier review.*Restore &lt;fallback&gt;/s);
  await clickButton({action: "close"});
  await clickButton({removeComment: "1"});
  await clickButton({removeComment: "0"});
  diffs[1].finish({diff});
  await setImmediate();
  await clickButton({reviewLine: "2"});
  await submitForm({action: "review", message: "Nice"});
  await renderView();
  await clickButton({action: "review-code"});
  await submitForm({decision: "approve", message: ""});
  await renderView();
  assert.deepEqual(codeReviews[1].comments, [{path: "new", side: "revision", line: 10, message: "Nice"}]);
  assert.equal(codeReviews[1].revision, "ccc");
  assert.ok(isTaskTabSelected(content.innerHTML, "activity"));
  await clickButton({tab: "code_review"});
  assert.match(content.innerHTML, /Submit review \(0\)/);
});

test("Code review bookmarks handle drafts, unchanged revisions and removed checkouts without Git requests", async () => {
  const repository = "/checkouts/source";
  const task = {id: 1, title: "New task", repository, state: "draft", revision: "main", turns: []};
  const workspace = mockWorkspace([repository], [task], {url: "http://localhost/?task=1&tab=code_review"});
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "code_review");
  const content = workspace.element("#content");
  assert.match(content.innerHTML, /Submit the task to see/);
  Object.assign(task, {state: "active", base: "a", revision: "a"});
  await workspace.renderView();
  assert.match(content.innerHTML, /No committed changes yet/);
  assert.doesNotMatch(content.innerHTML, /No code reviews yet/);
  task.revision = "b";
  await workspace.renderView(undefined, []);
  assert.match(content.innerHTML, /Add the repository again/);
  assert.equal(workspace.diffs.length, 0);
});

test("Activity follows review handoffs in message order and keeps filtered actions during refresh", async () => {
  const repository = "/checkouts/source";
  const turn = (id, stage, outcome) => ({id, task: 4, repository, stage, outcome, status: "done"});
  const turns = [turn(12, "implement", "submit"), turn(17, "code_review", "changes"),
    {...turn(19, "sceptic", "assess"), review_batch: {stage: "code_review", turn: 17}},
    {...turn(21, "implement"), status: "failed", attempts: 2}];
  const issues = [{id: 5, opener: "reviewer", body: "Handle <empty>", state: "open"},
    {id: 6, opener: "user", body: "Keep API", state: "resolved", decision_message: 4}];
  const task = {id: 4, title: "Mixed activity", repository, state: "active", turns, issues};
  const messages = [];
  function add(job, speaker, body) {
    messages.push({id: messages.length + 1, job, speaker, body, created: "2026-12-10 10:00:00"});
  }
  add(null, "user", "First standalone");
  add(12, "scheduler", "Queued implementation");
  add(12, "author", "[submit] Implemented <change>");
  add(17, "reviewer", "[changes] Fix the boundary case");
  add(19, "sceptic", "Opened issue #5: Handle <empty>");
  add(19, "sceptic", "[assess] Confirmed");
  add(21, "scheduler", "Queued implementation");
  add(26, "helper", "[reply] Historical turn without metadata");
  const workspace = mockWorkspace([repository], [task], {
    url: "http://localhost/?task=4&tab=activity", threads: new Map([[task.id, messages]]),
  });
  const {element, renderView, clickButton} = workspace;
  const content = element("#content");
  const filter = (key, value) => content.listeners.get("change")({target: {dataset: {activityFilter: key}, value}});
  const rows = () => [...content.innerHTML.matchAll(/data-discussion-message="(\d+)"/g)].map(match => Number(match[1]));
  await renderView();
  assertTaskDetail(workspace, task.title, "activity");
  assert.deepEqual(rows(), [8, 7, 6, 5, 4, 3, 2, 1]);
  assert.doesNotMatch(content.innerHTML, /discussion-panel|<change>|<empty>|data-activity-turn="26"/);
  await filter("order", "oldest");
  assert.match(content.innerHTML, /Author.*?Submitted.*?Reviewer.*?Blockers proposed.*?Sceptic.*?on review #17.*?Blockers assessed.*?Author.*?Failed/s);
  await filter("type", "reviews");
  assert.deepEqual(rows(), [4, 5, 6]);
  await filter("role", "reviewer");
  assert.deepEqual(rows(), [4]);
  add(17, "user", "New reply");
  await renderView();
  assert.deepEqual(rows(), [4, 9]);
  assert.match(content.innerHTML, /data-activity-status="failed"[^>]*>\s*<span class="badge failed">1</);
  assert.doesNotMatch(content.innerHTML, /data-activity-status="queued"/);
  await clickButton({activityStatus: "failed"});
  assert.deepEqual(rows(), [7]);
  assert.match(content.innerHTML, /Turn #21.*?data-retry="21" data-attempt="2"/s);
  assert.doesNotMatch(content.innerHTML, /Turn #17|View turn|data-tab="turns"|data-tab="discussion"/);
  workspace.history.back();
  await renderView();
  assert.equal(workspace.location.search, "?task=4&tab=activity&view=reviews");
  assert.deepEqual(rows(), [4, 9]);
  workspace.history.forward();
  await renderView();
  assert.deepEqual(rows(), [7]);
  await filter("role", "reviewer");
  assert.match(content.innerHTML, /No activity matches/);
  await filter("type", "messages");
  assert.deepEqual(rows(), [4]);
  assert.doesNotMatch(content.innerHTML, /activity-filter="status"|discussion-entry/);
  assert.match(content.innerHTML, /Fix the boundary case/);
  assert.doesNotMatch(content.innerHTML, /New reply|Confirmed/);
  await filter("role", "");
  assert.deepEqual(rows(), [1, 2, 3, 4, 5, 6, 7, 8, 9]);
  await filter("role", "helper");
  assert.deepEqual(rows(), [8]);
  await filter("type", "turns");
  assert.deepEqual(rows(), [2, 3, 4, 9, 5, 6, 7]);
  assert.match(content.innerHTML, /Turn #12.*?Turn #17.*?Turn #19.*?Turn #21.*?data-retry="21" data-attempt="2"/s);
  await filter("role", "author");
  assert.deepEqual(rows(), [2, 3, 7]);
  await clickButton({activityStatus: ""});
  assert.deepEqual(rows(), [1, 2, 3, 4, 9, 5, 6, 7, 8]);
  assert.equal(workspace.location.search, "?task=4&tab=activity");
  assert.match(content.innerHTML, /data-tab="issues" data-all-issues>Issues · 1 open/);
  await clickButton({tab: "issues", allIssues: ""});
  const opener = value => content.listeners.get("change")({target: {id: "issue-opener", value}});
  await opener("reviewer");
  assert.match(content.innerHTML, /Handle &lt;empty&gt;.*?data-issue="5" data-decision="resolve"/s);
  assert.doesNotMatch(content.innerHTML, /Keep API|data-decision="dismiss"/);
  await opener("user");
  assert.match(content.innerHTML, /Keep API.*?data-tab="activity" data-message="4"/s);
});

test("Activity keeps actions and execution details on turns without messages and isolates task filters", async () => {
  const repository = "/source";
  const revision = "abcdef0123456789";
  const turn = {task: 4, repository, revision, attempts: 2, stage: "experiment"};
  const task = {id: 4, title: "Test a change", repository, state: "active", turns: [
    {...turn, id: 1, status: "running", request: "SELECT <42>", pass_condition: "One row",
      cluster: {deployment: "ydb", min_hosts: 1, labels: ["ssd"]},
      assignment: {name: "Slice A", hosts: 3, attempt: 2, build: 72}},
    {...turn, id: 2, status: "queued", waiting: "Waiting for a free host"},
    {...turn, id: 3, stage: "human_design_review", status: "waiting_input", request_message: 5, proposal: "[submit] Plan"},
    {...turn, id: 4, stage: "implement", status: "failed", error: "Missing input"},
  ]};
  const empty = {id: 5, title: "New task", repository, state: "draft", turns: []};
  const messages = [{id: 1, job: 1, body: "Started", speaker: "scheduler", created: "2026-12-10 10:00:00"}];
  const workspace = mockWorkspace([repository], [task, empty], {
    url: "http://localhost/?task=4&tab=activity", threads: new Map([[task.id, messages]]),
  });
  const {renderView, clickButton, element, retries, designDecisions} = workspace;
  const content = element("#content");
  const html = () => content.innerHTML.split('<div class="order-body">').at(-1);
  const filter = (key, value) => content.listeners.get("change")({target: {dataset: {activityFilter: key}, value}});
  await renderView();
  const tabs = [...content.innerHTML.matchAll(/data-tab="(\w+)" aria-current/g)].map(match => match[1]);
  assert.deepEqual(tabs, ["overview", "activity", "code_review", "issues"]);
  assert.match(html(), /Turn #1.*abcdef012345.*Attempt 2.*SELECT &lt;42&gt;.*Pass condition · One row.*Slice A · 3 hosts · attempt 2.*Build #72.*Started/s);
  assert.match(html(), /Turns without messages.*Turn #4.*Missing input.*data-retry="4".*Turn #3.*Plan.*Approve design.*Turn #2.*Waiting for a free host/s);
  assert.doesNotMatch(html().split("Turns without messages")[1], /<time|Invalid Date/);
  assert.doesNotMatch(html(), /data-select-turn|retry-selected/);
  await clickButton({retry: "4", attempt: "2"});
  assert.deepEqual(retries, [{job: 4, attempt: 2}]);
  await filter("type", "reviews");
  assert.match(html(), /Turns without messages.*Turn #3/s);
  assert.doesNotMatch(html(), /Turn #1|Turn #2|Turn #4/);
  await clickButton({reviewDesign: "3", designDecision: "approve"});
  assert.deepEqual(designDecisions, [{task: 4, job: 3, decision: "approve"}]);
  await filter("type", "turns");
  assert.match(html(), /Turn #4.*Turn #3.*Turn #2.*Turn #1.*Started/s);
  assert.doesNotMatch(html(), /Turns without messages/);
  await filter("order", "oldest");
  await filter("status", "running");
  await renderView();
  assert.match(html(), /Turn #1/);
  assert.doesNotMatch(html(), /Turn #[234]/);
  await clickButton({task: "5"});
  await renderView();
  await clickButton({tab: "activity"});
  assert.match(html(), /value="" selected>All activity.*value="newest" selected.*Add message.*Ask helper.*No activity yet/s);
  assert.doesNotMatch(html(), /Clear filters/);
  await renderView(undefined, []);
  assert.doesNotMatch(html(), /Ask helper/);
  assert.match(html(), /Add message/);
});

test("Activity answers stay bound to the displayed attempt if the same turn asks again", async () => {
  const repository = "/source";
  const turn = {id: 7, task: 1, attempts: 2, repository, stage: "implement", status: "waiting_input",
    input_request: {question: "Which format?", options: ["CSV", "JSON"]}};
  const task = {id: 1, title: "Format", repository, state: "active", turns: [turn]};
  const messages = [{id: 10, job: 7, speaker: "author", body: "Prior transcript", created: "2026-12-10 10:00:00"}];
  const {renderView, element, clickButton, submitForm, replies} = mockWorkspace([repository], [task], {
    url: "http://localhost/?task=1&tab=activity", threads: new Map([[1, messages]]),
  });
  await renderView();
  await clickButton({activityStatus: "waiting_input"});
  assert.match(element("#content").innerHTML, /Which format\?.*data-answer="7".*Prior transcript/s);
  await clickButton({answer: "7"});
  task.turns[0] = {...turn, attempts: 3, input_request: {question: "Which delimiter?", options: ["Comma", "Tab"]}};
  await renderView();
  await submitForm({message: "CSV with a header"});
  assert.deepEqual(replies, [{task: 1, job: 7, attempt: 2, message: "CSV with a header"}]);
  assert.equal(element("#dialog").open, true);
  assert.equal(task.turns[0].status, "waiting_input");
  await clickButton({action: "close"});
  await clickButton({answer: "7", choice: "1"});
  assert.deepEqual(replies[1], {task: 1, job: 7, attempt: 3, message: "Tab"});
  await renderView();
  assert.match(element("#content").innerHTML, /No activity matches/);
  assert.doesNotMatch(element("#content").innerHTML, /data-answer="7"/);
});

test("Activity groups interleaved turns and preserves each original message in either order", async () => {
  const repository = "/checkouts/source";
  const turn = (id, stage, outcome) => ({id, stage, outcome, status: "done"});
  const task = {id: 4, title: "Mixed history", repository, state: "active",
    turns: [turn(12, "implement", "submit"), turn(17, "code_review", "changes"),
      turn(19, "code_review", "approve"), turn(21, "experiment", "pass")]};
  const messages = [];
  function add(job, speaker, body) {
    messages.push({id: messages.length + 1, job, speaker, body, created: "2026-12-10 10:00:00",
      revision: "abcdef0123456789"});
  }
  add(null, "user", "First standalone");
  add(12, "scheduler", "Queued implementation");
  add(17, "scheduler", "Queued review");
  add(12, "author", "[submit] Implemented <change>\n\n" + "Details. ".repeat(100) + "Original ending");
  add(17, "reviewer", "[changes] Fix the boundary case");
  add(17, "reviewer", "Opened issue #7 after requesting changes");
  add(19, "reviewer", "[approve] Boundary case covered");
  add(21, "experimenter", "[pass] Regression passed");
  add(26, "helper", "[reply] Historical turn without metadata");
  add(null, "scheduler", "Second standalone");
  const {element, clickButton, renderView} = mockWorkspace([repository], [task], {threads: new Map([[task.id, messages]])});
  const content = element("#content");
  function checkRows(expected) {
    const disclosures = /<details\b([^>]*)>\s*<summary\b[^>]*\sid="([^"]+)"[^>]*>(.*?)<\/summary>(.*?)<\/details>/gs;
    const groups = [];
    const summaries = new Map();
    for (const [, attributes, summaryId, summary, contents] of content.innerHTML.matchAll(disclosures)) {
      assert.doesNotMatch(attributes, /\bopen\b/);
      assert.doesNotMatch(summary, /Original ending|Opened issue #7/);
      summaries.set(summaryId, summary);
      const ids = [];
      for (const [, messageId, article] of contents.matchAll(/data-discussion-message="(\d+)"[^>]*>(.*?)<\/article>/gs)) {
        const {id, job, body, speaker} = messages[Number(messageId) - 1];
        assert.equal(summaryId, job == null ? `discussion-standalone-${id}` : `discussion-turn-${job}`);
        assert.ok(article.includes(`<p>${body.replace("<change>", "&lt;change&gt;")}</p>`));
        assert.ok(article.includes(`<strong>${speaker[0].toUpperCase() + speaker.slice(1)}</strong>`));
        assert.ok(article.includes("abcdef0123"));
        ids.push(id);
      }
      groups.push(ids);
    }
    assert.deepEqual(groups, expected);
    assert.match(summaries.get("discussion-turn-12"), /Implementation.*?Turn #12.*?Submitted.*?Implemented &lt;change&gt;/s);
    assert.match(summaries.get("discussion-turn-17"), /Code review.*?Turn #17.*?Changes requested.*?Fix the boundary case/s);
    assert.match(summaries.get("discussion-turn-19"), /Code review.*?Turn #19.*?Approved.*?Boundary case covered/s);
    assert.match(summaries.get("discussion-turn-26"), /Helper.*?Turn #26.*?Historical turn without metadata/s);
  }

  await renderView();
  await clickButton({tab: "activity"});
  checkRows([[10], [9], [8], [7], [6, 5, 3], [4, 2], [1]]);
  content.listeners.get("change")({target: {dataset: {activityFilter: "order"}, value: "oldest"}});
  checkRows([[1], [2, 4], [3, 5, 6], [7], [8], [9], [10]]);
  add(12, "user", "Follow-up in the earlier turn");
  await renderView();
  checkRows([[1], [2, 4, 11], [3, 5, 6], [7], [8], [9], [10]]);
  content.listeners.get("change")({target: {dataset: {activityFilter: "order"}, value: "newest"}});
  checkRows([[11, 4, 2], [10], [9], [8], [7], [6, 5, 3], [1]]);
});

test("resumed activity turns preview the answer linked to the latest question", async () => {
  const repository = "/checkouts/source";
  const turn = {id: 12, stage: "implement", outcome: "input", status: "queued"};
  const task = {id: 4, title: "Resume after input", repository, state: "active", turns: [turn]};
  const messages = [];
  function add(job, speaker, body, revision = "abcdef0123") {
    messages.push({id: messages.length + 1, job, speaker, body, revision, created: "2026-12-10 10:00:00"});
  }
  add(turn.id, "author", "[input] Which branch?");
  add(turn.id, "user", "Use main");
  const {element, clickButton, renderView} = mockWorkspace([repository], [task], {threads: new Map([[task.id, messages]])});
  const content = element("#content");
  function checkSummary(status, excerpt) {
    const match = content.innerHTML.match(/<summary\b[^>]*\sid="discussion-turn-12"[^>]*>(.*?)<\/summary>/s);
    assert.ok(match, "Missing summary for turn #12");
    const summary = match[1];
    assert.ok(summary.includes('class="badge input">Input requested</span>'));
    assert.ok(summary.includes(`class="badge ${status}"`));
    assert.ok(summary.includes(`class="discussion-excerpt">${excerpt}</span>`));
  }
  await renderView();
  await clickButton({tab: "activity"});
  checkSummary("queued", "Use main");
  assert.ok(content.innerHTML.includes("<p>[input] Which branch?</p>"));
  add(turn.id, "scheduler", "Turn #12 failed: Worker timed out");
  add(turn.id, "user", "Retry turn #12.", null);
  turn.status = "running";
  await renderView();
  content.listeners.get("change")({target: {dataset: {activityFilter: "order"}, value: "oldest"}});
  checkSummary("running", "Use main");

  add(turn.id, "author", "[input] Which target?");
  turn.status = "waiting_input";
  await renderView();
  checkSummary("waiting_input", "Which target?");
  add(null, "user", "Use staging");
  turn.status = "queued";
  await renderView();
  checkSummary("queued", "Which target?");
});

test("a failed activity turn shows its current error and keeps the answered question on expansion", async () => {
  const repository = "/checkouts/source";
  const turn = {id: 12, repository, stage: "implement", outcome: "input", status: "failed", error: "Worker timed out"};
  const task = {id: 4, title: "Resume after input", repository, state: "active", turns: [turn]};
  const messages = [
    {speaker: "author", body: "[input] Which branch?"},
    {speaker: "user", body: "Use main"},
    {speaker: "scheduler", body: "Turn #12 failed: Worker timed out"},
  ].map((message, index) => ({...message, id: index + 1, job: turn.id, created: "2026-12-10 10:00:00"}));
  const {element, clickButton, renderView} = mockWorkspace([repository], [task], {threads: new Map([[task.id, messages]])});
  await renderView();
  await clickButton({tab: "activity"});
  const markup = element("#content").innerHTML;
  assert.match(markup, /<span class="discussion-excerpt">Worker timed out<\/span>/);
  for (const {body} of messages) assert.ok(markup.includes(`<p>${body}</p>`));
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

test("Turns and Activity show the model settings recorded for each run", async () => {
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
  await clickButton({tab: "activity"});
  const entries = [...content.innerHTML.matchAll(/<article\b[^>]*id="message-(\d+)"[^>]*>(.*?)<\/article>/gs)];
  const discussion = new Map(entries.map(([, id, html]) => [id, html]));
  assert.match(discussion.get("10"), /Model Codex default \(provider\/&lt;first&gt;\) · Reasoning high · Fast mode off \(on requested\)/);
  assert.doesNotMatch(discussion.get("11"), /Model|Fast mode/);
  assert.match(discussion.get("12"), /Model provider\/second · Reasoning low · Fast mode off/);
  assert.match(discussion.get("13"), /Model Codex default · Reasoning Codex default · Fast mode default/);
  function checkTurns(expected) {
    assert.match(content.innerHTML, /Model provider\/second · Reasoning low · Fast mode off/);
    assert.match(content.innerHTML, /Model Codex default \(provider\/reviewer\) · Reasoning Codex default \(medium\) · Fast mode Codex default \(on\)/);
    assert.match(content.innerHTML, /Model Codex default · Reasoning Codex default · Fast mode default/);
    assert.equal(content.innerHTML.match(/Fast mode/g).length, expected);
  }
  checkTurns(6);
  await clickButton({page: "turns"});
  await renderView();
  checkTurns(3);
});

test("Issues shows each decision maker and opens the exact review or human reason in Activity", async () => {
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
  const {element, clickButton, renderView, location, history} = mockWorkspace([repository], [task], {
    threads: new Map([[task.id, messages]]),
  });
  const content = element("#content");
  await renderView();
  await clickButton({tab: "activity"});
  await content.listeners.get("change")({target: {dataset: {activityFilter: "type"}, value: "reviews"}});
  assert.match(content.innerHTML, /No activity matches/);
  await clickButton({tab: "issues"});
  const cards = new Map([...content.innerHTML.matchAll(/<article class="entry"><div class="item-head"><strong>Issue #(\d+)<\/strong>([\s\S]*?)<\/article>/g)]
    .map(([, id, body]) => [id, body]));
  assert.match(cards.get("1"), /Opened by user · Resolved by reviewer/);
  assert.match(cards.get("2"), /Opened by reviewer · Dismissed by reviewer/);
  for (const id of ["1", "2"]) {
    assert.match(cards.get(id), /data-tab="activity" data-message="12">View review from turn #9</);
  }
  assert.match(cards.get("3"), /Dismissed by user/);
  assert.ok(cards.get("3").includes("<p>Issue #3 dismissed:   Keep &lt;old&gt; &amp; new.\n  Signed.  </p>"));
  assert.match(cards.get("3"), /data-tab="activity" data-message="15"/);
  assert.doesNotMatch(cards.get("4"), /Resolved by|data-message/);
  // The adjacent discussion preview links to the message without copying its text into each finding.
  assert.doesNotMatch([...cards.values()].join(""), /Both findings verified/);
  assert.match(content.innerHTML, /<aside class="discussion-panel".*?data-message="12".*?Both findings verified/s);

  for (const id of [12, 15]) {
    let focused = false;
    let scrolled = false;
    const disclosure = {open: false};
    const target = element(`#message-${id}`);
    target.closest = selector => {
      assert.equal(selector, ".discussion-entry");
      return disclosure;
    };
    target.focus = () => { focused = disclosure.open; };
    target.scrollIntoView = () => { scrolled = disclosure.open; };
    await clickButton({tab: "activity", message: String(id)});
    assert.equal(location.searchParams.get("task"), String(task.id));
    assert.equal(location.searchParams.get("tab"), "activity");
    assert.equal(location.searchParams.has("view"), false);
    assert.match(content.innerHTML, /data-tab="activity" aria-current="true"/);
    assert.ok(content.innerHTML.includes(`id="message-${id}" tabindex="-1"`));
    assert.ok(content.innerHTML.includes(`Message #${id} ·`));
    assert.ok(content.innerHTML.includes("Issue #4 resolved: Historical reason"));
    assert.equal(focused, true);
    assert.equal(scrolled, true);
    history.back();
    await renderView();
    assert.match(content.innerHTML, /data-tab="issues" aria-current="true"/);
    assert.equal(location.searchParams.get("tab"), "issues");
  }
});

test("task details track the current review budget and distinguish design and code issues", async () => {
  const task = {id: 1, title: "Handle empty input", repository: "/repo", state: "active", turns: [],
    issues: [{id: 5, opener: "reviewer", state: "open", scope: "code", body: "Reject an empty list"},
      {id: 6, opener: "reviewer", state: "open", scope: "design", body: "Specify a fallback"}]};
  const {element, clickButton, renderView} = mockWorkspace([task.repository], [task]);
  const content = element("#content");
  await renderView();
  assert.doesNotMatch(content.innerHTML, /Review budget|Redesigns/);
  Object.assign(task, {review_budget: 3, failed_code_reviews: 3, redesign_count: 1});
  await renderView();
  assert.match(content.innerHTML, /Review budget.*3 of 3 used before redesign.*Redesigns.*>1</s);
  task.failed_code_reviews = 0;
  await renderView();
  assert.match(content.innerHTML, /Review budget.*0 of 3 used before redesign.*Redesigns.*>1</s);
  await clickButton({tab: "issues"});
  assert.match(content.innerHTML, /Code issue #5/);
  assert.match(content.innerHTML, /Design issue #6/);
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

test("live refresh keeps only the same pending answer across reordered turns", async () => {
  const repository = "/checkouts/source";
  const turns = [7, 8].map(id => ({id, task: 4, attempts: 2, repository, stage: "implement", status: "waiting_input",
    input_request: {question: "Which format?", options: ["Text", "JSON"]}}));
  const task = {id: 4, title: "Pick a format", repository, state: "active", turns};
  const {element, document, clickButton, renderView} = mockWorkspace([repository], [task], {jobs: turns});
  const content = element("#content");
  const target = turns[0];
  const button = choice => content.querySelectorAll('[data-answer="7"]').find(item => item.dataset.choice === choice);
  await renderView();
  for (const route of [null, {tab: "activity"}, {page: "turns"}]) {
    if (route) await clickButton(route);
    if (route?.page) await renderView();
    for (const choice of ["1", "0", undefined]) {
      const previous = button(choice);
      previous.focus();
      turns.reverse();
      await renderView();
      assert.notEqual(document.activeElement, previous);
      assert.deepEqual(document.activeElement.dataset, {answer: "7", choice});
      assert.equal(document.activeElement.focusOptions.preventScroll, true);
    }
  }

  // A new poll can make the old view inert while the user moves focus elsewhere.
  button("1").focus();
  await clickButton({page: "turns"});
  document.activeElement = element("#waiting-count");
  await renderView();
  assert.equal(document.activeElement, element("#waiting-count"));

  button(undefined).focus();
  await clickButton({page: "turns"});
  document.activeElement = document.body;
  element("#dialog").showModal();
  await renderView();
  assert.equal(document.activeElement, document.body);
  element("#dialog").close();

  async function changed(choice, update) {
    button(choice).focus();
    update();
    await renderView();
    assert.equal(document.activeElement, document.body);
  }
  await changed("1", () => target.input_request.options.reverse());
  await changed("1", () => target.input_request.options.pop());
  await changed("0", () => target.input_request.question = "Which fallback?");
  await changed(undefined, () => target.attempts++);
  await changed(undefined, () => target.status = "queued");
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
  const workspace = mockWorkspace([repository], [task], {
    jobs: [turn, failed],
  });
  const {element, views, replies, retries, clickButton, renderView} = workspace;
  const content = element("#content");
  await renderView();
  assert.match(taskRow(content.innerHTML, task.id), /Answer author/);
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
  assert.match(taskLink(workspace, task.id).label, /Task #4/);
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

test("a slow Overview links delivered tasks and shows local facts before enabling integration", async () => {
  const repository = "/checkouts/source";
  const other = "/checkouts/other";
  const task = {id: 4, title: "Reviewed <change>", state: "delivered", repository, branch: "topic",
    revision: "1234567890abcdef", turns: [], issues: []};
  const tasks = [task, {...task, id: 5, repository: other}, {...task, id: 6, state: "active"}];
  const workspace = mockWorkspace([repository, other], tasks, {deferRepositoryStatus: true});
  const {element, renderView, clickButton, repositoryStatuses, checkoutStatuses, timers, document} = workspace;
  const content = element("#content");
  await renderView();
  await clickButton({repository});
  await renderView();
  assert.match(content.innerHTML, /Delivered tasks/);
  assert.match(content.innerHTML, /Reviewed &lt;change&gt;/);
  assert.match(content.innerHTML, /topic · 1234567890ab/);
  assert.doesNotMatch(content.innerHTML, /branch-[56]|Ready to merge|data-integrate/);
  taskLink(workspace, task.id).focus();
  timers.shift().callback();
  assert.equal(checkoutStatuses[0].repo, repository);
  const checkout = {connection: "network", remote: "origin", source_project: "github.com/team/fork",
    checkout_branch: "personal", dirty: true};
  checkoutStatuses[0].finish(checkout);
  await setImmediate();
  assert.match(content.innerHTML, /origin · github.com\/team\/fork/);
  assert.match(content.innerHTML, /personal.*\s+<small>Uncommitted changes/);
  assert.match(content.innerHTML, /Checking…/);
  assert.doesNotMatch(content.innerHTML, /data-integrate|data-merge-pr|data-resolve-conflicts|sync-fork|pr-target/);
  assert.equal(document.activeElement.dataset.taskLink, "branch-4");
  repositoryStatuses[0]({...checkout, base: "stable", project: "github.com/org/project", branches: [task], pulls: []});
  await setImmediate();
  assert.match(content.innerHTML, /data-integrate="4">Create PR/);
  assert.doesNotMatch(content.innerHTML, /Delivered tasks|Loading repository/);
  assert.equal(document.activeElement.dataset.taskLink, "branch-4");

  await clickButton({action: "refresh-repository"});
  assert.doesNotMatch(content.innerHTML, /data-integrate/);
  await clickLink(workspace, taskLink(workspace, task.id));
  await renderView();
  assertTaskDetail(workspace, "Reviewed &lt;change&gt;", "overview");

  // The pending Overview refresh must not authorize the task's explicit check.
  await clickButton({action: "check-merge"});
  assert.equal(repositoryStatuses.length, 2);
  repositoryStatuses[1]({connection: "local", base: "main", branches: [task]});
  await setImmediate();
  assert.match(content.innerHTML, /Checking merge readiness/);
  assert.doesNotMatch(content.innerHTML, /data-integrate/);
  repositoryStatuses[2]({connection: "local", base: "main", branches: [], conflicts: [task]});
  await setImmediate();
  assert.match(content.innerHTML, /data-resolve-conflicts="4"/);
});

test("Overview keeps delivered links on remote errors and ignores superseded or late checkout facts", async () => {
  const repository = "/checkouts/source";
  const task = {id: 1, title: "Approved", state: "delivered", branch: "topic", revision: "abc", repository};
  const {element, renderView, clickButton, timers, checkoutStatuses, repositoryStatuses} =
    mockWorkspace([repository], [task], {deferRepositoryStatus: true});
  const content = element("#content");
  const checkout = {connection: "network", remote: "origin", checkout_branch: "personal", dirty: false};
  await renderView();
  await clickButton({repository});
  await renderView();
  timers.shift().callback();
  await clickButton({action: "refresh-repository"});
  timers.shift().callback();
  assert.equal(checkoutStatuses.length, 1);
  checkoutStatuses[0].finish({...checkout, checkout_branch: "stale"});
  await setImmediate();
  assert.doesNotMatch(content.innerHTML, /stale/);
  checkoutStatuses[1].finish(checkout);
  repositoryStatuses[0]();
  await setImmediate();
  repositoryStatuses[1](new Error("Request failed"));
  await setImmediate();
  assert.match(content.innerHTML, /personal/);
  assert.match(content.innerHTML, /Request failed/);
  assert.match(content.innerHTML, /data-task-link="branch-1"/);
  for (const error of [{destination_error: "No destination"}, {branch_error: "Offline"}]) {
    await clickButton({action: "refresh-repository"});
    repositoryStatuses.at(-1)({...checkout, ...error, branches: [], pulls: []});
    await setImmediate();
    timers.shift().callback();
    assert.match(content.innerHTML, /data-task-link="branch-1"/);
    assert.doesNotMatch(content.innerHTML, /data-integrate/);
  }
  assert.equal(checkoutStatuses.length, 2);
  await clickButton({action: "refresh-repository"});
  timers.shift().callback();
  repositoryStatuses.at(-1)({connection: "local", remotes: [], branches: [task], base: "main"});
  await setImmediate();
  const current = content.innerHTML;
  assert.match(current, /data-integrate="1">Merge/);
  checkoutStatuses[2].finish(checkout);
  await setImmediate();
  assert.equal(content.innerHTML, current);
});

test("a failed checkout preview leaves the full check and partial branch results usable", async () => {
  const repository = "/checkouts/source";
  const tasks = [1, 2, 3].map(id => ({id, title: `Change ${id}`, state: "delivered",
    branch: `topic-${id}`, revision: `abc${id}`, repository}));
  const {element, renderView, clickButton, timers, checkoutStatuses, repositoryStatuses} =
    mockWorkspace([repository], tasks, {deferRepositoryStatus: true});
  await renderView();
  await clickButton({repository});
  await renderView();
  timers.shift().callback();
  checkoutStatuses[0].finish(new Error("Preview unavailable"));
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /Loading repository/);
  assert.equal(checkoutStatuses.length, 1);
  repositoryStatuses[0]({connection: "network", remotes: ["origin"], project: "github.com/team/project",
    base: "main", branches: [tasks[0]], conflicts: [tasks[1]], pulls: [], branch_error: "History unavailable"});
  await setImmediate();
  assert.match(content.innerHTML, /History unavailable/);
  assert.match(content.innerHTML, /data-integrate="1"/);
  assert.match(content.innerHTML, /data-resolve-conflicts="2"/);
  assert.match(content.innerHTML, /Delivered tasks.*data-task-link="branch-3"/s);
  assert.doesNotMatch(content.innerHTML, /data-(integrate|resolve-conflicts)="3"/);
  assert.equal(content.querySelectorAll("a[data-task-link]").length, 3);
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

test("Overview combines three refreshes and two checkout changes into one fresh follow-up", async () => {
  const repository = "/checkouts/source";
  const repos = [repository];
  const {element, clickButton, renderView, overviews, repositoryStatuses} =
    mockWorkspace(repos, [], {deferRepositoryStatus: true});
  const content = element("#content");
  const showVersion = version => renderView(undefined, repos, {repository_versions: {[repository]: version}});
  await renderView();
  await clickButton({repository});
  await showVersion(0);
  for (let count = 0; count < 3; count++) await clickButton({action: "refresh-repository"});
  await showVersion(1);
  await showVersion(2);
  assert.deepEqual(overviews, [repository]);

  const stale = {id: 1, title: "Obsolete branch", branch: "topic", revision: "old"};
  repositoryStatuses[0]({connection: "local", remotes: [], branches: [stale]});
  await setImmediate();
  assert.deepEqual(overviews, [repository, repository]);
  assert.match(content.innerHTML, /Loading repository/);
  assert.doesNotMatch(content.innerHTML, /Obsolete branch|data-integrate/);

  repositoryStatuses[1]({connection: "local", remotes: [], branches: [], checkout_branch: "fresh"});
  await setImmediate();
  await showVersion(2);
  assert.match(content.innerHTML, /<dd>fresh/);
  assert.deepEqual(overviews, [repository, repository]);
});

test("Overview follows up after a superseded failure and allows Refresh after a current failure", async () => {
  const repository = "/checkouts/source";
  const {element, clickButton, renderView, overviews, repositoryStatuses} =
    mockWorkspace([repository], [], {deferRepositoryStatus: true});
  const content = element("#content");
  await renderView();
  await clickButton({repository});
  await renderView();
  await clickButton({action: "refresh-repository"});
  assert.deepEqual(overviews, [repository]);
  repositoryStatuses[0](new Error("Obsolete error"));
  await setImmediate();
  assert.match(content.innerHTML, /Loading repository/);
  assert.doesNotMatch(content.innerHTML, /Obsolete error/);
  repositoryStatuses[1](new Error("Status unavailable"));
  await setImmediate();
  assert.match(content.innerHTML, /Status unavailable/);
  await clickButton({action: "refresh-repository"});
  assert.deepEqual(overviews, [repository, repository, repository]);
  repositoryStatuses[2]();
  await setImmediate();
  assert.match(content.innerHTML, /Local only/);
});

test("Overview loads other checkouts independently and ignores a late response after switching back", async () => {
  const first = "/checkouts/first";
  const second = "/checkouts/second";
  const {element, clickButton, renderView, overviews, repositoryStatuses} =
    mockWorkspace([first, second], [], {deferRepositoryStatus: true});
  await renderView();
  for (const repository of [first, second, first]) {
    await clickButton({repository});
    await renderView();
  }
  assert.deepEqual(overviews, [first, second]);
  repositoryStatuses[0]();
  await setImmediate();
  assert.deepEqual(overviews, [first, second, first]);
  repositoryStatuses[2]();
  await setImmediate();
  const content = element("#content");
  assert.match(content.innerHTML, /Local only/);
  const current = content.innerHTML;
  repositoryStatuses[1](new Error("Late error"));
  await setImmediate();
  assert.equal(content.innerHTML, current);
  assert.deepEqual(overviews, [first, second, first]);
});

test("a token handoff isolates pending Overview requests for the same checkout", async () => {
  const repository = "/checkouts/source";
  const {element, clickButton, renderView, overviews, repositoryStatuses, followFragment} =
    mockWorkspace([repository], [], {deferRepositoryStatus: true});
  await renderView();
  await clickButton({repository});
  await renderView();
  followFragment("#token=replacement");
  await renderView();
  await clickButton({repository});
  await renderView();
  assert.deepEqual(overviews, [repository, repository]);
  repositoryStatuses[0]();
  await setImmediate();
  assert.match(element("#content").innerHTML, /Loading repository/);
  await clickButton({action: "refresh-repository"});
  assert.deepEqual(overviews, [repository, repository]);
  repositoryStatuses[1]();
  await setImmediate();
  assert.deepEqual(overviews, [repository, repository, repository]);
  repositoryStatuses[2]();
  await setImmediate();
  assert.match(element("#content").innerHTML, /Local only/);
});

test("Delivery checks are explicit and a late, stale or failed check cannot offer a merge", async () => {
  const repository = "/checkouts/source";
  const task = {id: 7, title: "Approved task", repository, branch: "topic", revision: "approved",
    state: "delivered", turns: []};
  const repos = ["/checkouts/other", repository];
  const {element, clickButton, renderView, overviews, repositoryStatuses} =
    mockWorkspace(repos, [task], {deferRepositoryStatus: true});
  const content = element("#content");
  const check = () => clickButton({action: "check-merge"});
  const finish = async result => { repositoryStatuses.at(-1)(result); await setImmediate(); };
  await renderView();
  assert.match(content.innerHTML, /Check merge readiness/);
  assert.deepEqual(overviews, []);
  await check();
  await check();
  await renderView();
  assert.deepEqual(overviews, [repository]);
  assert.match(content.innerHTML, /Checking merge readiness/);
  const status = {base: "main", connection: "local", branches: [{...task}]};
  task.revision = "reapproved";
  await renderView();
  await finish(status);
  assert.doesNotMatch(content.innerHTML, /data-integrate|data-resolve-conflicts/);
  assert.deepEqual(overviews, [repository]);
  await check();
  await finish({...status, conflicts: [{...task, id: 8}]});
  assert.doesNotMatch(content.innerHTML, /data-integrate|data-resolve-conflicts/);
  await clickButton({integrate: "7"});
  assert.ok(!element("#dialog").open);
  await check();
  await finish(new Error("Cannot fetch <origin>"));
  assert.match(content.innerHTML, /Cannot fetch &lt;origin&gt;/);
  await renderView();
  assert.equal(overviews.length, 3);
  await check();
  await finish({destination_error: "Original unavailable", branches: [{...task}]});
  assert.match(content.innerHTML, /Original unavailable/);
  assert.doesNotMatch(content.innerHTML, /data-integrate/);
  await renderView(undefined, [repos[0]]);
  assert.doesNotMatch(content.innerHTML, /data-action="check-merge"|data-integrate/);
});

test("All tasks checks its own checkout and confirms the current approval before merging locally", async () => {
  const repository = "/checkouts/source";
  const task = {id: 7, title: "Delivered", repository, state: "delivered", branch: "topic",
    revision: "approved", turns: []};
  const actions = [];
  const repositoryApi = (command, request) => {
    actions.push({command, request});
    if (command === "repository-status") return {connection: "local", base: "main", branches: [{...task}]};
    return {revision: request.revision, hook_error: "Hook failed <details>"};
  };
  const {element, clickButton, renderView, submitForm} =
    mockWorkspace(["/checkouts/other", repository], [task], {repositoryApi});
  const content = element("#content");
  async function confirm() {
    await clickButton({action: "check-merge"});
    await setImmediate();
    assert.match(content.innerHTML, /topic → source\/main.*data-integrate="7">Merge/s);
    await clickButton({integrate: "7"});
    assert.equal(element("#dialog-title").textContent, "Merge branch?");
    assert.ok(element("#fields").innerHTML.includes(task.revision));
  }
  await renderView();
  await confirm();
  await renderView();
  assert.deepEqual(actions, [{command: "repository-status", request: {repo: repository}}]);
  task.revision = "updated";
  await renderView();
  await submitForm({});
  assert.equal(actions.length, 1);
  assert.match(element("#form-error").textContent, /Check merge readiness again/);
  await clickButton({action: "close"});
  await confirm();
  await submitForm({});
  assert.deepEqual(actions.at(-1), {command: "merge-branch",
    request: {repo: repository, task: 7, revision: "updated", base: "main"}});
  task.state = "merged";
  await renderView();
  assert.match(content.innerHTML, /Merged topic into local main.*Hook failed &lt;details&gt;/);
  assert.doesNotMatch(content.innerHTML, /data-action="check-merge"|data-integrate/);
});

test("Delivery keeps the verified PR destination and head for updates and conflict repairs", async () => {
  const repository = "/checkouts/fork";
  const task = {id: 7, title: "Delivered", repository, state: "delivered", branch: "topic", revision: "approved", turns: []};
  const destination = {base: "stable", project: "github.com/team/project", source_project: "github.com/team/fork",
    origin_confirmation: "github.com/1"};
  const branch = {...task, branch: "fork/topic", pull: {number: 17, revision: "previous"}};
  let status = {branches: [branch]};
  const writes = [];
  const repositoryApi = (command, request) => {
    if (command === "repository-status") return {connection: "network", ...destination, ...status};
    writes.push({command, request});
    return {number: 17};
  };
  const {element, clickButton, renderView, submitForm} = mockWorkspace([repository], [task], {repositoryApi});
  const content = element("#content");
  const check = async () => { await clickButton({action: "check-merge"}); await setImmediate(); };
  await renderView();
  await check();
  assert.match(content.innerHTML, /fork\/topic → github.com\/team\/project\/stable.*data-integrate="7">Update PR/s);
  assert.match(content.innerHTML, /href="https:\/\/github.com\/team\/project\/pull\/17"/);
  await clickButton({integrate: "7"});
  assert.match(element("#fields").innerHTML, /verified <code>origin<\/code>/);
  assert.equal(writes.length, 0);
  await submitForm({});
  const common = {repo: repository, task: 7, revision: "approved", ...destination};
  assert.deepEqual(writes, [{command: "update-pr", request: {...common, number: 17, pull_revision: "previous"}}]);
  await renderView();
  status = {branches: [], conflicts: [branch]};
  await check();
  assert.match(content.innerHTML, /data-resolve-conflicts="7"/);
  await clickButton({resolveConflicts: "7"});
  assert.equal(writes.length, 1);
  await submitForm({});
  assert.deepEqual(writes.at(-1), {command: "resolve-conflicts", request: common});
  await renderView();
  status = {branches: [], pulls: [{head: "topic", number: 19, revision: task.revision, base: "stable"}]};
  await check();
  assert.match(content.innerHTML, /PR #19/);
  assert.doesNotMatch(content.innerHTML, /data-integrate|data-merge-pr|data-resolve-conflicts/);
  assert.match(content.innerHTML, /data-repository="\/checkouts\/fork">Repo overview/);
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
    if (command === "create-pr") return {number: 8, auto_merge: true};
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
  assert.match(content.innerHTML, /Created PR #8\. GitHub auto-merge enabled\./);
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
    if (command === "create-pr") return {number: 8, warning: "Check auto-merge on GitHub."};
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
  assert.match(element("#content").innerHTML, /Created PR #8\. Check auto-merge on GitHub\./);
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

test("the inbox opens a lone code decision on its diff and keeps competing actions together", async () => {
  const repository = "/checkouts/source";
  const gate = {stage: "human_code_review", status: "waiting_input", count: 1};
  const failure = {stage: "experiment", status: "failed", count: 1};
  const review = {id: 5, repository, title: "Check changes", state: "active", base: "a", revision: "b",
    turns: [{id: 21, ...gate}], turn_summary: [gate]};
  const mixed = {id: 4, repository, title: "Resolve problems", state: "active", turns: [
    {id: 19, task: 4, ...gate}, {id: 20, ...failure, attempts: 3, error: "Unexpected <value>"},
  ], turn_summary: [gate, failure]};
  const draft = {id: 6, repository, title: "An unrelated draft", state: "draft", turns: []};
  const workspace = mockWorkspace([repository], [mixed, review, draft]);
  const {views, renderView, clickButton, element} = workspace;
  assert.equal(views[0].request.prefer_attention, true);
  await renderView(views[0], [repository], {detail: review});
  assertTaskDetail(workspace, review.title, "code_review");
  assert.equal(views.at(-1).request.task, review.id);
  assert.equal(views.at(-1).request.prefer_attention, false);
  const content = element("#content");
  assert.match(content.innerHTML, /Needs you <span class="count">2</);
  assert.match(content.innerHTML, /data-group="draft" aria-expanded="false"/);
  await clickButton({action: "next-decision"});
  assert.equal(views.at(-1).request.task, mixed.id);
  await renderView();
  assertTaskDetail(workspace, mixed.title, "overview");
  assert.match(content.innerHTML, /Attempt 3.*Unexpected &lt;value&gt;.*data-retry="20".*Review code/s);
  await clickButton({action: "next-decision"});
  await renderView();
  assertTaskDetail(workspace, review.title, "code_review");
  const bookmarked = mockWorkspace([repository], [review], {url: "http://localhost/?task=5&tab=overview"});
  await bookmarked.renderView();
  assertTaskDetail(bookmarked, review.title, "overview");
  assert.doesNotMatch(bookmarked.element("#content").innerHTML, /data-action="next-decision"/);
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
    assert.match(row, /Answer · Design review/);
    assert.match(row, /Inspect failure · Helper/);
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

test("design feedback targets the proposal shown when the editor opened", async () => {
  const repository = "/checkouts/source";
  const proposal = {id: 20, task: 3, stage: "human_design_review", status: "waiting_input", repository,
    request_message: 18, proposal: "[submit] Keep the <old> input."};
  const task = {id: 3, repository, title: "Handle old input", state: "active", human_design_review: true,
    turns: [proposal]};
  const {element, clickButton, submitForm, renderView, designDecisions} = mockWorkspace([repository], [task]);
  await renderView();
  const content = element("#content");
  assert.match(content.innerHTML, /Human design review/);
  assert.match(content.innerHTML, /Keep the &lt;old&gt; input/);
  assert.doesNotMatch(content.innerHTML, /Write a custom answer/);
  await clickButton({reviewDesign: "20", designDecision: "changes"});
  assert.equal(element("#dialog-title").textContent, "Request design changes");

  task.turns = [{...proposal, id: 22, request_message: 21, proposal: "[submit] Revised proposal."}];
  await renderView();
  await submitForm({message: "Explain migration for existing callers."}, element("#save"));
  await clickButton({reviewDesign: "22", designDecision: "approve"});
  assert.deepEqual(designDecisions, [
    {task: 3, job: 20, decision: "changes", message: "Explain migration for existing callers."},
    {task: 3, job: 22, decision: "approve"},
  ]);
});

test("empty task queues keep their scope-specific guidance", async () => {
  const repository = "/checkouts/empty";
  const {document, element, clickButton, renderView} = mockWorkspace([repository], [
    {id: 1, title: "Already merged", repository, state: "merged", turns: []},
  ]);
  const content = element("#content");
  function checkEmpty() {
    assert.match(content.innerHTML, /No tasks in this view\./);
    assert.doesNotMatch(content.innerHTML, /data-task=|Already merged/);
  }

  await renderView();
  checkEmpty();
  assert.match(content.innerHTML, /Create a task/);
  assert.match(content.innerHTML, /data-action="new"/);
  await clickButton({action: "new"});
  assert.match(element("#fields").innerHTML, /<option value="\/checkouts\/empty"[^>]* selected>/);
  assert.equal(document.activeElement, element("#fields [name=description]"));
  const description = document.activeElement;
  Object.assign(description, {clientHeight: 288, offsetHeight: 290, scrollHeight: 430});
  description.listeners.get("input")();
  assert.equal(description.style.height, "432px");
  description.clientHeight = 500;
  description.style.height = "502px";
  description.listeners.get("input")();
  assert.equal(description.style.height, "502px");
  await clickButton({action: "close"});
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

test("New task in All tasks requires a checkout and summarizes overrides while editing", async () => {
  const {element, clickButton, renderView} = mockWorkspace(["/work/first", "/work/second"]);
  await renderView();
  await clickButton({action: "new"});
  const markup = element("#fields").innerHTML;
  assert.match(markup, /<select name="repo" required><option value="">Choose checkout<\/option>/);
  assert.doesNotMatch(markup, /<option [^>]* selected>/);
  assert.match(element("#draft-review-plan").textContent, /Automated code review · Manual merge/);
  assert.equal(element("#draft-git-plan").textContent, "Latest local main → Generated branch · Priority 0");
  for (const name of ["human_design_review", "human_code_review", "auto_merge"]) {
    element(`#fields [name=${name}]`).checked = true;
  }
  element("#fields [name=revision]").value = " stable ";
  element("#fields [name=branch]").value = "area/parsing/feature";
  element("#fields [name=priority]").value = "7";
  element("#fields .draft-options").listeners.get("input")();
  assert.match(element("#draft-review-plan").textContent, /You approve the design · You review code first · Auto-merge after approval/);
  assert.equal(element("#draft-git-plan").textContent, "stable → area/parsing/feature · Priority 7");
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

test("Delete task keeps the reviewed draft version through live edits, submission and delayed rejection", async () => {
  const repository = "/source";
  for (const submitted of [false, true]) {
    const draft = {id: 4, title: "Original draft", repository, state: "draft", draft_version: 7, turns: []};
    const tasks = [draft];
    const {element, clickButton, submitForm, renderView, deletions, views} = mockWorkspace([repository], tasks);
    await renderView();
    await clickButton({action: "delete"});
    assert.match(element("#fields").innerHTML, /Original draft/);
    // An edit reaches the open dialog via polling. Submission wins while the request is in flight.
    if (!submitted) {
      tasks[0] = {...draft, title: "Edited draft", draft_version: 8};
      await renderView();
    }
    const pending = submitForm({}, element("#save"));
    assert.deepEqual(deletions[0].request, {task: 4, expected_draft_version: 7});
    if (submitted) tasks[0] = {...draft, state: "active", draft_version: undefined};
    const error = "The draft changed or was submitted. Close this dialog and review the current task.";
    deletions[0].reject(error);
    await pending;
    assert.equal(views.at(-1).request.after, undefined);
    await renderView();
    assert.equal(element("#dialog").open, true);
    assert.equal(element("#form-error").textContent, error);
    assert.match(element("#fields").innerHTML, /Original draft/);
    const repeated = submitForm({}, element("#save"));
    assert.deepEqual(deletions[1].request, deletions[0].request);
    deletions[1].reject(error);
    await repeated;
    await renderView();
    await clickButton({action: "close"});
    assertTaskDetail({element}, tasks[0].title, "overview");
    await clickButton({action: "delete"});
    assert.equal(element("#form-error").textContent, "");
    const fresh = submitForm({}, element("#save"));
    assert.deepEqual(deletions[2].request, submitted
      ? {task: 4, expected_submitted: true} : {task: 4, expected_draft_version: 8});
    deletions[2].finish();
    await fresh;
    assert.equal(element("#dialog").open, false);
  }
});

test("Delete task guards an unchanged draft and never falls back to unguarded deletion without a version", async () => {
  const repository = "/source";
  for (const draft_version of [1, undefined]) {
    const draft = {id: 1, title: "Unchanged", repository, state: "draft", draft_version, turns: []};
    const {element, clickButton, submitForm, renderView, deletions} = mockWorkspace([repository], [draft]);
    await renderView();
    await clickButton({action: "delete"});
    const pending = submitForm({}, element("#save"));
    if (draft_version) {
      assert.deepEqual(deletions[0].request, {task: 1, expected_draft_version: 1});
      deletions[0].finish();
    }
    await pending;
    assert.equal(element("#dialog").open, !draft_version);
    if (!draft_version) {
      assert.equal(deletions.length, 0);
      assert.match(element("#form-error").textContent, /Refresh and review/);
    }
  }
});

test("two draft editors retain their opening values through polls, conflicts and explicit reconciliation", async () => {
  const repository = "/source";
  const draft = {id: 1, title: "Parser", repository, state: "draft", criteria: "Original", description: "",
    priority: 0, revision: null, branch: null, experiments: 1, turns: []};
  const tasks = [draft];
  const first = mockWorkspace([repository], tasks);
  const second = mockWorkspace([repository], tasks);
  for (const editor of [first, second]) {
    await editor.renderView();
    await editor.clickButton({action: "edit"});
  }
  const fields = {title: "Parser", description: "", priority: "0", revision: "", branch: "", experiments: "on"};
  const criteria = "First </textarea> edit";
  const saving = first.submitForm({...fields, criteria}, first.element("#save"));
  assert.deepEqual(first.edits[0].request, {task: 1, criteria, expected: {criteria: "Original"}});
  first.edits[0].save("Parser", {criteria});
  await saving;
  await second.renderView();

  const {element, edits, submitForm} = second;
  const mine = {...fields, title: "New title", criteria: "Second"};
  const request = {task: 1, title: mine.title, criteria: mine.criteria, expected: {title: "Parser", criteria: "Original"}};
  const error = element("#form-error");
  error.focus = () => { second.document.activeElement = error; };
  for (let attempt = 0; attempt < 2; attempt++) {
    const pending = submitForm(mine, element("#save"));
    assert.deepEqual(edits[attempt].request, request);
    edits[attempt].conflict({criteria});
    await pending;
    assert.equal(edits.length, attempt + 1);
    assert.ok(element("#dialog").open);
    assert.equal(element("#save").disabled, false);
    assert.equal(second.document.activeElement, error);
    assert.match(element("#draft-conflict").innerHTML, /Saved acceptance criteria.*First &lt;\/textarea&gt; edit/s);
  }
  // A helper changes the same field after the user reviews the first conflict.
  element("#draft-conflict #confirm-draft-edit").checked = true;
  tasks[0] = {...draft, criteria: "Helper"};
  await second.renderView();
  const retry = submitForm(mine, element("#save"));
  assert.deepEqual(edits[2].request.expected, {title: "Parser", criteria});
  edits[2].conflict({criteria: "Helper"});
  await retry;
  assert.match(element("#draft-conflict").innerHTML, /Helper/);
  assert.equal(element("#draft-conflict #confirm-draft-edit").checked, false);
  element("#draft-conflict #confirm-draft-edit").checked = true;
  const merged = submitForm({...mine, criteria: "Helper and second"}, element("#save"));
  assert.deepEqual(edits[3].request, {...request, criteria: "Helper and second",
    expected: {title: "Parser", criteria: "Helper"}});
  edits[3].save(mine.title, {criteria: "Helper and second"});
  await merged;
  assert.equal(element("#dialog").open, false);
});

test("large draft saves use compact opening and reviewed guards without changing the displayed text", async () => {
  const repository = "/source";
  const guards = {description: {sha256: "a".repeat(64)}, criteria: {sha256: "b".repeat(64)}};
  const draft = {id: 1, title: "Parser", repository, state: "draft", priority: 0, turns: [],
    description: "D".repeat(800 * 1024), criteria: "C".repeat(800 * 1024), draft_guards: guards};
  const tasks = [draft];
  const {renderView, clickButton, submitForm, element, edits} = mockWorkspace([repository], tasks);
  await renderView();
  await clickButton({action: "edit"});
  const fields = {title: draft.title, priority: "0", revision: "", branch: "",
    description: "D".repeat(300 * 1024), criteria: "C".repeat(300 * 1024)};
  const shorter = {description: fields.description, criteria: fields.criteria};
  const current = {description: {sha256: "e".repeat(64)}, criteria: {sha256: "c".repeat(64)}};
  tasks[0] = {...draft, ...shorter, draft_guards: current};
  await renderView();
  const saving = submitForm(fields, element("#save"));
  assert.ok(JSON.stringify(edits[0].request).length < 1024 * 1024);
  assert.deepEqual(edits[0].request, {task: 1, ...shorter, expected: guards});
  edits[0].save(draft.title, shorter);
  await saving;
  assert.equal(element("#dialog").open, false);

  await renderView();
  await clickButton({action: "edit"});
  const mine = {...fields, criteria: "Mine"};
  const pending = submitForm(mine, element("#save"));
  assert.deepEqual(edits[1].request, {task: 1, criteria: "Mine", expected: {criteria: current.criteria}});
  const reviewed = {criteria: {sha256: "d".repeat(64)}};
  const saved = "Helper " + "x".repeat(800 * 1024);
  edits[1].conflict({criteria: saved}, reviewed);
  await pending;
  assert.ok(element("#draft-conflict").innerHTML.includes(saved));
  element("#draft-conflict #confirm-draft-edit").checked = true;
  const retry = submitForm(mine, element("#save"));
  assert.deepEqual(edits[2].request.expected, reviewed);
  edits[2].conflict({criteria: "Shorter"}, {});
  await retry;
  assert.equal(element("#draft-conflict #confirm-draft-edit").checked, false);
  element("#draft-conflict #confirm-draft-edit").checked = true;
  const confirmed = submitForm(mine, element("#save"));
  assert.deepEqual(edits[3].request.expected, {criteria: "Shorter"});
  edits[3].save(draft.title, {criteria: "Mine"});
  await confirmed;
  assert.equal(element("#dialog").open, false);
});

test("confirming a return to empty criteria guards the reviewed value with the other edits", async () => {
  const repository = "/source";
  const draft = {id: 1, title: "Parser", repository, state: "draft", criteria: "", priority: 0, turns: []};
  const {renderView, clickButton, submitForm, element, edits} = mockWorkspace([repository], [draft]);
  await renderView();
  await clickButton({action: "edit"});
  const fields = {title: "New title", criteria: "Mine", priority: "0", revision: "", branch: ""};
  const saving = submitForm(fields, element("#save"));
  edits[0].conflict({criteria: "First"});
  await saving;
  for (const [index, reviewed] of ["First", "Helper"].entries()) {
    const confirm = element("#draft-conflict #confirm-draft-edit");
    assert.equal(confirm.checked, false);
    confirm.checked = true;
    const retry = submitForm({...fields, criteria: ""}, element("#save"));
    const edit = edits[index + 1];
    assert.deepEqual(edit.request, {task: 1, title: fields.title, criteria: "",
      expected: {title: "Parser", criteria: reviewed}});
    if (index === 0) edit.conflict({criteria: "Helper"});
    else edit.save(fields.title, {criteria: ""});
    await retry;
    assert.equal(element("#dialog").open, index === 0);
  }
});

test("draft priorities preserve exact CLI values on open, conflict and confirmation", async () => {
  const repository = "/source";
  const priority = "9007199254740993";
  const draft = {id: 1, title: "Parser", repository, state: "draft", criteria: "", priority, turns: []};
  const {renderView, clickButton, submitForm, element, edits} = mockWorkspace([repository], [draft]);
  await renderView();
  await clickButton({action: "edit"});
  assert.ok(element("#fields").innerHTML.includes(`value="${priority}"`));
  const fields = {title: "Parser", priority, revision: "", branch: ""};
  const saving = submitForm({...fields, priority: "7"}, element("#save"));
  assert.deepEqual(edits[0].request, {task: 1, priority: 7, expected: {priority}});
  const current = "9007199254740992";
  edits[0].conflict({priority: current});
  await saving;
  assert.ok(element("#draft-conflict").innerHTML.includes(current));
  element("#draft-conflict #confirm-draft-edit").checked = true;
  const retry = submitForm(fields, element("#save"));
  assert.deepEqual(edits[1].request, {task: 1, priority, expected: {priority: current}});
  edits[1].save(draft.title, {priority});
  await retry;
  await renderView();
  await clickButton({action: "edit"});
  const disjoint = submitForm({...fields, criteria: "Mine"}, element("#save"));
  assert.deepEqual(edits[2].request, {task: 1, criteria: "Mine", expected: {criteria: ""}});
  edits[2].save(draft.title, {criteria: "Mine"});
  await disjoint;
});

test("normalized opening refs stay out of disjoint saves and retain exact guards when edited", async () => {
  const repository = "/source";
  const refs = {branch: "area/name/topic\uFEFF", revision: "\uFEFFmain\nline"};
  const draft = {id: 1, title: "Parser", repository, state: "draft", criteria: "", priority: 0, turns: [], ...refs};
  for (const changeRefs of [false, true]) {
    const tasks = [draft];
    const {renderView, clickButton, submitForm, element, edits} = mockWorkspace([repository], tasks);
    const controls = {branch: refs.branch, revision: "\uFEFFmainline"};
    element("#fields").querySelectorAll = () => Object.entries(controls).map(([name, value]) => ({name, value}));
    await renderView();
    await clickButton({action: "edit"});
    tasks[0] = {...draft, branch: "area/name/other", revision: "other"};
    await renderView();
    const changes = changeRefs ? {branch: "area/name/mine", revision: "mine"} : {};
    const saving = submitForm({title: "Parser", criteria: "Mine", priority: "0", ...controls, ...changes}, element("#save"));
    assert.deepEqual(edits[0].request, {task: 1, criteria: "Mine", ...changes,
      expected: {criteria: "", ...(changeRefs ? refs : {})}});
    if (changeRefs) edits[0].conflict({branch: tasks[0].branch, revision: tasks[0].revision});
    else edits[0].save(draft.title, {criteria: "Mine"});
    await saving;
    assert.equal(element("#dialog").open, changeRefs);
  }
});

test("a helper's disjoint draft edit stays out of the browser patch and late conflicts leave new forms alone", async () => {
  const repository = "/source";
  const tasks = [{id: 1, repository, title: "Parser", criteria: "Original", state: "draft", priority: 0,
    experiments: 1, human_code_review: 1, turns: []}];
  const {renderView, clickButton, submitForm, element, edits} = mockWorkspace([repository], tasks);
  await renderView();
  await clickButton({action: "edit"});
  tasks[0] = {...tasks[0], criteria: "Helper"};
  await renderView();
  const pending = submitForm({title: "Parser", criteria: "Original", revision: " main ", branch: "",
    priority: "9", experiments: "on", auto_merge: "on"}, element("#save"));
  assert.deepEqual(edits[0].request, {task: 1, priority: 9, revision: "main", human_code_review: false, auto_merge: true,
    expected: {priority: 0, revision: null, human_code_review: true, auto_merge: false}});
  await clickButton({action: "close"});
  await clickButton({action: "edit"});
  edits[0].conflict({priority: 7});
  await pending;
  assert.equal(element("#draft-conflict").innerHTML, "");
  assert.equal(element("#form-error").textContent, "");
  assert.match(element("#fields").innerHTML, /Helper/);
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
  assert.deepEqual(edits[0].request, {task: draft.id, title: "", expected: {title: draft.title}});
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
    auto_merge: "on", human_design_review: "on", human_code_review: "on"};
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
    design: true, experiments: true, auto_merge: true, human_design_review: true, human_code_review: true});
  const draft = drafts[0].save("Submit immediately");
  await setImmediate();
  assert.deepEqual(submissions, [{task: draft.id, human_design_review: true, human_code_review: true, expected_auto_merge: true}]);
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
  assert.match(element("#content").innerHTML, /Human approval required/);
  assert.ok(element("#content").innerHTML.includes(warning));
});

test("New task stops before submission if the save did not confirm automatic merge", async () => {
  const repository = "/checkouts/source";
  for (const [requested, saved] of [[true, 0], [false, 1], [false, undefined]]) {
    const {element, drafts, submissions, clickButton, submitForm, renderView} = mockWorkspace([repository]);
    await renderView();
    await clickButton({action: "new"});
    const fields = {title: "Check save", repo: repository, priority: "", revision: "", branch: ""};
    if (requested) fields.auto_merge = "on";
    const pending = submitForm(fields, element("#submit-task"));
    drafts[0].save(fields.title, {auto_merge: saved});
    await pending;
    assert.deepEqual(submissions, []);
    assert.equal(element("#dialog").open, true);
    assert.match(element("#form-error").textContent, /did not save.*automatic merge/);
  }
});

test("editing a draft reports a failure to save the requested automatic merge setting", async () => {
  const repository = "/checkouts/source";
  const draft = {id: 1, title: "Check edit", repository, state: "draft", turns: [], auto_merge: 1};
  const {element, edits, clickButton, submitForm, renderView} = mockWorkspace([repository], [draft]);
  await renderView();
  await clickButton({action: "edit"});
  const pending = submitForm({title: draft.title, priority: "", revision: "", branch: ""}, element("#save"));
  assert.equal(edits[0].request.auto_merge, false);
  edits[0].save(draft.title);
  await pending;
  assert.equal(element("#dialog").open, true);
  assert.match(element("#form-error").textContent, /did not save.*automatic merge/);
});

test("Task actions can enable automatic merge once for an active task", async () => {
  const repository = "/checkouts/source";
  const task = {id: 7, title: "Handle <input>", repository, state: "active", turns: [], auto_merge: 0};
  const {element, clickButton, submitForm, renderView} = mockWorkspace([repository], [task]);
  await renderView();
  const content = element("#content");
  assert.match(content.innerHTML, /data-action="enable-auto-merge"/);
  await clickButton({action: "enable-auto-merge"});
  assert.match(element("#dialog-title").textContent, /task #7/);
  assert.match(element("#fields").innerHTML, /Handle &lt;input&gt;/);
  assert.equal(task.auto_merge, 0);
  await submitForm({}, element("#save"));
  await renderView();
  assert.match(content.innerHTML, /<dt>Automatic merge<\/dt><dd class="mono">Enabled<\/dd>/);
  assert.doesNotMatch(content.innerHTML, /data-action="enable-auto-merge"/);
});

test("delivery while confirming automatic merge leaves the task unchanged", async () => {
  const repository = "/checkouts/source";
  const task = {id: 7, title: "Manual merge", repository, state: "active", turns: [], auto_merge: 0};
  const {element, clickButton, submitForm, renderView} = mockWorkspace([repository], [task]);
  await renderView();
  await clickButton({action: "enable-auto-merge"});
  task.state = "delivered";
  await renderView();
  assert.doesNotMatch(element("#content").innerHTML, /data-action="enable-auto-merge"/);
  await submitForm({}, element("#save"));
  assert.equal(element("#dialog").open, true);
  assert.match(element("#form-error").textContent, /no longer active/);
  assert.equal(task.auto_merge, 0);
});

test("immediate and saved draft submissions guard the displayed automatic merge setting across edits", async () => {
  const repository = "/checkouts/source";
  const tasks = [];
  const {element, drafts, submissions, clickButton, submitForm, renderView} = mockWorkspace([repository], tasks);
  await renderView();
  await clickButton({action: "new"});
  const fields = {title: "Review changes", repo: repository, priority: "", revision: "", branch: ""};
  const pending = submitForm(fields, element("#submit-task"));
  const draft = drafts[0].save(fields.title, {auto_merge: 0});
  // Another client edits the stored draft after the save response and again after the next view.
  tasks[0] = {...draft, auto_merge: 1};
  await pending;
  await renderView();
  const content = element("#content");
  assert.deepEqual(submissions[0], {task: draft.id, human_design_review: false, human_code_review: false, expected_auto_merge: false});
  assert.match(content.innerHTML, /role="alert">Automatic merge changed/);
  assert.match(content.innerHTML, /<dt>Automatic merge<\/dt><dd class="mono">Enabled<\/dd>/);

  tasks[0] = {...draft, auto_merge: 0};
  await clickButton({action: "submit"});
  assert.deepEqual(submissions[1], {task: draft.id, human_design_review: false, human_code_review: false, expected_auto_merge: true});
  assert.match(content.innerHTML, /role="alert">Automatic merge changed/);
  assert.equal(tasks[0].state, "draft");
  await renderView();
  assert.match(content.innerHTML, /<dt>Automatic merge<\/dt><dd class="mono">Disabled<\/dd>/);
  await clickButton({action: "submit"});
  assert.deepEqual(submissions[2], submissions[0]);
  assert.equal(tasks[0].state, "active");
});

test("a draft cannot silently lose human code review while Activity is open", async () => {
  const task = {id: 1, title: "Check review", repository: "/source", state: "draft", turns: [], human_code_review: 1};
  const {element, submissions, clickButton, renderView} = mockWorkspace(["/source"], [task]);
  await renderView();
  await clickButton({tab: "activity"});
  task.human_code_review = 0;
  await renderView();
  await clickButton({action: "submit"});
  assert.deepEqual(submissions, []);
  assert.match(element("#content").innerHTML, /code review setting on Overview/);
});

test("a live update on Activity requires review of a changed automatic merge setting", async () => {
  const repository = "/checkouts/source";
  for (const displayed of [false, true]) {
    const tasks = [{id: 1, title: "Check merge", repository, state: "draft", turns: [], auto_merge: displayed}];
    const {element, submissions, clickButton, renderView} = mockWorkspace([repository], tasks);
    const content = element("#content");
    const setting = enabled => `<dt>Automatic merge</dt><dd class="mono">${enabled ? "Enabled" : "Disabled"}</dd>`;
    await renderView();
    // The operator must be able to see the expectation without expanding Details.
    const visibleOverview = () => content.innerHTML.split('<details class="task-facts">')[0];
    assert.ok(visibleOverview().includes(setting(displayed)));
    await clickButton({tab: "activity"});
    tasks[0] = {...tasks[0], auto_merge: !displayed};
    await renderView();
    assert.match(content.innerHTML, /data-tab="activity" aria-current="true"/);
    assert.match(content.innerHTML, /data-action="submit"/);
    await clickButton({action: "submit"});
    assert.deepEqual(submissions, []);
    assert.equal(tasks[0].state, "draft");
    assert.match(content.innerHTML, /role="alert">Review the automatic merge setting on Overview/);

    await clickButton({tab: "overview"});
    assert.ok(visibleOverview().includes(setting(!displayed)));
    await clickButton({tab: "activity"});
    await renderView();
    await clickButton({action: "submit"});
    assert.deepEqual(submissions, [{task: 1, expected_auto_merge: !displayed}]);
    assert.equal(tasks[0].state, "active");
  }
});

test("cancelling Edit draft on Activity keeps the automatic merge setting shown in the editor", async () => {
  const repository = "/checkouts/source";
  for (const original of [false, true]) {
    const tasks = [{id: 1, title: "Check merge", repository, state: "draft", turns: [], auto_merge: original}];
    const {element, submissions, clickButton, renderView} = mockWorkspace([repository], tasks);
    await renderView();
    await clickButton({tab: "activity"});
    tasks[0] = {...tasks[0], auto_merge: !original};
    await renderView();
    await clickButton({action: "edit"});
    assert.match(element("#fields").innerHTML, original ? /name="auto_merge"\s*>/ : /name="auto_merge" checked>/);
    await clickButton({action: "close"});

    // Another client restores the old Overview value after the operator saw its opposite.
    tasks[0] = {...tasks[0], auto_merge: original};
    await renderView();
    await clickButton({action: "submit"});
    assert.deepEqual(submissions, []);
    assert.equal(tasks[0].state, "draft");
    assert.match(element("#content").innerHTML, /role="alert">Review the automatic merge setting on Overview/);

    await clickButton({tab: "overview"});
    await clickButton({action: "submit"});
    assert.deepEqual(submissions, [{task: 1, expected_auto_merge: original}]);
    assert.equal(tasks[0].state, "active");
  }
});

test("closing a pending edit on Activity requires review if another client reverses the save", async () => {
  const repository = "/checkouts/source";
  for (const original of [false, true]) {
    const draft = {id: 1, title: "Check merge", repository, state: "draft", turns: [], auto_merge: Number(original)};
    const tasks = [draft];
    const {element, edits, submissions, clickButton, submitForm, renderView} = mockWorkspace([repository], tasks);
    await renderView();
    await clickButton({tab: "activity"});
    await clickButton({action: "edit"});
    const fields = {title: draft.title, priority: "", revision: "", branch: ""};
    if (!original) fields.auto_merge = "on";
    const pending = submitForm(fields, element("#save"));
    assert.equal(edits[0].request.auto_merge, !original);
    await clickButton({action: "close"});
    tasks[0] = {...draft, auto_merge: Number(!original)};
    edits[0].save(draft.title);
    await pending;
    assert.equal(element("#notice").textContent, "");
    await renderView();
    assert.match(element("#content").innerHTML, /data-tab="activity" aria-current="true"/);

    // Another client restores the setting that was shown when the editor opened.
    tasks[0] = {...draft};
    await renderView();
    await clickButton({action: "submit"});
    assert.deepEqual(submissions, []);
    assert.equal(tasks[0].state, "draft");
    assert.match(element("#content").innerHTML, /role="alert">Review the automatic merge setting on Overview/);

    await clickButton({tab: "overview"});
    await clickButton({action: "submit"});
    assert.deepEqual(submissions, [{task: draft.id, expected_auto_merge: original}]);
    assert.equal(tasks[0].state, "active");
  }
});

test("a direct link to a draft's Turns requires reviewing automatic merge before submission", async () => {
  const repository = "/checkouts/source";
  const draft = {id: 1, title: "Check merge", repository, state: "draft", turns: [], auto_merge: 0};
  const {element, submissions, clickButton, renderView} = mockWorkspace([repository], [draft], {
    url: "http://localhost/?task=1&tab=turns",
  });
  await renderView();
  await clickButton({action: "submit"});
  assert.deepEqual(submissions, []);
  assert.match(element("#content").innerHTML, /role="alert">Review the automatic merge setting on Overview/);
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
  assert.deepEqual(submissions.map(request => request.task), [draft.id, draft.id]);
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
  assert.deepEqual(submissions.map(request => request.task), [draft.id]);

  finishSubmission();
  await queued;
  assert.ok(content.innerHTML.includes(`<p class="error" role="alert">${error}</p>`));
  await clickButton({action: "submit"});
  await renderView();
  assert.deepEqual(submissions.map(request => request.task), [draft.id, draft.id]);
  assert.match(content.innerHTML, /class="badge active"/);
});

function investigationWorkspace(prorabApi) {
  const repository = "/checkouts/second";
  const repositories = ["/checkouts/first", repository];
  const jobs = [1, 2, 3].map(id => ({id, investigation: id, stage: "prorab", status: "failed",
    repository: id === 1 ? repositories[0] : repository}));
  const workspace = mockWorkspace(repositories, [], {jobs, prorabApi});
  const prorab = {repository, policy: {}, usage: {}, findings: [], turns: [], events: [],
    investigations: [2, 3].map(id => ({id, subject: `Subject ${id}`, status: "idle"}))};
  const snapshot = (changes = {}, poll) => workspace.renderView(poll, repositories, {prorab: {...prorab, ...changes}});
  return {...workspace, repository, snapshot};
}

test("keyboard activation from all Turns opens just the named investigation in its checkout", async () => {
  const event = {id: 42, speaker: "user", created: "2026-01-01 01:00:00", investigation: 3, body: "Evidence for three"};
  const {repository, renderView, clickButton, element, views, click, document, snapshot, prorabWrites, history} =
    investigationWorkspace(() => ({events: [event]}));
  await renderView();
  await clickButton({page: "turns"});
  assert.equal(views.at(-1).request.repo, null);
  await renderView();
  const content = element("#content");
  assert.match(content.innerHTML, /Investigation #1/);
  const attributes = content.innerHTML.match(/<button\b([^>]*)>Investigation #3<\/button>/)?.[1];
  assert.match(attributes, /type="button"/);
  const control = {tagName: "BUTTON", dataset: {
    prorabRepo: attributes.match(/data-prorab-repo="([^"]+)"/)[1],
    investigation: attributes.match(/data-investigation="(\d+)"/)[1],
  }};
  // Native keyboard activation dispatches a click with no pointer clicks.
  await click({detail: 0, target: {closest: () => control}});
  assert.equal(views.at(-1).request.page, "prorab");
  assert.equal(views.at(-1).request.repo, repository);
  assert.deepEqual(prorabWrites, []);
  await snapshot();
  assert.equal(element("#dialog").open, true);
  assert.equal(element("#dialog-title").textContent, "Investigation #3");
  assert.equal(document.activeElement, element("#history-query"));
  assert.match(element("#history-results").innerHTML, /Evidence for three/);
  assert.deepEqual(prorabWrites, [{repo: repository, action: "show", investigation: 3, search: ""}]);
  await snapshot();
  const historyButton = element('[data-prorab="history"][data-id="3"]');
  content.querySelector = selector => selector === '[data-prorab="history"][data-id="3"]' ? historyButton : null;
  await clickButton({action: "close"});
  assert.equal(document.activeElement, historyButton);
  await snapshot();
  assert.equal(element("#dialog").open, false);
  history.back();
  assert.equal(views.at(-1).request.repo, null);
  await renderView();
  await clickButton({prorabRepo: repository});
  await snapshot();
  assert.equal(element("#dialog").open, false);
  assert.equal(prorabWrites.length, 1);
});

test("missing or superseded investigation targets never open another history", async () => {
  const {repository, renderView, clickButton, element, views, snapshot, prorabWrites} = investigationWorkspace();
  await renderView();
  await clickButton({page: "turns"});
  await renderView();
  await clickButton({prorabRepo: repository, investigation: "3"});
  const superseded = views.at(-1);
  await clickButton({page: "turns"});
  await renderView();
  await snapshot({}, superseded);
  assert.ok(!element("#dialog").open);
  await clickButton({prorabRepo: repository, investigation: "3"});
  await snapshot({investigations: [{id: 2, subject: "Other", status: "idle"}]});
  assert.match(element("#notice").textContent, /Investigation #3 is unavailable/);
  await snapshot();
  assert.ok(!element("#dialog").open);
  assert.deepEqual(prorabWrites, []);
});

test("a failed investigation history request can be retried without losing its scope", async () => {
  let rejectSearch;
  const {repository, renderView, clickButton, element, snapshot, prorabWrites} = investigationWorkspace(() => {
    if (prorabWrites.length === 1) return Promise.reject(new Error("Connection interrupted"));
    if (prorabWrites.length === 3) return new Promise((resolve, reject) => { rejectSearch = reject; });
    return {events: []};
  });
  await renderView();
  await clickButton({page: "turns"});
  await renderView();
  element("#repo-filter").listeners.get("change")({target: {value: repository}});
  await renderView();
  await clickButton({prorabRepo: repository, investigation: "2"});
  await snapshot();
  assert.equal(element("#dialog-title").textContent, "Investigation #2");
  assert.match(element("#form-error").textContent, /Could not load history.*Connection interrupted/);
  element("#history-query").value = "retry";
  await element("#history-search").onclick();
  assert.equal(element("#form-error").textContent, "");
  assert.match(element("#history-results").innerHTML, /No messages yet/);
  assert.deepEqual(prorabWrites, ["", "retry"].map(search => ({repo: repository, action: "show", investigation: 2, search})));
  const delayed = element("#history-search").onclick();
  await clickButton({action: "close"});
  await clickButton({prorab: "history", id: "3"});
  rejectSearch(new Error("Old search failed"));
  await delayed;
  assert.equal(element("#dialog-title").textContent, "Investigation #3");
  assert.equal(element("#form-error").textContent, "");
});

test("Prorab configuration, direction, evidence and approvals keep their checkout and displayed versions", async () => {
  const repository = "/checkouts/source";
  const task = {id: 5, repository, title: "Handle an empty list", state: "active", turns: [], issues: []};
  const workspace = mockWorkspace([repository], [task], {modelCatalog: {defaults: {}, models: []}});
  const {renderView, clickButton, submitForm, element, prorabWrites} = workspace;
  const config = {parallelism: 2, prorab_limit: 1, models: {prorab: null}, reasoning_efforts: {prorab: null},
    fast_modes: {prorab: null}};
  const policy = {enabled: true, paused: false, instructions: "Investigate", sources: [], code: true, external: false,
    local_experiments: false, cluster_experiments: false, submit: false, auto_merge: false,
    cooldown: 30, exploration_cooldown: 900, max_tasks: 1, max_findings: 5, max_experiments: 1,
    release_size: 1, release_wait: 3600};
  const proposal = {title: "Empty list", description: "Handle it", criteria: "No crash", evidence: "Experiment #4",
    impact: "Avoid crash", priority: 1, design: false, human_design_review: false, human_code_review: false,
    experiments: false, auto_merge: false};
  const finding = {id: 8, investigation: 2, version: 3, revision: "a".repeat(40), proposal, status: "pending"};
  const prorab = {repository, policy, usage: {tasks: 0}, active: 0, version: 1, memory: "old", memory_version: 2,
    investigations: [{id: 2, subject: "Parser", status: "finding", next_action: "Await decision"}],
    findings: [finding], turns: [{id: 4, stage: "experiment", repository, investigation: 2, status: "done", outcome: "fail"}],
    events: [{id: 1, speaker: "experimenter", investigation: 2, job: 4, body: "Observed <error>", created: "2026-01-01 01:00:00"}]};
  const refresh = (changes = {}) => renderView(undefined, [repository], {config, prorab: {...prorab, ...changes}});
  await refresh();
  await clickButton({action: "config"});
  await setImmediate();
  assert.match(element("#role-models").innerHTML, /model-prorab/);
  await submitForm({limit: "2", prorab_limit: "0", "model-prorab": "alpha", "fast-prorab": "on", "effort-prorab": "high"});
  assert.deepEqual(workspace.configWrites, [{prorab_limit: 0, models: {prorab: "alpha"},
    reasoning_efforts: {prorab: "high"}, fast_modes: {prorab: true}}]);
  await refresh();
  await clickButton({repository});
  await refresh();
  await clickButton({repositoryPage: "prorab"});
  assert.equal(workspace.views.at(-1).request.repo, repository);
  await refresh();
  const content = element("#content");
  assert.match(content.innerHTML, /Observed &lt;error&gt;/);
  assert.match(content.innerHTML, /Await decision/);
  await clickButton({prorab: "config"});
  assert.match(element("#fields").innerHTML, /name="release_size" type="number" value="1"/);
  assert.match(element("#fields").innerHTML, /name="release_wait" type="number" value="3600"/);
  await submitForm({instructions: "Measure latency", sources: "owner/repo", external: "on", code: "on",
    cooldown: "5", exploration_cooldown: "300", max_tasks: "2", max_findings: "3", max_experiments: "0",
    release_size: "3", release_wait: "600"});
  assert.deepEqual(prorabWrites[0], {action: "config", repo: repository, version: 1,
    settings: {instructions: "Measure latency", sources: ["owner/repo"], code: true, external: true,
      local_experiments: false, cluster_experiments: false, submit: false, auto_merge: false, cooldown: 5,
      exploration_cooldown: 300, max_tasks: 2, max_findings: 3, max_experiments: 0, release_size: 3, release_wait: 600}});
  await refresh();
  await clickButton({prorab: "memory"});
  await refresh({memory_version: 3, memory: "newer"});
  assert.match(element("#fields").innerHTML, /old/);
  await submitForm({memory: "human"});
  assert.deepEqual(prorabWrites[1], {repo: repository, action: "memory", version: 2, memory: "human"});
  await refresh();
  await clickButton({prorab: "message", id: "2"});
  await submitForm({message: "Measure again"});
  assert.deepEqual(prorabWrites[2], {repo: repository, action: "message", investigation: 2, message: "Measure again"});
  await refresh();
  await clickButton({prorab: "schedule", id: "8"});
  assert.match(element("#fields").innerHTML, /type="checkbox" name="human_code_review"/);
  await refresh({findings: [{...finding, version: 4}]});
  await submitForm({title: task.title, description: proposal.description, criteria: proposal.criteria,
    evidence: proposal.evidence, impact: proposal.impact, priority: "1", human_code_review: "on"});
  assert.deepEqual(prorabWrites[3], {repo: repository, action: "schedule", finding: 8, version: 3,
    changes: {...proposal, title: task.title, human_code_review: true}});
  const batching = {...finding, release_due: 1110, batch_due: 1060, status: "batching"};
  await refresh({findings: [batching]});
  assert.ok(content.innerHTML.includes(new Date(1060000).toLocaleString()));
  assert.ok(!content.innerHTML.includes(new Date(1110000).toLocaleString()));
  assert.match(content.innerHTML, /full batch can be scheduled sooner/i);
  assert.match(content.innerHTML, /capacity and permissions/);
  for (const action of ["investigate", "reject", "edit", "approve", "schedule"]) {
    assert.ok(content.innerHTML.includes(`data-prorab="${action}" data-id="8"`));
  }
  await refresh({findings: [{...batching, batch_due: 1110}]});
  assert.ok(content.innerHTML.includes(new Date(1110000).toLocaleString()));
  assert.ok(!content.innerHTML.includes(new Date(1060000).toLocaleString()));
  await clickButton({prorab: "message", id: "2"});
  await refresh({findings: [{...finding, version: 4, status: "scheduled"}]});
  assert.doesNotMatch(content.innerHTML, /Release deadline/);
  await submitForm({message: "Hold this finding"});
  assert.deepEqual(prorabWrites[4], {repo: repository, action: "message", investigation: 2,
    finding: 8, version: 3, message: "Hold this finding"});
  await refresh({findings: [{...finding, task: 5, task_state: "active", status: "scheduled"}]});
  await clickLink(workspace, taskLink(workspace, task.id));
  await refresh();
  assertTaskDetail(workspace, task.title, "overview");
});

test("Dashboard shows global state, samples runtime in place and reconnects across restarts", async () => {
  const html = readFileSync(new URL("../zavod/web/index.html", import.meta.url), "utf8");
  for (const selector of ['class="workspace-nav"', 'id="workspace-menu"']) {
    assert.match(html.split(selector)[1].split("</nav>")[0], /<button type="button"(?: class="compact-nav")? data-page="dashboard">/);
  }
  const repo = "/source";
  const {element, views, requests, timers, clickButton, renderView, history, document} = mockWorkspace([repo]);
  assert.equal(views.at(-1).request.page, "tasks");
  await renderView();
  await clickButton({page: "turns"});
  await renderView();
  element("#repo-filter").listeners.get("change")({target: {value: repo}});
  await renderView();
  await clickButton({page: "dashboard"});
  assert.equal(views.at(-1).request.repo, null);
  const config = {parallelism: 4, halted: 1, allow_local_builds: false, active_experiments: 3, queued_experiments: 7,
    server_started_at: "2026-03-10T09:30:45+00:00", server_revision: "a".repeat(40)};
  const runtime = {uptime_seconds: 90061, scheduler_alive: true, requests: 12, "2xx": 10, "4xx": 1, "5xx": 1,
    mean_command_ms: 2.25};
  const dashboard = {runtime, effective_build_slots: 0, active_distributed: 2, queued_distributed: 3, manual_cleanup: 2,
    tasks: {draft: 3, merged: 4}, turns: {waiting_input: 1, failed: 2, done: 9},
    stages: {code_review: {failed: 2, done: 9}, human_code_review: {waiting_input: 1}}};
  await renderView(undefined, [repo], {config, dashboard, active: 3, build_slots: 2});
  const content = element("#content");
  assert.equal(element("#page-title").textContent, "Dashboard");
  assert.equal(element("#scope-label").hidden, true);
  assert.match(content.innerHTML, /Halted/);
  assert.match(content.innerHTML, /0 effective · 2 configured/);
  assert.match(content.innerHTML, /Local<\/th><td>1<\/td>\s*<td>4<\/td>/);
  assert.match(content.innerHTML, /Distributed<\/th><td>2<\/td><td>3<\/td>/);
  assert.match(content.innerHTML, /Tasks<strong>7<\/strong>/);
  assert.match(content.innerHTML, /Code review<\/th>(<td>0<\/td>){3}<td>2<\/td><td>9<\/td>/);
  for (const page of ["turns", "clusters", "build-hosts"]) assert.ok(content.innerHTML.includes(`data-page="${page}"`));
  assert.equal(element("#uptime").textContent, "1d 01:01:01");
  assert.equal(element("#scheduler-thread").textContent, "Alive");
  assert.equal(element("#api-mean").textContent, "2.3 ms");
  const link = {dataset: {page: "clusters", dashboardLink: ""}};
  document.activeElement = link;
  const originalQuery = content.querySelector;
  content.querySelector = selector => selector === '[data-page="clusters"]' ? element("#content clusters") : originalQuery(selector);
  await renderView(undefined, [repo], {config, dashboard, active: 3, build_slots: 2});
  assert.equal(document.activeElement, element("#content clusters"));
  content.querySelector = originalQuery;
  const poll = views.at(-1);
  const version = poll.request.after;
  assert.ok(version);
  const marker = element("#content marker");
  poll.resolve({ok: true, json: () => ({version, dashboard: {runtime: {...runtime, requests: 13, scheduler_alive: false}}})});
  await setImmediate();
  assert.equal(element("#content marker"), marker);
  assert.equal(element("#api-requests").textContent, 13);
  assert.equal(element("#scheduler-thread").textContent, "Stopped");
  assert.equal(views.at(-1).request.after, version);
  // Only the existing quota footer can request data outside the view.
  assert.deepEqual(requests.filter(path => path !== "/api/view"), ["/api/provider-quotas"]);

  views.at(-1).reject(new Error("Disconnected"));
  await setImmediate();
  assert.match(element("#notice").textContent, /Reconnecting/);
  timers.shift().callback();
  await setImmediate();
  assert.equal(views.at(-1).request.page, "dashboard");
  await renderView(undefined, [], {build_slots: 0,
    config: {...config, server_revision: null, active_experiments: 0, queued_experiments: 0},
    dashboard: {tasks: {}, turns: {}, stages: {}, manual_cleanup: 0, effective_build_slots: 0,
      active_distributed: 0, queued_distributed: 0, runtime: {...runtime, requests: 0, mean_command_ms: null}}});
  assert.equal(element("#notice").hidden, true);
  assert.equal(element("#api-mean").textContent, "Unavailable");
  assert.match(content.innerHTML, /No turns yet/);
  assert.doesNotMatch(content.innerHTML, /NaN|Infinity|undefined|max="0"/);
  const stale = views.at(-1);
  await clickButton({page: "turns", dashboardLink: ""});
  assert.equal(views.at(-1).request.repo, null);
  await renderView();
  stale.resolve({ok: true, json: () => ({version, dashboard: {runtime}})});
  await setImmediate();
  assert.equal(element("#page-title").textContent, "Turns");
  assert.equal(element("#api-requests").textContent, 0);
  history.back();
  assert.equal(views.at(-1).request.page, "dashboard");
  await renderView();
  assert.match(content.innerHTML, /Restart the server/);
});

test("Builder forms keep the observed machine, pinned commit and selected consumer across refreshes", async () => {
  const {element, clickButton, submitForm, renderView, hostWrites} = mockWorkspace(["/ydb"]);
  await renderView();
  await clickButton({page: "build-hosts"});
  const host = {id: 3, version: 7, name: "Linux", hostname: "linux", builder_key: "observed", status: "connected"};
  await renderView(undefined, ["/ydb"], {build_hosts: [host]});
  await clickButton({host: "3", hostAction: "environment"});
  await renderView(undefined, ["/ydb"], {build_hosts: [{...host, version: 8, builder_key: "other"}]});
  await submitForm({enabled: "on", workspace: "/private", pool: "dev", capacity: "1", min_bytes: "10"}, element("#save"));
  assert.deepEqual(hostWrites.pop(), ["/api/build-environment", {host: 3, version: 7, key: "observed",
    enabled: true, workspace: "/private", pool: "dev", capacity: 1, min_bytes: 10}]);
  await clickButton({page: "builds"});
  const revision = "a".repeat(40);
  const build = {id: 6, repository: "/ydb", profile: "ydbd-release", revision, version: "v1", state: "compiling",
    attempts: [{id: 7, phase: "compiling", duration: 5, hostname: "linux", log: "<b>compile</b>"}],
    requests: [{id: 8, job: 14, status: "pending"}], artifacts: []};
  const builder = {cache: {bytes: 10, pinned: 5, reserved: 3, budget: 20, idle_seconds: 86400},
    builds: [build], trusted: ["/ydb"], profile: build.profile, version: build.version};
  await renderView(undefined, ["/ydb"], {builder});
  assert.match(element("#content").innerHTML, /Turn #14/);
  assert.match(element("#content").innerHTML, /&lt;b&gt;compile/);
  assert.match(element("#content").innerHTML, /5 B pinned/);
  await clickButton({buildRequest: "8", operation: "cancel"});
  await renderView(undefined, ["/ydb"], {builder: {...builder, builds: []}});
  await submitForm({}, element("#save"));
  assert.deepEqual(hostWrites.pop(), ["/api/cancel-build", {request: 8}]);
  await renderView(undefined, ["/ydb"], {builder});
  await clickButton({action: "new-build"});
  await submitForm({repo: "/ydb", revision}, element("#save"));
  assert.deepEqual(hostWrites.pop(), ["/api/build", {repo: "/ydb", revision}]);
  assert.equal(element("#dialog").open, false);
});

test("Standalone build recovery keeps the submitted checkout and commit across polls without replay", async () => {
  const revision = "a".repeat(40);
  const repo = "/selected";
  const confirmation = {build: 6, request: 9, revision};
  const build = {id: 6, repository: repo, revision, state: "failed", attempts: [], artifacts: [],
    requests: [{id: 8, status: "failed"}]};
  const builder = {cache: {}, builds: [build], trusted: ["/other", repo]};
  let respond;
  const {element, clickButton, submitForm, renderView, hostWrites, document} =
    mockWorkspace(builder.trusted, [], {buildApi: () => new Promise(resolve => { respond = resolve; })});
  const feedback = element("#form-error");
  document.createElement = tag => element(tag);
  feedback.append = child => {
    if (typeof child === "string") feedback.textContent += child;
    else feedback.link = child;
  };
  await renderView();
  await clickButton({page: "builds"});
  for (const retry of [false, true]) {
    const values = retry ? {} : {repo, revision: ` \u001c${revision}\u0085 `};
    const success = Response.json(confirmation);
    const invalidUtf8 = new TextEncoder().encode(JSON.stringify({...confirmation, profile: "?"}));
    invalidUtf8[invalidUtf8.indexOf("?".charCodeAt(0))] = 255;
    for (const response of [
      new TypeError("Connection lost"),
      ...[502, 503, 504].map(status => Response.json({error: "Gateway lost Bearer test-token"}, {status})),
      new Response('{"request":'), new Response(invalidUtf8),
      Response.json(null), Response.json({...confirmation, request: null}),
      Response.json({...confirmation, revision: "b".repeat(40)}),
      Response.json({error: "Rejected"}, {status: 400}), success,
    ]) {
      await renderView(undefined, undefined, {builder});
      await clickButton(retry ? {buildRequest: "8", operation: "retry"} : {action: "new-build"});
      const submitted = submitForm(values, element("#save"));
      await submitForm(values, element("#save"));
      await renderView(undefined, undefined, {builder: {...builder, builds: [], trusted: ["/other"]}});
      respond(response instanceof Error ? Promise.reject(response) : response);
      await submitted;
      assert.deepEqual(hostWrites.splice(0), [retry ? ["/api/retry-build", {request: 8}] : ["/api/build", values]]);
      assert.equal(element("#save").disabled, false);
      assert.equal(element("#dialog").open, response !== success);
      if (response === success) {
        assert.equal(feedback.textContent, "");
      } else if (response.status === 400) {
        assert.equal(feedback.textContent, "Rejected");
      } else {
        assert.match(feedback.textContent, /may already exist.*Before retrying.*Builds.*this Zavod instance/);
        assert.ok(feedback.textContent.includes(`${repo} at revision ${revision}.`));
        assert.doesNotMatch(feedback.textContent, /test-token/);
        assert.equal(document.activeElement, feedback.link);
        assert.equal(feedback.link.href, "http://localhost/");
        assert.equal(feedback.link.target, "_blank");
      }
      element("#dialog").close();
    }
  }
});
