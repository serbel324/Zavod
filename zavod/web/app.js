"use strict";

const $ = selector => document.querySelector(selector);
const escapeHTML = value => String(value ?? "").replace(/[&<>"']/g, ch =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[ch]);
const labels = {
  implement: "Implementation", design: "Design", code_review: "Code review",
  design_review: "Design review", experiment: "Experiment", help: "Helper", auto_merge: "Automatic merge",
  human_design_review: "Human design review", human_code_review: "Human code review",
  prorab_submit: "Finding submission", update_pull: "Update pull request",
  waiting_input: "Waiting for input", "build-hosts": "Build Hosts",
  pending: "Awaiting check", ssh_failed: "SSH failed", probe_failed: "Check failed",
};
const label = key => labels[key] ?? (key.charAt(0).toUpperCase() + key.slice(1));
const badge = (state, caption = label(state)) => `<span class="badge ${escapeHTML(state)}">${escapeHTML(caption)}</span>`;
const action = (id, name, primary = false) =>
  `<button type="button" data-action="${id}" class="${primary ? "primary" : ""}">${name}</button>`;
const hasApprovedRevision = task => ["delivered", "merged"].includes(task.state);
const detailTabs = ["overview", "activity", "code_review", "issues"];
const narrowQueue = window.matchMedia("(max-width: 899px)");
let queueHidden = false;
let queueSearch = "";
const collapsedGroups = new Set(["draft", "merged"]);
const collapsedSearchGroups = new Set();
let token = sessionStorage.getItem("zavod.token") || "";
let page = "tasks";
let taskRoute = null;
let turnsRepository = "";
let turnRetries = null;
let mergeRetryTimer;
let view = null;
let watching = null;
let submitEditor = null;
let reviewMessageKey = null;
let displayedDraftSettings = null;
const taskSubmissions = new Map();
const replyDrafts = new Map();
const reviewMessagePrefix = "zavod.reviewMessage.";
const unsavedReviewMessages = new Map();
const pendingReviews = new Set();
let discussionHidden = false;
let selectedRepository = "";
let repositoryPanel = null;
const pendingRepositoryStatuses = new Map();
let taskDiff = null;
let inlineReview = null;
let diffLayout = "unified";
let hostsMarkup = null;
let quotaRequest = null;
let quotaRefreshAt = 0;
const sortOrders = {issues: "newest", turns: "newest"};
const activityViews = [["", "All activity"], ["reviews", "Reviews"], ["messages", "Messages"], ["turns", "Turns only"]];
const repositoryMessages = new Map();
const quotaResetFormat = new Intl.DateTimeFormat(undefined, {
  month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
});

function taskUrl(id, tab, type) {
  const params = new URLSearchParams({task: id ?? "", tab});
  if (tab === "activity" && type) params.set("view", type);
  return location.pathname + "?" + params;
}

function readTaskRoute(search) {
  const params = new URLSearchParams(search);
  if (!params.has("task")) return null;
  const rawId = params.get("task");
  const parsed = Number(rawId);
  const id = /^[1-9]\d*$/.test(rawId) && Number.isSafeInteger(parsed) ? parsed : null;
  const tab = params.get("tab");
  if (tab === "turns") return {id, tab: "activity", type: "turns"};
  if (tab === "discussion") return {id, tab: "activity"};
  const type = params.get("view");
  if (tab === "activity" && activityViews.some(([key]) => key === type)) return {id, tab, type};
  return {id, tab: detailTabs.includes(tab) ? tab : "overview"};
}

function openLocation() {
  const handoffToken = new URLSearchParams(location.hash.slice(1)).get("token");
  if (handoffToken && handoffToken !== token) {
    pendingRepositoryStatuses.clear();
    repositoryMessages.clear();
    $("#draft-recoveries").innerHTML = "";
    $("#submission-warnings").textContent = "";
    clearReviewMessages();
    token = handoffToken;
  }
  if ($("#dialog").open) $("#dialog").close();
  const linkedTask = readTaskRoute(location.search);
  const saved = history.state;
  page = linkedTask ? "tasks" : saved?.page ?? "tasks";
  taskRoute = page === "tasks" ? linkedTask : saved?.taskRoute ?? null;
  if (linkedTask?.tab === "activity" && saved?.activity?.id === linkedTask.id) {
    const {role, status, order} = saved.activity;
    Object.assign(taskRoute, {role, status, order});
  }
  selectedRepository = saved?.selectedRepository ?? "";
  turnsRepository = saved?.turnsRepository ?? "";
  $("#merged-filter").checked = saved?.showMerged ?? false;
  repositoryPanel = null;
  // Consume the authentication fragment in this entry before making a request or accepting navigation.
  saveLocation(true);
  watch();
}

function saveLocation(replace = false) {
  // Only the task, tab and activity view travel with a shared URL. History also remembers the originating view and filters.
  const state = {page, selectedRepository, turnsRepository, showMerged: $("#merged-filter").checked};
  if (page !== "tasks" && taskRoute) state.taskRoute = taskRoute;
  if (page === "tasks" && taskRoute?.tab === "activity") {
    const {id, role = "", status = "", order = "newest"} = taskRoute;
    state.activity = {id, role, status, order};
  }
  const path = page === "tasks" && taskRoute ? taskUrl(taskRoute.id, taskRoute.tab, taskRoute.type) : location.pathname;
  if (path === location.pathname + location.search + location.hash &&
      JSON.stringify(state) === JSON.stringify(history.state)) return;
  if (replace) history.replaceState(state, "", path);
  else history.pushState(state, "", path);
}

async function api(command, data, signal) {
  const response = await fetch(`/api/${command}`, {
    method: "POST", signal, cache: "no-store",
    headers: {"Authorization": `Bearer ${token}`, "Content-Type": "application/json"},
    body: JSON.stringify(data),
  });
  if (response.ok && ["draft", "experiment", "cluster-experiment", "build", "retry-build"].includes(command)) {
    // Response.json() silently replaces malformed UTF-8, even in confirmation keys.
    const bytes = await response.arrayBuffer();
    let text;
    try {
      text = new TextDecoder("utf-8", {fatal: true}).decode(bytes);
    } catch (error) {
      const kind = command.split("-").at(-1);
      throw new Error(`Invalid UTF-8 in ${kind} response: ${error.message}`);
    }
    return JSON.parse(text);
  }
  if (response.ok) return response.json();
  let result;
  try {
    result = await response.json();
  } catch {
    // An empty or non-JSON error page must not mask an HTTP authentication rejection.
  }
  const error = new Error(result?.error ?? (response.statusText || `HTTP ${response.status}`));
  error.status = response.status;
  error.conflicts = result?.conflicts;
  error.draftGuards = result?.draft_guards;
  throw error;
}

function isUncertainWrite(error) {
  // The response can be lost, unreadable or timed out by a gateway after Zavod commits.
  return !error.status || error.status === 502 || error.status === 504;
}

function notice(message = "") {
  $("#notice").textContent = message;
  $("#notice").hidden = !message;
}

function disconnect(message = "") {
  leaveReviewLine();
  watching?.controller.abort();
  quotaRequest?.abort();
  quotaRequest = null;
  quotaRefreshAt = 0;
  $("#provider-quotas").textContent = "Loading…";
  token = "";
  view = null;
  taskDiff = null;
  taskRoute = null;
  displayedDraftSettings = null;
  taskSubmissions.clear();
  $("#draft-recoveries").innerHTML = "";
  replyDrafts.clear();
  clearReviewMessages();
  discussionHidden = false;
  queueHidden = false;
  queueSearch = "";
  collapsedSearchGroups.clear();
  collapsedGroups.clear();
  collapsedGroups.add("draft");
  collapsedGroups.add("merged");
  selectedRepository = "";
  repositoryPanel = null;
  pendingRepositoryStatuses.clear();
  hostsMarkup = null;
  repositoryMessages.clear();
  turnsRepository = "";
  turnRetries = null;
  $("#merged-filter").checked = false;
  page = "tasks";
  sessionStorage.removeItem("zavod.token");
  $("#shell").hidden = true;
  for (const popup of document.querySelectorAll("details[data-popup][open]")) popup.open = false;
  $("#content").innerHTML = "";
  $("#submission-warnings").textContent = "";
  $("#connect").hidden = false;
  $("#connecting").hidden = true;
  $("#login").hidden = false;
  $("#login-error").textContent = message;
  if ($("#dialog").open) $("#dialog").close();
  $("#login").elements.token.focus();
}

function setViewPending(pending) {
  $(".page-tools").inert = pending;
  $("#repository-nav").inert = pending;
  $("#repo-tools").inert = pending;
  $("#content").inert = pending;
}

function refreshView() {
  // Background completions can restart a poll while navigation is still awaiting its first snapshot.
  return watch(watching?.controller.signal.aborted ? undefined : watching ?? undefined);
}

function waitForRetry(signal) {
  return new Promise(resolve => {
    const timer = setTimeout(finish, 2000);
    signal.addEventListener("abort", finish);
    function finish() {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    }
  });
}

async function watch({deferHistory = false, focusTaskTab = false, investigation} = {}) {
  watching?.controller.abort();
  if (page !== "turns" || turnRetries?.repository !== turnsRepository) turnRetries = null;
  if (!token) return;
  const controller = new AbortController();
  const navigation = {controller, deferHistory, focusTaskTab, investigation};
  watching = navigation;
  if (!deferHistory) saveLocation();
  if (!view) {
    $("#login").hidden = true;
    $("#connecting").hidden = false;
    $("#connection-status").textContent = "Connecting to your workspace…";
  }
  // Making the previous view inert can blur the control that started this request.
  let pendingFocus = document.activeElement;
  setViewPending(true);
  let after;
  while (!controller.signal.aborted) {
    try {
      let repo = null;
      if (page === "tasks" || page === "prorab") repo = selectedRepository || null;
      if (page === "turns") repo = turnsRepository || null;
      const requestedTask = page === "tasks" ? taskRoute : null;
      const next = await api("view", {task: requestedTask?.id ?? null, exact_task: requestedTask !== null, repo, page, after,
        prefer_attention: page === "tasks" && !requestedTask,
        include_merged: page === "tasks" && $("#merged-filter").checked}, controller.signal);
      if (controller.signal.aborted) return;
      notice();
      refreshQuotas();
      after = next.version;
      if (!next.config) {
        if (page === "dashboard" && next.dashboard?.runtime && view?.dashboard) {
          view.dashboard.runtime = next.dashboard.runtime;
          paintDashboardRuntime(next.dashboard.runtime);
        }
        continue;
      }
      // Older servers can substitute a visible task for a bookmarked ID.
      if (requestedTask && next.detail && next.detail.id !== requestedTask.id) {
        next.detail = null;
        next.thread = [];
      }
      if (next.config.server_started_at !== view?.config.server_started_at ||
          next.config.server_revision !== view?.config.server_revision) {
        paintServerIdentity(next.config);
      }
      view = next;
      if (page === "tasks") {
        selectedRepository = next.repo || "";
        if (!taskRoute && next.detail) {
          const selected = view.tasks.find(item => item.id === next.detail.id);
          taskRoute = {id: next.detail.id, tab: landingTab(selected)};
        }
      }
      if (page === "turns") turnsRepository = next.repo || "";
      if (document.activeElement === $("#connecting button")) navigation.focusTaskTab = true;
      $("#connect").hidden = true;
      $("#shell").hidden = false;
      sessionStorage.setItem("zavod.token", token);
      setViewPending(false);
      paint({liveUpdate: true, pendingFocus});
      pendingFocus = null;
      if (navigation.focusTaskTab && !$("#dialog").open) {
        $("#content").querySelector('[data-tab][aria-current="true"]')?.focus();
      }
      navigation.focusTaskTab = false;
      if (navigation.investigation !== undefined) {
        openTurnInvestigation(Number(navigation.investigation));
        navigation.investigation = undefined;
      }
      saveLocation(!navigation.deferHistory);
      navigation.deferHistory = false;
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429) {
        disconnect(error.message);
        return;
      }
      if (view) notice("Connection interrupted. Reconnecting…");
      else $("#connection-status").textContent = "Reconnecting to your workspace…";
      await waitForRetry(controller.signal);
    }
  }
}

function quotaWindow({minutes, used_percent: used, resets_at: resetsAt, kind}) {
  let duration = label(kind);
  if (minutes > 0) {
    if (minutes % 1440 === 0) duration = `${minutes / 1440}d`;
    else if (minutes % 60 === 0) duration = `${minutes / 60}h`;
    else duration = `${minutes}m`;
  }
  const reset = new Date(resetsAt * 1000);
  const time = resetsAt && Number.isFinite(reset.getTime())
    ? ` <span class="quota-reset">Resets <time datetime="${reset.toISOString()}">${escapeHTML(quotaResetFormat.format(reset))}</time></span>` : "";
  return `<span class="quota-window">${escapeHTML(duration)} <meter min="0" max="100" value="${escapeHTML(used)}" aria-hidden="true"></meter>
    <strong>${escapeHTML(used)}% used</strong>${time}</span>`;
}

function providerQuota(provider) {
  const name = `<strong>${escapeHTML(provider.name)}</strong>`;
  const buckets = provider.buckets.map(bucket => {
    const title = bucket.name ? `<span>${escapeHTML(bucket.name)}</span>` : "";
    return `<div class="quota-bucket">${title}${bucket.windows.map(quotaWindow).join("")}</div>`;
  }).join("");
  return `<div class="provider-quota">${name}${buckets || "<span>Quota usage unavailable</span>"}</div>`;
}

async function refreshQuotas() {
  if (quotaRequest || performance.now() < quotaRefreshAt) return;
  const controller = new AbortController();
  quotaRequest = controller;
  try {
    const {providers} = await api("provider-quotas", {}, controller.signal);
    if (!controller.signal.aborted) $("#provider-quotas").innerHTML = providers.map(providerQuota).join("");
  } catch {
    if (!controller.signal.aborted) $("#provider-quotas").textContent = "Quota usage unavailable";
  } finally {
    if (!controller.signal.aborted) {
      quotaRequest = null;
      quotaRefreshAt = performance.now() + 60_000;
    }
  }
}

function repoName(path) {
  const name = path.split("/").pop();
  return view.repositories.some(other => other !== path && other.split("/").pop() === name) ? path : name;
}

function repoOptions(selectedPath, emptyLabel) {
  const options = view.repositories.map(path =>
    `<option value="${escapeHTML(path)}" title="${escapeHTML(path)}"${path === selectedPath ? " selected" : ""}>${escapeHTML(repoName(path))}</option>`);
  return (emptyLabel ? `<option value="">${emptyLabel}</option>` : "") + options.join("");
}

function repoField(repository, fallback = view.config.repository) {
  const choice = view.repositories.includes(repository) ? repository : fallback;
  return `<label>Repository<select name="repo" required>${repoOptions(choice, "Choose checkout")}</select></label>`;
}

const reviewPaths = {
  queue: "M3 4h18v16H3zM10 4v16",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6",
  question: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M9 9a3 3 0 1 1 4.5 2.6Q12 12.5 12 14m0 3h.01",
  failed: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 7v6m0 4h.01",
  running: "M12 2a10 10 0 1 0 10 10M12 6v6h6M16 3l.2.1M20 6l.1.2",
  queued: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2",
  delivered: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0m-14 0 3 3 5-6",
  draft: "M4 20h4L21 7l-4-4L4 16Zm10-14 4 4",
  down: "m6 9 6 6 6-6", previous: "m15 6-6 6 6 6", next: "m9 6 6 6-6 6",
  more: "M4 12h1M11.5 12h1M19 12h1",
  panel: "M3 4h18v16H3zM15 4v16",
  branch: "M6 3v12m0 0a3 3 0 1 1 0 6 3 3 0 0 1 0-6Zm12-6a3 3 0 1 1 0-6 3 3 0 1 1 0 6Zm0 0c0 5-4 9-9 9",
  chat: "M3 3h18v14H9l-6 4ZM7 8h10M7 12h6",
  user: "M5 21v-2a7 5 0 0 1 14 0v2M12 11a4 4 0 1 1 0-8 4 4 0 1 1 0 8Z",
  author: "m8 6-6 6 6 6M16 6l6 6-6 6M14 3l-4 18",
  reviewer: "m5 12 5 5 9-11",
  send: "m4 12 8-8 8 8M12 4v16",
};

function reviewIcon(name) {
  return `<svg class="review-icon" aria-hidden="true" viewBox="0 0 24 24"><path d="${reviewPaths[name]}"/></svg>`;
}

function authorChecks(task) {
  const report = task.author_report;
  if (!task.revision || report?.revision !== task.revision || !report.checks?.length) {
    return '<p class="hint">No author report for this revision.</p>';
  }
  const rows = report.checks.map(({check, outcome, detail}) => {
    const status = ["passed", "failed", "blocked", "omitted"].includes(outcome) ? outcome : "unknown";
    return `<dt>${badge(status)}</dt><dd>${escapeHTML(check)}${detail ? ` — ${escapeHTML(detail)}` : ""}</dd>`;
  });
  return `<section><h3>Author-reported checks <span class="meta">· Turn #${escapeHTML(report.turn)}
    · ${escapeHTML(report.revision.slice(0, 12))}</span></h3><dl class="refs author-checks">${rows.join("")}</dl></section>`;
}

function overview(task) {
  let designReview = task.design ? "Requested" : "Author’s discretion";
  if (task.human_design_review) designReview = "Human approval required";
  const refs = [
    ["Branch", task.branch], ["Revision", task.state === "draft" ? task.revision || "Latest main at submission" : task.revision],
    ["Repository", task.repository],
    ["Priority", task.priority],
    ["Initial design review", designReview],
    ["Experiments", task.experiments ? "Allowed" : "Disabled"],
  ].filter(([, value]) => value != null);
  const draft = task.state === "draft";
  if (task.state === "active" && task.failed_code_reviews != null && task.review_budget != null) {
    refs.push(["Review budget", `${task.failed_code_reviews} of ${task.review_budget} used before redesign`]);
  }
  if (!draft && task.redesign_count != null) refs.push(["Redesigns", task.redesign_count]);
  const approvalSettings = `<dt>Automatic merge</dt><dd class="mono">${task.auto_merge ? "Enabled" : "Disabled"}</dd>
    <dt>Code review</dt><dd class="mono">${task.human_code_review ? "Human approval before automated review" : "Automated"}</dd>`;
  const pending = task.turns.filter(turn => ["waiting_input", "failed"].includes(turn.status));
  const integration = repositoryMessages.get(task.repository);
  let html = `<div class="sections">
    ${pending.length ? `<section class="task-attention" aria-label="Needs attention">${turnList(pending.reverse(), {compact: true})}</section>` : ""}
    ${integration?.task === task.id && integration.revision === task.revision ?
      `<p class="repository-message" role="status">${escapeHTML(integration.message)}</p>` : ""}
    ${canCheckDelivery(task) ? deliveryActions(task) : ""}
    <section><h3>Description</h3><p class="prose">${escapeHTML(task.description || "No description yet.")}</p></section>
    <section><h3>Acceptance criteria</h3><p class="prose">${escapeHTML(task.criteria || "No criteria specified.")}</p></section>
    ${draft ? "" : authorChecks(task)}
    ${draft ? `<dl class="refs">${approvalSettings}</dl>` : ""}
    <details class="task-facts"><summary>${reviewIcon("branch")}
      <span class="mono">${escapeHTML(task.branch || repoName(task.repository))}</span>
      ${task.revision ? `<span class="mono short-revision">· ${escapeHTML(task.revision.slice(0, 10))}</span>` : ""}
      <span class="facts-label">Details</span>${reviewIcon("down")}</summary>
      <dl class="refs">${refs.map(([name, value]) => `<dt>${name}</dt><dd class="mono">${escapeHTML(value)}</dd>`).join("")}${draft ? "" : approvalSettings}</dl>
    </details>`;
  if (view.repositories.includes(task.repository)) {
    if (draft && !task.finding) html += `<div class="actions">${action("task-helper", "Ask helper")}</div>`;
    if (hasApprovedRevision(task) && task.experiments) html += `<div>${action("experiment", "Schedule experiment")}</div>`;
  }
  return html + "</div>";
}

function orderedList(kind, entries, render, buttons = "") {
  const newestFirst = sortOrders[kind] === "newest";
  // The server returns entries in ascending ID order.
  return `<div class="actions list-tools">${buttons}<label class="sort-order">Sort order
    <select data-sort-order="${kind}">
      <option value="oldest"${newestFirst ? "" : " selected"}>Oldest first</option>
      <option value="newest"${newestFirst ? " selected" : ""}>Newest first</option>
    </select></label></div>${render(newestFirst ? [...entries].reverse() : entries)}`;
}

function modelDetails(info) {
  if (!info) return "";
  const model = info.model
    ? reportedSetting(info.model, info.effective_model)
    : codexDefault(info.effective_model);
  const effort = info.reasoning_effort
    ? reportedSetting(info.reasoning_effort, info.effective_reasoning_effort)
    : codexDefault(info.effective_reasoning_effort);
  let fast = "default";
  if (info.effective_fast_mode != null) {
    const effective = info.effective_fast_mode ? "on" : "off";
    if (info.fast_mode == null) fast = codexDefault(effective);
    else fast = reportedSetting(info.fast_mode ? "on" : "off", effective);
  } else if (info.fast_mode != null) {
    fast = info.fast_mode ? "on requested" : "off requested";
  }
  return `<p class="meta">Model ${escapeHTML(model)} · Reasoning ${escapeHTML(effort)} · Fast mode ${escapeHTML(fast)}</p>`;
}

function reportedSetting(requested, effective) {
  if (!effective || effective === requested) return requested;
  return `${effective} (${requested} requested)`;
}

function messageTime(msg) {
  return new Date(msg.created.replace(" ", "T") + "Z").toLocaleString();
}

function thread(messages, inDiscussion = false) {
  if (!messages.length) return '<p class="hint">No messages yet.</p>';
  return messages.map(msg => {
    const anchor = inDiscussion ? ` data-discussion-message="${escapeHTML(msg.id)}"` : "";
    const message = inDiscussion ? `Message #${escapeHTML(msg.id)} · ` : "";
    const ref = msg.revision ? ` · ${escapeHTML(msg.revision.slice(0, 10))}` : "";
    const repo = page === "helper" && msg.repository ? ` · ${escapeHTML(repoName(msg.repository))}` : "";
    return `<article class="entry" id="message-${escapeHTML(msg.id)}" tabindex="-1"${anchor}><div class="item-head"><strong>${escapeHTML(label(msg.speaker))}</strong>
      <span class="meta">${message}${escapeHTML(messageTime(msg))}${repo}${ref}</span></div>${modelDetails(msg.model_info)}<p>${escapeHTML(msg.body)}</p></article>`;
  }).join("");
}

function discussionDisclosure(kind, id, heading, body, messages, execution = "") {
  const excerpt = body.trim().replace(/\s+/g, " ").replace(/^(.{140}).+$/u, "$1…");
  return `<details class="discussion-entry">
    <summary id="discussion-${kind}-${escapeHTML(id)}"><span class="discussion-heading">${heading}</span>
      <span class="discussion-excerpt">${escapeHTML(excerpt)}</span></summary>
    <div class="discussion-messages">${execution}${thread(messages, true)}</div></details>`;
}

const outcomeLabels = {
  submit: "Submitted", changes: "Changes requested", approve: "Approved", propose_design: "Design proposed",
  input: "Input requested", experiment: "Experiment requested", pass: "Passed", fail: "Failed",
  edit_draft: "Draft edited", reply: "Replied",
};

function discussionTurn(messages, turn, order, proposals) {
  const job = turn?.id ?? messages[0].job;
  const newestFirst = order === "newest" ? messages : [...messages].reverse();
  const agentMessages = newestFirst.filter(msg => msg.speaker !== "scheduler" && msg.speaker !== "user");
  // A turn may have several replies across attempts and issue events after its final reply.
  const prefix = turn?.outcome && `[${turn.outcome}] `;
  const result = prefix && agentMessages.find(msg => msg.body.startsWith(prefix));
  const representative = result || agentMessages[0] || newestFirst[0];
  const role = turn ? turnRole(turn) : representative.speaker;
  let heading = activitySpeaker(role);
  if (turn && label(turn.stage) !== label(role)) heading += `<span>${escapeHTML(label(turn.stage))}</span>`;
  heading += `<span class="meta mono">Turn #${escapeHTML(job)}</span>`;
  if (turn?.review_batch?.turn) {
    heading += `<span class="meta">on review #${escapeHTML(turn.review_batch.turn)}</span>`;
  }
  if (proposals.has(job)) heading += badge("proposed", "Blockers proposed");
  else if (turn?.outcome === "assess") heading += badge("assess", "Blockers assessed");
  else if (turn?.outcome) heading += badge(turn.outcome, outcomeLabels[turn.outcome]);
  if (turn?.status && (!turn.outcome || turn.status !== "done")) heading += badge(turn.status);
  const revision = turn?.revision || turn?.result_revision || representative?.revision;
  if (revision) heading += `<span class="meta mono">${escapeHTML(revision.slice(0, 12))}</span>`;
  if (messages.length) {
    const when = order === "newest" ? "Last message" : "First message";
    heading += `<time class="meta" title="${when}">${escapeHTML(messageTime(messages[0]))}</time>`;
  }

  let body = result ? result.body.slice(prefix.length) : representative?.body;
  if (turn?.status === "failed") {
    body = turn.error || newestFirst[0]?.body;
  } else if (turn?.status === "waiting_input") {
    body = turn.input_request?.question || turn.proposal || body;
  } else if (turn?.outcome === "input" && result && ["queued", "running"].includes(turn.status)) {
    // Targeted answers carry the question's revision. A later manual retry has no revision.
    const answer = newestFirst.find(msg =>
      msg.speaker === "user" && msg.id > result.id && msg.revision === result.revision);
    if (answer) body = answer.body;
  } else if (turn?.status === "queued") {
    body = turn.waiting || turn.error || turn.request || body;
  } else if (turn?.status === "running" && turn.attempts) {
    body = `Attempt ${turn.attempts}`;
  }
  const excerpt = body || turn?.request || (turn?.attempts ? `Attempt ${turn.attempts}` : "No messages yet.");
  const execution = turn ? turnEntry(turn, {inline: true}) : "";
  return discussionDisclosure("turn", job, heading, excerpt, messages, execution);
}

const turnRoles = {
  design: "author", implement: "author", design_review: "reviewer", code_review: "reviewer",
  sceptic: "sceptic", experiment: "experimenter", help: "helper", prorab: "prorab",
  human_design_review: "user", human_code_review: "user",
};
const turnRole = turn => turnRoles[turn.stage] ?? "scheduler";

function activitySpeaker(role) {
  const icon = ["user", "author", "reviewer"].includes(role) ? role : "chat";
  return `<strong class="activity-speaker"><span class="speaker ${escapeHTML(role)}">${reviewIcon(icon)}</span>
    ${role === "user" ? "You" : escapeHTML(label(role))}</strong>`;
}

function roleOptions(roles, selected) {
  if (selected) roles.add(selected);
  return [...roles].sort().map(role => [role, role === "user" ? "You" : label(role)]);
}

function filterOptions(entries, selected) {
  return entries.map(([value, text]) =>
    `<option value="${escapeHTML(value)}"${selected === value ? " selected" : ""}>${escapeHTML(text)}</option>`).join("");
}

function activitySelect(key, name, entries, selected) {
  return `<select id="activity-${key}" aria-label="${name}" title="${name}" data-activity-filter="${key}">${filterOptions(entries, selected)}</select>`;
}

const attentionStatuses = ["waiting_input", "failed", "running", "queued"];

function activitySummary(task, status) {
  const counts = attentionStatuses.map(key => {
    const count = task.turns.filter(turn => turn.status === key).length;
    if (!count) return "";
    return `<button id="activity-${key}" data-activity-status="${key}" aria-pressed="${status === key}">
      ${badge(key, count)} ${label(key)}</button>`;
  }).join("");
  const open = task.issues?.filter(issue => issue.state === "open").length || 0;
  const link = `<button id="activity-issues" data-tab="issues" data-all-issues>Issues · ${open} open</button>`;
  return `<div class="actions activity-summary">${counts}${link}</div>`;
}

function activityScope(task, type) {
  if (type === "messages") return {roles: new Set(view.thread.map(msg => msg.speaker))};
  const reviews = ["design_review", "code_review", "human_design_review", "human_code_review", "sceptic"];
  const turns = type === "reviews" ? task.turns.filter(turn => reviews.includes(turn.stage)) : task.turns;
  const jobs = new Map(turns.map(turn => [turn.id, turn]));
  const roles = new Set(turns.map(turnRole));
  if (!type) {
    for (const msg of view.thread) {
      if (!jobs.has(msg.job)) roles.add(msg.speaker);
    }
  }
  return {turns, jobs, roles};
}

function activity(task) {
  const {type = "", role = "", status = "", order = "newest"} = taskRoute;
  const matches = actor => !role || role === actor;
  const ordered = rows => order === "newest" ? [...rows].reverse() : rows;
  const {turns, jobs, roles} = activityScope(task, type);
  let actor = "Turn owner or standalone speaker";
  let body = "";
  if (type === "messages") {
    actor = "Speaker";
    const selected = view.thread.filter(msg => matches(msg.speaker));
    if (selected.length) body = thread(ordered(selected), true);
  } else {
    if (type) actor = "Turn owner";
    const selected = turns.filter(turn => matches(turnRole(turn)) && (!status || turn.status === status));
    const ids = new Set(selected.map(turn => turn.id));
    const proposals = new Set(task.turns.filter(turn => turn.review_batch?.turn).map(turn => turn.review_batch.turn));
    // The first encounter positions a group by its newest or oldest message. A standalone
    // message has its own key because turn and message IDs are independent sequences.
    const groups = new Map();
    for (const msg of ordered(view.thread)) {
      if (jobs.has(msg.job)) {
        if (!ids.has(msg.job)) continue;
      } else if (type || status || !matches(msg.speaker)) continue;
      const key = msg.job ?? `message-${msg.id}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(msg);
    }
    const row = turn => discussionTurn(groups.get(turn.id) ?? [], turn, order, proposals);
    if (type === "turns") {
      body = ordered(selected).map(row).join("");
    } else {
      for (const group of groups.values()) {
        const msg = group[0];
        if (msg.job != null) {
          body += discussionTurn(group, jobs.get(msg.job), order, proposals);
        } else {
          const heading = `${activitySpeaker(msg.speaker)}<time class="meta">${escapeHTML(messageTime(msg))}</time>`;
          body += discussionDisclosure("standalone", msg.id, heading, msg.body, group);
        }
      }
      const other = selected.filter(turn => !groups.has(turn.id));
      if (other.length) body += `<h3>Turns without messages</h3>${ordered(other).map(row).join("")}`;
    }
  }
  const filtered = type || role || status;
  const statuses = [...attentionStatuses, "done"].map(key => [key, label(key)]);
  const helper = view.repositories.includes(task.repository) && !(task.state === "draft" && task.finding);
  if (!body) body = `<p class="hint">${filtered ? "No activity matches these filters." : "No activity yet."}</p>`;
  return `<div class="activity" data-discussion-task="${task.id}">
    ${activitySummary(task, status)}
    <div class="actions list-tools">
      ${activitySelect("type", "Activity view", activityViews, type)}
      ${activitySelect("role", actor, [["", "All roles"], ...roleOptions(roles, role)], role)}
      ${type === "messages" ? "" : activitySelect("status", "Turn status", [["", "All statuses"], ...statuses], status)}
      ${activitySelect("order", "Sort order", [["newest", "Newest first"], ["oldest", "Oldest first"]], order)}
      ${filtered ? '<button id="activity-clear" data-activity-status="">Clear filters</button>' : ""}
      <div class="actions">${action("reply", "Add message")}${helper ? action("task-helper", "Ask helper") : ""}</div>
    </div>${body}</div>`;
}

function diffPath(header) {
  // Git appends a tab to unquoted paths containing spaces. Keep C-quoted names quoted.
  return header.slice(4).replace(/\t$/, "").replace(/^("?)[ab]\//, "$1");
}

const diffLanguages = new Map(Object.entries({
  c: "c", h: "cpp", cc: "cpp", cpp: "cpp", cxx: "cpp", hh: "cpp", hpp: "cpp", hxx: "cpp", inl: "cpp",
  js: "javascript", jsx: "javascript", mjs: "javascript", cjs: "javascript", ts: "typescript", tsx: "typescript",
  py: "python", html: "xml", htm: "xml", xml: "xml", css: "css", json: "json", yaml: "yaml", yml: "yaml",
  sh: "bash", bash: "bash", sql: "sql", proto: "protobuf",
}));

if (typeof hljs !== "undefined") {
  hljs.registerLanguage("protobuf", language => ({
    keywords: {
      keyword: "syntax package import public option message enum service rpc returns stream reserved extend extensions oneof optional required repeated",
      type: "double float int32 int64 uint32 uint64 sint32 sint64 fixed32 fixed64 sfixed32 sfixed64 bool string bytes map",
      literal: "true false",
    },
    contains: [language.C_LINE_COMMENT_MODE, language.C_BLOCK_COMMENT_MODE, language.QUOTE_STRING_MODE,
      language.APOS_STRING_MODE, language.C_NUMBER_MODE],
  }));
}

const tokenColors = new Map(Object.entries({
  keyword: "keyword", literal: "keyword", meta: "keyword", selector: "keyword", tag: "keyword",
  string: "string", regexp: "string", comment: "comment", number: "number", type: "type",
  title: "type", built_in: "type", name: "type", attr: "type", attribute: "type", variable: "type",
}));

function highlightLines(path, lines) {
  const extension = path?.match(/\.([a-z]+)"?$/i)?.[1].toLowerCase();
  const language = diffLanguages.get(extension);
  if (!language || typeof hljs === "undefined" || !lines.length ||
      lines.some(line => line.length > 2000)) return;
  const source = lines.join("\n");
  if (source.length > 32000) return;
  try {
    // Walk the pinned Highlight.js token tree instead of injecting generated HTML.
    // Close spans at each line boundary, even inside a multiline token.
    const rendered = [""];
    function append(node, color) {
      if (typeof node !== "string") {
        const scope = tokenColors.get(node.scope?.split(".")[0]) ?? color;
        for (const child of node.children) append(child, scope);
        return;
      }
      for (const [index, part] of node.split("\n").entries()) {
        if (index) rendered.push("");
        const text = escapeHTML(part);
        rendered[rendered.length - 1] += color && text ? `<span class="syntax-${color}">${text}</span>` : text;
      }
    }
    const result = hljs.highlight(source, {language});
    if (result.errorRaised || result.illegal) return;
    append(result._emitter.rootNode);
    if (rendered.length === lines.length) return rendered;
  } catch { /* Leave the escaped source intact if tokenization fails. */ }
}

function sourceRow(panel, before, after, kind, left, right, hunkLines, source) {
  if (kind !== "added") hunkLines.base.push(source);
  if (kind !== "removed") hunkLines.revision.push(source);
  const removed = kind === "removed";
  const side = removed ? "base" : "revision";
  const number = removed ? left : right;
  const path = removed ? before : after;
  let control = "";
  let position;
  if (path && path !== "/dev/null") {
    const lines = hunkLines[side];
    const location = {path, side, line: number, blob: hunkLines.blobs[side], lines, offset: lines.length - 1};
    // Context defaults to the revision, but can also bound a range of removed lines.
    if (kind === "context" && before && before !== "/dev/null") {
      location.base = {path: before, side: "base", line: left, blob: hunkLines.blobs.base,
        lines: hunkLines.base, offset: hunkLines.base.length - 1};
    }
    position = panel.locations.push(location) - 1;
    control = `<button type="button" data-review-line="${position}" aria-label="Review ${side} line ${number}"
      title="Review this line or drag to select a range">+</button>`;
  }
  return {kind, left, right, control, position, text: escapeHTML(source)};
}

function diffFile(lines, panel, lineCounts, clipped) {
  const header = lines[0];
  const file = {header, added: 0, removed: 0};
  const headers = [];
  const metadata = [];
  let before;
  let after;
  let oldLine;
  let newLine;
  let hunkLines;
  let blobs = {};
  const rows = [];
  let hunkStart;
  function addGap(end, trailing = false) {
    const right = newLine ?? 1;
    if (!lineCounts?.[blobs.revision] || end <= right) return;
    const gap = {id: panel.gaps.length, blobs, before, after, left: oldLine ?? 1, right, count: end - right,
      up: !trailing, down: Boolean(hunkLines), rows};
    panel.gaps.push(gap);
    rows.push(gap);
    return gap;
  }
  function finishHunk() {
    if (!hunkLines) return;
    const base = highlightLines(before, hunkLines.base);
    const revision = highlightLines(after, hunkLines.revision);
    let left = 0;
    let right = 0;
    for (const row of rows.slice(hunkStart)) {
      if (!row.kind) continue;
      if (row.left !== "") row.baseText = base?.[left++] ?? row.text;
      if (row.right !== "") row.text = revision?.[right++] ?? row.text;
      else row.text = row.baseText;
    }
  }
  for (const line of lines) {
    const hunk = line.match(/^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/);
    if (hunk) {
      finishHunk();
      // An empty side of a zero-context hunk names the line before the change.
      const next = Number(hunk[3]) + (hunk[4] === "0" ? 1 : 0);
      const gap = addGap(next);
      const heading = `<div class="hunk">${escapeHTML(line)}</div>`;
      // When two hunks meet, their separator disappears with the last hidden lines.
      if (gap && hunkLines) gap.heading = heading;
      else rows.push(heading);
      oldLine = Number(hunk[1]) + (hunk[2] === "0" ? 1 : 0);
      newLine = next;
      hunkLines = {base: [], revision: [], blobs};
      hunkStart = rows.length;
      continue;
    }
    if (oldLine === undefined) {
      // Git's full index identifies both blobs, including binary changes. Keep paths and modes too.
      metadata.push(line);
      const index = line.match(/^index ([0-9a-f]+)\.\.([0-9a-f]+)(?: |$)/);
      if (index) blobs = {base: index[1], revision: index[2]};
      if (line.startsWith("--- ")) before = diffPath(line);
      else if (line.startsWith("+++ ")) after = diffPath(line);
      else if (line.startsWith("rename from ")) before = line.slice(12);
      else if (line.startsWith("rename to ")) after = line.slice(10);
      if (/^(diff --git |index |--- |\+\+\+ )/.test(line)) {
        headers.push(line);
        continue;
      }
    } else if (line === "" || ["+", "-", " "].includes(line[0])) {
      // Git can omit the leading space on empty context lines (diff.suppressBlankEmpty).
      const added = line[0] === "+";
      const removed = line[0] === "-";
      if (added) file.added++;
      if (removed) file.removed++;
      const left = added ? "" : oldLine++;
      const right = removed ? "" : newLine++;
      // Rows already supply the line break. A CR left by splitting on LF becomes another newline in HTML.
      const source = line.slice(1).replace(/\r$/, "");
      let kind = "context";
      if (added) kind = "added";
      if (removed) kind = "removed";
      rows.push(sourceRow(panel, before, after, kind, left, right, hunkLines, source));
      continue;
    }
    const meta = `<div class="diff-meta">${escapeHTML(line)}</div>`;
    // Keep Git's no-newline annotation with its line when pairing replacements.
    if (line.startsWith("\\ ") && rows.at(-1)?.kind) rows.at(-1).note = meta;
    else rows.push(meta);
  }
  finishHunk();
  if (hunkLines && !clipped) addGap(lineCounts?.[blobs.revision] + 1, true);
  const fallback = header.replace(/^diff --git a\/(.*) b\/\1$/, "$1");
  file.name = after && after !== "/dev/null" ? after : before || fallback;
  if (before && after && before !== after && before !== "/dev/null" && after !== "/dev/null") {
    file.name = `${before} → ${after}`;
  }
  file.rows = rows;
  file.headers = headers.join("\n");
  file.version = metadata.join("\n");
  if (clipped) {
    file.extent = [lines.length, lines.at(-1).length];
    file.hasHunk = Boolean(hunkLines);
  }
  return file;
}

function diffRow({kind, left, right, control, position, text, baseText, note = ""}, side) {
  if (side === "base" && baseText !== undefined) text = baseText;
  const gutter = number => `<span class="gutter">${number}</span>`;
  let numbers = "";
  if (side !== "revision") numbers += gutter(left);
  if (side !== "base") numbers += gutter(right);
  // Unchanged lines have one review action, on the revision as in unified view.
  if (side === "base" && kind === "context" && control) control = `<span data-base-line="${position}" tabindex="-1"></span>`;
  return `<div class="diff-row ${kind}">${numbers}<span class="line-action">${control}</span><span class="${kind}">${text}</span>${note}</div>`;
}

const contextStep = 30;

function diffSeparator(gap) {
  if (typeof gap === "string") return gap;
  const button = (direction, label) => `<button type="button" data-expand-gap="${gap.id}"
    data-direction="${direction}"${gap.loading ? " disabled" : ""}>${label}</button>`;
  let controls = "";
  if (gap.count <= contextStep) {
    controls = button(gap.down ? "down" : "up", "Show lines");
  } else {
    if (gap.down) controls += button("down", `↓ Show ${contextStep} below`);
    if (gap.up) controls += button("up", `↑ Show ${contextStep} above`);
  }
  return `<div id="diff-gap-${gap.id}"><div class="diff-gap">${controls}
    <span role="status">${gap.loading ? "Loading…" : `${gap.count} unchanged line${gap.count === 1 ? "" : "s"} hidden`}</span>
    ${gap.error ? `<span class="error" role="alert">${escapeHTML(gap.error)}</span>` : ""}</div>${gap.heading ?? ""}</div>`;
}

async function expandGap(panel, gap, direction) {
  if (gap.loading || !gap.count) return;
  const count = Math.min(contextStep, gap.count);
  const offset = direction === "up" ? gap.count - count : 0;
  const context = {blob: gap.blobs.revision, start: gap.right + offset, count};
  const selector = `#diff-gap-${gap.id}`;
  gap.loading = true;
  gap.error = "";
  $(selector).outerHTML = diffSeparator(gap);
  let lines;
  try {
    const {task, base, revision} = panel;
    ({lines} = await api("task-diff", {task, base, revision, context}));
    if (lines?.length !== count) throw new Error("Missing lines. Refresh the comparison.");
  } catch (error) {
    gap.error = error.message;
  }
  if (panel !== taskDiff) return;
  gap.loading = false;
  // The layout or scope may have changed during the fetch. Only replace the
  // gap, keeping existing review markers and any open editor mounted.
  const target = $(selector);
  if (gap.error) {
    if (target) target.outerHTML = diffSeparator(gap);
    return;
  }
  const hunk = {base: [], revision: [], blobs: gap.blobs};
  const highlighted = highlightLines(gap.after, lines);
  const added = lines.map((source, index) => {
    const row = sourceRow(panel, gap.before, gap.after, "context", gap.left + offset + index,
      context.start + index, hunk, source);
    if (highlighted) row.text = highlighted[index];
    return row;
  });
  gap.count -= count;
  if (direction === "down") {
    gap.left += count;
    gap.right += count;
  }
  const index = gap.rows.indexOf(gap);
  if (gap.count) added.splice(direction === "up" ? 0 : added.length, 0, gap);
  gap.rows.splice(index, 1, ...added);
  if (target) {
    target.outerHTML = diffRows(added);
    panel.noteVersion = null;
    paintReviewNotes(view.detail);
  }
}

function diffRows(rows) {
  if (diffLayout === "unified") return rows.map(row => row.kind ? diffRow(row) : diffSeparator(row)).join("");

  // Keep each side contiguous in the DOM so copying multiple lines stays on that side.
  const parts = [];
  const base = [];
  const revision = [];
  function flush() {
    if (!base.length && !revision.length) return;
    parts.push(`<div class="diff-split"><div class="base">${base.join("")}</div><div class="revision">${revision.join("")}</div></div>`);
    base.length = 0;
    revision.length = 0;
  }
  for (const row of rows) {
    if (!row.kind) {
      flush();
      parts.push(diffSeparator(row));
      continue;
    }
    if (row.kind === "context") {
      // Pair changes in order, then resume both sides at the same context line.
      while (base.length < revision.length) base.push("<div></div>");
      while (revision.length < base.length) revision.push("<div></div>");
    }
    if (row.left !== "") base.push(diffRow(row, "base"));
    if (row.right !== "") revision.push(diffRow(row, "revision"));
  }
  flush();
  return parts.join("");
}

function diffStats({added, removed}) {
  return `<span class="diff-stats"><span>+${added}</span> <span>−${removed}</span></span>`;
}

function viewedFileKey(prefix, header, version) {
  // An unquoted " b/" in either path makes the diff header ambiguous. Git lists each path separately.
  const paths = version.match(/\n(?:rename|copy) (?:from|to) [^\n]*/g);
  if (paths) return prefix + header + paths.join("");
  // Git can split a type change into a deletion and an addition with the same header.
  // Binary and empty deletions may have no +++ line.
  const deleted = version.includes("\ndeleted file mode ") || version.includes("\n+++ /dev/null");
  return prefix + header + (deleted ? "\ndeleted" : "");
}

function reconcileViewedFiles({viewScope, base, revision, submission}, files, complete) {
  // Conflict resolution advances the base. Complete marks follow the file's own Git comparison.
  const prefix = "zavod.viewed." + JSON.stringify(viewScope);
  const legacy = "zavod.viewed." + JSON.stringify([...viewScope, base]);
  // Both limits stop at the first clipped section. Its header alone may alias a complete file.
  const previewKey = prefix + "\npreview";
  let preview;
  for (const [index, file] of files.entries()) {
    if (file.clipped) {
      const version = JSON.stringify([base, revision, submission, index, file.version, ...file.extent]);
      file.mark = {key: previewKey, version, viewed: false};
      preview = file;
    } else {
      file.mark = {key: viewedFileKey(prefix, file.header, file.version), version: file.version, viewed: false};
    }
  }

  const present = new Set(files.map(file => file.mark.key));
  // Older previews had no section position. Only import one with complete metadata and a unique header.
  const identifiable = preview?.hasHunk &&
    !files.some(file => file !== preview && file.header === preview.header);
  try {
    const migrations = [];
    for (const key of Object.keys(localStorage)) {
      const fromLegacy = key.startsWith(legacy);
      if (!fromLegacy && !key.startsWith(prefix)) continue;
      if (complete && !files.length) {
        localStorage.removeItem(key);
        continue;
      }
      if (!fromLegacy && !present.has(key) && (complete || key === previewKey)) {
        localStorage.removeItem(key);
        continue;
      }
      const saved = localStorage.getItem(key);
      if (!saved) continue;
      if (saved.includes("\npartial ")) {
        const comparison = fromLegacy ? revision : `${base} ${revision}`;
        if (identifiable && saved === `${preview.version}\npartial ${comparison} ${preview.extent.join(" ")}` &&
            localStorage.getItem(previewKey) === null) {
          localStorage.setItem(previewKey, preview.mark.version);
        }
        localStorage.removeItem(key);
      } else if (fromLegacy) {
        migrations.push({key, saved, current: viewedFileKey(prefix, key.slice(legacy.length), saved)});
      }
    }
    // A historical partial value may have occupied the destination before the scan.
    for (const {key, saved, current} of migrations) {
      if ((!complete || present.has(current)) && localStorage.getItem(current) === null) {
        localStorage.setItem(current, saved);
      }
      localStorage.removeItem(key);
    }
  } catch { /* The diff remains usable when browser storage is blocked. */ }

  for (const {mark} of files) {
    try {
      const saved = localStorage.getItem(mark.key);
      mark.viewed = saved === mark.version;
      if (saved && !mark.viewed) localStorage.removeItem(mark.key);
    } catch { /* The diff remains usable when browser storage is blocked. */ }
  }
}

function changedFiles(files, viewFiles, expanded) {
  const folders = [];
  for (const [index, file] of files.entries()) {
    // Keep rename pairs intact. Git's quoted paths are display strings, not paths to resolve.
    const split = file.name.includes(" → ") ? -1 : file.name.lastIndexOf("/");
    const folder = file.name.slice(0, split + 1);
    if (folders.at(-1)?.[0] !== folder) folders.push([folder, []]);
    const name = escapeHTML(file.name.slice(split + 1));
    folders.at(-1)[1].push(`<button type="button" data-jump-file="${index}" title="${escapeHTML(file.name)}">
      <span class="file-mark"${viewFiles[index].viewed ? "" : " hidden"}>${reviewIcon("reviewer")}<span class="sr-only">Viewed</span></span>
      <span>${name}</span></button>`);
  }
  const tree = folders.map(([folder, rows]) => folder
    ? `<details open><summary>${escapeHTML(folder)}</summary>${rows.join("")}</details>`
    : rows.join("")).join("");
  return `<nav class="changed-files" id="changed-files" aria-label="Changed files"${expanded ? "" : " hidden"}>
    <input type="search" id="filter-files" aria-label="Filter changed files" placeholder="Filter files…">
    <div class="file-list">${tree}<p class="hint" role="status" hidden>No matching files</p></div>
  </nav>`;
}

function filterChangedFiles(input) {
  const query = input.value.trim().toLowerCase();
  const tree = input.closest(".changed-files");
  let matches = 0;
  for (const button of tree.querySelectorAll("[data-jump-file]")) {
    button.hidden = !taskDiff.files[button.dataset.jumpFile].name.toLowerCase().includes(query);
    if (!button.hidden) matches++;
  }
  for (const folder of tree.querySelectorAll("details")) {
    folder.hidden = !folder.querySelector("button:not([hidden])");
    if (query && !folder.hidden) folder.open = true;
  }
  tree.querySelector(".hint").hidden = matches > 0;
}

function jumpToFile(index) {
  const file = $(`#diff-file-${Number(index)}`);
  file.open = true;
  file.querySelector("summary").focus({preventScroll: true});
  file.scrollIntoView({block: "start"});
}

function viewedProgress(panel) {
  const count = panel.viewFiles.filter(file => file.viewed).length;
  const total = panel.viewFiles.length;
  if (!total) return "";
  const unit = panel.unclassified ? "sections" : "files";
  return `<progress value="${count}" max="${total}" aria-label="Viewed ${unit}"></progress>
    ${count} of ${total} ${panel.partial ? "shown " : ""}viewed`;
}

function prepareDiff(result, panel) {
  const groups = [];
  let remaining = 10000;
  if (result.files) {
    for (const {diff, kind, clipped} of result.files) {
      if (!remaining) break;
      const lines = diff.replace(/\n$/, "").split("\n", remaining + 1);
      groups.push({kind, lines: lines.slice(0, remaining), clipped: clipped || lines.length > remaining});
      remaining -= groups.at(-1).lines.length;
    }
  } else if (result.diff) {
    // Older servers and comparisons for which Git's sections could not be matched.
    const lines = result.diff.replace(/\n$/, "").split("\n", remaining + 1);
    for (const line of lines.slice(0, remaining)) {
      if (!groups.length || line.startsWith("diff --git ")) groups.push({lines: []});
      groups.at(-1).lines.push(line);
    }
    // Keep the partial-diff warning, but a following Git header proves this section ended in full.
    const last = groups.at(-1);
    last.moreSections = lines[remaining]?.startsWith("diff --git ");
    last.clipped = !last.moreSections && (result.truncated || lines.length > remaining);
  }
  panel.totals = result.totals;
  panel.unclassified = result.unclassified;
  panel.allFiles = groups.map(({lines, kind, clipped, moreSections}) => {
    const file = diffFile(lines, panel, result.line_counts, clipped);
    return {...file, kind, clipped, partial: clipped || moreSections};
  });
  const complete = !result.truncated && !panel.allFiles.at(-1)?.partial &&
    (!result.files || groups.length === result.files.length);
  if (result.files || typeof result.diff === "string") reconcileViewedFiles(panel, panel.allFiles, complete);
}

function diffScopes(panel) {
  return `<div class="diff-scopes" role="group" aria-label="Files to review">
    ${[["all", "All changes"], ["production", "Production only"]].map(([scope, name]) => {
      const stats = panel.totals[scope];
      const summary = `<strong>${name}</strong> <span>${stats.files} ${stats.files === 1 ? "file" : "files"}</span> ${diffStats(stats)}`;
      if (panel.unclassified) return `<div>${summary}</div>`;
      return `<button type="button" data-action="diff-${scope}" aria-pressed="${scope === panel.scope}">${summary}</button>`;
    }).join("")}</div>`;
}

function diffMarkup(panel) {
  if (!panel.allFiles.length) return '<p class="hint">No committed changes.</p>';
  const files = panel.scope === "production"
    ? panel.allFiles.filter(file => file.kind === "production") : panel.allFiles;
  panel.files = files;
  panel.viewFiles = files.map(file => file.mark);
  const fileCount = panel.totals?.[panel.scope].files ?? files.length;
  panel.partial = files.some(file => file.partial) || (!panel.unclassified && files.length < fileCount);
  const {partial, locations, viewFiles} = panel;
  const totals = {added: 0, removed: 0};
  const warning = "Counts may be incomplete";
  const options = [];
  const sections = files.map((file, index) => {
    totals.added += file.added;
    totals.removed += file.removed;
    const {mark: {viewed}} = file;
    const category = {test: "Test", test_support: "Test support"}[file.kind];
    const name = escapeHTML(file.name);
    const option = `<option value="${index}">${name} (+${file.added} −${file.removed}${file.partial ? " shown" : ""})</option>`;
    // Keep the warning visible for long paths and the filename first for keyboard lookup.
    options.push(file.partial ? `<optgroup label="${warning}">${option}</optgroup>` : option);
    return `<details class="diff-file" id="diff-file-${index}"${viewed ? "" : " open"}>
      <summary title="${escapeHTML(file.headers)}"><span class="mono">${name}</span>
        ${category ? badge("test-file", category) : ""}${file.partial ? badge("partial", warning) : ""}${diffStats(file)}
        <label class="check"><input type="checkbox" data-viewed="${index}" aria-label="Viewed ${name}"${viewed ? " checked" : ""}>Viewed</label>
      </summary>
      <div class="task-diff">${diffRows(file.rows)}</div></details>`;
  });
  panel.tools = "";
  if (!files.length) return '<p class="hint">No production changes. All changed files are tests or test support.</p>';
  const expanded = $(".task-main").clientWidth >= 820;
  const unit = panel.unclassified ? "section" : "file";
  panel.tools = `<button type="button" data-action="toggle-files" aria-controls="changed-files" aria-expanded="${expanded}">
        ${reviewIcon("queue")} <strong>${files.length} ${unit}${files.length === 1 ? "" : "s"}${partial ? " shown" : ""}</strong></button>
      ${panel.totals ? "" : diffStats(totals)}
      <select id="diff-layout" aria-label="Diff view">
        <option value="unified">Unified</option><option value="split"${diffLayout === "split" ? " selected" : ""}>Split</option>
      </select>`;
  return `${panel.unclassified ? '<p class="hint">Patch sections could not be matched to files. Showing the original Git diff without filtering.</p>' : ""}
    ${partial ? '<p class="hint">Showing a partial diff. Use Git to inspect the full comparison.</p>' : ""}
    <div class="diff-workspace">
      ${changedFiles(files, viewFiles, expanded)}
      <div class="diff-files">
        <div class="file-actions">
          <select id="diff-jump" aria-label="Jump to file"><option value="">Jump to file…</option>${options.join("")}</select>
          ${locations.length ? '<span class="meta">Click + to comment or drag across lines on one side of a hunk.</span>' : ""}
          ${action("collapse-files", "Collapse all")}${action("expand-files", "Expand all")}
        </div>
        ${sections.join("")}
      </div>
    </div>`;
}

function comparisonKey({id, repository, base, revision}) {
  return JSON.stringify([view.version.split("-")[0], id, repository, base, revision]);
}

function committedChanges(task) {
  const {id, repository, base, revision} = task;
  const viewScope = [view.config.instance, repository, id];
  if (!base || !revision || (base === revision && !reviewTarget(task))) {
    taskDiff = null;
    if (base && base === revision) reconcileViewedFiles({viewScope, base}, [], true);
    return '<p class="hint">No committed changes yet.</p>';
  }
  if (!view.repositories.includes(repository)) return '<p class="hint">Add the repository again to view changes.</p>';
  const key = comparisonKey(task);
  const submission = task.author_report?.turn;
  if (taskDiff?.key !== key || (!taskDiff.redraw && taskDiff.submission !== submission)) {
    const panel = {key, submission, task: id, base, revision, viewScope, locations: [], gaps: [], scope: "all",
      html: '<p class="meta" role="status">Loading changes…</p>'};
    taskDiff = panel;
    api("task-diff", {task: id, base, revision, structured: true})
      .then(result => {
        if (taskDiff !== panel) return;
        panel.hosted = result.hosted;
        prepareDiff(result, panel);
        panel.html = null;
      })
      .catch(error => {
        panel.html = `<p class="error" role="alert">${escapeHTML(error.message)}</p>${action("retry-diff", "Retry")}`;
      })
      .finally(() => { if (taskDiff === panel) paint(); });
  }
  return taskDiff.html ?? diffMarkup(taskDiff);
}

function reviewTarget(task) {
  const {id, base, revision, delivery_version} = task;
  if (!view.repositories.includes(task.repository)) return null;
  if (task.state === "delivered" && !task.auto_merge && Number.isSafeInteger(delivery_version)) {
    return {task: id, base, revision, delivery_version};
  }
  if (task.state !== "active") return null;
  const job = task.turns.find(turn => turn.stage === "human_code_review" && turn.status === "waiting_input")?.id;
  if (!job && (task.human_code_review || !base || base === revision)) return null;
  return {task: id, base, revision, job};
}

function reviewKey(task) {
  return "zavod.review." + JSON.stringify([view.config.instance, task.repository, task.id]);
}

function sameReview(saved, target) {
  return target && saved.task === target.task && saved.base === target.base &&
    saved.revision === target.revision && saved.job === target.job && saved.delivery_version === target.delivery_version;
}

function reviewEditorVersion(target) {
  if (target?.delivery_version !== undefined) return ["delivery", target.delivery_version];
  return target?.job;
}

function reviewDraft(task) {
  const key = reviewKey(task);
  const target = reviewTarget(task);
  const saved = JSON.parse(sessionStorage.getItem(key) ?? "null");
  const stale = saved && !sameReview(saved, target);
  return {key, target, stale, comments: saved?.comments ?? []};
}

function commentActions(index, editable = true) {
  return `<span>${editable ? `<button type="button" data-edit-comment="${index}">Edit</button>` : ""}
    <button type="button" data-remove-comment="${index}">Remove</button></span>`;
}

function commentSource(source) {
  if (!source) return "";
  const label = escapeHTML(source.label);
  if (!source.url.startsWith("https://")) return label;
  return `<a class="meta" target="_blank" rel="noopener noreferrer" href="${escapeHTML(source.url)}">${label}</a>`;
}

function reviewComments(comments, removable, editable = true) {
  return comments.map(({path, side, line, end_line, message, general, source}, index) => {
    const range = end_line ? `${line}–${end_line}` : line;
    const location = general ? "General" : `${path}:${range} · ${side}`;
    return `<article class="entry"><div class="item-head">
      <strong class="mono">${escapeHTML(location)}</strong>
      ${removable ? commentActions(index, editable) : ""}
      </div>${commentSource(source)}<p class="prose">${escapeHTML(message)}</p></article>`;
  }).join("");
}

function reviewMarker(index, side) {
  // A range of deletions can end on context, whose + normally targets the revision.
  const baseContext = side === "base" && taskDiff.locations[index].base && diffLayout === "split";
  const attribute = baseContext ? "data-base-line" : "data-review-line";
  return $("#content").querySelector(`[${attribute}="${index}"]`);
}

function paintReviewNotes(task) {
  const {comments, stale} = reviewDraft(task);
  const version = JSON.stringify([diffLayout, stale, comments]);
  if (taskDiff.noteVersion === version) return;
  taskDiff.noteVersion = version;
  for (const note of document.querySelectorAll(".review-note")) note.remove();
  if (stale) return;
  for (const [index, comment] of comments.entries()) {
    if (comment.general) continue;
    const {path, side, line, end_line: end, message} = comment;
    const position = taskDiff.locations.findIndex(location => {
      const source = side === "base" && location.base ? location.base : location;
      return source.path === path && source.side === side && source.line === (end ?? line);
    });
    if (position === -1) continue;
    const row = reviewMarker(position, side)?.closest(".diff-row");
    const range = end ? `${line}–${end}` : line;
    row?.insertAdjacentHTML("beforeend", `<aside class="review-note">
      <div class="item-head"><strong>Pending · ${escapeHTML(side)} ${escapeHTML(range)}</strong>
        ${commentActions(index)}</div>${commentSource(comment.source)}
      <p class="prose">${escapeHTML(message)}</p></aside>`);
  }
}

function reviewControls(task) {
  const {key, target, stale, comments} = reviewDraft(task);
  if (pendingReviews.has(key)) return '<p role="status">Submitting review…</p>';
  if (stale) return `<details class="review-popover" id="pending-review" data-popup>
    <summary class="error">${comments.length} outdated</summary>
    <div><p>These pending comments belong to an earlier review. Remove them before starting another.</p>
    ${reviewComments(comments, true, false)}</div></details>`;
  if (!target) return "";
  return `<button type="button" class="primary" data-action="review-code" aria-label="Submit review (${comments.length})">Submit review</button>
    ${taskDiff?.hosted ? action("import-comments", "Import PR comments") : ""}
    ${comments.length ? `<details class="review-popover" id="pending-review" data-popup>
      <summary>${comments.length} pending</summary>
      <div><h3>Pending in this tab</h3>${reviewComments(comments, true)}</div></details>` : ""}`;
}

function issueTitle(issue) {
  const number = `#${issue.id}`;
  if (issue.scope === "design") return `Design issue ${number}`;
  if (issue.scope === "code") return `Code issue ${number}`;
  return `Issue ${number}`;
}

function reviewContext(task) {
  const blockers = (task.issues ?? []).filter(issue => issue.state === "open");
  const count = blockers.length;
  const messages = view.thread.filter(message => message.speaker !== "scheduler").slice(-3).reverse();
  return `<details class="review-popover" id="review-context" data-popup>
    <summary>${reviewIcon("panel")} Context ${count ? badge("blocked", `${count} open`) : ""}</summary>
    <div>
      <section><h3>Open issues · ${count}</h3>
        ${blockers.map(issue => `<p class="prose"><strong>${escapeHTML(issueTitle(issue))}</strong> ${escapeHTML(issue.body)}</p>`).join("")}
        ${count ? '<button data-tab="issues" data-all-issues>Manage issues</button>' : ""}</section>
      ${authorChecks(task)}
      <section><h3>Recent discussion</h3>
        ${messages.map(message => `<button class="preview-message" data-tab="activity" data-message="${escapeHTML(message.id)}">
          <strong>${escapeHTML(label(message.speaker))}</strong> <span class="prose">${escapeHTML(message.body)}</span></button>`).join("")}
        <button data-tab="activity" data-all-activity>All activity</button></section>
    </div></details>`;
}

function reviewStatus(task) {
  const target = reviewTarget(task);
  if (!target) return "";
  if (target.delivery_version !== undefined) return "Delivered for manual merge.";
  return target.job ? "Waiting for your review. Approval starts automated review." : "Automated work continues while you review.";
}

function refreshReview(task, content) {
  const status = content.querySelector(".review-status");
  if (status) status.textContent = reviewStatus(task);
  for (const [name, render] of [["draft", reviewControls], ["context", reviewContext]]) {
    const region = content.querySelector(`.review-${name}`);
    if (!region) continue;
    const html = render(task);
    if (taskDiff[name] === html) continue;
    taskDiff[name] = html;
    const scrollTop = region.querySelector("details[open] > div")?.scrollTop;
    const focused = region.contains(document.activeElement);
    region.innerHTML = html;
    const current = region.querySelector("details");
    if (scrollTop !== undefined && current) {
      current.open = true;
      current.querySelector("div").scrollTop = scrollTop;
    }
    if (focused) region.querySelector("summary, button")?.focus({preventScroll: true});
  }
}

function codeReview(task) {
  if (task.state === "draft") return '<p class="hint">Submit the task to see the branch diff.</p>';
  const changes = committedChanges(task);
  const tools = taskDiff?.tools;
  const ready = tools !== undefined;
  const {base, revision} = task;
  const controls = reviewControls(task);
  if (ready) {
    taskDiff.draft = controls;
    taskDiff.context = reviewContext(task);
  }
  return `<section class="branch-diff">
    <div class="diff-heading"><h3>Branch diff ${task.branch ? `<code>${escapeHTML(task.branch)}</code>` : ""}</h3>
      ${taskDiff ? `<span class="mono" title="${escapeHTML(base)} → ${escapeHTML(revision)}">${escapeHTML(base.slice(0, 12))} → ${escapeHTML(revision.slice(0, 12))}</span>` : ""}
      <span class="review-status meta">${reviewStatus(task)}</span>
    </div>
    ${ready && taskDiff.totals ? diffScopes(taskDiff) : ""}
    <div class="${ready ? "diff-tools" : "diff-options"}">
      ${tools ?? ""}
      ${ready ? `<span class="diff-progress" role="status">${viewedProgress(taskDiff)}</span>
        <div class="review-context">${taskDiff.context}</div>` : ""}
      <div class="review-draft">${controls}</div>
    </div>
    ${changes}
  </section>`;
}

function issues(entries) {
  if (!entries.length) return '<p class="hint">No issues recorded.</p>';
  const messages = new Map(view.thread.map(message => [message.id, message]));
  let html = "";
  for (const issue of entries) {
    const decision = messages.get(issue.decision_message);
    let attribution = `Opened by ${escapeHTML(issue.opener)}`;
    if (decision) attribution += ` · ${escapeHTML(label(issue.state))} by ${escapeHTML(decision.speaker)}`;
    html += `<article class="entry"><div class="item-head"><strong>${escapeHTML(issueTitle(issue))}</strong>${badge(issue.state)}</div>
      <p>${escapeHTML(issue.body)}</p><span class="meta">${attribution}</span>`;
    if (issue.state === "open") {
      html += `<div class="actions"><button data-issue="${issue.id}" data-decision="resolve">Resolve</button>`;
      if (issue.opener === "user") html += `<button data-issue="${issue.id}" data-decision="dismiss">Dismiss</button>`;
      html += "</div>";
    } else if (decision) {
      if (decision.speaker === "user") html += `<p>${escapeHTML(decision.body)}</p>`;
      const link = decision.job ? `View review from turn #${escapeHTML(decision.job)}` : "View decision in Activity";
      html += `<div class="actions"><button data-tab="activity" data-message="${escapeHTML(decision.id)}">${link}</button></div>`;
    } else {
      html += '<div class="actions"><button data-tab="activity" data-all-activity>View activity</button></div>';
    }
    html += "</article>";
  }
  return html;
}

function retryCheckbox(id, title, {selected, pending}) {
  const checked = selected.has(id) ? " checked" : "";
  const disabled = pending ? " disabled" : "";
  return `<label class="check turn-choice"><input type="checkbox" data-select-turn="${id}"
    aria-label="Select turn #${id} for retry"${checked}${disabled}>${title}</label>`;
}

function mergeRetryNotice(turn) {
  if (turn.stage !== "auto_merge" || turn.status !== "queued" || !Number.isFinite(turn.retry_at)) return "";
  const retry = new Date(turn.retry_at * 1000);
  if (!(retry.getTime() > Date.now())) return "";
  const time = `<time datetime="${retry.toISOString()}">${escapeHTML(retry.toLocaleString())}</time>`;
  const reason = turn.error ? `<p>${escapeHTML(turn.error)}</p>` : "";
  return `<div class="merge-retry"><p><strong>Earliest automatic retry</strong> · ${time}</p>${reason}</div>`;
}

// A paused queue can outlast the deadline without a new snapshot. Leave focus and disclosures intact.
function expireMergeRetries() {
  if (mergeRetryTimer) clearTimeout(mergeRetryTimer);
  let next = Infinity;
  const now = Date.now();
  for (const time of document.querySelectorAll(".merge-retry time")) {
    const deadline = Date.parse(time.dateTime);
    if (deadline <= now) time.closest(".merge-retry").remove();
    else next = Math.min(next, deadline);
  }
  // Browser timers accept a signed 32-bit delay in milliseconds.
  if (next < Infinity) mergeRetryTimer = setTimeout(expireMergeRetries, Math.min(next - now, 2_147_483_647));
}

function turnList(turns, options) {
  if (!turns.length) return '<p class="hint">No turns scheduled.</p>';
  return turns.map(turn => turnEntry(turn, options)).join("");
}

function turnEntry(turn, {retries, compact = false, inline = false} = {}) {
  const refs = inline ? [] : [`Turn #${escapeHTML(turn.id)}`];
  if (turn.attempts && (inline || compact && turn.status === "failed")) refs.push(`Attempt ${escapeHTML(turn.attempts)}`);
  if (turn.task && !compact && !inline) {
    refs.push(`<a data-task-link="turn-${escapeHTML(turn.id)}" href="${escapeHTML(taskUrl(turn.task, "activity", "turns"))}">Task #${escapeHTML(turn.task)}</a>`);
  }
  const status = turn.outcome === "skipped" ? "skipped" : turn.status;
  if (!compact && !inline) refs.push(...[repoName(turn.repository), turn.revision?.slice(0, 12),
    turn.outcome && turn.outcome !== status && label(turn.outcome)]
    .filter(Boolean).map(escapeHTML));
  let title = `<strong>${escapeHTML(label(turn.stage))}</strong>`;
  const selectedAttempt = retries?.selected.get(turn.id);
  if (retries && !turn.investigation && (turn.status === "failed" || selectedAttempt !== undefined)) {
    title = retryCheckbox(turn.id, title, retries);
  }
  if (turn.investigation && page !== "prorab") {
    refs.push(`<button type="button" id="turn-history-${turn.id}" data-prorab-repo="${escapeHTML(turn.repository)}"
      data-investigation="${turn.investigation}">Investigation #${turn.investigation}</button>`);
  }
  const heading = inline ? "" : badge(status) + " " + title;
  let html = `<article class="entry" id="turn-${turn.id}">`;
  if (heading || refs.length) html += `<div class="turn-heading">${heading}<span class="meta">${refs.join(" · ")}</span></div>`;
  if (!compact) html += modelDetails(turn.model_info);
  if (selectedAttempt !== undefined && selectedAttempt !== turn.attempts) {
    html += `<p class="hint" data-retry-attempt>Selected attempt ${selectedAttempt}. Current attempt ${turn.attempts}.</p>`;
  }
  if (turn.status === "waiting_input" && turn.stage === "human_design_review") {
    const id = escapeHTML(turn.id);
    html += `<p class="meta">Design proposal in message #${escapeHTML(turn.request_message)}</p>
      <p class="prose">${escapeHTML(turn.proposal?.replace(/^\[(submit|propose_design)\] /, ""))}</p>
      <div class="actions">
        <button type="button" class="primary" data-review-design="${id}" data-design-decision="approve">Approve design</button>
        <button type="button" data-review-design="${id}" data-design-decision="changes">Request design changes</button>
      </div>`;
  } else if (turn.status === "waiting_input" && turn.stage === "human_code_review") {
    html += `<a data-task-link="review-${turn.id}" href="${escapeHTML(taskUrl(turn.task, "code_review"))}">Review code</a>`;
  } else if (turn.status === "waiting_input") {
    const {question, options} = turn.input_request ?? {options: []};
    if (question) html += `<p class="turn-question">${escapeHTML(question)}</p>`;
    const choices = options.map((option, index) =>
      `<button type="button" data-answer="${turn.id}" data-choice="${index}">${escapeHTML(option)}</button>`).join("");
    html += `<div class="input-answers" role="group" aria-label="Answer the agent"
      data-answer-task="${turn.task}" data-attempt="${turn.attempts}">
      ${choices ? `<div class="answer-options">${choices}</div>` : ""}
      <button type="button" data-answer="${turn.id}">Write a custom answer</button></div>`;
  }
  const previewError = (compact || inline) && turn.status === "failed";
  if (previewError && turn.error) {
    html += `<p class="error">${escapeHTML(turn.error.slice(0, 300))}${turn.error.length > 300 ? "…" : ""}</p>`;
  }
  if (turn.error && (!previewError || turn.error.length > 300)) {
    html += `<details><summary id="turn-error-${turn.id}">Error details</summary><p class="error">${escapeHTML(turn.error)}</p></details>`;
  }
  if (turn.status === "failed" && !turn.investigation) {
    const disabled = retries?.pending ? " disabled" : "";
    html += `<div class="actions"><button data-retry="${turn.id}" data-attempt="${turn.attempts}"${disabled}>Retry turn</button></div>`;
  } else if (turn.can_skip) {
    html += `<div class="actions"><button type="button" data-skip="${turn.id}">Skip</button></div>`;
  }
  const ydb = turn.cluster?.deployment === "ydb";
  if (turn.request) html += `<p${ydb ? ' class="mono"' : ""}>${escapeHTML(turn.request)}</p>`;
  if (turn.pass_condition) html += `<p class="meta">Pass condition · ${escapeHTML(turn.pass_condition)}</p>`;
  if (turn.cluster) {
    const needs = [ydb ? "YDB cluster" : "Legacy cluster",
      turn.cluster.min_hosts + "+ hosts", ...turn.cluster.labels];
    if (turn.cluster.slice) needs.push("Slice " + turn.cluster.slice);
    if (turn.assignment && turn.status !== "queued") {
      const {name, hosts, attempt} = turn.assignment;
      needs.push(name, `${hosts} ${hosts === 1 ? "host" : "hosts"}`, "attempt " + attempt);
    }
    html += `<p class="meta">${escapeHTML(needs.join(" · "))}</p>`;
  }
  if (turn.status === "queued" && !view.repositories.includes(turn.repository))
    html += '<p class="hint">Paused until the repository is added again.</p>';
  else if ((turn.waiting || turn.cluster) && turn.status === "queued") {
    html += `<p class="hint">${escapeHTML(turn.waiting || "Waiting for a cluster")}</p>`;
  } else if (turn.stage === "experiment" && turn.status === "queued") {
    const experimentInstructions = [];
    if (view.config.allow_local_builds === false) {
      experimentInstructions.push("Allow local builds and tests in Build Hosts.");
    }
    if (!view.build_slots) {
      experimentInstructions.push("Start the server with --build-slots to enable experiments.");
    }
    if (experimentInstructions.length) html += `<p class="hint">Waiting for a build slot. ${experimentInstructions.join(" ")}</p>`;
  }
  const build = turn.build || turn.assignment?.build;
  if (build) html += `<button id="turn-build-${turn.id}-${build}" data-page="builds">Build #${build}</button>`;
  html += mergeRetryNotice(turn);
  return html + "</article>";
}

function turnsPage() {
  if (turnRetries?.repository !== turnsRepository) {
    turnRetries = {repository: turnsRepository, selected: new Map(), pending: false, results: [], error: ""};
  }
  const {selected, pending, results, error} = turnRetries;
  const outcomes = {
    queued: "Queued", not_failed: "Skipped · no longer failed", turn_changed: "Skipped · turn changed since selection",
    not_found: "Skipped · turn no longer exists", outside_repository: "Skipped · outside the selected repository",
  };
  const feedback = results.length ? `<div data-retry-feedback tabindex="-1" role="status"><h3>Retry results</h3><ul>${results.map(result =>
    `<li>Turn #${escapeHTML(result.id)} · ${escapeHTML(outcomes[result.outcome] ?? result.outcome)}</li>`).join("")}</ul></div>` : "";
  const visible = new Set(view.jobs.map(turn => turn.id));
  const missing = [...selected.keys()].filter(id => !visible.has(id)).map(id =>
    retryCheckbox(id, `Turn #${id} is no longer listed`, turnRetries)).join("");
  let button = "";
  if (selected.size || view.jobs.some(turn => turn.status === "failed")) {
    button = `<button type="button" data-action="retry-selected"${selected.size ? "" : " disabled"}${pending ? ' aria-disabled="true"' : ""}>
      ${pending ? "Retrying…" : `Retry selected (${selected.size})`}</button>`;
  }
  const failure = error ? `<p class="error" data-retry-feedback tabindex="-1" role="alert">${escapeHTML(error)}</p>` : "";
  return `<section class="panel panel-pad">${feedback}${failure}
    ${missing}${orderedList("turns", view.jobs, turns => turnList(turns, {retries: turnRetries}), button)}</section>`;
}

async function retrySelectedTurns() {
  const state = turnRetries;
  if (page !== "turns" || $("#content").inert || !state?.selected.size || state.pending) return;
  // Retry exactly the attempts that were checked, even if a live update has replaced one.
  const jobs = [...state.selected].map(([id, attempt]) => ({id, attempt}));
  state.pending = true;
  state.error = "";
  state.results = [];
  paint();
  try {
    const {results} = await api("retry", {jobs, repo: state.repository || null});
    state.results = results;
    state.selected.clear();
  } catch (error) {
    state.error = error.message;
  } finally {
    state.pending = false;
    if (state === turnRetries) {
      const focusFeedback = document.activeElement?.dataset?.action === "retry-selected";
      paint();
      if (focusFeedback) $("[data-retry-feedback]")?.focus();
    }
  }
}

function taskTabs(task) {
  const tab = taskRoute.tab;
  const counts = {issues: task.issues?.length};
  const names = detailTabs.map(key =>
    `<button data-tab="${key}" aria-current="${tab === key}">${label(key)}${counts[key] ? ` <span class="count">${counts[key]}</span>` : ""}</button>`).join("");
  const toggle = !["code_review", "activity"].includes(tab) && !showDiscussionPanel() ? discussionToggle() : "";
  return names + toggle;
}

function detail(task) {
  if (!task && taskRoute) {
    if (taskRoute.id === null) return '<section class="blank"><h2>Invalid task link</h2><p class="hint">A task link needs a positive numeric ID.</p></section>';
    const hint = view.missing_task === taskRoute.id ? "No task with this ID exists in this workspace." :
      "Restart the Zavod server to open this task link.";
    return `<section class="blank"><h2>Task #${taskRoute.id} is unavailable</h2>
      <p class="hint">${hint}</p></section>`;
  }
  if (!task && !view.repositories.length) return `<section class="blank"><h2>Connect a repository</h2>
    <p class="hint">Add a Git checkout on the server to start drafting tasks.</p>${action("add-repo", "Add repository")}</section>`;
  if (!task) return `<section class="blank"><h2>Create a task</h2>
    <p class="hint">Describe the change and how the reviewer can tell it’s complete.</p></section>`;
  const tab = taskRoute.tab;
  let body;
  if (tab === "overview") body = overview(task);
  if (tab === "activity") body = activity(task);
  if (tab === "code_review") body = codeReview(task);
  if (tab === "issues") {
    const opener = taskRoute.opener || "";
    const findings = task.issues ?? [];
    const authors = new Set(findings.map(issue => issue.opener));
    const filter = `<select id="issue-opener" aria-label="Opened by">
      ${filterOptions([["", "All openers"], ...roleOptions(authors, opener)], opener)}</select>`;
    const selected = findings.filter(issue => !opener || issue.opener === opener);
    body = orderedList("issues", selected, issues, filter + (hasApprovedRevision(task) ? "" : action("issue", "Open issue")));
  }
  return `<nav class="tabs" aria-label="Task details">${taskTabs(task)}</nav>
    <div class="order-body">${body}</div>`;
}

function showDiscussionPanel() {
  return view.detail && ["overview", "issues"].includes(taskRoute.tab) && !discussionHidden;
}

function discussionToggle() {
  const title = showDiscussionPanel() ? "Hide discussion panel" : "Show discussion panel";
  return `<button type="button" class="review-control" data-action="toggle-discussion"
    aria-label="${title}" title="${title}">${reviewIcon("panel")}</button>`;
}

function discussionPreview() {
  // Keep the sidebar small. Activity groups all events, including scheduler messages, by turn.
  const messages = view.thread.filter(message => message.speaker !== "scheduler").slice(-12);
  return messages.map(message => {
    const {speaker, id, created, body} = message;
    const time = new Date(created.replace(" ", "T") + "Z").toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    const icon = ["user", "author", "reviewer"].includes(speaker) ? speaker : "chat";
    const text = speaker === "user" ? body :
      body.replace(/^\[(\w+)\] /, (prefix, outcome) => Object.hasOwn(outcomeLabels, outcome) ? "" : prefix);
    return `<button type="button" class="preview-message" data-action="open-discussion" data-message="${escapeHTML(id)}">
      <span class="message-heading"><span class="speaker ${icon}">${reviewIcon(icon)}</span>
        <strong>${speaker === "user" ? "You" : escapeHTML(label(speaker))}</strong>
        <time title="${escapeHTML(messageTime(message))}">${escapeHTML(time)}</time></span>
      <span class="message-text">${escapeHTML(text.length > 600 ? text.slice(0, 600) + "…" : text)}</span></button>`;
  }).join("") || '<p class="hint">No messages yet.</p>';
}

function waitingQuestions(task) {
  return task.turns.filter(turn => turn.status === "waiting_input" &&
    !["human_design_review", "human_code_review"].includes(turn.stage)).map(({id, attempts}) => ({id, attempts}));
}

function replyHint(task) {
  const waiting = waitingQuestions(task);
  if (!waiting.length) return view.repositories.includes(task.repository)
    ? "The helper will reply." : "The helper will reply when the repository is added again.";
  if (waiting.length === 1) return `Sending resumes turn #${waiting[0].id}.`;
  return `Sending resumes all ${waiting.length} turns waiting for answers.`;
}

function discussionPanel(task) {
  const draft = replyDrafts.get(task.id);
  return `<aside class="discussion-panel" data-discussion-task="${task.id}" aria-label="Recent discussion">
    <div class="panel-content">
      <div class="panel-title"><button type="button" data-action="open-discussion" title="Open all activity">
        ${reviewIcon("chat")} Discussion <span class="count">${view.thread.length}</span></button>${discussionToggle()}</div>
      <div class="recent-messages">${discussionPreview()}</div>
      <form class="quick-reply" data-reply-task="${task.id}">
        <textarea name="message" rows="1" aria-label="Add message" placeholder="Add a message…" required
          ${draft?.pending ? "readonly" : ""}>${escapeHTML(draft?.message)}</textarea>
        <button type="submit" class="primary" aria-label="Send message" title="Send message" ${draft?.pending ? "disabled" : ""}>${reviewIcon("send")}</button>
        <p class="hint" role="status">${escapeHTML(replyHint(task))}</p>
        <p class="error" role="alert">${escapeHTML(draft?.error)}</p>
      </form>
    </div></aside>`;
}

function refreshDiscussionPanel(panel) {
  panel.querySelector(".count").textContent = view.thread.length;
  panel.querySelector(".quick-reply .hint").textContent = replyHint(view.detail);
  const feed = panel.querySelector(".recent-messages");
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight <= 2;
  // When the preview drops older entries, keep the first visible message in place.
  const anchor = !atBottom && [...feed.children].find(row => row.offsetTop >= feed.scrollTop);
  const offset = anchor && anchor.offsetTop - feed.scrollTop;
  feed.innerHTML = discussionPreview();
  if (atBottom) feed.scrollTop = feed.scrollHeight;
  else if (anchor) {
    const row = feed.querySelector(`[data-message="${anchor.dataset.message}"]`);
    feed.scrollTop = row ? row.offsetTop - offset : 0;
  }
}

function taskStatus(task) {
  if (task.state !== "active") return badge(task.state);
  const summary = view.tasks.find(item => item.id === task.id)?.turn_summary ?? [];
  if (summary.some(group => group.status === "failed")) return badge("failed", "Turn failed");
  if (summary.some(group => group.status === "waiting_input")) return badge("waiting_input");
  if (summary.length === 1) return workLabel(summary[0]);
  return badge(task.state);
}

function taskHeading(task) {
  const draft = task.state === "draft";
  const registered = view.repositories.includes(task.repository);
  const submission = taskSubmissions.get(task.id);
  let submit = "";
  if (draft && registered && !task.finding) {
    submit = submission?.pending ? '<button type="button" class="primary" disabled>Submitting…</button>' :
      action("submit", "Submit task", true);
  }
  return `<div class="task-title">
      <h2>${escapeHTML(task.title)}</h2>${taskStatus(task)}
      <span class="order-id">${taskReference(task)}</span>
    </div>
    ${task.finding && registered ? `<button data-prorab-repo="${escapeHTML(task.repository)}">Finding #${task.finding}</button>` : ""}
    ${draft && !task.finding ? `<div class="draft-actions">${action("edit", "Edit draft")}${submit}</div>` : ""}
    <details class="task-options" data-popup><summary aria-label="Task actions" title="Task actions">${reviewIcon("more")}</summary>
      <div>${action("open-discussion", "All activity")}${action("reply", "Add message")}
        ${task.state === "active" && !task.auto_merge ? action("enable-auto-merge", "Enable auto-merge") : ""}
        ${registered && !(draft && task.finding) ? action("task-helper", "Ask helper") : ""}${action("delete", "Delete task")}</div>
    </details>`;
}

function taskNotices(task) {
  if (!task) return "";
  const submission = taskSubmissions.get(task.id);
  const draft = task.state === "draft";
  return `${view.repositories.includes(task.repository) ? "" : '<p class="hint">Repository removed. Add the checkout again to run new turns.</p>'}
    ${draft && submission?.error ? `<p class="error" role="alert">${escapeHTML(submission.error)}</p>` : ""}
    ${!draft && submission?.warning ? `<p class="hint" role="status">${escapeHTML(submission.warning)}</p>` : ""}`;
}

const queueStatusOrder = ["failed", "waiting_input", "running", "queued"];
const taskGroups = {
  attention: "Needs you", active: "In progress & queued", delivered: "Delivered", draft: "Drafts", merged: "Merged",
};

function needsAttention(task) {
  return task.waiting_input || task.turn_summary?.some(group => ["failed", "waiting_input"].includes(group.status));
}

function landingTab(task) {
  // A single human code decision can open directly on its pinned diff. Show all competing actions on Overview.
  if (!task || !view.repositories.includes(task.repository)) return "overview";
  const blockers = task.turn_summary?.filter(group => ["failed", "waiting_input"].includes(group.status));
  if (blockers?.length === 1 && blockers[0].count === 1 &&
      blockers[0].stage === "human_code_review" && blockers[0].status === "waiting_input") {
    return "code_review";
  }
  return "overview";
}

function queueGroup(task) {
  if (needsAttention(task)) return "attention";
  if (task.state === "active" || task.turn_summary?.length) return "active";
  return task.state;
}

function hiddenGroups() {
  return queueSearch.trim() ? collapsedSearchGroups : collapsedGroups;
}

function matchesTask(task, search) {
  return `#${task.id} ${task.title} ${task.repository} ${task.branch ?? ""}`.toLowerCase().includes(search);
}

function queueSections() {
  const search = queueSearch.trim().toLowerCase();
  const sections = new Map(Object.keys(taskGroups).map(key => [key, []]));
  // Preserve the familiar newest-first order within each section, independently of scheduler priority.
  for (const task of [...view.tasks].reverse()) {
    if (search && !matchesTask(task, search)) continue;
    sections.get(queueGroup(task)).push(task);
  }
  return sections;
}

function workLabel({stage, status, count}) {
  let text = `${label(stage)} · ${label(status)}`;
  if (status === "waiting_input") {
    if (stage === "human_code_review") text = "Review code";
    else if (stage === "human_design_review") text = "Review design";
    else if (stage === "implement" || stage === "design") text = "Answer author";
    else text = `Answer · ${label(stage)}`;
  } else if (status === "failed") {
    text = `Inspect failure · ${label(stage)}`;
  }
  if (count > 1) text += ` ×${count}`;
  return badge(status, text);
}

function taskRow(task) {
  const selected = task.id === taskRoute?.id;
  const groups = [...(task.turn_summary ?? [])].sort((a, b) =>
    queueStatusOrder.indexOf(a.status) - queueStatusOrder.indexOf(b.status));
  const work = groups.map(workLabel);
  if (!groups.length && task.waiting_input) work.push(badge("waiting_input"));
  if (task.state !== "active" || !work.length) work.unshift(badge(task.state));
  const status = groups[0]?.status || (task.waiting_input ? "waiting_input" : task.state);
  let icon = status;
  if (status === "waiting_input") icon = groups[0]?.stage === "human_code_review" ? "author" : "question";
  if (status === "merged") icon = "branch";
  if (status === "active") icon = "running";
  return `<button type="button" data-task="${task.id}" class="queue-row ${escapeHTML(status)}" aria-pressed="${selected}">
    ${reviewIcon(icon)}<strong>${escapeHTML(task.title)}</strong>
    <span class="queue-state"><span class="queue-id">${taskReference(task)}</span> ${work.join(" ")}</span></button>`;
}

function queueRows() {
  const rows = [];
  for (const [key, tasks] of queueSections()) {
    if (!tasks.length) continue;
    rows.push(`<section class="queue-group"><button type="button" data-group="${key}" aria-expanded="${!hiddenGroups().has(key)}">
      ${taskGroups[key]} <span class="count">${tasks.length}</span>${reviewIcon("down")}</button>
      <div>${tasks.map(taskRow).join("")}</div></section>`);
  }
  if (rows.length) return rows.join("");
  return `<p class="empty">${queueSearch.trim() ? "No matching tasks." : "No tasks in this view."}</p>`;
}

function taskSidebar() {
  const open = !narrowQueue.matches && !queueHidden;
  return `<div class="task-sidebar"><details id="task-queue"${open ? " open" : ""}>
    <summary aria-label="Toggle task list" title="Toggle task list">${reviewIcon("queue")}<span>Task list</span></summary>
    <div class="queue-body">
      <label class="queue-search">${reviewIcon("search")}<input type="search" id="task-search" aria-label="Find a task"
        placeholder="Find a task…" value="${escapeHTML(queueSearch)}" autocomplete="off" aria-keyshortcuts="/"><kbd>/</kbd></label>
      <nav class="queue" aria-label="Tasks by status" data-scope="${escapeHTML(selectedRepository)}">${queueRows()}</nav>
    </div>
  </details></div>`;
}

function visibleTasks() {
  return [...queueSections()].flatMap(([key, group]) => hiddenGroups().has(key) ? [] : group);
}

function adjacentTask(direction, tasks = visibleTasks()) {
  const index = tasks.findIndex(task => task.id === taskRoute?.id);
  if (index < 0 || tasks.length < 2) return null;
  const step = direction === "previous-task" ? -1 : 1;
  return tasks[(index + step + tasks.length) % tasks.length];
}

function nextDecision() {
  const pending = view.tasks.filter(needsAttention).reverse();
  const index = pending.findIndex(task => task.id === taskRoute?.id);
  if (!pending.length || (pending.length === 1 && index === 0)) return null;
  return pending[(index + 1) % pending.length];
}

function taskSteps() {
  const tasks = visibleTasks();
  const adjacent = direction => {
    const target = adjacentTask(direction, tasks);
    const previous = direction === "previous-task";
    const name = previous ? "Previous task" : "Next task";
    const destination = target ? ` · #${target.id} ${escapeHTML(target.title)}` : "";
    return `<button type="button" class="review-control" data-action="${direction}" aria-label="${name}"
      aria-keyshortcuts="${previous ? "k" : "j"}" title="${name} (${previous ? "K" : "J"})${destination}" ${target ? "" : "disabled"}>
      ${reviewIcon(previous ? "previous" : "next")}</button>`;
  };
  const decision = nextDecision();
  return adjacent("previous-task") + adjacent("next-task") + (decision ?
    `<button type="button" data-action="next-decision" title="#${decision.id} · ${escapeHTML(decision.title)}">Next decision ${reviewIcon("next")}</button>` : "");
}

function taskReference(task) {
  const repository = selectedRepository === task.repository ? "" : escapeHTML(repoName(task.repository)) + " ";
  return `${repository}#${task.id}`;
}

function taskToolbar(task) {
  return `<div class="task-navigation">
      ${task ? `<span class="order-id" title="${escapeHTML(task.repository)}">${taskReference(task)}</span>` : ""}
      <div class="task-steps">${taskSteps()}</div>
      ${view.repositories.length ? action("new", "+ New task") : ""}
    </div>
    ${task ? taskHeading(task) : ""}
    ${taskNotices(task)}`;
}

function refreshQueue() {
  const content = $("#content");
  content.querySelector(".queue").innerHTML = queueRows();
  content.querySelector(".task-steps").innerHTML = taskSteps();
}

function taskBoard(content) {
  const task = view.detail;
  const toolbar = taskToolbar(task);
  const board = content.querySelector(".work-order");
  if (board) {
    const queue = content.querySelector(".queue");
    queue.dataset.scope = selectedRepository;
    queue.innerHTML = queueRows();
  }
  if (taskDiff && taskDiff.key === comparisonKey(task) && !taskDiff.redraw &&
      (taskDiff.submission === task.author_report?.turn || inlineReview) && content.querySelector(".diff-tools")) {
    // Keep file disclosures, focus and text selection intact during unrelated live updates.
    content.querySelector(".detail-head").innerHTML = toolbar;
    content.querySelector(".tabs").innerHTML = taskTabs(task);
    refreshReview(task, content);
    return;
  }
  const main = detail(task);
  const panel = showDiscussionPanel();
  const current = panel && content.querySelector(`.discussion-panel[data-discussion-task="${task.id}"]`);
  if (current) {
    // Leave the live editor mounted so refreshing the queue cannot interrupt text composition.
    content.querySelector(".detail-head").innerHTML = toolbar;
    content.querySelector(".task-main").innerHTML = main;
    refreshDiscussionPanel(current);
  } else {
    const body = `<header class="detail-head">${toolbar}</header>
      <div class="review-layout${panel ? " with-discussion" : ""}">
        <div class="task-main">${main}</div>${panel ? discussionPanel(task) : ""}
      </div>`;
    const id = task?.id ?? "";
    if (board) {
      board.dataset.currentTask = id;
      board.innerHTML = body;
    } else {
      content.innerHTML = taskSidebar() + `<section class="work-order" data-current-task="${id}">${body}</section>`;
    }
    const feed = content.querySelector(".recent-messages");
    if (feed) feed.scrollTop = feed.scrollHeight;
  }
  const diff = content.querySelector(".branch-diff");
  const tools = diff?.querySelector(".diff-tools");
  if (tools) {
    // Review actions and progress can wrap as the available width or pending review changes.
    new ResizeObserver(([entry]) => {
      diff.style.setProperty("--diff-tools-height", `${entry.borderBoxSize[0].blockSize}px`);
    }).observe(tools, {box: "border-box"});
  }
}

async function loadRepositoryStatus(panel, command) {
  // Coalesce refreshes independently so a slow remote never holds up the local preview.
  const preview = command === "checkout-status";
  const field = preview ? "checkout" : "result";
  const key = command + ":" + panel.path;
  if (panel[field] !== undefined || pendingRepositoryStatuses.has(key)) return;
  pendingRepositoryStatuses.set(key, panel);
  try {
    panel[field] = await api(command, {repo: panel.path});
  } catch (error) {
    panel[field] = null;
    // The full check reports errors even if the optional preview is unavailable.
    if (!preview) panel.error = error.message;
  }
  if (pendingRepositoryStatuses.get(key) !== panel) return;
  pendingRepositoryStatuses.delete(key);
  if (repositoryPanel?.path !== panel.path) return;
  if (page === "repositories") {
    if (preview && repositoryPanel.result) return;
    paint();
  } else if (!preview && page === "tasks" && taskRoute?.tab === "overview" && view.detail?.repository === panel.path) {
    paint();
  }
}

function repositoryFacts(result, missingBase = "Unavailable") {
  const connection = {
    local: "Local only", filesystem: "Filesystem remote", network: "Network remote", multiple: "Multiple remotes",
  }[result.connection];
  const remote = [result.remote, result.source_project || result.project || result.host].filter(Boolean).join(" · ")
    || result.remotes.join(", ");
  return `<dl class="repository-facts">
    <div><dt>Connection</dt><dd>${escapeHTML(connection)}${remote ? `<small class="mono">${escapeHTML(remote)}</small>` : ""}</dd></div>
    <div><dt>Checkout</dt><dd>${escapeHTML(result.checkout_branch || "Detached HEAD")}
      <small>${result.dirty ? "Uncommitted changes" : "Clean worktree"}</small></dd></div>
    <div><dt>Merge target</dt><dd>${escapeHTML(result.base || missingBase)}
      ${result.base ? `<small>${result.project ? "Remote default branch" : "Local branch"}</small>` : ""}</dd></div>
    </dl>`;
}

function deliveredTasks(tasks) {
  return tasks.length ? branchPanel("Delivered tasks", tasks) : "";
}

function repositoryStatusKey(path, delivery) {
  const revision = view.repository_versions ? (view.repository_versions[path] ?? 0) : view.repository_version;
  const scope = delivery ? [delivery.id, delivery.revision] : view.tasks
    .filter(task => task.repository === path && task.state === "delivered").map(task => [task.id, task.revision]);
  return JSON.stringify([path, view.version.split("-")[0], revision, scope]);
}

function canCheckDelivery(task) {
  return task?.state === "delivered" && task.revision && view.repositories.includes(task.repository);
}

function deliveryActions(task) {
  const path = task.repository;
  const key = repositoryStatusKey(path, task);
  // Only an explicit check starts a repository scan. Superseded approvals need a fresh check.
  const panel = repositoryPanel?.key === key ? repositoryPanel : null;
  if (panel) loadRepositoryStatus(panel, "repository-status");
  const result = panel?.result;
  const pending = panel && !result && panel.error === undefined;
  let state = result ? "Merge target unavailable" : "Approved revision";
  let refs = `${task.branch || repoName(path)} · ${task.revision.slice(0, 12)}`;
  let controls = "";
  let note = "";
  const errors = [panel?.error, result?.destination_error, result?.branch_error, result?.pull_error].filter(Boolean);
  if (errors.length) state = "Could not verify merge readiness";
  if (result?.base) {
    const ready = branchForAction(task.id, "branches");
    const conflict = branchForAction(task.id, "conflicts");
    const branch = ready || conflict;
    const target = result.project || repoName(path);
    refs = `${branch?.branch || task.branch || repoName(path)} → ${target}/${result.base} · ${task.revision.slice(0, 12)}`;
    if (ready) {
      state = result.project ? "Ready to publish" : "Ready to merge";
      controls = `<button type="button" class="primary" data-integrate="${task.id}">${integrationAction(result, ready).label}</button>`;
    } else if (conflict) {
      state = "Merge conflicts";
      controls = `<button type="button" data-resolve-conflicts="${task.id}">Resolve conflicts</button>`;
    } else if (!errors.length) {
      state = "No merge or publication available";
    }
    // Published squashes can differ from the approved SHA. Never infer an action from a PR name.
    const pull = branch?.pull || result.pulls?.find(item =>
      item.head === task.branch && item.base === result.base && item.revision === task.revision);
    if (result.project && pull) {
      if (!branch) state = "Pull request open";
      const url = `https://${result.project}/pull/${pull.number}`;
      controls += `<a class="pr-link" href="${escapeHTML(url)}" target="_blank" rel="noopener noreferrer">PR #${escapeHTML(pull.number)}</a>`;
    }
  }
  if (result?.discovery_warning) note = `<p class="hint">${escapeHTML(result.discovery_warning)}</p>`;
  if (result?.merge_confirmation_required) note += '<p class="hint">Confirm merged tasks in Repo overview.</p>';
  return `<section class="delivery-actions">
    <div role="status"><h3>${pending ? "Checking merge readiness…" : state}</h3><span class="meta mono">${escapeHTML(refs)}</span></div>
    ${note}${[...new Set(errors)].map(error => `<p class="error" role="alert">${escapeHTML(error)}</p>`).join("")}
    <div class="actions">${controls}
      <button type="button" data-action="check-merge"${pending ? " disabled" : ""}>${panel ? "Check again" : "Check merge readiness"}</button>
      <button type="button" data-repository="${escapeHTML(path)}">Repo overview</button>
    </div></section>`;
}

function repositoriesPage(path) {
  if (!path) return '<section class="panel blank"><h2>No repositories yet</h2><p class="hint">Add a Git checkout to see its branches and pull requests.</p></section>';
  const delivered = view.tasks.filter(task => task.repository === path && task.state === "delivered").reverse();
  const key = repositoryStatusKey(path);
  if (repositoryPanel?.key !== key) {
    const focusedTaskLink = repositoryPanel?.path === path ? repositoryPanel.focusedTaskLink : null;
    const panel = {key, path, focusedTaskLink};
    repositoryPanel = panel;
    // Avoid a second worktree scan when the full status is fast.
    setTimeout(() => {
      if (page !== "repositories" || repositoryPanel !== panel || panel.result) return;
      panel.slow = true;
      loadRepositoryStatus(panel, "checkout-status");
    }, 500);
  }
  const {result, error, checkout} = repositoryPanel;
  loadRepositoryStatus(repositoryPanel, "repository-status");
  if (!result && (repositoryPanel.slow || error)) loadRepositoryStatus(repositoryPanel, "checkout-status");
  const message = repositoryMessages.get(path)?.message;
  const head = `<section class="panel repository-summary"><div class="panel-head">
    <span class="meta mono">${escapeHTML(path)}</span><div class="actions">
    ${action("refresh-repository", "Refresh")}${action("remove-repo", "Remove repository")}</div></div>
    <div class="panel-pad">${message ? `<p class="repository-message" role="status">${escapeHTML(message)}</p>` : ""}`;
  if (!result) {
    const facts = checkout ? repositoryFacts(checkout, error ? "Unavailable" : "Checking…") : "";
    const status = error ? `<p class="error" role="alert">${escapeHTML(error)}</p>`
      : '<p class="meta" role="status">Loading repository… Checking branches and pull requests.</p>';
    return head + facts + status + "</div></section>" + deliveredTasks(delivered);
  }
  const {project, source_project: source, upstream_project: upstream} = result;
  const destinationError = result.destination_error;
  const resetTarget = result.can_reset_to_fork ? action("reset-pr-target", "Use fork for pull requests") : "";
  const forkActions = upstream ? `<div class="actions fork-actions">
    <label for="pr-target">Pull request target</label>
    <select id="pr-target">
      <option value="${escapeHTML(source)}"${project === source ? " selected" : ""}>Fork · ${escapeHTML(source)}</option>
      <option value="${escapeHTML(upstream)}"${project === upstream ? " selected" : ""}>Original · ${escapeHTML(upstream)}</option>
    </select>${action("sync-fork", "Sync fork")}</div>` : "";
  const summary = head + repositoryFacts(result) + `
    ${result.discovery_warning ? `<p class="hint" role="status">${escapeHTML(result.discovery_warning)}</p>` : ""}
    ${destinationError ? `<p class="error" role="alert">${escapeHTML(destinationError)}</p>${resetTarget}` : forkActions}
    ${result.merge_confirmation_required ? action("confirm-merged-tasks", "Confirm merged tasks") : ""}</div></section>`;
  if (destinationError) return summary + deliveredTasks(delivered);
  const showPulls = result.connection === "network";
  const ready = branchPanel("Ready to merge", result.branches, {
    error: result.branch_error, empty: "No approved branches are ready to merge.",
    button: branch => `<button type="button" class="primary" data-integrate="${branch.id}">${integrationAction(result, branch).label}</button>`,
  });
  const conflicts = result.conflicts?.length ? branchPanel("Branches with conflicts", result.conflicts, {
    button: branch => `<button type="button" data-resolve-conflicts="${branch.id}">Resolve conflicts</button>`,
  }) : "";
  let unchecked = "";
  if (result.branch_error) {
    const shown = new Set([...result.branches, ...(result.conflicts ?? [])].map(branch => branch.id));
    unchecked = deliveredTasks(delivered.filter(task => !shown.has(task.id)));
  }
  return summary + `<div class="repository-lists${showPulls ? " with-pulls" : ""}">
    <div class="repository-lists">${ready}${conflicts}${unchecked}</div>${showPulls ? pullRequests(result) : ""}</div>`;
}

function branchPanel(title, branches, {error, empty, button} = {}) {
  let html = `<section class="panel"><div class="panel-head"><h2>${escapeHTML(title)}</h2>
    ${branches.length || !error ? `<span class="count">${branches.length}</span>` : ""}</div><div class="panel-pad">`;
  if (error) html += `<p class="error" role="alert">${escapeHTML(error)}</p>`;
  else if (!branches.length) html += `<p class="meta">${escapeHTML(empty)}</p>`;
  for (const branch of branches) {
    html += `<article class="entry"><div class="repository-row"><div>
      <a data-task-link="branch-${escapeHTML(branch.id)}" href="${escapeHTML(taskUrl(branch.id, "overview"))}">${escapeHTML(branch.title)}</a>
      <p class="meta mono">${escapeHTML(branch.branch)} · ${escapeHTML(branch.revision.slice(0, 12))}${branch.pull ?
        ` · PR #${escapeHTML(branch.pull.number)}` : ""}</p></div>
      ${button ? button(branch) : ""}</div></article>`;
  }
  return html + "</div></section>";
}

function pullRequests(result) {
  const {project, pulls, pull_error: error} = result;
  let html = `<section class="panel"><div class="panel-head"><h2>Open task pull requests</h2>
    ${project && !error ? `<span class="count">${pulls.length}</span>` : ""}</div><div class="panel-pad">`;
  if (!project) html += '<p class="meta">Pull request management is available for GitHub remotes.</p>';
  else if (error) html += `<p class="error" role="alert">${escapeHTML(error)}</p>`;
  else if (!pulls.length) html += '<p class="meta">No open task pull requests.</p>';
  else for (const pr of pulls) {
    const url = `https://${project}/pull/${pr.number}`;
    const source = pr.source && !pr.same_repository ? `${pr.source}:` : "";
    html += `<article class="entry"><div class="repository-row"><div>
      <a class="pr-link" href="${escapeHTML(url)}" target="_blank" rel="noopener noreferrer">#${escapeHTML(pr.number)} · ${escapeHTML(pr.title)}</a>
      <p class="meta mono">${escapeHTML(source + pr.head)} → ${escapeHTML(pr.base)}</p>
      ${pr.author ? `<span class="meta">${escapeHTML(pr.author)}</span>` : ""}</div>
      ${pr.draft ? '<span class="badge">Draft</span>' :
        `<button type="button" data-merge-pr="${escapeHTML(pr.number)}" aria-label="Merge pull request #${escapeHTML(pr.number)}">Merge</button>`}
      </div></article>`;
  }
  return html + "</div></section>";
}

async function repositoryAction(path, command, request, success) {
  const session = token;
  if (page === "tasks" && request.task) {
    const list = command === "resolve-conflicts" ? "conflicts" : "branches";
    const branch = branchForAction(request.task, list);
    if (!branch || branch.revision !== request.revision || path !== repositoryPanel.path) {
      throw new Error("The approval or repository changed. Check merge readiness again.");
    }
  }
  try {
    const outcome = await api(command, {repo: path, ...request});
    let message = success(outcome);
    if (outcome.hook_error) {
      message += ` The post-merge hook reported an error. ${outcome.hook_error}`;
    }
    if (outcome.conflict_resolution_tasks?.length) {
      const tasks = outcome.conflict_resolution_tasks.map(id => `#${id}`).join(", ");
      message += ` Queued conflict resolution for ${tasks}.`;
    }
    if (outcome.conflict_check_error) {
      message += ` Automatic conflict check failed. ${outcome.conflict_check_error}`;
    }
    if (view && session === token) repositoryMessages.set(path, {message, task: request.task, revision: request.revision});
  } finally {
    if (session === token && repositoryPanel?.path === path) {
      repositoryPanel = null;
      if (page === "repositories" || (page === "tasks" && view.detail?.id === request.task)) paint();
    }
  }
}

function integrationAction(result, branch) {
  if (branch.pull) return {command: "update-pr", label: "Update PR"};
  if (result.project) return {command: "create-pr", label: "Create PR"};
  return {command: "merge-branch", label: "Merge"};
}

async function setPrTarget(project) {
  const {path, result} = repositoryPanel;
  try {
    await repositoryAction(path, "set-pr-target", {project, source_project: result.source_project},
      () => `Pull request target set to ${project}.`);
  } catch (error) {
    notice(error.message);
  }
}

function syncFork() {
  const {path, result} = repositoryPanel;
  const {source_project, upstream_project} = result;
  modal("Sync fork?", `<p>Fast-forward the default branch of <code>${escapeHTML(source_project)}</code>
    from <code>${escapeHTML(upstream_project)}</code>.</p>`, "Sync fork", () =>
    repositoryAction(path, "sync-fork", {source_project, upstream_project}, outcome =>
      outcome.updated ? `Synced the fork’s ${outcome.base} branch.` : `The fork’s ${outcome.base} branch is up to date.`));
}

function repositoryDestination(result) {
  const {project, source_project, origin_confirmation} = result;
  return {
    destination: {project, source_project, origin_confirmation},
    confirmation: origin_confirmation ?
      '<p class="hint">This action uses the verified <code>origin</code> while other remotes are unavailable.</p>' : "",
  };
}

function confirmMergedTasks() {
  const panel = repositoryPanel;
  const {path, result: {project, origin_confirmation}} = panel;
  modal("Confirm merged tasks?", `<p>Use the verified <code>origin</code> (<code>${escapeHTML(project)}</code>)
    to mark tasks whose approved revisions have already been merged.</p>`, "Confirm merged tasks", async () => {
    const refreshed = await api("repository-status", {repo: path, origin_confirmation});
    if (repositoryPanel === panel) {
      panel.result = refreshed;
      paint();
    }
  });
}

function branchForAction(id, list) {
  const {result, key, path} = repositoryPanel ?? {};
  if (!result) return;
  if (page === "repositories") return result[list]?.find(item => item.id === id);
  const task = view.detail;
  if (page !== "tasks" || taskRoute?.tab !== "overview" || !canCheckDelivery(task) || task.id !== id ||
      task.repository !== path || (!result.project && !["local", "filesystem"].includes(result.connection)) ||
      key !== repositoryStatusKey(path, task) || !result.base || result.destination_error || result.pull_error) return;
  return result[list]?.find(item => item.id === id && item.revision === task.revision);
}

function integrateBranch(id) {
  const branch = branchForAction(id, "branches");
  if (!branch) return;
  const {path, result} = repositoryPanel;
  const {project, base} = result;
  const {destination, confirmation} = repositoryDestination(result);
  const request = {task: id, revision: branch.revision, base, ...destination};
  const refs = `<p class="hint"><code>${escapeHTML(branch.branch)}</code> → <code>${escapeHTML(base)}</code>
    in ${escapeHTML(project || repoName(path))}</p>
    <p class="hint">Approved commit <code>${escapeHTML(branch.revision)}</code></p>`;
  const {command, label} = integrationAction(result, branch);
  let title = project ? label : "Merge branch";
  if (branch.pull) {
    request.number = branch.pull.number;
    request.pull_revision = branch.pull.revision;
    title = `Update PR #${request.number}`;
  }
  const autoMerge = command === "create-pr" && page === "tasks" && view.detail.auto_merge
    ? '<p class="hint">Automatic merge is enabled. Zavod may enable auto-merge on GitHub.</p>' : "";
  modal(`${title}?`, `<p>${escapeHTML(branch.title)}</p>${refs}${confirmation}${autoMerge}`, project ? label : title, () =>
    repositoryAction(path, command, request, outcome => {
      if (branch.pull) return `Updated PR #${outcome.number}.`;
      if (project) {
        const created = outcome.branch ? `Created PR #${outcome.number} from ${outcome.branch}.` : `Created PR #${outcome.number}.`;
        if (outcome.warning) return `${created} ${outcome.warning}`;
        return outcome.auto_merge ? `${created} GitHub auto-merge enabled.` : created;
      }
      return `Merged ${branch.branch} into local ${base}.`;
    }));
}

function resolveConflicts(id) {
  const branch = branchForAction(id, "conflicts");
  if (!branch) return;
  const {path, result} = repositoryPanel;
  const {project, base} = result;
  const {destination, confirmation} = repositoryDestination(result);
  modal("Resolve conflicts?", `<p>${escapeHTML(branch.title)}</p>
    <p class="hint"><code>${escapeHTML(branch.branch)}</code> → <code>${escapeHTML(base)}</code>
    in ${escapeHTML(project || repoName(path))}</p>
    <p class="hint">Approved commit <code>${escapeHTML(branch.revision)}</code></p>
    <p class="hint">The author will resolve the conflicts and send the task for another review.</p>${confirmation}`,
    "Resolve conflicts", () => repositoryAction(path, "resolve-conflicts",
      {task: id, revision: branch.revision, base, ...destination},
      () => `Queued conflict resolution for task #${id}.`));
}

function mergePull(number) {
  const {path, result} = repositoryPanel;
  const pr = result.pulls.find(item => item.number === number);
  if (!pr || pr.draft) return;
  const {project} = result;
  const {destination, confirmation} = repositoryDestination(result);
  const {base, revision} = pr;
  modal(`Merge pull request #${number}?`, `<p>${escapeHTML(pr.title)}</p>
    <p class="hint"><code>${escapeHTML(pr.head)}</code> → <code>${escapeHTML(base)}</code>
    in ${escapeHTML(project)}</p>
    <p class="hint">Head commit <code>${escapeHTML(revision)}</code></p>${confirmation}`, "Merge pull request", () =>
    repositoryAction(path, "merge-pr", {number, base, revision, ...destination},
      () => `Merged PR #${number} into ${base}.`));
}

function selectTasks(repository, task = null, detailTab = "overview", type) {
  // A dialog callback can change the selection before its caller restarts the poll.
  watching?.controller.abort();
  page = "tasks";
  selectedRepository = repository;
  taskRoute = task === null ? null : {id: task, tab: detailTab, type};
}

function selectRepository(path) {
  page = "repositories";
  if (selectedRepository !== path) taskRoute = null;
  selectedRepository = path;
  repositoryPanel = null;
}

function paintRepositoryMenu(activeRepository) {
  const paths = view.repositories;
  const list = $("#repository-list");
  const existing = list.querySelectorAll("button");
  // Keep the focused checkout button when repository details finish loading.
  if (existing.length !== paths.length || paths.some((path, index) => existing[index].dataset.repository !== path)) {
    list.innerHTML = paths.map(path => `<li><button type="button" data-repository="${escapeHTML(path)}"
      title="${escapeHTML(path)}">${escapeHTML(repoName(path))}</button></li>`).join("");
  }
  for (const button of list.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.repository === activeRepository));
  }
}

function cleanupDetails(cluster) {
  const {run, hosts} = cluster.manual_cleanup;
  const guidance = cluster.deployment === "ydb"
    ? "Check that the interrupted update and query have stopped. Verify the installed YDB version and database health on every host. Data changes persist."
    : "Zavod won’t clean up earlier deployments automatically. Verify that the run has stopped and its resources have been removed from every host.";
  return `<p>Run <code>${escapeHTML(run)}</code> on <code>${escapeHTML(hosts.join(", "))}</code></p>
    <p class="hint">${guidance}</p>`;
}

function cleanupLabel(cluster) {
  return cluster.deployment === "ydb" ? "Confirm recovery" : "Confirm manual cleanup";
}

function repositoryAccess(resource) {
  const paths = resource.repositories ?? [];
  return `<p class="meta">Repositories · ${paths.length ? escapeHTML(paths.join(", ")) : "All"}</p>`;
}

function clusterCard(cluster) {
  const members = cluster.hosts.map(id => view.cluster_hosts.find(host => host.id === id)?.name);
  let controls = "";
  if (cluster.manual_cleanup) {
    controls = `${cleanupDetails(cluster)}
      <div class="actions"><button data-cluster="${cluster.id}" data-cluster-action="confirm-cleanup">${cleanupLabel(cluster)}</button></div>`;
  } else if (!cluster.job) {
    controls = `${cluster.slice && members.length ? "" : '<p class="hint">Edit this cluster to set its YDB slice and assign dedicated hosts.</p>'}
      <div class="actions">
        <button data-cluster="${cluster.id}" data-cluster-action="edit">Edit</button>
        <button data-cluster="${cluster.id}" data-cluster-action="remove">Remove</button></div>`;
  }
  return `<article class="panel panel-pad host-card">
    <div class="item-head"><h3>${escapeHTML(cluster.name)}</h3>${badge(cluster.status)}</div>
    ${members.length ? `<p>${escapeHTML(members.join(" · "))}</p>` : ""}
    ${cluster.slice ? `<p class="meta">YDB slice · <code>${escapeHTML(cluster.slice)}</code></p>` : ""}
    <p class="meta">Labels · ${escapeHTML(cluster.labels.join(", ") || "None")}</p>
    ${repositoryAccess(cluster)}
    ${cluster.error ? `<p class="error">${escapeHTML(cluster.error)}</p>` : ""}
    ${cluster.job ? `<p>Turn #${cluster.job}</p>` : ""}
    ${controls}
    </article>`;
}

function hostDestination(host) {
  const hostname = host.port && host.hostname.includes(":") ? `[${host.hostname}]` : host.hostname;
  return `${host.ssh_user ? host.ssh_user + "@" : ""}${hostname}${host.port ? ":" + host.port : ""}`;
}

function hostCard(host, owner) {
  const checked = host.checked_at && new Date(host.checked_at * 1000);
  const status = host.checking && host.status === "pending" ? "checking" : host.status;
  const disk = host.disk_available_kib == null ? "Unavailable"
    : `${host.disk_used_percent}% used · ${(host.disk_available_kib / 1048576).toFixed(1)} GiB available`;
  const installation = typeof host.ydb_ready === "boolean"
    ? `<dt>YDB installation</dt><dd>${host.ydb_ready ? "Ready" : "Unavailable"}</dd>` : "";
  const metrics = host.status === "connected" ? `<dl class="refs host-metrics">
    <dt>Uptime and load</dt><dd>${escapeHTML(host.uptime || "Unavailable")}</dd>
    <dt>Login disk</dt><dd>${escapeHTML(disk)}</dd>${installation}</dl>` : "";
  return `<article class="panel panel-pad host-card"><div class="item-head">
    <h3>${escapeHTML(host.name)}</h3>${badge(status)}</div>
    <p class="meta mono">${escapeHTML(hostDestination(host))}</p>
    ${page === "build-hosts" ? repositoryAccess(host) : ""}
    ${metrics}
    ${page === "build-hosts" && (host.builder_key || host.environment) ?
      `<p class="meta">${host.environment ? "ydbd-release · " + host.environment.capacity + " slots" : "Monitoring only"}</p>
       <button data-host="${host.id}" data-host-action="environment">Build environment</button>` : ""}
    ${host.error ? `<p class="error">${escapeHTML(host.error)}</p>` : ""}
    ${checked ? `<p class="meta">Last checked <time datetime="${checked.toISOString()}">${escapeHTML(checked.toLocaleString())}</time></p>` : ""}
    <div class="actions">
      <button type="button" data-host="${host.id}" data-host-action="check" aria-disabled="${host.checking}">${host.checking ? "Checking…" : "Check now"}</button>
      ${owner ? `<span class="meta">Dedicated to ${escapeHTML(owner.name)}</span>` : `
      <button type="button" data-host="${host.id}" data-host-action="edit">Edit</button>
      <button type="button" data-host="${host.id}" data-host-action="remove">Remove</button>`}
    </div></article>`;
}

function paintDashboardRuntime(runtime) {
  const seconds = runtime.uptime_seconds;
  const days = Math.floor(seconds / 86400);
  const clock = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60]
    .map(value => String(value).padStart(2, "0")).join(":");
  $("#uptime").textContent = days ? `${days}d ${clock}` : clock;
  $("#scheduler-thread").textContent = runtime.scheduler_alive ? "Alive" : "Stopped";
  $("#api-requests").textContent = runtime.requests;
  for (const group of ["2xx", "4xx", "5xx"]) $("#api-" + group).textContent = runtime[group];
  $("#api-mean").textContent = runtime.mean_command_ms == null ? "Unavailable" : `${runtime.mean_command_ms.toFixed(1)} ms`;
}

function distribution(title, counts, states) {
  const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
  const bars = states.map(state => {
    const count = counts[state] ?? 0;
    return `<dt>${escapeHTML(label(state))}</dt><dd>
      <meter aria-hidden="true" max="${total || 1}" value="${count}"></meter>${count}</dd>`;
  }).join("");
  return `<section class="panel panel-pad"><h3 class="item-head">${title}<strong>${total}</strong></h3>
    <dl class="distribution">${bars}</dl></section>`;
}

function dashboardPage() {
  const {config, dashboard} = view;
  if (!dashboard) return '<p class="hint">Restart the server to enable the dashboard.</p>';
  const {tasks, turns, stages, active_distributed, queued_distributed} = dashboard;
  const statuses = ["queued", "running", "waiting_input", "failed", "done"];
  const rows = Object.entries(stages).map(([stage, counts]) =>
    `<tr><th scope="row">${escapeHTML(label(stage))}</th>${statuses.map(key => `<td>${counts[key] ?? 0}</td>`).join("")}</tr>`);
  const links = ["turns", "build-hosts", "clusters"].map(target =>
    `<button type="button" data-page="${target}" data-dashboard-link>${label(target)}</button>`);
  return `<div class="dashboard">
    <section class="panel panel-pad actions">
      <h2>Needs attention</h2>
      <span>${badge(turns.failed ? "failed" : "", turns.failed ?? 0)} Failed turns</span>
      <span>${badge(turns.waiting_input ? "waiting_input" : "", turns.waiting_input ?? 0)} Waiting for input</span>
      <span>${badge(dashboard.manual_cleanup ? "blocked" : "", dashboard.manual_cleanup)} Clusters awaiting manual cleanup</span>
      <nav class="actions" aria-label="Investigate">${links.join("")}</nav>
    </section>
    <div class="dashboard-cards">
      <section class="panel panel-pad">
        <h2>Server</h2>
        <dl class="refs">
          <dt>Scheduling</dt><dd>${config.halted ? badge("blocked", "Halted") : badge("running")}</dd>
          <dt>Scheduler thread</dt><dd id="scheduler-thread"></dd>
          <dt>Uptime</dt><dd id="uptime"></dd>
          <dt>Registered repositories</dt><dd>${view.repositories.length}</dd>
        </dl>
        ${serverIdentity(config)}
      </section>
      <section class="panel panel-pad">
        <h2>API activity</h2>
        <p class="hint">Since server startup</p>
        <dl class="refs">
          <dt>Requests</dt><dd id="api-requests"></dd>
          <dt>HTTP 2xx</dt><dd id="api-2xx"></dd>
          <dt>HTTP 4xx</dt><dd id="api-4xx"></dd>
          <dt>HTTP 5xx</dt><dd id="api-5xx"></dd>
          <dt>Mean command latency</dt><dd id="api-mean"></dd>
        </dl>
        <p class="hint">Latency excludes view requests.</p>
      </section>
      <section class="panel panel-pad">
        <h2>Capacity</h2>
        <dl class="refs">
          <dt>Occupied workers</dt><dd>${view.active} / ${config.parallelism}</dd>
          <dt>Local build slots</dt><dd>${dashboard.effective_build_slots} effective · ${view.build_slots} configured</dd>
        </dl>
        ${config.allow_local_builds ? "" : '<p class="hint">Local builds disabled</p>'}
        <table><thead><tr><th>Experiments</th><th>Active</th><th>Queued</th></tr></thead>
          <tbody><tr><th scope="row">Local</th><td>${config.active_experiments - active_distributed}</td>
            <td>${config.queued_experiments - queued_distributed}</td></tr>
          <tr><th scope="row">Distributed</th><td>${active_distributed}</td><td>${queued_distributed}</td></tr></tbody>
        </table>
      </section>
    </div>
    <section>
      <h2>Retained history</h2>
      <p class="hint">Includes unregistered repositories. Queued turns include deferred and ineligible work.
        Done includes cancellations and inconclusive results.</p>
      <div class="dashboard-cards">
        ${distribution("Tasks", tasks, ["draft", "active", "delivered", "merged"])}
        ${distribution("Turns", turns, statuses)}
      </div>
    </section>
    <section class="panel panel-pad">
      <h3>Turns by stage</h3>
      ${rows.length ? `<div class="stage-table" tabindex="0" role="region" aria-label="Turns by stage">
        <table><thead><tr><th>Stage</th>${statuses.map(key => `<th>${label(key)}</th>`).join("")}</tr></thead>
        <tbody>${rows.join("")}</tbody></table></div>` : '<p class="hint">No turns yet.</p>'}
    </section>
  </div>`;
}

function buildsPage() {
  const {cache, builds, profile, version, trusted} = view.builder;
  const size = bytes => bytes < 1048576 ? bytes + " B" : (bytes / 1073741824).toFixed(2) + " GiB";
  const date = seconds => new Date(seconds * 1000).toLocaleString();
  function attemptRow(item) {
    return `<p>Attempt #${item.id} · ${escapeHTML(item.hostname || "Controller")} ·
      ${escapeHTML(item.phase)} · ${item.duration}s · ${escapeHTML(item.outcome || "in progress")}
      ${item.exit_code != null ? " · exit " + item.exit_code : ""}
      ${item.retry ? " · retry " + date(item.retry) : ""}
      ${item.cleanup && item.finished ? " · cleanup pending" : ""}</p>
      ${item.log ? `<pre class="prose">${escapeHTML(item.log)}</pre>` : ""}
      ${item.cleanup_error ? `<p class="error">${escapeHTML(item.cleanup_error)}</p>` : ""}`;
  }
  function requestRow(item) {
    const cancel = ["pending", "ready"].includes(item.status) && item.turn_status !== "running";
    const retry = ["failed", "cancelled"].includes(item.status);
    return `<p>Request #${item.id} · ${item.job ? "Turn #" + item.job : "Standalone"} · ${escapeHTML(item.status)}
      ${item.attempt ? " · attempt #" + item.attempt : ""}
      ${cancel || retry ? `<button data-build-request="${item.id}" data-operation="${cancel ? "cancel" : "retry"}">${cancel ? "Cancel request" : "Retry binary only"}</button>` : ""}</p>`;
  }
  return `<section class="panel panel-pad">
    <div class="item-head"><h2>Managed ydbd cache</h2>${action("new-build", "New build", true)}</div>
    <p>${size(cache.bytes)} of ${size(cache.budget)} · ${size(cache.pinned)} pinned · ${size(cache.reserved)} reserved</p>
    <p class="meta">Expires after ${cache.idle_seconds / 86400} idle days · ${escapeHTML(profile)} · ${escapeHTML(version)}</p>
    <h3>Repository trust</h3>
    ${view.repositories.map(repo => `<p class="mono">${escapeHTML(repo)}
      <button data-trust-repo="${escapeHTML(repo)}">${trusted.includes(repo) ? "Disable builds" : "Enable builds"}</button></p>`).join("")}
    </section>
    ${builds.map(build => `<article class="panel panel-pad host-section">
      <div class="item-head"><h3>Build #${build.id} · ${escapeHTML(build.profile)}</h3>${badge(build.state)}</div>
      <p class="mono">${escapeHTML(build.repository)} · ${escapeHTML(build.version)}</p>
      <p class="mono">${escapeHTML(build.revision)}</p>
      ${build.attempts.length ? attemptRow(build.attempts[0]) : ""}
      ${build.requests.map(requestRow).join("")}
      ${build.artifacts.map(item => `<p class="meta">Attempt #${item.attempt} · ${size(item.size)} · ${escapeHTML(item.state)}
        ${item.used ? " · last used " + date(item.used) : ""}
        ${escapeHTML(item.reason || "")} ${escapeHTML(item.error || "")}</p>`).join("")}
      ${build.attempts.length > 1 ? `<details><summary>Earlier attempts</summary>${build.attempts.slice(1).map(attemptRow).join("")}</details>` : ""}
    </article>`).join("")}`;
}

async function submitBuild(repo, revision, request) {
  // Match Python str.strip() in nonempty() when checking the server's revision.
  const commit = revision.replace(/^[\p{White_Space}\u001c-\u001f]+|[\p{White_Space}\u001c-\u001f]+$/gu, "");
  try {
    const result = request == null ? await api("build", {repo, revision}) : await api("retry-build", {request});
    if (!Number.isSafeInteger(result?.build) || result.build < 1 ||
        !Number.isSafeInteger(result.request) || result.request < 1 || result.revision !== commit || result.error) {
      throw new Error("The response did not confirm the build request and revision.");
    }
  } catch (error) {
    // Shutdown can interrupt the wait for source retention after the request is recorded.
    if (!isUncertainWrite(error) && error.status !== 503) throw error;
    const warning = new Error(`The build request may already exist. Before retrying, choose Operations → Builds ` +
      `on this Zavod instance. Look for a Standalone request for ${repo} at revision ${commit}.`);
    warning.recoveryLink = {href: location.origin + location.pathname, label: "Open this Zavod instance in a new tab"};
    warning.detail = token ? error.message.replaceAll(token, "[redacted]") : error.message;
    throw warning;
  }
}

function environmentForm(host) {
  const settings = host.environment;
  const fields = `<p>Run trusted ydbd-release builds on ${escapeHTML(hostDestination(host))}.</p>
    <label class="check"><input type="checkbox" name="enabled" ${settings ? "checked" : ""}>Allow execution</label>` +
    field("workspace", "Absolute private workspace (0700)", settings?.workspace) +
    field("pool", "Interactive ssh_ya_pool user", settings?.pool) +
    field("capacity", "Concurrent builds (1–4)", settings?.capacity ?? 1, "number") +
    field("min_bytes", "Minimum free bytes", settings?.min_bytes ?? 50 * 1024 ** 3, "number");
  modal("Build environment", fields, "Save environment", form => api("build-environment", {
    host: host.id, version: host.version, key: host.builder_key, enabled: form.has("enabled"),
    workspace: form.get("workspace"), pool: form.get("pool"),
    capacity: Number(form.get("capacity")), min_bytes: Number(form.get("min_bytes")),
  }));
}

function buildHostsPage() {
  const hosts = view.build_hosts ?? [];
  const allowed = view.config.allow_local_builds;
  const slots = view.build_slots;
  const localBuildStatus = allowed ? "Local builds and tests allowed."
    : "Local experiment scheduling paused. New author and helper turns are instructed to skip local builds and tests. " +
      "Git hooks can still run local checks.";
  return `<section class="panel panel-pad host-local"><h2>Server build slots</h2>
    <p>${view.active_experiments ?? 0} active · ${view.queued_experiments ?? 0} queued · ${slots} configured ${slots === 1 ? "slot" : "slots"}</p>
    ${typeof allowed === "boolean" ? `<p>${localBuildStatus}</p>
      <div class="actions">${action("local-build-settings", "Local build settings")}</div>` : ""}
    ${slots ? "" : '<p class="hint">Start the server with <code>--build-slots N</code> to configure experiment slots.</p>'}
    </section>
    <section class="host-section"><h2>Shared build hosts</h2>
    <p class="hint">Use these servers only for builds and tests. Never deploy here, format disks or change the shared environment.</p>
    ${hosts.length ? `<div class="host-grid">${hosts.map(host => hostCard(host)).join("")}</div>`
    : '<p class="hint">Add a build host to check its SSH connection, load, and disk usage.</p>'}
    </section>`;
}

function clustersPage() {
  const hosts = view.cluster_hosts ?? [];
  const clusters = view.clusters ?? [];
  const root = view.config.ydb_root;
  const cards = hosts.map(host => hostCard(host, clusters.find(cluster => cluster.hosts.includes(host.id))));
  return `<section class="host-section">
    <div class="item-head"><h2>YDB clusters</h2>${action("add-cluster", "Add cluster")}</div>
    <p>${view.active_distributed ?? 0} active · ${view.queued_distributed ?? 0} queued</p>
    ${typeof root === "string" ? `<div class="item-head">
      <p>Controller directory · ${root ? `<code>${escapeHTML(root)}</code>` : "Not configured"}</p>
      ${action("ydb-settings", "Controller settings")}</div>` : ""}
    <p class="hint">Each run reserves the entire cluster and updates the existing YDB installation.
      The installed binary and database changes persist between runs.</p>
    ${clusters.length ? `<div class="host-grid">${clusters.map(clusterCard).join("")}</div>` : ""}
    </section>
    <section class="host-section"><h2>Dedicated cluster hosts</h2>
    <p class="hint">Each machine must belong to one cluster only. Never share it with other users or use it as a build host.</p>
    ${cards.length ? `<div class="host-grid">${cards.join("")}</div>`
    : '<p class="hint">Add at least one cluster host and wait for a successful SSH check before creating a cluster.</p>'}
    </section>`;
}

function paintHosts(html) {
  if (html === hostsMarkup) return;
  const content = $("#content");
  const {host, hostAction, cluster, clusterAction, action: focusedAction} = document.activeElement?.dataset ?? {};
  content.innerHTML = html;
  hostsMarkup = html;
  if (host && hostAction) {
    content.querySelector(`[data-host="${host}"][data-host-action="${hostAction}"]`)?.focus({preventScroll: true});
  } else if (cluster && clusterAction) {
    content.querySelector(`[data-cluster="${cluster}"][data-cluster-action="${clusterAction}"]`)?.focus({preventScroll: true});
  } else if (["local-build-settings", "add-cluster", "ydb-settings"].includes(focusedAction)) {
    content.querySelector(`[data-action="${focusedAction}"]`)?.focus({preventScroll: true});
  }
}

function discussionAnchors(discussion, focused) {
  const insideHistory = discussion.getBoundingClientRect().top <= 0;
  const rows = discussion.querySelectorAll("summary, .discussion-entry[open] .entry, .activity > .entry");
  const focusedDisclosure = focused?.closest("details[open]");
  const focusedEntries = [];
  const focusedMessages = [];
  const messages = [];
  const otherRows = [];
  for (const row of rows) {
    const {top, bottom} = row.getBoundingClientRect();
    if (top >= window.innerHeight) break;
    if (bottom <= 0) continue;
    const anchor = {id: row.id, top};
    if (row.classList.contains("entry") && row.contains(focused)) {
      focusedEntries.push(anchor);
    } else if (row.hasAttribute("data-discussion-message")) {
      if (focusedDisclosure?.contains(row)) focusedMessages.push(anchor);
      else messages.push(anchor);
    } else if (row === focused) {
      otherRows.unshift(anchor);
    } else if (insideHistory) {
      otherRows.push(anchor);
    }
  }
  // Prefer the passage in the focused turn, but a status change can filter out entire turns.
  return [...focusedEntries, ...focusedMessages, ...messages, ...otherRows];
}

function taskFocusSelector(order, focused) {
  if (!focused || !order.contains(focused)) return;
  if (focused.id) return `#${CSS.escape(focused.id)}`;
  if (focused.matches("summary")) {
    if (focused.parentElement.matches(".task-facts")) return ".task-facts > summary";
    if (focused.parentElement.matches(".task-options")) return ".task-options > summary";
  }
  if (focused.dataset.retry) return `[data-retry="${focused.dataset.retry}"][data-attempt="${focused.dataset.attempt}"]`;
  if (focused.dataset.skip) return `[data-skip="${focused.dataset.skip}"]`;
  if (focused.dataset.reviewDesign) {
    return `[data-review-design="${focused.dataset.reviewDesign}"][data-design-decision="${focused.dataset.designDecision}"]`;
  }
  if (focused.dataset.action === "toggle-discussion") return '[data-action="toggle-discussion"]';
  // Action names and message IDs can occur both in the main view and in a menu or preview.
  const region = [".detail-head", ".task-main", ".discussion-panel"].find(selector => focused.closest(selector));
  for (const attribute of ["data-message", "data-tab", "data-action"]) {
    if (focused.hasAttribute(attribute)) {
      return `${region} [${attribute}="${CSS.escape(focused.getAttribute(attribute))}"]`;
    }
  }
}

function draftSettings(task) {
  return {id: task.id, autoMerge: Boolean(task.auto_merge), humanReview: Boolean(task.human_code_review)};
}

function paintTaskBoard(content, liveUpdate, focused) {
  const queue = content.querySelector(".queue");
  const sameScope = queue?.dataset.scope === selectedRepository;
  if (!sameScope) {
    queueSearch = "";
    const search = content.querySelector("#task-search");
    if (search) search.value = "";
  }
  const order = view.detail && content.querySelector(`[data-current-task="${view.detail.id}"]`);
  if (view.detail && (!sameScope || !order)) {
    const selected = view.tasks.find(task => task.id === view.detail.id) || view.detail;
    if (queueSearch && !matchesTask(selected, queueSearch.trim().toLowerCase())) {
      queueSearch = "";
      content.querySelector("#task-search").value = "";
    }
    hiddenGroups().delete(queueGroup(selected));
  }
  const scrollTop = sameScope ? queue.scrollTop : 0;
  const control = focused?.dataset;
  const factsOpen = order?.querySelector(".task-facts")?.open;
  const optionsOpen = order?.querySelector(".task-options")?.open;
  const discussion = taskRoute?.tab === "activity" && order?.querySelector(".activity");
  const opened = discussion ? [...discussion.querySelectorAll("details[open] > summary")].map(row => row.id) : [];
  const focusSelector = order && taskFocusSelector(order, focused);
  const anchors = liveUpdate && discussion ? discussionAnchors(discussion, focused) : [];
  taskBoard(content);
  if (taskDiff?.tools !== undefined) paintReviewNotes(view.detail);
  // Live polls replace the draft on every tab, but only Overview and Edit draft show these settings.
  if (taskRoute?.tab === "overview" && view.detail?.state === "draft") {
    displayedDraftSettings = draftSettings(view.detail);
  }
  if (scrollTop) content.querySelector(".queue").scrollTop = scrollTop;
  if (!order && view.detail && !narrowQueue.matches) {
    content.querySelector('.queue [aria-pressed="true"]')?.scrollIntoView({block: "nearest"});
  }
  if (factsOpen && taskRoute.tab === "overview") content.querySelector(".task-facts").open = true;
  if (optionsOpen) content.querySelector(".task-options").open = true;
  for (const id of opened) {
    const summary = document.getElementById(id);
    if (summary) summary.parentElement.open = true;
  }
  if (sameScope && control?.group) {
    content.querySelector(`[data-group="${control.group}"]`)?.focus({preventScroll: true});
  } else if (sameScope && control?.task) {
    content.querySelector(`[data-task="${control.task}"]`)?.focus({preventScroll: true});
  } else if (sameScope && ["new", "previous-task", "next-task", "next-decision"].includes(control?.action)) {
    content.querySelector(`[data-action="${control.action}"]`)?.focus({preventScroll: true});
  } else if (control?.tab && control.tab === taskRoute?.tab) {
    content.querySelector('[data-tab][aria-current="true"]')?.focus({preventScroll: true});
  } else if (focusSelector) {
    content.querySelector(focusSelector)?.focus({preventScroll: true});
  }
  for (const anchor of anchors) {
    const row = document.getElementById(anchor.id);
    if (!row) continue;
    const {top, height} = row.getBoundingClientRect();
    if (!height) continue;
    window.scrollBy(0, top - anchor.top);
    break;
  }
}

function restoreAnswerFocus(content, focused) {
  if ($("#dialog").open || document.activeElement !== document.body) return;
  const {answer, choice} = focused.dataset;
  const button = [...content.querySelectorAll(`[data-answer="${Number(answer)}"]`)]
    .find(candidate => candidate.dataset.choice === choice);
  if (!button || button.textContent !== focused.textContent) return;

  // A resumed turn can ask again under the same ID, even with identical suggestions.
  const before = focused.closest(".input-answers").dataset;
  const after = button.closest(".input-answers").dataset;
  const question = control => control.closest(".entry").querySelector(".turn-question")?.textContent;
  if (before.answerTask === after.answerTask && before.attempt === after.attempt && question(focused) === question(button)) {
    button.focus({preventScroll: true});
  }
}

function paint({liveUpdate = false, pendingFocus} = {}) {
  if ($("#content").inert) return;
  if (page !== "tasks" || taskRoute?.tab !== "code_review" || !view.repositories.includes(view.detail?.repository)) {
    taskDiff = null;
  }
  if (inlineReview && (!taskDiff || taskDiff.key !== comparisonKey(view.detail))) {
    leaveReviewLine(page === "tasks" && taskRoute?.tab === "code_review" && view.detail?.id === inlineReview.task);
  }
  if (page === "repositories" && !view.repositories.includes(selectedRepository)) {
    selectRepository(view.repositories[0] || "");
  }
  const activeRepository = ["repositories", "tasks", "prorab"].includes(page) ? selectedRepository : "";
  const allTasks = page === "tasks" && !activeRepository;
  let title = label(page);
  if (activeRepository) title = repoName(activeRepository);
  if (allTasks) title = "All tasks";
  $("#page-title").textContent = title;
  $(".workspace").classList.toggle("task-context", page === "tasks");
  const pickerName = $("#repository-name");
  pickerName.textContent = activeRepository || allTasks ? title : "Repositories";
  pickerName.title = activeRepository;
  $("#repository-nav").hidden = !activeRepository;
  // Repository overview receives tasks from all checkouts, unlike the scoped queue.
  if (activeRepository) {
    $("#task-count").textContent = view.tasks.filter(task => task.repository === activeRepository).length;
  }
  const showRepositoryFilter = page === "turns" && view.repositories.length > 0;
  const showMergedFilter = page === "tasks";
  $("#repo-tools").hidden = !showRepositoryFilter && !showMergedFilter;
  $("#scope-label").hidden = !showRepositoryFilter;
  $("#merged-label").hidden = !showMergedFilter;
  if (showRepositoryFilter) $("#repo-filter").innerHTML = repoOptions(turnsRepository, "All repositories");
  paintRepositoryMenu(activeRepository);
  $("#scheduler-status").textContent = view.config.halted ? "Halted" : "Running";
  $(".scheduler-link").classList.toggle("halted", Boolean(view.config.halted));
  $("#agent-count").textContent = `${view.active ?? 0}/${view.config.parallelism} agents`;
  $("#queued-count").textContent = `${view.counts.queued} queued`;
  const waiting = $("#waiting-count");
  const firstWaiting = view.tasks.find(task => task.waiting_input);
  waiting.hidden = !view.counts.waiting;
  waiting.disabled = !firstWaiting;
  waiting.title = firstWaiting ? `Open task #${firstWaiting.id} · ${firstWaiting.title}` : "";
  waiting.textContent = `${view.counts.waiting} waiting for input`;
  for (const button of document.querySelectorAll("[data-page], [data-repository-page], [data-action=all-tasks]")) {
    if (button.dataset.page === page ||
        (activeRepository && button.dataset.repositoryPage === page) ||
        (allTasks && button.dataset.action === "all-tasks")) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  let headerAction;
  let headerLabel;
  if (activeRepository && page === "repositories") {
    headerAction = "new";
    headerLabel = "+ New task";
  } else if (page === "helper" && view.repositories.length) {
    headerAction = "helper";
    headerLabel = "Ask helper";
  } else if (page === "build-hosts") {
    headerAction = "add-build-host";
    headerLabel = "Add build host";
  } else if (page === "clusters") {
    headerAction = "add-cluster-host";
    headerLabel = "Add cluster host";
  }
  const actions = $("#page-actions");
  // Keep the focused action button when repository details finish loading.
  if (actions.firstElementChild?.dataset.action !== headerAction) {
    actions.innerHTML = headerAction ? action(headerAction, headerLabel, true) : "";
  }
  if (page === "build-hosts") return paintHosts(buildHostsPage());
  if (page === "clusters") return paintHosts(clustersPage());
  hostsMarkup = null;
  const content = $("#content");
  const focusOnBody = document.activeElement === document.body;
  const focused = focusOnBody ? pendingFocus : document.activeElement;
  const focusedControl = focused?.dataset;
  let focusedTaskLink = focusedControl?.taskLink;
  if (page === "tasks") paintTaskBoard(content, liveUpdate, focused);
  if (page === "repositories") {
    content.innerHTML = repositoriesPage(selectedRepository);
    if (repositoryPanel) {
      if (focusOnBody) focusedTaskLink ??= repositoryPanel.focusedTaskLink;
      // The branch list may be replaced briefly by a loading state.
      repositoryPanel.focusedTaskLink = !repositoryPanel.result && !repositoryPanel.error ? focusedTaskLink : null;
    }
  }
  if (page === "dashboard") {
    const scrollLeft = content.querySelector(".stage-table")?.scrollLeft ?? 0;
    content.innerHTML = dashboardPage();
    if (view.dashboard) paintDashboardRuntime(view.dashboard.runtime);
    const table = content.querySelector(".stage-table");
    if (table) table.scrollLeft = scrollLeft;
    if (focusedControl?.dashboardLink !== undefined) {
      content.querySelector(`[data-page="${focusedControl.page}"]`)?.focus({preventScroll: true});
    } else if (focused?.matches?.(".stage-table")) table?.focus({preventScroll: true});
  }
  if (page === "prorab") content.innerHTML = prorabPage();
  if (page === "builds") content.innerHTML = buildsPage();
  if (page === "turns") content.innerHTML = turnsPage();
  if (page === "helper") content.innerHTML = `<section class="panel"><div class="panel-head">
    <h2>Instance conversation</h2></div><div class="panel-pad">${thread(view.helper)}</div></section>`;
  expireMergeRetries();
  if (focusedTaskLink) {
    const link = [...content.querySelectorAll("a[data-task-link]")]
      .find(anchor => anchor.dataset.taskLink === focusedTaskLink);
    link?.focus({preventScroll: true});
  }
  if (focusedControl?.answer) {
    restoreAnswerFocus(content, focused);
  } else if (focusedControl?.sortOrder) {
    const sort = content.querySelector("[data-sort-order]");
    if (sort?.dataset.sortOrder === focusedControl.sortOrder) sort.focus({preventScroll: true});
  } else if (page === "turns" && focusedControl?.investigation) {
    content.querySelector(`#${focused.id}`)?.focus({preventScroll: true});
  } else if (focusedControl?.selectTurn) {
    content.querySelector(`[data-select-turn="${Number(focusedControl.selectTurn)}"]`)?.focus({preventScroll: true});
  } else if (focusedControl?.action === "retry-selected") {
    content.querySelector('[data-action="retry-selected"]')?.focus({preventScroll: true});
  } else if (focusedControl?.retryFeedback !== undefined) {
    content.querySelector("[data-retry-feedback]")?.focus({preventScroll: true});
  }
}

function field(name, title, value = "", type = "text", required = false) {
  const must = required ? " required" : "";
  const content = escapeHTML(value);
  return `<label>${title}` + (type === "textarea"
    ? `<textarea name="${name}"${must}>\n${content}</textarea>`
    : `<input name="${name}" type="${type}" value="${content}"${must}>`) + "</label>";
}

function setEditorPending(pending) {
  const submit = $("#submit-task");
  const newTaskPending = pending && !submit.hidden;
  $("#save").disabled = pending;
  submit.disabled = pending;
  $("#fields").inert = newTaskPending;
  $("#form-status").hidden = !newTaskPending;
  $(".dialog-foot [data-action=close]").textContent = newTaskPending ? "Close" : "Cancel";
}

function modal(title, fields, submitText, callback, {showSubmitTask = false, reviewAnchor} = {}) {
  leaveReviewLine();
  $("#dialog-title").textContent = title;
  $("#fields").innerHTML = fields;
  const save = $("#save");
  save.textContent = submitText;
  save.classList.toggle("primary", !showSubmitTask);
  $("#submit-task").hidden = !showSubmitTask;
  setEditorPending(false);
  $("#form-error").textContent = "";
  $("#draft-conflict").innerHTML = "";
  submitEditor = callback;
  reviewMessageKey = null;
  if (reviewAnchor) return openReviewLine(reviewAnchor);
  $("#dialog").showModal();
  ($("#fields").querySelector("input,textarea,select,button") ?? $(".dialog-foot [data-action=close]")).focus();
}

async function submitTask(task, settings) {
  if (taskSubmissions.get(task)?.pending) return false;
  const pending = {pending: true};
  taskSubmissions.set(task, pending);
  if (page === "tasks" && view?.detail?.id === task) paint();
  let feedback;
  try {
    const {warning} = await api("submit", {
      task,
      human_design_review: settings.human_design_review == null ? undefined : Boolean(settings.human_design_review),
      human_code_review: settings.human_code_review == null ? undefined : Boolean(settings.human_code_review),
      expected_auto_merge: Boolean(settings.auto_merge),
    });
    if (warning) feedback = {warning};
    return true;
  } catch (error) {
    feedback = {error: error.message};
    return false;
  } finally {
    // Disconnecting or deleting the task discards its pending submission feedback.
    if (taskSubmissions.get(task) === pending) {
      if (feedback) taskSubmissions.set(task, feedback);
      else taskSubmissions.delete(task);
    }
  }
}

const autoMergeWarning = '<p class="hint">Changing a GitHub pull request’s target during automatic merge can land it on the new target branch.</p>';

function showDraftConflict(conflicts) {
  const names = {criteria: "acceptance criteria", revision: "starting revision", branch: "branch name"};
  const saved = Object.entries(conflicts).map(([key, value]) =>
    `<label>Saved ${names[key] ?? escapeHTML(key)}<textarea readonly>\n${escapeHTML(value)}</textarea></label>`);
  $("#draft-conflict").innerHTML = `<p class="hint">Compare the saved values below with your edits above.
    Copy any changes you want to keep into your fields, then confirm and save again.</p>
    ${saved.join("")}
    <label class="check"><input type="checkbox" id="confirm-draft-edit">
      I’ve reviewed these values. Apply my edits over this version.</label>`;
}

function draftPriority(value, edit) {
  const number = Number(value);
  if (Number.isSafeInteger(number)) return number;
  // Guarded edits can round-trip CLI priorities as decimal text without rounding.
  if (edit && /^-?\d{1,19}$/.test(value)) return value;
  throw new Error(edit ? "Enter a signed 64-bit whole-number priority." :
    "Enter a whole-number priority between −9007199254740991 and 9007199254740991.");
}

function draftRef(value) {
  return value.trim() || null;
}

function growDraftDescription() {
  const description = $("#fields [name=description]");
  // Browsers without field-sizing need an explicit height. Keep a larger manual resize.
  if (!("fieldSizing" in description.style) && description.scrollHeight > description.clientHeight) {
    const border = description.offsetHeight - description.clientHeight;
    description.style.height = `${description.scrollHeight + border}px`;
  }
}

function updateDraftOptions() {
  const checked = name => $(`#fields [name=${name}]`).checked;
  const review = [];
  if (checked("human_design_review")) review.push("You approve the design");
  else if (checked("design")) review.push("Automated design review");
  review.push(checked("human_code_review") ? "You review code first" : "Automated code review");
  review.push(checked("auto_merge") ? "Auto-merge after approval" : "Manual merge");
  if (!checked("experiments")) review.push("Experiments off");
  $("#draft-review-plan").textContent = review.join(" · ");

  const revision = $("#fields [name=revision]").value.trim() || "Latest local main";
  const branch = $("#fields [name=branch]").value.trim() || "Generated branch";
  const priority = $("#fields [name=priority]").value || "0";
  $("#draft-git-plan").textContent = `${revision} → ${branch} · Priority ${priority}`;
}

function offerDraftRecovery(error) {
  // Keep each dismissed attempt outside the poll's transient notice and the shared editor.
  const {draftForm, message} = error;
  const entry = document.createElement("div");
  entry.className = "panel-pad";
  entry.innerHTML = `<p class="error">${escapeHTML(message)}</p>
    <div class="actions"><button type="button">Reopen draft form</button>
      <button type="button">Discard form</button></div>`;
  const [reopen, discard] = entry.querySelectorAll("button");
  reopen.addEventListener("click", () => {
    taskForm(false);
    for (const field of $("#fields").querySelectorAll("[name]")) {
      if (field.type === "checkbox") field.checked = draftForm.has(field.name);
      else field.value = draftForm.get(field.name);
    }
    growDraftDescription();
    updateDraftOptions();
    entry.remove();
    showEditorError(error, true);
  });
  discard.addEventListener("click", () => entry.remove());
  $("#draft-recoveries").append(entry);
}

function taskForm(edit) {
  const task = edit ? view.detail : {experiments: true};
  const displayed = {...task, design: Boolean(task.design), experiments: Boolean(task.experiments),
    human_design_review: Boolean(task.human_design_review), human_code_review: Boolean(task.human_code_review),
    branch: task.branch ?? null, revision: task.revision ?? null, auto_merge: Boolean(task.auto_merge)};
  const original = {...displayed, ...task.draft_guards};
  let conflicts;
  const conflictGuards = {};
  const repository = selectedRepository;
  const onlyCheckout = view.repositories.length === 1 ? view.repositories[0] : "";
  const checkout = edit
    ? `<div class="draft-repository">Repository<span class="mono">${escapeHTML(task.repository)}</span></div>`
    : repoField(repository, onlyCheckout);
  const fields = `<div class="draft-editor">
    <div class="draft-settings">
      ${checkout}
      ${field("title", '<span>Title <small>Leave blank to use the description</small></span>', task.title)}
    </div>
    ${field("description", "Description", task.description, "textarea")}
    ${field("criteria", "Acceptance criteria", task.criteria, "textarea")}
    <div class="draft-options">
      <details>
        <summary>Review and merge <span id="draft-review-plan"></span></summary>
        <label class="check"><input type="checkbox" name="design" ${task.design ? "checked" : ""}> Start with a design review</label>
        <label class="check"><input type="checkbox" name="human_design_review" ${task.human_design_review ? "checked" : ""}> Ask me to approve the design after automated design review</label>
        <label class="check"><input type="checkbox" name="human_code_review" ${task.human_code_review ? "checked" : ""}> Ask me to review code before automated code review</label>
        <label class="check"><input type="checkbox" name="experiments" ${task.experiments ? "checked" : ""}> Allow experiments</label>
        <label class="check"><input type="checkbox" name="auto_merge" ${task.auto_merge ? "checked" : ""}> Merge automatically after code approval</label>
        ${autoMergeWarning}
      </details>
      <details>
        <summary>Git and priority <span id="draft-git-plan"></span></summary>
        <div class="draft-settings">
          ${field("priority", "Priority (optional)", task.priority, "number")}
          ${field("revision", "Starting revision (optional)", task.revision)}
        </div>
        <p class="hint">Defaults to priority 0 and the latest local main commit at submission.</p>
        ${field("branch", "Branch name (optional)", task.branch)}
        <p class="hint">Use area/component/feature, for example storage/disk/improve-trim-admission. Leave blank to generate a name.</p>
      </details>
    </div>
  </div>`;
  modal(edit ? "Edit draft" : "New task", fields, "Save draft", async (form, submitter, isCurrent) => {
    const submitNow = !edit && submitter === $("#submit-task");
    const values = {...Object.fromEntries(form), design: form.has("design"),
      human_design_review: form.has("human_design_review"),
      human_code_review: form.has("human_code_review"),
      experiments: form.has("experiments"), auto_merge: form.has("auto_merge"),
      priority: draftPriority(form.get("priority"), edit), revision: draftRef(form.get("revision")),
      branch: draftRef(form.get("branch"))};
    // Polls can replace view.detail while the dialog is open. Only explicit review
    // advances the comparison, and only to the values shown in the conflict.
    const expected = {};
    if (edit) {
      const reviewed = conflicts && $("#draft-conflict #confirm-draft-edit").checked;
      for (const key of Object.keys(values)) {
        if (reviewed && key in conflicts) expected[key] = conflictGuards[key];
        else if (values[key] === displayed[key]) delete values[key];
        else expected[key] = original[key];
      }
      if (typeof expected.priority === "number" && !Number.isSafeInteger(expected.priority)) {
        throw new Error("Restart the server and reopen the draft to compare this priority exactly.");
      }
    }
    // The operator can dismiss the editor and review the draft again before the save returns.
    if (edit && ("auto_merge" in values || "human_code_review" in values)) {
      displayedDraftSettings = draftSettings({...task, ...values});
    }
    let result;
    try {
      result = edit ? await api("edit-draft", {...values, task: task.id, expected}) : await api("draft", values);
      if (!edit && (!Number.isSafeInteger(result?.id) || result.id < 1 || result.repository !== values.repo)) {
        throw new Error("The server response did not identify the new draft in the selected repository.");
      }
    } catch (error) {
      if (!edit && isUncertainWrite(error)) {
        const title = values.title.trim() ? `“${values.title}”` :
          "a title generated from the first nonblank line of your description";
        const recovery = new Error(`The draft may already exist. Before trying again, open Zavod in another tab and select ` +
          `${values.repo}. Check the task list for ${title}.\n\n${error.message}`);
        recovery.draftForm = form;
        throw recovery;
      }
      if (edit && isCurrent() && error.status === 409 && error.conflicts) {
        conflicts = {...conflicts, ...error.conflicts};
        // A later conflict can replace a long saved value with short text or vice versa.
        Object.assign(conflictGuards, error.conflicts, error.draftGuards);
        showDraftConflict(conflicts);
      }
      throw error;
    }
    for (const setting of ["human_design_review", "human_code_review"]) {
      if (setting in values && Boolean(result[setting]) !== values[setting]) {
        throw new Error(`The server did not save the requested ${setting.replaceAll("_", " ")} setting.`);
      }
    }
    if ("auto_merge" in values && ![values.auto_merge, Number(values.auto_merge)].includes(result.auto_merge)) {
      throw new Error("The server did not save the requested automatic merge setting. Refresh and review the draft.");
    }
    if (submitNow) {
      const submitted = await submitTask(result.id, values);
      if (!isCurrent() && page === "tasks" && view?.detail?.id === result.id) {
        if (submitted) refreshView();
        else paint();
      }
    }
    if (edit && !taskSubmissions.get(task.id)?.pending) taskSubmissions.delete(task.id);
    if (isCurrent()) selectTasks(edit ? repository : result.repository, result.id);
  }, {showSubmitTask: !edit});
  const description = $("#fields [name=description]");
  description.addEventListener("input", growDraftDescription);
  $("#fields .draft-options").addEventListener("input", updateDraftOptions);
  growDraftDescription();
  updateDraftOptions();
  if (edit || repository || onlyCheckout) description.focus();
  if (edit) {
    // Compare controls after browser line-break normalization and the same trimming
    // used on submit. Keep the exact server values for the write guard.
    for (const input of $("#fields").querySelectorAll('input[type="text"], textarea')) {
      displayed[input.name] = ["revision", "branch"].includes(input.name) ? draftRef(input.value) : input.value;
    }
    displayedDraftSettings = draftSettings(task);
  }
}

function clusterLabels(form) {
  return form.get("labels").split(",").map(label => label.trim()).filter(Boolean);
}

async function scheduleExperiment(request) {
  const ydb = Boolean(request.cluster);
  const session = token;
  try {
    // Both commands return the task as it was when the turn was queued.
    const result = await api(ydb ? "cluster-experiment" : "experiment", request);
    if (result?.id !== request.task || result.revision !== request.revision ||
        !hasApprovedRevision(result) || ![1, true].includes(result.experiments) || result.error) {
      const detail = typeof result?.error === "string" && result.error;
      throw new Error(detail || "The response did not confirm the requested task and revision.");
    }
  } catch (error) {
    if (session !== token) return;
    if (!isUncertainWrite(error)) throw error;
    const warning = new Error(`The experiment may already be scheduled for task #${request.task}. ` +
      `Check Activity for a matching experiment at revision ${request.revision.slice(0, 12)} before submitting again.` +
      (ydb ? " Repeating this YDB query can change persistent data again." : ""));
    warning.recoveryLink = {href: taskUrl(request.task, "activity", "turns"), label: "Open Activity in a new tab"};
    warning.detail = error.message;
    throw warning;
  }
}

function showSubmissionWarning(warning, current) {
  // A dismissed form's response must survive polling without overwriting a newer dialog.
  const alert = current ? $("#form-error") : document.createElement("p");
  alert.textContent = warning.message + " ";
  const link = document.createElement("a");
  link.href = warning.recoveryLink.href;
  link.target = "_blank";
  link.rel = "opener"; // Let this same-origin tab inherit the session without putting the token in the URL.
  link.textContent = warning.recoveryLink.label;
  alert.append(link);
  if (warning.detail) alert.append("\n" + warning.detail);
  if (current) {
    link.focus();
    alert.scrollIntoView({block: "start"});
  } else {
    alert.className = "error panel-pad";
    alert.setAttribute("role", "alert");
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.textContent = "Dismiss";
    dismiss.onclick = () => alert.remove();
    alert.append(" ", dismiss);
    $("#submission-warnings").append(alert);
  }
}

function experimentForm({id: task, revision}) {
  const fields = `<label>Run on<select id="experiment-target" name="deployment">
      <option value="local">Local</option><option value="ydb">YDB cluster</option>
    </select></label>
    <fieldset id="local-experiment">${field("scenario", "Scenario", "", "textarea", true)}</fieldset>
    <fieldset id="ydb-experiment" hidden disabled>
      <p class="hint">Zavod uses <code>ydbd_slice</code> to update the installed YDB binary to revision
        <code>${escapeHTML(revision.slice(0, 12))}</code>. The YDB CLI then runs the YQL below as written.
        Database changes persist.</p>
      ${field("scenario", "YQL query", "", "textarea", true)}
      ${field("slice", "YDB slice name (optional)")}
      <label>Minimum cluster hosts<input type="number" min="1" name="min_hosts" value="1" required></label>
      ${field("labels", "Required cluster labels (comma-separated)")}
    </fieldset>
    ${field("pass_condition", "Pass condition", "", "textarea", true)}`;
  modal("Schedule experiment", fields, "Schedule experiment", form => {
    const request = {task, revision, scenario: form.get("scenario"), pass_condition: form.get("pass_condition")};
    if (form.get("deployment") === "ydb") {
      request.cluster = {deployment: "ydb", min_hosts: Number(form.get("min_hosts")), labels: clusterLabels(form)};
      const slice = form.get("slice")?.trim();
      if (slice) request.cluster.slice = slice;
    }
    return scheduleExperiment(request);
  });
  $("#fields #experiment-target").addEventListener("change", ({target}) => {
    const ydb = target.value === "ydb";
    const localFields = $("#fields #local-experiment");
    const ydbFields = $("#fields #ydb-experiment");
    localFields.hidden = localFields.disabled = ydb;
    ydbFields.hidden = ydbFields.disabled = !ydb;
  });
}

function repositoryFields(resource) {
  // Keep the paths behind the checkboxes stable while a live refresh changes the inventory.
  const allowed = resource?.repositories ?? [];
  const paths = [...new Set([...view.repositories, ...allowed])];
  const fields = paths.length ? `<fieldset class="resource-repositories"><legend>Allowed repositories</legend>
    <p class="hint">Leave all unchecked to allow every repository, including new ones.</p>
    ${paths.map((path, index) => `<label class="check"><input type="checkbox" name="repository-${index}"
      ${allowed.includes(path) ? "checked" : ""}>${escapeHTML(path)}${view.repositories.includes(path) ? "" : " (removed)"}</label>`).join("")}
    </fieldset>` : "";
  return {fields, read: form => paths.length ? paths.filter((path, index) => form.has("repository-" + index)) : undefined};
}

function clusterForm(cluster) {
  const repositories = repositoryFields(cluster);
  const hosts = view.cluster_hosts.filter(host =>
    !view.clusters.some(item => item.id !== cluster?.id && item.hosts.includes(host.id)));
  const fields = field("name", "Cluster name", cluster?.name, "text", true) +
    field("slice", "YDB slice name", cluster?.slice, "text", true) +
    `<p class="hint">Use the name of the slice description provisioned on the controller.
      Select every host in that description.</p>` +
    field("labels", "Capability labels (comma-separated)", cluster?.labels.join(", ")) +
    repositories.fields +
    `<p class="hint">Choose at least one verified cluster host. Check the SSH connection if a host is unavailable.</p>` +
    hosts.map(host => `<label class="check"><input type="checkbox" name="member-${host.id}"
      ${cluster?.hosts.includes(host.id) ? "checked" : ""} ${host.member_key || cluster?.hosts.includes(host.id) ? "" : "disabled"}>
      ${escapeHTML(host.name)} · ${escapeHTML(host.hostname)}${host.member_key ? "" : " (unavailable)"}</label>`).join("");
  modal(cluster ? "Edit cluster" : "Add cluster", fields, "Save cluster", form => {
    const slice = form.get("slice").trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(slice)) {
      throw new Error("Use up to 64 letters, digits, underscores or hyphens for the slice name. Start with a letter or digit.");
    }
    const members = hosts.filter(host => form.has("member-" + host.id))
      .map(host => ({host: host.id, key: host.member_key}));
    if (!members.length) throw new Error("Select at least one dedicated cluster host.");
    return api(cluster ? "edit-cluster" : "add-cluster", {
      cluster: cluster?.id, version: cluster?.version, name: form.get("name"), deployment: "ydb", slice,
      labels: clusterLabels(form), members, repositories: repositories.read(form),
    });
  });
}

function hostForm(kind, host) {
  const repositories = kind === "build" ? repositoryFields(host) : null;
  const policy = kind === "cluster"
    ? "Reserve this machine for one YDB cluster. It must already have YDB installed and be free of other users and build workloads. " +
      "As the SSH user, create <code>~/.zavod-cluster-hosts</code> with mode <code>0700</code> on local storage " +
      "or set <code>ZAVOD_CLUSTER_HOST_LOCK_DIR</code> to an existing private directory."
    : "Shared build hosts are for builds and tests only.";
  const destination = kind === "cluster" ? "Hostname, IPv4 address, or SSH alias" : "Hostname, IP address, or SSH alias";
  const fields = `<p class="hint">${policy}</p>` + field("name", "Display name", host?.name, "text", true) +
    field("hostname", destination, host?.hostname, "text", true) +
    `<div class="draft-settings">
      ${field("ssh_user", "SSH user (optional)", host?.ssh_user)}
      <label>SSH port (optional)<input name="port" type="number" min="1" max="65535" value="${escapeHTML(host?.port)}"></label>
    </div><p class="hint">Leave user and port blank to use the SSH defaults. The Zavod server account supplies credentials and trusted host keys.</p>` +
    (repositories?.fields ?? "");
  const operation = host ? "edit" : "add";
  modal(`${label(operation)} ${kind} host`, fields, `Save ${kind} host`, form => {
    const port = form.get("port");
    const values = {name: form.get("name"), hostname: form.get("hostname"),
      ssh_user: form.get("ssh_user").trim() || null, port: port ? Number(port) : null};
    if (host) {
      for (const key of Object.keys(values)) {
        if (values[key] === host[key]) delete values[key];
      }
    }
    return api(`${operation}-${kind}-host`, {host: host?.id, version: host?.version, ...values,
      repositories: repositories?.read(form)});
  });
}

function readReviewMessage(key) {
  return sessionStorage.getItem(key) ?? unsavedReviewMessages.get(key);
}

function updateReviewStorageWarning() {
  window.onbeforeunload = unsavedReviewMessages.size ? beforeReviewUnload : null;
  if (reviewMessageKey) {
    $("#review-storage-warning").hidden = !unsavedReviewMessages.has(reviewMessageKey);
  }
}

function saveReviewMessage(key, draft) {
  try {
    sessionStorage.setItem(key, draft);
    unsavedReviewMessages.delete(key);
  } catch {
    // Never restore an older edit if the latest one is too large for this tab.
    sessionStorage.removeItem(key);
    unsavedReviewMessages.set(key, draft);
  }
}

function retryReviewMessages() {
  for (const [key, draft] of unsavedReviewMessages) {
    // A failed save left the key empty. Don't overwrite a newer edit from another document.
    if (sessionStorage.getItem(key) === null) saveReviewMessage(key, draft);
    else unsavedReviewMessages.delete(key);
  }
  updateReviewStorageWarning();
}

function beforeReviewUnload(event) {
  retryReviewMessages();
  if (unsavedReviewMessages.size) event.preventDefault();
}

function discardReviewMessage(key) {
  if (!key) return;
  unsavedReviewMessages.delete(key);
  sessionStorage.removeItem(key);
  if (key === reviewMessageKey) $("#fields textarea").value = "";
  retryReviewMessages();
}

function clearReviewMessages() {
  unsavedReviewMessages.clear();
  if (reviewMessageKey) $("#fields textarea").value = "";
  updateReviewStorageWarning();
  const keys = Array.from({length: sessionStorage.length}, (_, index) => sessionStorage.key(index));
  for (const key of keys) {
    if (key.startsWith(reviewMessagePrefix)) sessionStorage.removeItem(key);
  }
}

function openReviewLine({index, side}) {
  const button = reviewMarker(index, side);
  const dialog = $("#dialog");
  inlineReview = {task: view.detail.id, index, side};
  button.closest(".diff-row").append(dialog);
  button.focus({preventScroll: true});
  dialog.show();
  dialog.scrollIntoView({block: "nearest"});
  $("#fields textarea").focus({preventScroll: true});
}

// A line editor shares the review form and draft lifecycle. Move it out of the
// diff before replacing the rows. A new comparison must never inherit its text.
function leaveReviewLine(comparisonChanged = false) {
  if (!inlineReview) return;
  inlineReview = null;
  const dialog = $("#dialog");
  const wasOpen = dialog.open;
  if (wasOpen) dialog.close();
  document.body.append(dialog);
  if (comparisonChanged && wasOpen) {
    dialog.showModal();
    $("#save").disabled = true;
    $("#form-error").textContent = "The comparison changed. Copy your comment and review the current diff.";
    $("#fields textarea").focus();
  }
}

function reviewModal(locationKey, title, fields, submitText, submit, reviewAnchor) {
  let key;
  let draft;
  fields += `<p id="review-storage-warning" class="error" role="alert" hidden>` +
    `This draft could not be saved in this tab. Copy the text before leaving the page.</p>`;
  modal(title, fields, submitText, async (...args) => {
    // Both the selected range and its text can change while the request is pending.
    const sentKey = key;
    const sent = draft;
    await submit(...args);
    if (sent && readReviewMessage(sentKey) === sent) discardReviewMessage(sentKey);
  }, {reviewAnchor});
  const field = $("#fields textarea");
  function selectDraft(nextLocationKey) {
    key = reviewMessagePrefix + nextLocationKey;
    draft = readReviewMessage(key);
    field.value = draft ? JSON.parse(draft).message : "";
    reviewMessageKey = key;
    updateReviewStorageWarning();
  }
  selectDraft(locationKey);
  field.addEventListener("input", () => {
    if (!field.value) {
      draft = null;
      return discardReviewMessage(key);
    }
    // Keep edits distinct even if another document in this tab retypes the same text.
    const edit = crypto.getRandomValues(new Uint32Array(4)).join("-");
    draft = JSON.stringify({edit, message: field.value});
    saveReviewMessage(key, draft);
    updateReviewStorageWarning();
  });
  return selectDraft;
}

function startReviewSelection(event) {
  if (event.button !== 0 || event.pointerType !== "mouse") return;
  const button = event.target.closest("[data-review-line]");
  if (!button) return;
  const panel = taskDiff;
  const anchor = panel.locations[button.dataset.reviewLine];
  const start = button.closest(".diff-row");
  const file = button.closest(".task-diff");
  const drag = new AbortController();
  const options = {signal: drag.signal};
  const highlighted = [];
  let endpoint;
  let range;

  function clear() {
    for (const row of highlighted) row.classList.remove("review-selected");
    highlighted.length = 0;
  }

  function update(pointer) {
    const row = document.elementFromPoint(pointer.clientX, pointer.clientY)?.closest(".diff-row");
    if (row === endpoint) return;
    endpoint = row;
    clear();
    range = null;
    // Split rows on opposite sides have different parents, even when both show the same context.
    if (!row || row.parentElement !== start.parentElement) return;
    const control = row.querySelector("[data-review-line]") ?? row.querySelector("[data-base-line]");
    if (!control) return;
    let first = anchor;
    let last = panel.locations[control.dataset.reviewLine ?? control.dataset.baseLine];
    if (first.side === "base") last = last.base ?? last;
    if (last.side === "base") first = first.base ?? first;
    // Each side of each hunk has its own array, even across files with identical paths.
    if (first.lines !== last.lines) return;
    const backwards = first.line > last.line;
    if (backwards) [first, last] = [last, first];
    range = {first, last, button: backwards ? button : control};
    const end = backwards ? start : row;
    const selector = first.side === "base" ? ".context, .removed" : ".context, .added";
    for (let current = backwards ? row : start; current; current = current.nextElementSibling) {
      if (current.matches(selector)) {
        current.classList.add("review-selected");
        highlighted.push(current);
      }
      if (current === end) break;
    }
  }

  function finish(pointer) {
    if (pointer.pointerId !== event.pointerId) return;
    drag.abort();
    const released = pointer.type === "pointerup" && panel === taskDiff && !$("#content").inert;
    if (released) update(pointer);
    clear();
    if (released && range) reviewLine(range.first, range.last.line, range.button);
  }

  // Capture on the file so the click following release cannot reopen the starting line.
  file.setPointerCapture(event.pointerId);
  file.addEventListener("pointermove", pointer => {
    if (pointer.pointerId === event.pointerId && panel === taskDiff) update(pointer);
  }, options);
  file.addEventListener("pointerup", finish, options);
  file.addEventListener("pointercancel", finish, options);
  file.addEventListener("lostpointercapture", finish, options);
  update(event);
}

function currentDraft({key, target}) {
  if (page !== "tasks" || taskRoute?.tab !== "code_review" || taskRoute.id !== target.task ||
      !view.detail || reviewKey(view.detail) !== key || pendingReviews.has(key)) return null;
  const draft = reviewDraft(view.detail);
  return !draft.stale && sameReview(target, draft.target) ? draft : null;
}

function saveComments(draft, comments) {
  const {key, target} = draft;
  const current = currentDraft(draft);
  if (!current || JSON.stringify(current.comments) !== JSON.stringify(draft.comments)) {
    throw new Error("The review changed. Reopen the current diff.");
  }
  try {
    sessionStorage.setItem(key, JSON.stringify({...target, comments}));
  } catch {
    throw new Error("Not enough storage in this tab. Try fewer or shorter comments.");
  }
}

function editComment(index) {
  const draft = reviewDraft(view.detail);
  const comment = draft.comments[index];
  if (!draft.target || draft.stale || !comment || pendingReviews.has(draft.key)) return;
  modal("Edit pending comment", commentSource(comment.source) + field("message", "Comment", comment.message, "textarea", true),
    "Save", form => {
      const message = form.get("message").trim();
      if (!message) throw new Error("Enter a comment.");
      const comments = draft.comments.slice();
      comments[index] = {...comment, message};
      saveComments(draft, comments);
    });
  $("#fields textarea").focus();
}

function importedComment({source, message, path, side, line, end_line, blob}, locations) {
  const general = {general: true, source, message};
  if (!blob || !["LEFT", "RIGHT"].includes(side) || !Number.isSafeInteger(line) ||
      !Number.isSafeInteger(end_line) || line < 1 || end_line < line) return general;
  const target = side === "LEFT" ? "base" : "revision";
  // A location's lines contain only its side of this hunk, including context.
  const verified = locations.some(row => {
    const start = target === "base" && row.base ? row.base : row;
    return start.path === path && start.side === target && start.blob === blob && start.line === line &&
      start.offset + end_line - line < start.lines.length;
  });
  if (!verified) return general;
  const comment = {source, message, path, side: target, line};
  if (end_line > line) comment.end_line = end_line;
  return comment;
}

function importComments() {
  const draft = reviewDraft(view.detail);
  const panel = taskDiff;
  if (!panel?.hosted || !draft.target || draft.stale || pendingReviews.has(draft.key)) return;
  const existing = new Set(draft.comments.map(comment => comment.source?.key));
  let choices = [];
  function add(form) {
    const selected = choices.filter((comment, index) =>
      !existing.has(comment.source.key) && form.has(`comment-${index}`));
    if (!selected.length) throw new Error("Select at least one new comment.");
    saveComments(draft, [...draft.comments, ...selected]);
  }
  modal("Import PR comments", "", "Add to pending review", add);
  const fields = $("#fields");
  const save = $("#save");
  async function load(pull) {
    save.disabled = true;
    fields.innerHTML = '<p role="status">Loading GitHub comments…</p>';
    let result;
    let failure;
    try {
      result = await api("review-pr-comments", {...draft.target, pull});
    } catch (error) {
      failure = error;
    }
    if (!$("#dialog").open || submitEditor !== add) return;
    if (taskDiff !== panel || !currentDraft(draft)) {
      fields.innerHTML = '<p role="alert">The review changed. Reopen the current diff.</p>';
      return;
    }
    if (failure) {
      fields.innerHTML = `<p class="error" role="alert">${escapeHTML(failure.message)}</p>
        <button type="button" id="retry-comments">Retry</button>`;
      $("#retry-comments").addEventListener("click", () => load());
      return;
    }
    if (result.pulls) {
      if (!result.pulls.length) {
        fields.innerHTML = "<p>No matching open pull request.</p>";
        return;
      }
      fields.innerHTML = `<label>Pull request<select id="choose-pr">
        <option value="" disabled selected>Choose an open pull request…</option>
        ${result.pulls.map(({number, title}, index) =>
          `<option value="${index}">#${escapeHTML(number)} · ${escapeHTML(title)}</option>`).join("")}</select></label>`;
      $("#choose-pr").addEventListener("change", event => load(result.pulls[event.target.value]));
      return;
    }
    const heading = `<h3 class="prose">#${escapeHTML(result.pull.number)} · ${escapeHTML(result.pull.title)}</h3>`;
    choices = result.comments.map(item => importedComment(item, panel.locations));
    if (!choices.length) {
      fields.innerHTML = heading + "<p>No comments on this pull request.</p>";
      return;
    }
    const available = choices.some(comment => !existing.has(comment.source.key));
    fields.innerHTML = heading + `<label class="check"><input type="checkbox" id="select-comments"
      ${available ? "" : "disabled"}>Select all new comments</label><div class="pr-comments">` +
      choices.map(({source, message, general}, index) => {
        const imported = existing.has(source.key);
        const type = general ? "General comment" : "Inline comment";
        return `<article class="entry">${commentSource(source)}
          <label class="check"><input type="checkbox" name="comment-${index}" ${imported ? "disabled" : ""}>
            ${imported ? "Already imported" : type}</label>
          <p class="prose">${escapeHTML(message)}</p></article>`;
      }).join("") + "</div>";
    save.disabled = !available;
    const all = $("#select-comments");
    const boxes = [...fields.querySelectorAll('input[name^="comment-"]:enabled')];
    all.addEventListener("change", () => {
      for (const box of boxes) box.checked = all.checked;
    });
    $(".pr-comments").addEventListener("change", () => {
      all.checked = boxes.every(box => box.checked);
      all.indeterminate = !all.checked && boxes.some(box => box.checked);
    });
  }
  load();
}

function reviewLine({path, side, line, lines, offset}, through = line, button) {
  const {id, base, revision} = view.detail;
  const draft = reviewDraft(view.detail);
  const {key, target, stale} = draft;
  const canAdd = target && !stale && !pendingReviews.has(key);
  const repository = selectedRepository;
  const active = view.detail.state === "active";
  const choice = !active && !canAdd ? "" :
    `<label>Action<select name="action">
      ${canAdd ? '<option value="review">Add to pending review</option>' : ""}
      <option value="helper">Ask helper</option>
      ${active ? '<option value="issue">Open issue (blocks approval)</option>' : ""}</select></label>`;
  const last = line + lines.length - offset - 1;
  const snippet = end => lines.slice(offset, offset + (end - line + 1)).join("\n");
  const fields = `<p class="mono prose">${escapeHTML(path)}:${line} · ${side} ${escapeHTML(view.detail[side].slice(0, 12))}</p>
    ${last > line ? `<label>Through line (${line}–${last})
      <input id="review-end" name="end_line" type="number" min="${line}" max="${last}" value="${through}" required></label>` : ""}
    <pre class="review-snippet">${escapeHTML(snippet(through))}</pre>
    ${field("message", "Comment", "", "textarea", true)}${choice}`;
  const messageKey = end => JSON.stringify([key, base, revision, reviewEditorVersion(target), path, side, line, end]);
  const validEnd = end => Number.isInteger(end) && end >= line && end <= last;
  async function submitLine(form, submitter, isCurrent) {
    const action = form.get("action") || "helper";
    const comment = {path, side, line, message: form.get("message").trim()};
    if (!comment.message) throw new Error("Enter a comment.");
    const end = Number(form.get("end_line") ?? line);
    if (!validEnd(end)) throw new Error("Choose a line in this hunk.");
    if (end > line) comment.end_line = end;
    if (action === "review") {
      if (!canAdd) throw new Error("The review changed. Reopen the current diff.");
      saveComments(draft, [...draft.comments, comment]);
      return;
    }
    await api("review-line", {task: id, base, revision, ...comment, action});
    // Inline editors stay mounted until the next snapshot arrives. Respect navigation already in flight.
    if (isCurrent() && page === "tasks" && taskRoute?.id === id && taskRoute.tab === "code_review") {
      selectTasks(repository, id, action === "issue" ? "issues" : "activity");
    }
  }
  const submit = canAdd ? "Add comment" : "Ask helper";
  const selectDraft = reviewModal(messageKey(through), "Review line", fields, submit, submitLine,
    button?.isConnected ? {index: button.dataset.reviewLine ?? button.dataset.baseLine, side} : null);
  $("#fields select[name=action]")?.addEventListener("change", event => {
    $("#save").textContent = {review: "Add comment", helper: "Ask helper", issue: "Open blocking issue"}[event.target.value];
  });
  $("#review-end")?.addEventListener("input", event => {
    const end = event.target.valueAsNumber;
    if (!validEnd(end)) return;
    $(".review-snippet").textContent = snippet(end);
    selectDraft(messageKey(end));
  });
  if (through > line) $('#fields textarea[name="message"]').focus();
}

function submitReview() {
  const {key, target, stale, comments} = reviewDraft(view.detail);
  if (!target || stale || pendingReviews.has(key)) return;
  const repository = selectedRepository;
  const delivered = target.delivery_version !== undefined;
  let approval = target.job ? "Start automated review." : "Automated review still applies.";
  if (delivered) approval = "Keep this revision ready for manual merge.";
  const fields = `<p class="mono">${escapeHTML(target.base)} → ${escapeHTML(target.revision)}</p>
    <p class="hint">This review covers all changes, including tests and test support.</p>
    ${reviewComments(comments, false)}
    ${field("message", "Review summary", "", "textarea")}
    <fieldset class="review-decision">
      <legend>Decision</legend>
      <label class="check"><input type="radio" name="decision" value="approve" required>
        <span>Approve<small>${approval} Share feedback without opening issues.</small></span></label>
      <label class="check"><input type="radio" name="decision" value="changes" required>
        <span>Request changes<small>${delivered ? "Withdraw this delivery and send it back to the author. " : ""}Open a blocking issue for each comment and any summary.</small></span></label>
    </fieldset>`;
  const messageKey = JSON.stringify([key, target.base, target.revision, reviewEditorVersion(target)]);
  reviewModal(messageKey, "Submit code review", fields, "Submit review", async (form, submitter, isCurrent) => {
    const request = {...target, comments, ...Object.fromEntries(form)};
    if (new TextEncoder().encode(JSON.stringify(request)).length > 1024 * 1024) {
      throw new Error("Review exceeds 1 MiB. Shorten the summary or remove some pending comments and try again.");
    }
    pendingReviews.add(key);
    try {
      await api("review-code", request);
      const saved = JSON.parse(sessionStorage.getItem(key));
      if (saved && sameReview(saved, target) && JSON.stringify(saved.comments) === JSON.stringify(comments)) {
        sessionStorage.removeItem(key);
      }
      if (isCurrent()) selectTasks(repository, target.task, "activity");
    } finally {
      pendingReviews.delete(key);
      if (!isCurrent() && view) paint();
    }
  });
}

function messageForm(kind, task) {
  const names = {issue: ["Open issue", "Finding", "Open issue"], helper: ["Ask helper", "Request", "Send request"],
    reply: ["Message the task thread", "Message", "Send message"]};
  const [title, name, submit] = names[kind];
  const draftHelp = kind === "helper" && task && view.detail?.state === "draft";
  let waiting = kind === "reply" ? waitingQuestions(view.detail) : undefined;
  const repository = page === "turns" ? turnsRepository : selectedRepository;
  const fields = (kind === "helper" && !task ? repoField(repository) : "") +
    (kind === "reply" ? `<p class="hint" id="reply-hint">${escapeHTML(replyHint(view.detail))}</p>` : "") +
    field("message", name, "", "textarea", true) +
    (draftHelp ? '<p class="hint">Ask for advice or request changes to the saved draft.</p>' : "");
  modal(title, fields, submit, async (form, submitter, isCurrent) => {
    try {
      await api(kind, {task, waiting, ...Object.fromEntries(form)});
    } catch (error) {
      if (kind === "reply" && isCurrent() && view.detail?.id === task) {
        waiting = waitingQuestions(view.detail);
        $("#reply-hint").textContent = replyHint(view.detail);
      }
      throw error;
    }
    if (task && isCurrent()) selectTasks(repository, task, kind === "issue" ? "issues" : "activity");
  });
}

function displayedTurns() {
  if (page === "turns") return view.jobs;
  if (page === "prorab") return view.prorab?.turns;
  return view.detail?.turns;
}

function skipExperiment(id) {
  const turns = displayedTurns();
  const turn = turns?.find(item => item.id === id && item.can_skip);
  if (!turn) return;
  const {task, revision, request} = turn;
  modal("Skip local follow-up?", `<p>Task #${task} · Turn #${id}</p>
    <p class="prose">Revision <code>${escapeHTML(revision)}</code></p>
    <p class="prose">Scenario\n${escapeHTML(request)}</p>
    <p>This experiment will stay in the task history as skipped and won’t run.</p>`,
    "Skip experiment", () => api("skip-experiment", {task, job: id, revision}));
}

async function answerTurn(button) {
  const {answer, choice} = button.dataset;
  const turns = displayedTurns();
  const turn = turns?.find(item => item.id === Number(answer) && item.status === "waiting_input");
  if (!turn) return;
  const {task, id, attempts} = turn;
  const send = message => api("reply", {task, job: id, attempt: attempts, message});
  if (choice === undefined) {
    const question = turn.input_request?.question;
    modal("Answer the agent", `<p class="meta">Your answer resumes only turn #${turn.id} (${escapeHTML(label(turn.stage))}).</p>` +
      (question ? `<p class="prose">${escapeHTML(question)}</p>` : "") +
      field("message", "Custom answer", "", "textarea", true), "Send answer", form => send(form.get("message")));
    return;
  }
  button.disabled = true;
  try {
    await send(turn.input_request.options[Number(choice)]);
  } catch (error) {
    button.disabled = false;
    throw error;
  }
}

async function reviewDesign(button) {
  const {reviewDesign: job, designDecision: decision} = button.dataset;
  const turns = displayedTurns();
  const turn = turns?.find(item => item.id === Number(job) && item.stage === "human_design_review"
    && item.status === "waiting_input");
  if (!turn) return;
  const send = message => api("review-design", {task: turn.task, job: turn.id, decision, message});
  if (decision === "changes") {
    modal("Request design changes", field("message", `Feedback on proposal #${escapeHTML(turn.request_message)}`, "", "textarea", true),
      "Request changes", form => send(form.get("message")));
    return;
  }
  button.disabled = true;
  try {
    await send();
  } catch (error) {
    button.disabled = false;
    throw error;
  }
}

function paintServerIdentity(config) {
  const identity = $("#fields").querySelector("#server-identity");
  if (!identity) return;
  const update = config.server_update_project ? action("update-server", "Update server") : "";
  identity.innerHTML = serverIdentity(config) +
    `<div class="actions">${action("restart", "Restart server")}${update}</div>`;
}

function serverIdentity({server_started_at, server_revision}) {
  return server_started_at ? `<dl class="refs">
    <dt>Server started</dt><dd><time datetime="${escapeHTML(server_started_at)}">${escapeHTML(
      new Date(server_started_at).toLocaleString(undefined, {timeZoneName: "short"}))}</time></dd>
    <dt>Server revision</dt><dd class="mono">${escapeHTML(server_revision || "Unavailable")}</dd></dl>`
    : '<p class="hint">This server does not report its start time or revision.</p>';
}

function modelOption(value, text, selected, disabled = false) {
  return `<option value="${escapeHTML(value)}"${value === selected ? " selected" : ""}${disabled ? " disabled" : ""}>${escapeHTML(text)}</option>`;
}

function codexDefault(value) {
  return value ? `Codex default (${value})` : "Codex default";
}

function modelOptions(catalog, role, modelId, effort, fast, config, preserveSaved) {
  const {defaults} = catalog;
  const model = catalog.models.find(item => item.id === (modelId || defaults.model));
  const levels = model?.reasoning_efforts || [];
  let fields = "";
  if (config.reasoning_efforts) {
    const defaultEffort = defaults.reasoning_effort || model?.default_reasoning_effort;
    const inherited = codexDefault(levels.includes(defaultEffort) ? defaultEffort : null);
    if (modelId && model) {
      const options = levels.map(level => modelOption(level, level, effort));
      if (preserveSaved && effort && !levels.includes(effort)) {
        options.push(modelOption(effort, `${effort} (saved)`, effort));
      }
      fields += `<label>Reasoning effort<select name="effort-${role}">${modelOption("", inherited, effort)}${options.join("")}</select></label>`;
    } else {
      fields += `<label>Reasoning effort<input name="effort-${role}" value="${escapeHTML(effort)}" placeholder="${escapeHTML(inherited)}" list="catalog-efforts"></label>`;
    }
  }
  if (config.fast_modes) {
    const tier = defaults.service_tier || model?.default_service_tier;
    let defaultFast;
    if (tier === "default") defaultFast = "Off";
    if (model?.supports_fast_mode && ["priority", "fast"].includes(tier)) defaultFast = "On";
    const unavailable = Boolean(modelId) && model?.supports_fast_mode === false;
    const savedFast = preserveSaved && fast === "on";
    if (unavailable && !savedFast && fast === "on") fast = "";
    fields += `<label>Fast mode<select name="fast-${role}">${modelOption("", codexDefault(defaultFast), fast)}
      ${modelOption("off", "Off", fast)}
      ${modelOption("on", unavailable ? "On (unavailable)" : "On", fast, unavailable && !savedFast)}</select></label>`;
  }
  if (model?.description) fields += `<p class="hint model-description">${escapeHTML(model.description)}</p>`;
  return fields;
}

const customModelChoice = "custom model"; // Model IDs cannot contain whitespace.

async function loadAgentModels(container, config) {
  let catalog;
  try {
    catalog = await api("model-catalog", {});
  } catch {
    catalog = {models: [], defaults: {}};
  }
  const rows = Object.entries(config.models).map(([role, savedModel]) => {
    const custom = savedModel && !catalog.models.some(model => model.id === savedModel);
    const choice = custom ? customModelChoice : savedModel || "";
    const effort = config.reasoning_efforts?.[role] ?? "";
    let fast = "";
    if (config.fast_modes?.[role] != null) fast = config.fast_modes[role] ? "on" : "off";
    const options = catalog.models.map(({id, name}) => modelOption(id, name && id !== name ? `${name} (${id})` : id, choice));
    const key = escapeHTML(role);
    return `<fieldset class="agent-role" data-role="${key}"><legend>${escapeHTML(label(role))}</legend>
      <label>Model<select name="model-${key}" data-model-choice>${modelOption("", codexDefault(catalog.defaults.model), choice)}
        ${options.join("")}${modelOption(customModelChoice, "Custom model…", choice)}</select></label>
      <label data-custom-model${custom ? "" : " hidden"}>Model ID<input name="custom-${key}" value="${escapeHTML(custom ? savedModel : "")}"${custom ? " required" : ""}></label>
      <div class="model-options">${modelOptions(catalog, key, savedModel, effort, fast, config, true)}</div>
    </fieldset>`;
  });
  const availability = catalog.models.length ? "" : '<p class="hint">Model list unavailable. Choose Custom model to enter a model ID.</p>';
  const efforts = new Set([...(catalog.reasoning_efforts || []),
    ...catalog.models.flatMap(model => model.reasoning_efforts || [])]);
  const suggestions = [...efforts].map(effort => `<option value="${escapeHTML(effort)}"></option>`);
  container.innerHTML = availability + rows.join("") + `<datalist id="catalog-efforts">${suggestions.join("")}</datalist>`;
  container.addEventListener("change", ({target}) => {
    if (!target.matches("[data-model-choice], [data-custom-model] input")) return;
    const row = target.closest(".agent-role");
    const role = row.dataset.role;
    const choice = row.querySelector("[data-model-choice]").value;
    const custom = row.querySelector("[data-custom-model]");
    const input = custom.querySelector("input");
    input.required = choice === customModelChoice;
    custom.hidden = !input.required;
    const modelId = input.required ? (input.value.trim() || customModelChoice) : choice;
    const effort = row.querySelector(`[name="effort-${role}"]`)?.value || "";
    const fast = row.querySelector(`[name="fast-${role}"]`)?.value || "";
    row.querySelector(".model-options").innerHTML = modelOptions(catalog, escapeHTML(role), modelId, effort, fast, config, false);
  });
}

const prorabPermissions = {
  code: "Inspect committed code", external: "Read configured GitHub issues",
  local_experiments: "Local experiments", cluster_experiments: "Dedicated YDB experiments",
  submit: "Submit without human approval", auto_merge: "Automatic merge after code review",
};
const prorabBounds = {
  cooldown: "Minimum seconds between planning turns", exploration_cooldown: "Exploration cooldown in seconds",
  max_tasks: "Outstanding tasks", max_findings: "Unresolved findings", max_experiments: "Investigation experiments",
  release_size: "Autonomous findings per release (1 for individual tasks)",
  release_wait: "Maximum seconds to collect a release",
};
const findingFields = {title: "Title", description: "Description", criteria: "Acceptance criteria",
  impact: "Impact", evidence: "Evidence", priority: "Priority", design: "Design review",
  human_design_review: "Human design review", human_code_review: "Human code review before automated review",
  experiments: "Task experiments", auto_merge: "Auto-merge"};

function prorabButton(command, text, id = "", primary = false) {
  return `<button type="button" data-prorab="${command}" data-id="${id}" class="${primary ? "primary" : ""}">${escapeHTML(text)}</button>`;
}

function prorabFields(labels, values) {
  return Object.entries(labels).map(([key, title]) => {
    const value = values[key];
    if (typeof value === "boolean") {
      return `<label class="check"><input type="checkbox" name="${key}" ${value ? "checked" : ""}>${title}</label>`;
    }
    const type = typeof value === "number" ? "number" : key === "title" ? "text" : "textarea";
    return field(key, title, value, type, true);
  }).join("");
}

function prorabValues(form, labels, values) {
  return Object.fromEntries(Object.keys(labels).map(key => {
    if (typeof values[key] === "boolean") return [key, form.has(key)];
    return [key, typeof values[key] === "number" ? Number(form.get(key)) : form.get(key)];
  }));
}

function findingCard(item) {
  const {id, proposal, status, task, task_state} = item;
  const decision = (name, title) => prorabButton(name, title, id, name === "schedule");
  let controls = status === "researching" ? decision("reject", "Reject") : "";
  if (["approved", "pending", "batching"].includes(status)) controls =
    decision("investigate", "Investigate further") + decision("reject", "Reject") + decision("edit", "Edit") +
    (status !== "approved" ? decision("approve", "Edit and approve") : "") +
    decision("schedule", status === "approved" ? "Schedule" : "Approve and schedule");
  const workflow = Object.entries(findingFields).filter(([key]) => proposal[key] === true).map(([, title]) => title);
  const related = task && task_state ? `<a data-task-link="finding-${id}" href="${escapeHTML(taskUrl(task, "overview"))}">Task #${task} · ${escapeHTML(task_state)}</a>` : "";
  return `<article class="entry" id="finding-${id}"><div class="item-head">
    <h3>#${id} · ${escapeHTML(proposal.title)}</h3>${badge(status)}</div>
    <p class="meta">Investigation #${item.investigation} · ${escapeHTML(item.revision.slice(0, 12))} · Priority ${proposal.priority}
    ${workflow.join(" · ")}</p>
    ${status === "batching" ? `<p class="hint">Release deadline for this batch · ${new Date((item.batch_due ?? item.release_due) * 1000).toLocaleString()}. ` +
      "A full batch can be scheduled sooner. Scheduling requires available capacity and permissions. " +
      "Discussing or deciding on this finding removes it from the batch.</p>" : ""}
    ${["impact", "evidence", "description", "criteria"].map(key =>
      `<p><strong>${findingFields[key]}</strong> · ${escapeHTML(proposal[key])}</p>`).join("")}
    <div class="actions">${related}${prorabButton("message", "Discuss", item.investigation)}${controls}</div></article>`;
}

function prorabPage() {
  const current = view.prorab;
  if (!current) return '<p class="hint">Select a registered checkout to use Prorab.</p>';
  const {policy, investigations, findings, usage, turns, events} = current;
  const status = !policy.enabled ? "Disabled" : policy.paused ? "Paused" : "Enabled";
  const limits = Object.entries(usage).map(([key, count]) => `${count}/${policy["max_" + key]} ${key}`).join(" · ");
  const controls = policy.enabled ? (policy.paused ? prorabButton("resume", "Resume") : prorabButton("pause", "Pause")) +
    prorabButton("disable", "Disable") + prorabButton("run", "Run now") : prorabButton("enable", "Enable");
  const permissions = Object.keys(prorabPermissions).filter(key => policy[key]).map(key => prorabPermissions[key]);
  const cards = investigations.map(item => {
    const running = turns.find(turn => turn.investigation === item.id && turn.status === "running");
    const next = item.next_wake > Date.now() / 1000 ? " · Next wake " + new Date(item.next_wake * 1000).toLocaleString() : "";
    const related = findings.filter(row => row.investigation === item.id).map(row =>
      prorabButton("finding", "Finding #" + row.id, row.id)).join("");
    return `<article class="entry"><div class="item-head"><h3>#${item.id} · ${escapeHTML(item.subject)}</h3>
      ${badge(running ? "running" : item.status)}</div>
      <p class="meta">${item.revision ? escapeHTML(item.revision.slice(0, 12)) : "Local main"}${escapeHTML(next)}</p>
      <p>${escapeHTML(item.next_action)}</p><div class="actions">
      ${prorabButton("message", "Reply", item.id)}${prorabButton("history", "History", item.id)}
      ${prorabButton("run", "Run now", item.id)}
      ${item.revision ? prorabButton("advance", "Use current main", item.id) : ""}
      ${related}${item.last_turn ? prorabButton("turn", "Turn #" + item.last_turn, item.last_turn) : ""}</div></article>`;
  });
  const panel = (title, buttons, body) => `<section class="panel"><div class="panel-head"><h2>${title}</h2>
    <div class="actions">${buttons}</div></div><div class="panel-pad">${body}</div></section>`;
  const summary = `<p>${escapeHTML(current.waiting || "Monitoring investigations")} · ${current.active}/${view.config.prorab_limit} autonomous workers globally</p>
    <p class="meta">${limits}</p><p class="prose">${escapeHTML(policy.instructions || "Add standing instructions before enabling Prorab.")}</p>
    <p class="hint">${escapeHTML(permissions.join(" · ") || "No permissions granted")}</p>`;
  return `<div class="prorab">
    ${panel("Prorab · " + status, controls + prorabButton("config", "Configure", "", true), summary)}
    ${panel("Working memory", prorabButton("memory", "Edit memory"), `<p class="prose">${escapeHTML(current.memory || "No notes yet.")}</p>`)}
    <div class="prorab-columns"><div>
    ${panel("Investigations", prorabButton("open", "New investigation"), cards.join("") || "No investigations yet.")}
    ${panel("Findings", "", findings.map(findingCard).join("") || "No findings yet.")}</div><div>
    ${panel("Conversation & evidence", prorabButton("history", "Search history") + prorabButton("message", "Add direction"),
      events.map(entry => `<div class="prorab-event"><span class="meta">Investigation #${entry.investigation}</span>
        ${entry.job ? prorabButton("turn", "Turn #" + entry.job, entry.job) : ""}${thread([entry])}</div>`).join("") || "No messages yet.")}
    </div></div>
    ${panel("Related turns", "", turnList(turns))}</div>`;
}

function openTurnInvestigation(id) {
  const {prorab} = view;
  if (prorab?.repository !== selectedRepository || !prorab.investigations.some(item => item.id === id)) {
    notice(`Investigation #${id} is unavailable in this repository.`);
    $("#notice").tabIndex = -1;
    $("#notice").focus();
    return;
  }
  const dialog = $("#dialog");
  if (dialog.open) return;
  // The original turn is gone, and live updates can replace the card while history is open.
  dialog.addEventListener("close", () => {
    if (!dialog.open && page === "prorab" && selectedRepository === prorab.repository) {
      $("#content").querySelector(`[data-prorab="history"][data-id="${id}"]`)?.focus();
    }
  }, {once: true});
  prorabAction("history", id);
}

async function prorabAction(command, id) {
  const current = view.prorab;
  const {repository: repo, policy} = current;
  const send = data => api("prorab", {repo, action: command, ...data});
  if (command === "turn" || command === "finding") {
    const target = document.getElementById(command + "-" + id);
    if (target) target.scrollIntoView({block: "center"});
    else if (command === "turn") {
      turnsRepository = repo;
      page = "turns";
      watch();
    }
    return;
  }
  if (command === "config") {
    const fields = {...prorabPermissions, ...prorabBounds};
    modal("Configure Prorab", field("instructions", "Standing instructions", policy.instructions, "textarea", policy.enabled) +
      field("sources", "GitHub issue sources · owner/repo, one per line", policy.sources.join("\n"), "textarea") +
      '<p class="hint">Both experiment types require committed code access. Zero outstanding tasks, findings or experiments prevents new work of that kind. A zero release wait schedules immediately.</p>' +
      prorabFields(fields, policy), "Save settings", form => send({version: current.version,
        settings: {...prorabValues(form, fields, policy), instructions: form.get("instructions"),
          sources: form.get("sources").trim().split(/\s+/).filter(Boolean)}}));
    return;
  }
  if (command === "memory") {
    modal("Working memory", field("memory", "Shared Markdown · up to 32 KiB", current.memory, "textarea"),
      "Save memory", form => send({version: current.memory_version, memory: form.get("memory")}));
    return;
  }
  if (command === "history") {
    modal(id ? "Investigation #" + id : "History", '<label>Search events<input id="history-query"></label>' +
      '<button type="button" id="history-search">Search</button><div id="history-results"></div>', "Close");
    const results = $("#history-results");
    let request = 0;
    const search = async before => {
      const currentRequest = ++request;
      const isCurrent = () => currentRequest === request && $("#dialog").open && results === $("#history-results");
      $("#form-error").textContent = "";
      if (!before) results.textContent = "Loading history…";
      try {
        const {events} = await send({action: "show", investigation: id, before, search: $("#history-query").value});
        if (!isCurrent()) return;
        results.innerHTML = thread(events);
        if (events.length === 100) {
          const older = document.createElement("button");
          older.type = "button";
          older.textContent = "Older results";
          older.onclick = () => search(events.at(-1).id);
          results.append(older);
        }
      } catch (error) {
        if (!isCurrent()) return;
        if (!before) results.textContent = "";
        $("#form-error").textContent = `Could not load history. ${error.message}`;
      }
    };
    $("#history-search").onclick = () => search();
    await search();
    return;
  }
  if (["message", "open"].includes(command)) {
    const title = command === "open" ? "New investigation" : id ? "Reply to investigation #" + id : "Add direction";
    const pending = current.findings.find(row => row.investigation === id && row.status === "batching");
    const withdrawal = pending ? {finding: pending.id, version: pending.version} : {};
    modal(title, field("message", command === "open" ? "Subject" : "Message", "", "textarea", true),
      "Send", form => send({investigation: id, message: form.get("message"), ...withdrawal}));
    return;
  }
  if (["edit", "approve", "schedule", "reject", "investigate"].includes(command)) {
    const item = current.findings.find(row => row.id === id);
    const decision = {finding: id, version: item.version};
    if (command === "reject" || command === "investigate") {
      modal("Finding #" + id, field("message", "Feedback", "", "textarea", true),
        command === "reject" ? "Reject" : "Investigate further", form => send({...decision, message: form.get("message")}));
    } else {
      const submit = {edit: "Save edits", approve: "Approve without scheduling", schedule: "Approve and schedule"};
      modal("Finding #" + id, prorabFields(findingFields, item.proposal), submit[command],
        form => send({...decision, changes: prorabValues(form, findingFields, item.proposal)}));
    }
    return;
  }
  await send({version: current.version, investigation: id});
  refreshView();
}

function schedulerForm() {
  const config = view.config;
  const {halted, parallelism, models, auto_resolve_conflicts} = config;
  const supportsAutoResolution = typeof auto_resolve_conflicts === "boolean";
  const conflictSetting = supportsAutoResolution ? `<label class="check">
    <input type="checkbox" name="auto_resolve_conflicts" ${auto_resolve_conflicts ? "checked" : ""}>
    Automatically resolve conflicts after merges, check open PRs and push reviewed fixes</label>` : "";
  const modelSettings = models ? `<fieldset class="agent-models"><legend>Agent models</legend>
    <p class="hint">These settings apply across repositories when a turn starts. Defaults shown here come from Codex on the server. Each checkout can have different defaults.</p>
    <div id="role-models"><p class="hint" role="status">Loading available models…</p></div></fieldset>`
    : '<p class="hint">Restart the server to enable agent model settings.</p>';
  modal("Scheduler", '<div id="server-identity"></div>' + field("limit", "Parallel agent limit", parallelism, "number", true) +
    (config.prorab_limit == null ? "" : field("prorab_limit", "Prorab limit · zero pauses autonomous starts", config.prorab_limit, "number", true)) +
    `<p class="hint">${view.active} active · ${view.build_slots} configured build slots</p>
    ${conflictSetting}
    ${modelSettings}
    <div class="actions"><button type="button" data-schedule="${halted ? "resume" : "halt"}">
    ${halted ? "Resume work" : "Halt work"}</button></div>
    <p class="hint">Halting interrupts active turns. Resume continues from their saved worktrees.</p>`,
    models || supportsAutoResolution ? "Save settings" : "Save limit", async form => {
      const settings = {};
      const limit = Number(form.get("limit"));
      if (limit !== parallelism) settings.limit = limit;
      if (form.has("prorab_limit") && Number(form.get("prorab_limit")) !== config.prorab_limit) {
        settings.prorab_limit = Number(form.get("prorab_limit"));
      }
      if (supportsAutoResolution && form.has("auto_resolve_conflicts") !== auto_resolve_conflicts) {
        settings.auto_resolve_conflicts = form.has("auto_resolve_conflicts");
      }
      for (const role of Object.keys(models ?? {})) {
        const choice = form.get(`model-${role}`);
        if (choice == null) continue;
        const model = choice === customModelChoice ? form.get(`custom-${role}`).trim() : choice;
        if (choice === customModelChoice && !model) throw new Error(`Enter a model ID for the ${role}.`);
        const fast = form.get(`fast-${role}`);
        const values = {models: model || null, reasoning_efforts: form.get(`effort-${role}`)?.trim() || null,
          fast_modes: fast ? fast === "on" : null};
        for (const [key, value] of Object.entries(values)) {
          if (config[key] && config[key][role] !== value) (settings[key] ??= {})[role] = value;
        }
      }
      if (!Object.keys(settings).length) return;
      const result = await api("config", settings);
      for (const key of ["models", "reasoning_efforts", "fast_modes"]) {
        if (settings[key] && !result[key]) throw new Error("Restart the server to enable agent model settings.");
      }
    });
  paintServerIdentity(view.config);
  $('#fields input[name="limit"]').min = "1";
  if (config.prorab_limit != null) $('#fields input[name="prorab_limit"]').min = "0";
  if (models) loadAgentModels($("#role-models"), config);
}

function openQueueTask(target) {
  if (!target || $("#content").inert) return;
  if (narrowQueue.matches) $("#task-queue").open = false;
  selectTasks(selectedRepository, target.id, landingTab(target));
  watch({focusTaskTab: true});
}

function handleAction(id) {
  const task = view.detail?.id;
  if (id === "diff-all" || id === "diff-production") {
    const scope = id.slice(5);
    if (taskDiff.scope === scope) return;
    const anchor = $("#dialog").open && inlineReview;
    leaveReviewLine();
    taskDiff.scope = scope;
    taskDiff.noteVersion = null;
    taskDiff.redraw = true;
    try {
      paint();
    } finally {
      taskDiff.redraw = false;
    }
    if (anchor && reviewMarker(anchor.index, anchor.side)) openReviewLine(anchor);
    else if (anchor) $("#dialog").showModal();
    else $(`[data-action="${id}"]`).focus({preventScroll: true});
    return;
  }
  if (id === "toggle-files") {
    const files = $("#changed-files");
    files.hidden = !files.hidden;
    $('[data-action="toggle-files"]').setAttribute("aria-expanded", String(!files.hidden));
    if (!files.hidden) $("#filter-files").focus();
    return;
  }
  if (id === "collapse-files" || id === "expand-files") {
    for (const file of document.querySelectorAll(".diff-file")) file.open = id === "expand-files";
    return;
  }
  if (id === "retry-diff") {
    taskDiff = null;
    return paint();
  }
  if (id === "review-code") return submitReview();
  if (id === "import-comments") return importComments();
  if (id === "close") {
    discardReviewMessage(reviewMessageKey);
    return $("#dialog").close();
  }
  if (id === "waiting") {
    const target = view.tasks.find(item => item.waiting_input);
    if (target && !$("#content").inert) {
      selectTasks(view.repo || "", target.id, landingTab(target));
      watch({focusTaskTab: true});
    }
    return;
  }
  if (id === "next-decision") return openQueueTask(nextDecision());
  if (id === "previous-task" || id === "next-task") return openQueueTask(adjacentTask(id));
  if (id === "toggle-discussion") {
    discussionHidden = showDiscussionPanel();
    return paint();
  }
  if (id === "all-tasks") {
    const inQueue = page === "tasks" && !selectedRepository;
    if (inQueue && !taskRoute && $("#content").inert) return;
    // Reselecting the visible default only adds a history entry if the server now chooses another task.
    const preferred = view.tasks.findLast(needsAttention) || view.tasks.at(-1);
    const refreshDefault = inQueue && !$("#content").inert && taskRoute &&
      taskRoute.tab === landingTab(preferred) && taskRoute.id === preferred?.id;
    selectTasks("");
    return watch({deferHistory: refreshDefault});
  }
  if (id === "new-build") {
    const options = view.builder.trusted.map(repo => `<option>${escapeHTML(repo)}</option>`).join("");
    return modal("New ydbd-release build", `<label>Trusted checkout<select name="repo" required>${options}</select></label>` +
      field("revision", "Full commit ID", "", "text", true), "Build",
      form => submitBuild(form.get("repo"), form.get("revision")));
  }
  if (id === "add-cluster") return clusterForm();
  if (id === "add-build-host") return hostForm("build");
  if (id === "add-cluster-host") return hostForm("cluster");
  if (id === "ydb-settings") {
    const initial = view.config.ydb_root;
    return modal("YDB controller settings",
      field("ydb_root", "Controller directory on the Zavod server", initial) +
      `<p class="hint">Enter the absolute path to the trusted directory containing <code>bin</code>,
      <code>slices</code> and <code>revisions</code>. Keep it outside repositories and agent worktrees.</p>
      <p class="hint">All clusters use this setting for new runs. Running deployments keep their original directory.
      Leave blank to clear it. Deployments require a configured directory.</p>`, "Save settings", form => {
        const root = form.get("ydb_root").trim();
        if (root === initial) return;
        return api("config", {ydb_root: root});
      });
  }
  if (id === "local-build-settings") {
    const initiallyAllowed = view.config.allow_local_builds;
    return modal("Local build settings", `<label class="check">
      <input type="checkbox" name="allow_local_builds" ${initiallyAllowed ? "checked" : ""}>
      Allow local builds and tests</label>
      <p class="hint">When disabled, queued local experiments wait and new agent turns are instructed to skip local builds
      and tests. Running turns can finish.</p>`, "Save settings",
      form => {
        const allowed = form.has("allow_local_builds");
        if (allowed === initiallyAllowed) return;
        return api("config", {allow_local_builds: allowed});
      });
  }
  if (id === "reset-pr-target") return setPrTarget(repositoryPanel.result.source_project);
  if (id === "sync-fork") return syncFork();
  if (id === "confirm-merged-tasks") return confirmMergedTasks();
  if (id === "check-merge") {
    const delivery = view.detail;
    if (!canCheckDelivery(delivery)) return;
    const path = delivery.repository;
    const key = repositoryStatusKey(path, delivery);
    if (repositoryPanel?.key === key && repositoryPanel.result === undefined) return;
    if (repositoryMessages.get(path)?.task === delivery.id) repositoryMessages.delete(path);
    repositoryPanel = {key, path};
    return paint();
  }
  if (id === "refresh-repository") {
    repositoryMessages.delete(selectedRepository);
    repositoryPanel = null;
    return paint();
  }
  if (id === "remove-repo") {
    const repository = selectedRepository;
    return modal("Remove repository?", `<p class="mono">${escapeHTML(repository)}</p>` +
      '<p class="hint">Active turns finish. Queued work pauses until you add this checkout again. Task history stays available.</p>',
      "Remove repository", async () => {
        await api("remove-repo", {repo: repository});
        repositoryMessages.delete(repository);
        repositoryPanel = null;
      });
  }
  if (id === "add-repo") {
    return modal("Add repository", field("path", "Checkout path on the server", "", "text", true),
      "Add repository", async (form, submitter, isCurrent) => {
        const result = await api("add-repo", {path: form.get("path")});
        if (isCurrent()) selectRepository(result.repository);
      });
  }
  if (id === "new" || id === "edit") return taskForm(id === "edit");
  if (id === "enable-auto-merge") {
    return modal(`Enable automatic merge for task #${task}?`, `<p>${escapeHTML(view.detail.title)}</p>
      <p>Zavod will merge the approved revision automatically after code review.</p>
      ${autoMergeWarning}`, "Enable automatic merge", () => api("enable-auto-merge", {task}));
  }
  if (id === "delete") {
    const draft = view.detail.state === "draft";
    const draftVersion = view.detail.draft_version;
    return modal(`Delete task #${task}?`, `<p class="prose">${escapeHTML(view.detail.title)}</p>
      <p class="hint">This permanently deletes the discussion, issues and turns. Running turns will stop.
      You can still access any Git branch and worktree on the server.</p>`, "Delete task",
      async (form, submitter, isCurrent) => {
        if (draft && !Number.isSafeInteger(draftVersion)) {
          throw new Error("Cannot verify this draft. Refresh and review the task before deleting it.");
        }
        try {
          await api("delete", draft ? {task, expected_draft_version: draftVersion} : {task, expected_submitted: true});
        } catch (error) {
          if (draft && isCurrent()) refreshView();
          throw error;
        }
        taskSubmissions.delete(task);
        replyDrafts.delete(task);
      });
  }
  if (id === "helper" || id === "task-helper") return messageForm("helper", id === "helper" ? null : task);
  if (id === "reply" || id === "issue") return messageForm(id, task);
  if (id === "experiment") return experimentForm(view.detail);
  if (id === "config") return schedulerForm();
  if (id === "restart" || id === "update-server") {
    const update = id === "update-server";
    const {server_update_project, server_started_at} = view.config;
    const title = update ? "Update server" : "Restart server";
    const details = update ? `<p>Fast-forward the server's clean main branch to the latest main from
      <strong>${escapeHTML(server_update_project)}</strong>, then restart.</p>` : "";
    modal(title + "?", details + "<p>Restarting interrupts active turns across all repositories. " +
      "The server retries local turns when scheduling is enabled. " +
      "Interrupted YDB runs require manual recovery in Clusters.</p>", title, async () => {
        await api(id, update ? {server_started_at} : {});
        notice("Server restarting. Reconnecting…");
      });
  }
}

document.addEventListener("click", async event => {
  const control = event.target.closest("button, a[data-task-link]");
  const button = control?.tagName === "BUTTON" ? control : null;
  for (const picker of document.querySelectorAll("details[data-popup][open]")) {
    if (button || !picker.contains(event.target)) {
      if (button && picker.contains(button)) picker.querySelector("summary").focus();
      picker.open = false;
    }
  }
  const drawer = $("#task-queue");
  if (narrowQueue.matches && drawer?.open && !drawer.contains(event.target)) drawer.open = false;
  if (button?.dataset.action === "disconnect") return disconnect();
  if (!control || !view) return;
  const data = control.dataset;
  try {
    if (data.prorabRepo) {
      selectedRepository = data.prorabRepo;
      taskRoute = null;
      page = "prorab";
      watch({investigation: data.investigation});
    } else if (data.prorab) {
      await prorabAction(data.prorab, Number(data.id) || undefined);
    } else if (data.taskLink !== undefined) {
      const modified = event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
      if (event.defaultPrevented || event.button !== 0 || modified) return;
      event.preventDefault();
      const {id, tab, type} = readTaskRoute(control.search);
      selectTasks(page === "turns" ? turnsRepository : selectedRepository, id, tab, type);
      watch({focusTaskTab: true});
    } else if (data.page) {
      if (data.page === "turns" && page === "dashboard") turnsRepository = "";
      if (data.page === "turns" && page === "tasks" && selectedRepository) turnsRepository = selectedRepository;
      if (data.page === "helper" && page === "turns" && selectedRepository !== turnsRepository) {
        taskRoute = null;
        selectedRepository = turnsRepository;
      }
      page = data.page;
      watch();
    } else if (data.repositoryPage) {
      if (page !== data.repositoryPage) repositoryPanel = null;
      page = data.repositoryPage;
      watch();
    }
    else if (data.repository) { selectRepository(data.repository); watch(); }
    else if (data.integrate) integrateBranch(Number(data.integrate));
    else if (data.resolveConflicts) resolveConflicts(Number(data.resolveConflicts));
    else if (data.mergePr) mergePull(Number(data.mergePr));
    else if (data.trustRepo) {
      const repo = data.trustRepo;
      const enabled = !view.builder.trusted.includes(repo);
      const version = view.builder.permissions[repo] ?? 0;
      const title = enabled ? "Enable builds" : "Disable builds";
      modal(title + "?", `<p class="mono">${escapeHTML(repo)}</p><p>Trusted revisions execute repository code
        as the build account on enabled hosts. Enable only for trusted sources.</p>`, title,
        () => api("trust-builds", {repo, enabled, version}));
    }
    else if (data.buildRequest) {
      const request = Number(data.buildRequest);
      const retry = data.operation === "retry";
      const build = retry && view.builder.builds.find(item => item.requests.some(row => row.id === request));
      const title = retry ? "Retry binary only" : "Cancel request";
      modal(title + "?", `<p>Request #${request}. ${retry ? "This will not replay the experiment." :
        "Other consumers can continue. A waiting experiment will finish as inconclusive."}</p>`, title,
        () => retry ? submitBuild(build.repository, build.revision, request) : api("cancel-build", {request}));
    }
    else if (data.clusterAction) {
      const cluster = view.clusters.find(item => item.id === Number(data.cluster));
      if (!cluster) return;
      if (data.clusterAction === "confirm-cleanup" && cluster.manual_cleanup) {
        const confirm = cleanupLabel(cluster);
        modal(confirm + "?", `<p>${escapeHTML(cluster.name)}</p>${cleanupDetails(cluster)}
          <p class="hint">Confirming releases the reservation. Queued experiments can resume once the YDB cluster is ready.</p>`,
          confirm, () => api("confirm-cluster-cleanup", {cluster: cluster.id, run: cluster.manual_cleanup.run}));
      }
      if (data.clusterAction === "edit") clusterForm(cluster);
      if (data.clusterAction === "remove") {
        modal("Remove cluster?", `<p>${escapeHTML(cluster.name)}</p>`, "Remove cluster",
          () => api("remove-cluster", {cluster: cluster.id, version: cluster.version}));
      }
    }
    else if (data.hostAction) {
      const kind = page === "clusters" ? "cluster" : "build";
      const host = view[`${kind}_hosts`]?.find(item => item.id === Number(data.host));
      if (!host) return;
      if (data.hostAction === "environment") environmentForm(host);
      if (data.hostAction === "edit") hostForm(kind, host);
      if (data.hostAction === "remove") {
        const details = `<p class="prose">${escapeHTML(host.name)}</p><p class="mono">${escapeHTML(hostDestination(host))}</p>`;
        modal(`Remove ${kind} host?`, details, `Remove ${kind} host`,
          () => api(`remove-${kind}-host`, {host: host.id, version: host.version}));
      }
      if (data.hostAction === "check" && !host.checking) await api(`check-${kind}-host`, {host: host.id});
    }
    else if (data.group) {
      const hidden = hiddenGroups();
      if (hidden.has(data.group)) hidden.delete(data.group);
      else hidden.add(data.group);
      control.setAttribute("aria-expanded", String(!hidden.has(data.group)));
      $(".task-steps").innerHTML = taskSteps();
    }
    else if (data.task) openQueueTask(view.tasks.find(item => item.id === Number(data.task)));
    else if (data.activityStatus !== undefined) {
      // Counts span the whole task, even when the current view shows just one reviewer.
      Object.assign(taskRoute, {type: "", role: "", status: data.activityStatus});
      saveLocation();
      paint();
      if (!data.activityStatus) $("#activity-type").focus({preventScroll: true});
    }
    else if (data.tab || data.action === "open-discussion") {
      taskRoute.tab = data.tab || "activity";
      if (data.message || data.action === "open-discussion" || data.allActivity !== undefined) {
        Object.assign(taskRoute, {type: "", role: "", status: ""});
      }
      if (data.allIssues !== undefined) taskRoute.opener = "";
      saveLocation();
      paint();
      if (data.message) {
        const message = $(`#message-${Number(data.message)}`);
        if (message) {
          message.closest(".discussion-entry").open = true;
          message.focus({preventScroll: true});
          message.scrollIntoView({block: "start"});
        }
      } else if (data.action === "open-discussion" || data.allActivity !== undefined) {
        $('#content [data-tab="activity"]').focus();
      }
    }
    else if (data.action === "submit") {
      const task = view.detail;
      if (displayedDraftSettings?.id !== task.id || displayedDraftSettings.autoMerge !== Boolean(task.auto_merge)) {
        taskSubmissions.set(task.id, {error: "Review the automatic merge setting on Overview before submitting this draft."});
        paint();
        return;
      }
      if (displayedDraftSettings.humanReview !== Boolean(task.human_code_review)) {
        taskSubmissions.set(task.id, {error: "Check the code review setting on Overview before submitting this draft."});
        paint();
        return;
      }
      control.disabled = true;
      if (await submitTask(task.id, task)) refreshView();
      else paint();
    } else if (data.action === "retry-selected") await retrySelectedTurns();
    else if (data.jumpFile !== undefined) jumpToFile(data.jumpFile);
    else if (data.expandGap !== undefined) expandGap(taskDiff, taskDiff.gaps[data.expandGap], data.direction);
    else if (data.reviewLine !== undefined) reviewLine(taskDiff.locations[data.reviewLine], undefined, control);
    else if (data.editComment !== undefined) editComment(Number(data.editComment));
    else if (data.removeComment !== undefined) {
      const key = reviewKey(view.detail);
      if (pendingReviews.has(key)) return;
      const draft = JSON.parse(sessionStorage.getItem(key));
      draft.comments.splice(Number(data.removeComment), 1);
      if (draft.comments.length) sessionStorage.setItem(key, JSON.stringify(draft));
      else sessionStorage.removeItem(key);
      paint();
    }
    else if (data.action) handleAction(data.action);
    else if (data.answer) await answerTurn(control);
    else if (data.reviewDesign) await reviewDesign(control);
    else if (data.skip) skipExperiment(Number(data.skip));
    else if (data.retry) { await api("retry", {job: Number(data.retry), attempt: Number(data.attempt)}); }
    else if (data.schedule) {
      const dialog = $("#dialog");
      const editor = submitEditor;
      try {
        await api(data.schedule, {});
        if (dialog.open && submitEditor === editor) dialog.close();
        refreshView();
      } catch (error) {
        if (dialog.open && submitEditor === editor) $("#form-error").textContent = error.message;
        else notice(error.message);
      }
    } else if (data.decision) {
      const task = view.detail.id;
      modal(`${label(data.decision)} issue #${data.issue}`, field("reason", "Reason", "", "textarea", true),
        label(data.decision), form => api(data.decision, {task, issue: Number(data.issue), reason: form.get("reason")}));
    }
  } catch (error) {
    if ($("#dialog").open) $("#form-error").textContent = error.message;
    else notice(error.message);
  }
});

narrowQueue.addEventListener("change", () => {
  const sidebar = $("#task-queue");
  if (sidebar) sidebar.open = !narrowQueue.matches && !queueHidden;
});

$("#content").addEventListener("toggle", ({target}) => {
  if (target.id === "task-queue" && !narrowQueue.matches && target.isConnected) queueHidden = !target.open;
}, true);

document.addEventListener("keydown", event => {
  if (event.defaultPrevented || event.isComposing || event.altKey || event.metaKey || event.ctrlKey) return;
  if (event.key === "Escape") {
    const popup = event.target.closest("details[data-popup][open]");
    if (popup) {
      popup.open = false;
      popup.querySelector("summary").focus();
      return;
    }
  }
  if (!view || page !== "tasks" || $("#dialog").open || $("#content").inert) return;
  const sidebar = $("#task-queue");
  if (event.key === "Escape" && sidebar?.open && sidebar.contains(event.target)) {
    if (event.target.id === "task-search" && queueSearch) return;
    if (narrowQueue.matches) sidebar.open = false;
    sidebar.querySelector("summary").focus();
    return;
  }
  if (event.target.id === "task-search" && event.key === "Enter") {
    const first = sidebar.querySelector('[aria-expanded="true"] + div [data-task]');
    if (first) first.click();
    return;
  }
  if (event.target.isContentEditable || event.target.closest("input, textarea, select, [role=textbox], details[data-popup][open]")) return;
  if (event.key === "/" && sidebar) {
    event.preventDefault();
    sidebar.open = true;
    $("#task-search").focus();
    $("#task-search").select();
  }
  if (event.key === "j" || event.key === "k") {
    const target = adjacentTask(event.key === "j" ? "next-task" : "previous-task");
    if (target) {
      event.preventDefault();
      openQueueTask(target);
    }
  }
});

document.addEventListener("focusout", event => {
  const popup = event.target.closest("details[data-popup][open]");
  if (popup && event.relatedTarget && !popup.contains(event.relatedTarget)) popup.open = false;
});

$("#repo-filter").addEventListener("change", event => {
  turnsRepository = event.target.value;
  watch();
});

$("#content").addEventListener("pointerdown", startReviewSelection);

document.addEventListener("copy", event => {
  if (!event.clipboardData || event.target.matches?.("input, textarea")) return;
  const selection = window.getSelection();
  if (selection.rangeCount !== 1 || selection.isCollapsed) return;
  const range = selection.getRangeAt(0);
  const container = range.commonAncestorContainer;
  const feedback = ".review-note, #dialog";
  if (!container.closest?.(".task-diff") || !container.querySelector(feedback)) return;

  // Cloning just the selection preserves partial lines even inside highlighted tokens.
  const fragment = range.cloneContents();
  if (!fragment.querySelector(feedback)) return;
  const lines = fragment.querySelectorAll(".diff-row > span:is(.context, .added, .removed)");
  if (!lines.length) return;
  event.clipboardData.setData("text/plain", Array.from(lines, line => line.textContent).join("\n"));
  event.preventDefault();
});

$("#content").addEventListener("input", event => {
  if (event.target.id === "filter-files") return filterChangedFiles(event.target);
  if (event.target.id === "task-search") {
    queueSearch = event.target.value;
    collapsedSearchGroups.clear();
    refreshQueue();
    return;
  }
  const task = event.target.form?.dataset.replyTask;
  if (!task) return;
  const message = event.target.value;
  if (message) {
    const waiting = replyDrafts.get(Number(task))?.waiting ?? waitingQuestions(view.detail);
    replyDrafts.set(Number(task), {message, waiting});
  } else replyDrafts.delete(Number(task));
});

$("#content").addEventListener("submit", async event => {
  const form = event.target;
  if (!form.dataset.replyTask) return;
  event.preventDefault();
  const task = Number(form.dataset.replyTask);
  const message = form.elements.message.value;
  if (task !== view.detail?.id || !message.trim() || replyDrafts.get(task)?.pending) return;
  // A poll can change who will receive an answer while the user is composing it.
  const waiting = waitingQuestions(view.detail);
  const original = replyDrafts.get(task)?.waiting;
  if (original && JSON.stringify(original) !== JSON.stringify(waiting)) {
    const error = "Recipients changed. Check the destination above and send again.";
    replyDrafts.set(task, {message, waiting, error});
    form.querySelector(".error").textContent = error;
    return;
  }
  const draft = {message, waiting, pending: true};
  replyDrafts.set(task, draft);
  form.elements.message.readOnly = true;
  form.querySelector("button").disabled = true;
  form.querySelector(".error").textContent = "";
  try {
    await api("reply", {task, message, waiting});
    draft.message = "";
  } catch (error) {
    draft.error = error.message;
  }
  // The user can change tasks or disconnect while the request is in flight.
  if (replyDrafts.get(task) !== draft) return;
  draft.pending = false;
  if (!draft.message) replyDrafts.delete(task);
  const current = $(`[data-reply-task="${task}"]`);
  if (!current) return;
  current.elements.message.value = draft.message;
  current.elements.message.readOnly = false;
  current.querySelector("button").disabled = false;
  current.querySelector(".error").textContent = draft.error ?? "";
});

$("#content").addEventListener("change", async event => {
  const {target} = event;
  if (target.dataset?.viewed !== undefined) {
    const index = Number(target.dataset.viewed);
    const file = taskDiff.viewFiles[index];
    file.viewed = target.checked;
    $(".diff-progress").innerHTML = viewedProgress(taskDiff);
    $(`[data-jump-file="${index}"] .file-mark`).hidden = !target.checked;
    const {key, version} = file;
    target.closest(".diff-file").open = !target.checked;
    try {
      if (target.checked) localStorage.setItem(key, version);
      else if (localStorage.getItem(key) === version) localStorage.removeItem(key);
    } catch {
      notice("Could not save viewed files in this browser.");
    }
    return;
  }
  if (target.id === "diff-layout") {
    diffLayout = target.value;
    const anchor = $("#dialog").open && inlineReview;
    leaveReviewLine();
    document.querySelectorAll(".task-diff").forEach((body, index) => {
      body.innerHTML = diffRows(taskDiff.files[index].rows);
    });
    if (anchor) openReviewLine(anchor);
    paintReviewNotes(view.detail);
    return;
  }
  if (target.id === "diff-jump" && target.value) {
    jumpToFile(target.value);
    target.value = "";
    return;
  }
  if (target.dataset?.selectTurn) {
    if (page !== "turns" || $("#content").inert || turnRetries.pending) return;
    const id = Number(target.dataset.selectTurn);
    const turn = view.jobs.find(item => item.id === id);
    const {selected} = turnRetries;
    if (target.checked) {
      if (turn?.status === "failed" && !selected.has(id)) selected.set(id, turn.attempts);
    } else {
      selected.delete(id);
      const choice = target.closest("label");
      choice?.closest(".entry")?.querySelector("[data-retry-attempt]")?.remove();
      if (!turn) choice?.remove();
      else if (turn.status !== "failed" && choice) {
        target.remove();
        choice.replaceWith(...choice.childNodes);
      }
    }
    const button = $('[data-action="retry-selected"]');
    button.textContent = `Retry selected (${selected.size})`;
    button.disabled = !selected.size;
    button.hidden = !selected.size && !view.jobs.some(item => item.status === "failed");
    return;
  }
  if (target.id === "pr-target") {
    target.disabled = true;
    await setPrTarget(target.value);
    return;
  }
  if (target.id === "issue-opener") {
    taskRoute.opener = target.value;
    return paint();
  }
  const filter = target.dataset?.activityFilter;
  if (filter && taskRoute?.tab === "activity") {
    if (filter === "type") {
      if (target.value === "messages") taskRoute.status = "";
      if (taskRoute.role && !activityScope(view.detail, target.value).roles.has(taskRoute.role)) taskRoute.role = "";
    }
    taskRoute[filter] = target.value;
    saveLocation(filter !== "type");
    return paint();
  }
  const sortOrder = target.dataset?.sortOrder;
  if (!sortOrder) return;
  sortOrders[sortOrder] = target.value;
  paint();
});

$("#merged-filter").addEventListener("change", () => {
  if (!$("#merged-filter").checked && view.detail?.state === "merged") taskRoute = null;
  else if (taskRoute) taskRoute.tab = "overview";
  watch();
});

$("#dialog").addEventListener("keydown", event => {
  // Non-modal dialogs have no native Escape handling.
  if (inlineReview && event.key === "Escape" && !event.isComposing && !event.defaultPrevented) {
    event.preventDefault();
    handleAction("close");
  }
});
$("#dialog").addEventListener("cancel", () => discardReviewMessage(reviewMessageKey));
$("#dialog").addEventListener("close", () => {
  if ($("#dialog").open) return;
  leaveReviewLine();
  // A submission at the same checkpoint can change the order. Wait until the
  // inline editor closes before replacing its rows.
  if (taskDiff && taskDiff.submission !== view.detail?.author_report?.turn) paint();
});

function showEditorError({message, status}, isNewTask) {
  const feedback = $("#form-error");
  feedback.textContent = message;
  if (isNewTask || status === 409) feedback.focus();
  if (isNewTask) feedback.scrollIntoView({block: "start"});
}

$("#editor").addEventListener("submit", async event => {
  event.preventDefault();
  const dialog = $("#dialog");
  if ($("#save").disabled) return;
  const isNewTask = !$("#submit-task").hidden;
  const sessionToken = token;
  const editor = submitEditor;
  if (!editor) return dialog.close();
  // A dismissed request can finish after the user opens a different form.
  const isCurrent = () => dialog.open && submitEditor === editor;
  try {
    const form = new FormData(event.currentTarget);
    setEditorPending(true);
    await editor(form, event.submitter, isCurrent);
    const current = isCurrent();
    if (current) dialog.close();
    if (current || !isNewTask) refreshView();
  } catch (error) {
    if (error.recoveryLink) {
      if (sessionToken === token) showSubmissionWarning(error, isCurrent());
    } else if (isCurrent()) {
      showEditorError(error, isNewTask);
    } else if (error.draftForm) {
      if (sessionToken === token) offerDraftRecovery(error);
    } else notice(error.message);
  } finally {
    if (submitEditor === editor) setEditorPending(false);
  }
});

$("#login").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget;
  const enteredToken = form.elements.token.value.trim();
  if (!enteredToken) {
    $("#login-error").textContent = "Enter a token to connect.";
    form.elements.token.focus();
    return;
  }
  token = enteredToken;
  $("#login-error").textContent = "";
  form.reset();
  openLocation();
});
window.addEventListener("popstate", openLocation);
window.addEventListener("pagehide", () => {
  // Some browsers skip beforeunload. Use any space freed since the last edit.
  retryReviewMessages();
  // A cached document may return after another page has submitted or discarded the draft.
  unsavedReviewMessages.clear();
  updateReviewStorageWarning();
  if (reviewMessageKey) {
    $("#fields textarea").value = "";
    if ($("#dialog").open) $("#dialog").close();
  }
});
window.addEventListener("hashchange", () => {
  if (location.hash) openLocation();
});
openLocation();
