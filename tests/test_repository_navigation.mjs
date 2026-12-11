import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";
import test from "node:test";
import {runInNewContext} from "node:vm";

const source = readFileSync(new URL("../zavod/web/app.js", import.meta.url), "utf8");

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
  return {location, history, followFragment, addEventListener: (type, handler) => listeners.set(type, handler)};
}

function taskRow(html, id) {
  const row = html.match(new RegExp(`<button\\b[^>]*\\bdata-task="${id}"[^>]*>.*?</button>`, "s"));
  assert.ok(row, `Missing task button #${id}`);
  return row[0];
}

function mockWorkspace(repositories, tasks = [], {
  deferRepositoryStatus = false, repositoryApi, submitWarning, firstSubmitError, submissionGate,
  overview = {connection: "local", remotes: [], branches: []},
  mergeResult, threads = new Map(), jobs = [], url = "http://localhost/", storedToken = "test-token", legacyTaskLookup = false,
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
  const scheduleChanges = [];
  const overviews = [];
  const repositoryStatuses = [];
  const browser = browserHistory(url);
  const storage = new Map([["zavod.token", storedToken]]);
  let click;
  const element = selector => {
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
          if (selector === "#page-actions") {
            const action = markup.match(/data-action="([^"]+)"/)?.[1];
            this.firstElementChild = action ? {dataset: {action}} : null;
          }
        },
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
  const failure = error => ({ok: false, status: 400, json: async () => ({error})});
  const login = element("#login");
  login.elements = {token: {value: "", focus() {}}};
  login.reset = () => { login.elements.token.value = ""; };
  const document = {
    querySelector: element,
    querySelectorAll: () => [],
    addEventListener: (type, handler) => { if (type === "click") click = handler; },
  };
  runInNewContext(source, {
    document,
    sessionStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key)},
    window: browser, ...browser,
    AbortController, URL, URLSearchParams, performance,
    FormData: function (form) {
      assert.equal(element("#fields").inert, false);
      return form;
    },
    fetch(path, {body, signal, headers}) {
      requests.push(path);
      if (path === "/api/provider-quotas") return Promise.resolve(response({providers: []}));
      if (path === "/api/config") {
        const request = JSON.parse(body);
        configWrites.push(request);
        return Promise.resolve(response(request));
      }
      if (path === "/api/halt" || path === "/api/resume") {
        return new Promise(resolve => scheduleChanges.push({command: path.slice(5),
          finish: () => resolve(response({}))}));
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
        retries.push(JSON.parse(body));
        return Promise.resolve(response({}));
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
      return new Promise(resolve => views.push({request: JSON.parse(body), resolve, signal, headers}));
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
  return {element, requests, views, drafts, edits, submissions, replies, retries, configWrites, scheduleChanges,
    overviews, repositoryStatuses,
    document, clickButton, submitForm, renderView, click, storage, location: browser.location, history: browser.history,
    followFragment: browser.followFragment};
}

function taskLink(workspace, taskId) {
  const links = workspace.element("#content").innerHTML.matchAll(/<a\b([^>]*)>(.*?)<\/a>/gs);
  for (const [, attributes, label] of links) {
    const href = attributes.match(/\bhref="([^"]+)"/)?.[1]?.replaceAll("&amp;", "&");
    if (!href) continue;
    const url = new URL(href, workspace.location);
    if (url.searchParams.get("task") !== String(taskId)) continue;
    assert.equal(url.origin, workspace.location.origin);
    const dataset = /(?:^|\s)data-task-link(?=\s|=|$)/.test(attributes) ? {taskLink: ""} : {};
    return {href: url.href, search: url.search, label, dataset, tagName: "A"};
  }
  assert.fail(`No task link to #${taskId}`);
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

test("Turn links open the task’s Turns tab and Back and Forward restore both detail and source", async () => {
  const repository = "/checkouts/source";
  const task = {id: 4, title: "Repair storage", state: "active", repository, turns: [], issues: []};
  const other = {id: 5, title: "Different draft", state: "draft", repository, turns: []};
  const turn = {id: 20, task: task.id, stage: "implement", status: "running", repository};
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
  assert.equal(new URL(link.href).searchParams.get("tab"), "turns");
  const entries = workspace.element("#content").innerHTML.match(/<article\b.*?<\/article>/gs);
  const helperEntry = entries.find(entry => entry.includes("Turn #21"));
  assert.doesNotMatch(helperEntry, /<a\b/);
  const tabFocus = [];
  const content = workspace.element("#content");
  const turnsTab = {dataset: {tab: "turns"}, focus(options) {
    workspace.document.activeElement = this;
    tabFocus.push(options?.preventScroll ?? false);
  }};
  content.querySelector = selector => selector === '[data-tab][aria-current="true"]' &&
    isTaskTabSelected(content.innerHTML, "turns") ? turnsTab : null;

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
  assertTaskDetail(workspace, task.title, "turns");
  assert.match(taskRow(content.innerHTML, task.id), /aria-pressed="true"/);
  assert.match(taskRow(content.innerHTML, other.id), /aria-pressed="false"/);
  assert.equal(workspace.location.href, link.href);
  assert.deepEqual(tabFocus, [false]);
  await workspace.renderView();
  assert.deepEqual(tabFocus, [false, true]);

  await workspace.clickButton({tab: "discussion"});
  await workspace.renderView();
  const discussionUrl = workspace.location.href;
  assertTaskDetail(workspace, task.title, "discussion");
  const reload = mockWorkspace([repository], [task, other], {url: discussionUrl});
  await reload.renderView();
  assertTaskDetail(reload, task.title, "discussion");

  workspace.history.back();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "turns");
  workspace.history.back();
  assert.equal(workspace.views.at(-1).request.repo, repository);
  await workspace.renderView();
  assert.equal(workspace.element("#page-title").textContent, "Turns");
  assert.match(workspace.element("#content").innerHTML, /Turn #21/);
  workspace.history.forward();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "turns");
  workspace.history.forward();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "discussion");
  assert.equal(workspace.location.href, discussionUrl);
  await workspace.clickButton({task: String(other.id)});
  await workspace.renderView();
  assertTaskDetail(workspace, other.title, "overview");
  assert.equal(workspace.location.searchParams.get("task"), String(other.id));
  workspace.history.back();
  await workspace.renderView();
  assertTaskDetail(workspace, task.title, "discussion");
});

test("a draft edit finishing after Back preserves the earlier task and its Forward entry", async () => {
  const repository = "/checkouts/source";
  const earlier = {id: 1, title: "Earlier task", repository, state: "active", turns: []};
  const draft = {id: 2, title: "Editable draft", repository, state: "draft", turns: [],
    revision: null, priority: 0};
  const url = "http://localhost/?task=1&tab=discussion";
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
  assert.deepEqual(edit.request, {task: draft.id, title: updatedTitle});

  workspace.history.back();
  await workspace.renderView();
  assert.equal(workspace.element("#dialog").open, false);
  assertTaskDetail(workspace, earlier.title, "discussion");
  edit.save(updatedTitle);
  await saving;
  await workspace.renderView();
  assert.equal(workspace.location.href, url);
  assertTaskDetail(workspace, earlier.title, "discussion");

  workspace.history.forward();
  await workspace.renderView();
  assert.equal(workspace.location.href, draftUrl);
  assertTaskDetail(workspace, updatedTitle, "overview");
});

test("Halt finishing after Back keeps the replacement draft editor open", async () => {
  const repository = "/checkouts/source";
  const task = {id: 1, title: "Editable draft", repository, state: "draft", turns: [], priority: 0};
  const workspace = mockWorkspace([repository], [task]);
  await workspace.renderView();
  await workspace.clickButton({tab: "discussion"});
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

test("auth handoff preserves linked discussion for a merged task from a removed repository", async () => {
  const repository = "/checkouts/current";
  const current = {id: 6, title: "Current draft", state: "draft", repository, turns: []};
  const merged = {id: 3, title: "Archived change", state: "merged", repository: "/checkouts/removed", turns: []};
  const target = "http://localhost/?task=3&tab=discussion";
  const workspace = mockWorkspace([repository], [merged, current], {
    url: target + "#token=handoff-secret", storedToken: null,
    threads: new Map([[merged.id, [{id: 1, body: "Historical message", speaker: "user", created: "2026-12-10"}]]]),
  });
  assert.equal(workspace.location.href, target);
  assert.equal(workspace.views[0].headers.Authorization, "Bearer handoff-secret");
  await workspace.renderView();
  assertTaskDetail(workspace, merged.title, "discussion");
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
  assertTaskDetail(opened, merged.title, "discussion");
  assert.equal(opened.location.href, target);

  opened.followFragment("#token=replacement-secret");
  assert.equal(opened.location.href, target);
  assert.equal(opened.views.at(-1).headers.Authorization, "Bearer replacement-secret");
  await opened.renderView();
  assertTaskDetail(opened, merged.title, "discussion");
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
  const url = "http://localhost/?task=4&tab=discussion";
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

  tasks.pop();
  await workspace.renderView();
  assert.match(content.innerHTML, /No tasks in this view/);
  checkUnavailable();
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
  await workspace.clickButton({tab: "discussion"});
  const sourceUrl = workspace.location.href;

  await workspace.clickButton({action: "all-tasks"});
  const pending = workspace.views.at(-1);
  workspace.history.back();
  assert.equal(pending.signal.aborted, true);
  await workspace.renderView(pending);
  await workspace.renderView();
  assert.equal(workspace.location.href, sourceUrl);
  assertTaskDetail(workspace, older.title, "discussion");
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
  await workspace.clickButton({tab: "discussion"});
  assertTaskDetail(workspace, older.title, "discussion");
  const discussionUrl = workspace.location.href;

  await navigate({page: "turns"});
  await navigate({page: "repositories"});
  await navigate({repositoryPage: "tasks"});
  assertTaskDetail(workspace, older.title, "discussion");
  assert.equal(workspace.location.href, discussionUrl);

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
  assertTaskDetail(workspace, older.title, "discussion");
  assert.equal(workspace.location.href, discussionUrl);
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
  const {element, clickButton, renderView, location, history} = mockWorkspace([repository], [task], {
    threads: new Map([[task.id, messages]]),
  });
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
    assert.equal(location.searchParams.get("task"), String(task.id));
    assert.equal(location.searchParams.get("tab"), "discussion");
    assert.match(content.innerHTML, /data-tab="discussion" aria-current="true"/);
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
  const failed = {id: 8, task: task.id, repository, stage: "help", status: "failed"};
  task.turns.push(turn, failed);
  const workspace = mockWorkspace([repository], [task], {
    jobs: [turn, failed],
  });
  const {element, views, replies, retries, clickButton, renderView} = workspace;
  const content = element("#content");
  await renderView();
  assert.match(taskRow(content.innerHTML, task.id), /Implementation · Waiting for input/);
  assert.match(content.innerHTML, /Needs attention.*?Keep the &lt;old&gt; interface\?.*?existing callers/s);
  assert.match(content.innerHTML, /data-answer="7" data-choice="0">Keep &lt;old&gt;<\/button>/);
  assert.match(content.innerHTML, /data-answer="7" data-choice="1">Adopt the new interface<\/button>/);
  assert.match(content.innerHTML, /data-answer="7">Write a custom answer<\/button>/);
  assert.match(content.innerHTML, /data-retry="8"/);
  assert.doesNotMatch(content.innerHTML, /data-retry="7"|data-answer="8"/);
  await clickButton({retry: "8"});
  assert.deepEqual(retries, [{job: 8}]);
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
