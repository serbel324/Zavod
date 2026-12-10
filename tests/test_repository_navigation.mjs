import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";
import test from "node:test";
import {runInNewContext} from "node:vm";

const source = readFileSync(new URL("../zavod/web/app.js", import.meta.url), "utf8");

function mockWorkspace(repositories, tasks = [], {
  deferRepositoryStatus = false, repositoryApi, submitWarning, overview = {connection: "local", remotes: [], branches: []},
  mergeResult, threads = new Map(), jobs = [],
} = {}) {
  const elements = new Map();
  const views = [];
  const drafts = [];
  const overviews = [];
  const repositoryStatuses = [];
  let click;
  const element = selector => {
    if (!elements.has(selector)) {
      let html = "";
      elements.set(selector, {
        checked: false,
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
  runInNewContext(source, {
    document: {
      querySelector: element,
      querySelectorAll: () => [],
      addEventListener: (type, handler) => { if (type === "click") click = handler; },
    },
    sessionStorage: {getItem: () => "test-token", setItem() {}},
    location: {hash: ""},
    AbortController, URLSearchParams, performance,
    FormData: function (form) { return form; },
    fetch(path, {body, signal}) {
      if (path === "/api/provider-quotas") return Promise.resolve(response({providers: []}));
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
        return new Promise(resolve => drafts.push({request: JSON.parse(body), resolve: data => resolve(response(data))}));
      }
      if (path === "/api/submit") {
        const {task: id} = JSON.parse(body);
        const task = tasks.find(candidate => candidate.id === id);
        task.state = "active";
        return Promise.resolve(response({...task, warning: submitWarning}));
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
  async function renderView(view = views.at(-1), registered = repositories, changes = {}) {
    const repo = registered.includes(view.request.repo) ? view.request.repo : null;
    const visibleTasks = tasks.filter(task => (!repo || task.repository === repo) &&
      (view.request.include_merged || task.state !== "merged"));
    const detail = visibleTasks.find(task => task.id === view.request.task) ?? visibleTasks.at(-1);
    view.resolve(response({
      version: `instance-${views.indexOf(view)}`, repositories: [...registered].sort(), repository_version: 0,
      config: {parallelism: 1, repository: registered[0]}, tasks: visibleTasks, helper: [], repo, detail,
      thread: view.request.page === "tasks" ? threads.get(detail?.id) ?? [] : [],
      jobs: view.request.page === "turns" ? jobs.filter(turn => !repo || turn.repository === repo) : [],
      counts: {queued: 0, waiting: 0}, active: 0, ...changes,
    }));
    await setImmediate();
  }
  return {element, views, drafts, overviews, repositoryStatuses, clickButton, renderView};
}

test("sorting Discussion, Issues and Turns updates the visible lists and survives live refreshes", async () => {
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
  checkSort("discussion", "oldest", "First message", "Second message");
  changeSort("discussion", "newest");
  checkSort("discussion", "newest", "Second message", "First message");
  assert.match(content.innerHTML, /data-action="reply"/);

  await clickButton({tab: "issues"});
  checkSort("issues", "oldest", "Issue #4", "Issue #8");
  changeSort("issues", "newest");
  checkSort("issues", "newest", "Issue #8", "Issue #4");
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
  checkSort("discussion", "newest", "Third message", "Second message", "First message");
  changeSort("discussion", "oldest");
  checkSort("discussion", "oldest", "First message", "Second message", "Third message");
  await clickButton({tab: "issues"});
  checkSort("issues", "newest", "Issue #8", "Issue #4");

  await clickButton({page: "turns"});
  await renderView();
  checkSort("turns", "oldest", "Turn #12", "Turn #18", "Turn #23");
  element("#repo-filter").listeners.get("change")({target: {value: repository}});
  await renderView();
  checkSort("turns", "oldest", "Turn #12", "Turn #18");
  assert.doesNotMatch(content.innerHTML, /Turn #23/);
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
  const {element, views, drafts, clickButton, renderView} = mockWorkspace([first, second], tasks);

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
  // Choose another checkout and leave Allow experiments unchecked.
  const form = new Map(Object.entries({title: "New draft", repo: first, priority: "", revision: "",
    branch: " storage/disk/improve-trim-admission ", auto_merge: "on"}));
  const saved = element("#editor").listeners.get("submit")({preventDefault() {}, currentTarget: form});
  const {request, resolve} = drafts[0];
  assert.equal(request.repo, first);
  assert.equal(request.experiments, false);
  assert.equal(request.auto_merge, true);
  assert.equal(request.branch, "storage/disk/improve-trim-admission");
  const newDraft = {id: 2, title: request.title, repository: request.repo, state: "draft",
    branch: request.branch, experiments: Number(request.experiments), auto_merge: Number(request.auto_merge), turns: []};
  tasks.push(newDraft);
  resolve(newDraft);
  // Let the save response start processing, then deliver the outgoing poll's response.
  await Promise.resolve();
  await renderView(overviewPoll);
  await saved;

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
