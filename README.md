# Zavod

Zavod runs coding tasks through author and reviewer turns in private Git worktrees. A Python server owns the queue and task history. A browser workspace and a CLI use the same HTTP API.

## Start the server and open the workspace

Use macOS or Linux with Python 3.10+, Git, and an authenticated Codex CLI supporting `codex exec --output-schema`. Each target checkout needs an initial commit and a configured Git author identity. From the Zavod source directory, start one server for your checkouts.

```sh
python3 -m zavod.server --build-slots 1
```

Open the browser client from another terminal.

```sh
python3 -m zavod ui
```

You can also open [the local workspace](http://127.0.0.1:8765/) and paste the token from the file printed by the server. The browser keeps it in the current tab's session storage. The default state directory is `~/.local/state/zavod`. Set `ZAVOD_URL` and `ZAVOD_TOKEN_FILE` for the CLI when using a different server.

The server listens on loopback. For a remote server, run `ssh -L 8765:127.0.0.1:8765 your-host` and open the local workspace using the remote instance's token.

## Run locally with Docker Compose

From the Zavod source directory, build and start the service, then display the token to paste into [the local workspace](http://127.0.0.1:8765/).

```sh
ZAVOD_BUILD_REVISION="$(
  checkout_git() { env -i PATH="$PATH" HOME="$HOME" git --git-dir=.git "$@"; }
  if revision=$(checkout_git rev-parse --verify 'HEAD^{commit}' 2>/dev/null) &&
     [ "$(checkout_git cat-file -t "$revision:zavod/server.py" 2>/dev/null)" = blob ]; then
    printf '%s\n' "$revision"
  fi
)" docker compose up -d --build --wait
docker compose exec zavod cat /home/node/.local/state/zavod/token
```

The optional `ZAVOD_BUILD_REVISION` build argument records the full source commit in the image. The command stamps the image only when the checkout's commit contains `zavod/server.py`. A source archive without Git metadata builds with the revision unavailable.

Compose publishes the service on host loopback and enables one experiment slot. Set `ZAVOD_PORT` before starting Compose to use another host port. To run CLI commands against this instance, use `docker compose exec zavod python3 -m zavod` followed by the command.

Before submitting a task, sign in to Codex inside the container. Zavod commits as `Zavod <zavod@localhost>` by default. To use your own identity, set `user.name` and `user.email` with `docker compose exec zavod git config --global`.

```sh
docker compose exec zavod codex login --device-auth
```

Register a checkout that the container can access. For example, import the committed history of a local repository into the persistent volume, then add it to Zavod.

```sh
docker compose run --rm --no-deps -v "/absolute/path/to/checkout:/source:ro" zavod \
  git -c safe.directory=/source clone --no-local /source /home/node/project
docker compose exec zavod python3 -m zavod add-repo /home/node/project
```

You can also clone from a Git URL directly into `/home/node/project`. Task branches are delivered in the container's checkout. The named volume stores checkouts under `/home/node`, task worktrees, the database, and credentials across rebuilds and restarts. Stop the service with `docker compose down` and start it again with `docker compose up -d --wait`.

The container runs as a non-root user with all capabilities dropped. Codex uses unprivileged user namespaces for its read-only and workspace-write sandboxes. The included seccomp profile extends the [Moby v0.2.3 default](https://github.com/moby/profiles/blob/seccomp/v0.2.3/seccomp/default.json) to let bubblewrap create those namespaces and mount their filesystems. The Docker host must allow unprivileged user namespaces.

## Work across repositories

Use **Add repository** in the repository menu beside the Zavod logo or `python3 -m zavod add-repo /path/to/checkout` to register a Git checkout on the server host. A fresh server starts with an empty list. The server saves changes in its SQLite database and loads the list on restart. Existing installations retain their registered checkouts.

Use **Remove repository** on **Repo overview** or `python3 -m zavod remove-repo /path/to/checkout` to unregister it. Active turns finish and queued work waits until you register the same path again. Task history, branches and worktrees are preserved. You can remove the last checkout.

Select a checkout in that menu and use **New task** on **Repo overview** or **Tasks** to create a task there. The CLI accepts the registered path or a unique checkout name. Run `python3 -m zavod repos` to see the paths. Tasks keep their repository through review, retries, experiments and delivery. A standalone helper request can specify its checkout with `--repo`. The CLI defaults to the first registered checkout for these requests.

Use **Tasks** in the repository bar to see that checkout’s tasks. **All tasks** in the repository menu includes tasks from removed checkouts. **Turns** has its own **Repository** filter. In the CLI, run `python3 -m zavod list --repo api` or `python3 -m zavod jobs --repo api`. All checkouts share one priority queue, parallel-agent limit, build-slot pool and helper conversation.

In **Turns**, check the failed turns you want to retry and choose **Retry selected**. Changing the repository filter clears the selection. From the CLI, run `python3 -m zavod retry 12 18 23` with your turn IDs. Each distinct ID gets a result. Zavod requeues a turn only if the selected attempt is still failed. The multi-ID command exits with status 1 if it skips any turn. To retry one turn, use `python3 -m zavod retry 12`.

Select a checkout in the repository menu to open **Repo overview** and see its remote, current branch, worktree status and merge target. A branch appears under **Ready to merge** when its tip matches a delivered task’s approved commit, has changes to integrate, and merges cleanly into the target. Checking divergent histories requires Git 2.38 or newer. Use **Refresh** after changing branches or PRs outside Zavod.

For a checkout with no remote or a filesystem remote, **Merge** integrates the approved commit into local `main`. If `main` is checked out, its worktree must be clean. Otherwise Zavod merges in a temporary worktree.

For a GitHub checkout, the tab lists open pull requests with their source and target branches. Use **Merge** on a PR to confirm the head revision and merge through GitHub. Repository rules and permissions apply. Repositories that require a merge queue use the GitHub interface for queueing.

**Create PR** opens a PR against the remote’s default branch using the task title and description. Both manual and automatic PRs open with one commit. If the branch has multiple commits to publish, Zavod squashes them for the PR and keeps the reviewed history on the local task branch. For ordinary checkouts, Zavod uses `origin` or the sole configured remote. Authenticate GitHub CLI on the server with `gh auth login` and configure Git push access. For HTTPS you can use `gh auth setup-git`. With Compose, run these commands inside the `zavod` container. When supplying an enterprise token through the environment, set `GH_HOST` to its intended GitHub Enterprise host.

When Zavod detects a GitHub fork and its original among a checkout’s remotes, **Pull request target** selects which repository receives PRs. Before a choice is saved, Zavod prefers a pair whose fork is `origin`. It can also use a unique verified pair among named remotes, including in a checkout with an unrelated `origin`. Zavod saves the choice per checkout and pushes a separate head branch to the fork for each target, so updating one PR leaves the other PR’s revision intact. If a saved original becomes unavailable, **Use fork for pull requests** switches back to the verified fork. **Sync fork** fast-forwards the fork’s remote default branch from the original’s default branch.

## Use the clients

Choose **New task** from **All tasks**. Zavod fills in the checkout when there’s only one or when you start from a checkout’s **Tasks** page. The description grows as you type or paste. Use **Review and merge** for approval settings and **Git and priority** to set a branch, starting revision or priority.

You can save a draft with its acceptance criteria. Use **Ask helper** on that draft to request advice or ask for specific edits. Requested edits appear in the saved draft and the helper summarizes them in **Activity**. If you submit the draft or change a field the helper was editing, its proposed edits appear in the thread for review.

Set an optional **Priority** while drafting. Higher numbers run first and a blank priority defaults to 0. Choose **Submit task** in the **New task** form to queue it immediately, or **Save draft** to submit it later from the task details. A blank **Starting revision** uses the latest commit on the checkout’s local `main` branch at the moment you submit. You can also enter a branch, tag or commit. If the repository has no usable commit, the task stays a draft. Select **Start with a design review** to request a proposal first.

Set **Branch name** to `area/component/feature`, for example `storage/disk/improve-trim-admission`. Use `--branch` with `draft` or `edit` in the CLI. A blank name generates `<checkout>/tasks/<short-feature>` with Git-safe segments. Zavod derives the feature from the title, skips common English connecting words, and caps it at 40 characters before adding any numeric suffix for a conflict. At submission, Zavod checks local names and checks remote availability if it already knows where to publish. It then reserves the local branch. If Zavod needs fork discovery to identify the publishing remote or the remote check fails, it checks availability when you create a pull request. **Create PR** can publish the approved changes under a free name if the requested name is taken.

The **Tasks** list groups tasks by status. **Needs you** includes unanswered questions, approval requests and failed turns. When you open the list without a task link, Zavod selects the newest such task, or the newest task if nothing needs attention. **Next decision** cycles through tasks that need you in the current repository scope. A task waiting only for code review opens on its diff. Bookmarks still open the selected tab.

Press `/` to search by task number, title, checkout or branch. Press Enter to open the first result. Use `J` and `K` outside text fields to move through visible tasks. On a small screen, use **Task list** above the task title to open the list.

Expand **Details** on **Overview** to see a task’s branch, revision and settings. For a delivered task, **Check merge readiness** checks the approved revision against the current target. Review the destination and commit in the confirmation dialog before merging or publishing.

To merge an active task automatically after code approval, choose **Enable auto-merge** in the **…** menu beside the task title or run `python3 -m zavod enable-auto-merge TASK_ID`. The current turn continues. If review requires changes, Zavod waits for approval of the revised code.

When a task is **Waiting for input**, its question appears at the top of **Overview**. Choose a suggested answer or use **Write a custom answer** to resume that turn. You can also answer from the expanded turn in **Activity** or from the workspace **Turns** page. Human design and code reviews require a separate decision.

To answer one question from the CLI, run `show TASK` and find the `waiting_input` turn with that question in `input_request`. Use its `id` and `attempts` together in `reply TASK MESSAGE --job TURN_ID --attempt ATTEMPT`. If that attempt is no longer waiting, the reply fails. Using **Add message** in **Activity** or using `reply TASK MESSAGE` without these options resumes all agents waiting for answers on that task. If no agent is waiting, the helper replies.

**Activity** shows the newest exchanges first. Select a count at the top to see all turns waiting for input, failed, running or queued across the task. Expand a turn to answer a question, retry a failure or inspect its messages, revision, model settings and experiment details. **Clear filters** returns to the full history.

**All activity** groups messages by turn and keeps standalone messages in place. **Reviews** follows review proposals and Sceptic assessments. Both views list turns without messages separately. **Messages** shows the transcript in message order and filters by speaker. **Turns only** sorts by turn number. You can filter turn views by role and status, and reverse the order in any view.

The **Discussion** panel shows recent messages beside **Overview** and **Issues**. The reply field shows who will receive your message. If the waiting turns change while you type, check the new destination before sending again. Select a message to open it in context, or select the panel heading for the full history. On narrow screens or with the panel hidden, use the **Activity** tab.

A read-only **Sceptic** checks each proposed blocker against the task and the reviewed design or code. Its verdicts appear in **Activity** alongside the number of the review it assessed. **Block** opens a reviewer-owned issue. **Duplicate** links the evidence to an open issue. **Advisory** records a nonblocking observation and **Reject** explains why a claim lacks support.

The first code review covers the full change. Subsequent reviews focus on the latest edits, affected callers and outstanding issues. Each review still checks the overall result against the acceptance criteria. A round counts against the **Review budget** in **Details** only when the automated review sends code back for rework after any Sceptic assessment. Retries, experiments and manual reviews do not use up rounds.

After three unsuccessful rounds, the author proposes or revises a design on the same task. The author and reviewer work through the design issues automatically. Each redesign considers the causes of earlier failures and which changes to keep, replace or remove. Design approval starts a fresh three-round budget and the next code review covers the full change again. Code issues stay open for verification against the implementation. All open issues block delivery. Previously configured human approval steps still apply.

Enable **Ask me to approve the design after automated design review** on a draft to start with a design proposal and wait for your approval once automated review clears it. Review the proposal in the task’s **Overview** and choose **Approve design** to queue implementation, or **Request design changes** to send the author feedback and review a revised proposal. In the CLI, set `--human-design-review` with `draft` or `edit` and use `review-design TASK_ID TURN_ID approve` or `review-design TASK_ID TURN_ID changes --message "Feedback"`. Find the pending turn ID with `show TASK_ID`.

Open **Code review** to compare **All changes** with **Production only**, which excludes tests and dedicated test support. Both summaries count the full comparison even when the preview is partial. Zavod uses the implementation author’s suggested reading order and file categories, with conventional test paths as a fallback. These hints stay in Zavod. Switching views keeps your **Viewed** marks and pending comments. Submitting a review always covers the entire comparison.

Search the file list or jump to a file and mark it **Viewed** as you go. **Context** shows open issues, checks reported for this revision and recent discussion. On an active task, drag from **+** to the last line you want to comment on. The range must be on one side of a single diff hunk. You can also click **+** for one line or adjust the range with **Through line**. Choose **Add to pending review** to collect comments in this browser tab, or ask the helper or open an issue immediately. **Submit review** lets you add a summary and choose **Approve** to share nonblocking feedback or **Request changes** to open a blocking issue for each comment and any summary. A changed comparison requires a fresh review.

To keep automation from finishing while you review, enable **Ask me to review code before automated code review** on the draft. Each implementation submission then waits for your decision. Requesting changes sends the issues to the author. Approval starts automated review. In the CLI, set `--human-code-review` on `draft` or `edit`, then use `review-code TASK_ID approve --job TURN_ID --base BASE --revision REVISION` with the IDs from `show TASK_ID`. For changes, use `changes` with `--message "Feedback"` or repeat `--comment '{"path":"file.py","side":"revision","line":4,"end_line":6,"message":"Handle empty input"}'`.

Before a manual merge, you can also **Submit review** on a delivered task, even if you skipped the initial human review. **Approve** keeps the revision ready to merge. **Request changes** requires a comment or summary, withdraws the delivery and sends the issues to the author. In the CLI, use `review-code TASK_ID changes --delivery-version VERSION --base BASE --revision REVISION --message "Feedback"`. Read `delivery_version`, `base` and `revision` from `show TASK_ID` for each review. Approval and redelivery both change the version, even at the same commit.

**Issues** records each finding’s opener and disposition. Use **All openers** to filter by who opened the issue. Human issues go directly to the issue list. Open draft issues apply to the first review stage. General issues opened during design are design issues. Inline comments submitted as issues and code review requests for changes always create code issues. Only the opener can dismiss a finding. Reviewers can mark verified fixes resolved.

On the workspace **Turns** page, follow **Task #…** to open **Activity** with **Turns only** selected. In **Repo overview**, an approved branch title opens the task overview. Select any task detail tab and copy the address bar URL to share or bookmark it. Activity links include the selected view. Old Discussion and task Turns bookmarks open **All activity** and **Turns only**, respectively. Anyone opening the link needs access to the same Zavod instance.

Use **Delete task** in the **…** menu beside the task title or run `python3 -m zavod delete TASK_ID` to interrupt that task’s active turns and permanently remove its queue entries, discussion and issues. Any Git branch and worktree created for the task stay on the server.

Open **Scheduler** from the workspace menu or select the agent count in the footer to set the parallel-agent limit, halt, or resume. The default limit is one. Reducing the limit lets existing turns finish. Halt stops new starts and interrupts running agent processes. Resume retries interrupted local turns with the partial worktree intact. YDB queries are never automatically replayed after interruption. Suspended tasks consume no agent slots. The browser updates when the server signals a state change.

After Zavod merges into local `main` or the GitHub default branch, it queues an author turn for each approved branch that conflicts with the updated target. Zavod also checks open GitHub PRs about every five minutes for conflicts with the selected target’s default branch. It checks delivered tasks while the scheduler is running. Tasks with auto-merge enabled use their own merge turns.

Resolved changes go through code review again. For an automatic repair of an open PR, a later check pushes the approved fix to the same PR branch if its head is unchanged. Manual repairs still use **Update PR**. Automatic conflict resolution is enabled by default across repositories. Turn it off in **Scheduler** or run `python3 -m zavod config --no-auto-resolve-conflicts`. You can still use **Resolve conflicts** on **Repo overview**.

In **Scheduler**, choose a model, reasoning effort and fast mode for each role. The model list and default hints come from the server’s Codex CLI. Choose **Custom model** to enter a model ID manually. With **Codex default**, Codex resolves the model in the checkout where the turn runs. You can still set reasoning effort and fast mode independently. These choices apply across repositories and persist after restart. The author settings cover design and implementation, and the reviewer settings cover both kinds of review.

**Turns** shows the latest attempt’s settings, including the model Codex selected in the checkout when its startup output reports it. Each agent reply in **Activity** keeps its own settings across retries and restarts. When Codex reports a different setting from the role’s selection, both are shown. Fast mode Off disables the fast tier and preserves a configured flex tier. Earlier history and Codex versions with different startup output can lack reported settings.

In the CLI, run `python3 -m zavod model-catalog` to list models and their options, or `python3 -m zavod config` to see the saved role settings. For example, `python3 -m zavod config --author-model MODEL --author-reasoning-effort high --author-fast-mode on` configures the author. Use `--author-model ''`, `--author-reasoning-effort ''` or `--author-fast-mode default` to restore the corresponding Codex default.

Before restarting, open **Scheduler** or run `python3 -m zavod config` to read the serving process's start time and source revision. A native server records its checkout's HEAD at startup, and a container reports the revision recorded in its image. The revision identifies the base commit even if the build includes uncommitted edits. For scripts, `python3 -m zavod --json config` returns `server_started_at` in UTC and `server_revision` as a full commit ID or `null` when unavailable. Older servers omit both fields.

Choose **Restart server** in **Scheduler** or run `python3 -m zavod restart` to restart the process with its current settings. The browser reconnects at the same address. Interrupted local turns return to the queue with their worktrees intact. Interrupted YDB runs require recovery in **Clusters**. A halted scheduler stays halted.

For a native Zavod checkout with a GitHub `origin`, **Update server** in **Scheduler** fetches `main` from the project shown in the confirmation. It fast-forwards the server's own clean `main` branch and restarts, including when already up to date. A failed fetch, local changes or divergent history prevent restart. If a local edit arrives during the update, `main` may already have advanced. Resolve the edit and retry. The running server keeps its original helpers and browser assets until restart. For Docker Compose, rebuild the image using the startup command above.

Open **Build Hosts** to monitor shared servers used for builds and tests. Zavod never selects these connections for deployment, runtime checks or cluster cleanup. Agents must never format disks or change the shared environment. Scheduled local experiments still run on the Zavod server.

To add a build host, choose **Add build host**. Enter a display name and a hostname, IP address, or SSH config alias. An optional user or port overrides the server account’s SSH defaults. Install the OpenSSH client on the Zavod server and set up the server account’s SSH credentials and trusted host keys. The Compose image includes OpenSSH and stores the server account’s SSH configuration under `/home/node/.ssh`.

Zavod checks saved hosts about once a minute and displays the last connection result, uptime and load, and disk usage for the SSH login directory. Use **Check now** to check a host after changing its SSH setup. The tab also shows local experiment capacity, active experiments, and queued experiments.

To dedicate a build host or cluster to particular checkouts, select **Allowed repositories** when adding or editing it. Leaving every box unchecked allows all current and future repositories. Restrictions follow the full checkout path, even if you remove and register it again. The scheduler checks access before reserving a cluster, including for named slices. If any builder is restricted, new agent turns receive only the permitted build hostnames and instructions to skip remote builds when a tool cannot honor that list. Zavod monitors builders globally and does not control external build tools.

Open **Local build settings** in **Build Hosts** to manage local experiment scheduling and build instructions across all repositories. Local builds are allowed by default. Turning off the setting keeps local experiments queued and instructs new author and helper turns to skip builds and tests on the Zavod server. Active turns can finish, and Git commit hooks can still run local checks. The setting persists across restarts. In the CLI, use `python3 -m zavod config` with `--allow-local-builds` or `--no-allow-local-builds`.

Monitoring requires `python3` on the remote account's PATH and a lock directory on a local filesystem. By default Zavod creates `~/.zavod-build-hosts` in the SSH account's home directory. If the home is on network storage or writable by other accounts, set `ZAVOD_BUILD_HOST_LOCK_DIR` in the remote SSH environment to the absolute path of an existing directory on a local filesystem, owned by the SSH account with mode `0700`. Use the same directory for every session and keep its lock file in place while probes may still be running.

The same workflow is available in the terminal.

```sh
python3 -m zavod draft "Fix empty input" --repo api --priority 5 --criteria "An empty list returns an empty result"
python3 -m zavod helper --task 1 "Add boundary cases to the acceptance criteria"
python3 -m zavod chat 1
python3 -m zavod edit 1 --description "Handle empty input in the list parser"
python3 -m zavod config --limit 2
python3 -m zavod submit 1
python3 -m zavod show 1
python3 -m zavod reply 1 "Preserve the current public signature"
python3 -m zavod halt
python3 -m zavod resume
```

Use the ID returned by `draft`. Run `python3 -m zavod --help` for all commands. Place `--json` before a command for machine-readable output.

## Execution and delivery

The scheduler wakes on submissions, replies, configuration changes and turn completions. It runs higher-priority eligible tasks first and serializes the instance helper. Each Codex invocation receives the task, issues, and human-readable thread. A successful turn records its outcome, commit, message and next assignment in a single SQLite transaction. A committed handoff survives restart. A turn interrupted before committing its outcome may execute again. External side effects inside an interrupted turn can also repeat.

The author edits a dedicated worktree based on the commit pinned at submission. The server commits its changes. Reviewers inspect the pinned revision in read-only mode. After code approval, if the task and local `main` have diverged, Zavod checks both the merge of the reviewed commit into `main` and the rebase of the task history onto that same tip. These checks run in a temporary checkout using the Git settings for `main`. If a check finds a conflict or the histories have no common ancestor, the author reconciles the task with the checked `main` commit and submits it for another code review. A clean check delivers the approved commit on the task branch shown in the overview.

Tasks become **Merged** when Zavod confirms their approved revision was integrated into the merge target. Zavod keeps the task branch and removes its worktree if it is still on the approved branch and revision and has no local changes or extra files, including ignored files. If Git refuses removal, Zavod logs a warning and keeps the task marked **Merged**. To pick up merges made outside Zavod, open the checkout’s **Repo overview** and choose **Refresh**. Merged tasks are hidden from the task queue and `list` by default. While viewing tasks, choose **Show merged** in the repository menu or run `python3 -m zavod list --include-merged` to see them again.

Run `python3 -m zavod cleanup-worktree TASK_ID` to retry cleanup for one merged task. The command reports `removed` or `absent` on success. If it reports `kept`, it gives the reason and exits with status 1. Zavod sets `PYTHONDONTWRITEBYTECODE=1` for turns, but existing Python caches still block removal. Inspect any extra files, move them somewhere safe and retry.

Zavod keeps replacements and older checkouts whose Git reflogs cannot confirm the original task commit. If interrupted cleanup left an isolated checkout or Git registration, the command reports its path. Inspect it with `git worktree list --porcelain` in the source repository and resolve the reported blocker before retrying.

An active task created before Zavod recorded worktree ownership may need confirmation if Git history cannot establish ownership, even after a conflict resolution or an interrupted commit. Inspect the checkout and any partial edits on the server. If it is the original task checkout, run the exact `git worktree lock` command shown in the failed turn and retry that turn. Zavod verifies the confirmation, records ownership and releases the lock before resuming. A different checkout or HEAD requires a new confirmation.

With `--build-slots N`, the server host provides N experiment slots when local builds are allowed, also subject to the global parallel-agent limit. Each local experiment runs in a disposable checkout of its assigned commit. An author or reviewer can request a blocking experiment with a scenario and pass condition. A reviewer can nominate follow-up testing on approval, and a human can schedule an experiment on a delivered task. Follow-ups run after eligible task work. The default of zero build slots keeps local experiments queued until the server is started with capacity.

In **Turns**, choose **Skip** to retire one queued local follow-up that has never started. The request stays in the task history as skipped. From the CLI, use `python3 -m zavod skip-experiment TASK_ID TURN_ID --revision FULL_COMMIT_ID` with the turn’s pinned revision from `python3 -m zavod jobs`. Earlier revisions remain queued until run or explicitly skipped.

To disable scheduled experiments for a task, clear **Allow experiments** in the draft or use `--no-experiments` with `draft` or `edit` in the CLI. This applies to agent requests and experiments scheduled by a human after delivery. When local builds are allowed, authors can still run checks in their worktree.

### YDB installations

**Clusters** manages dedicated YDB installations. Each cluster owns its machines exclusively. **Build Hosts** remains a separate inventory for shared build and test servers.

Follow the [YDB deployment instructions](scripts/README.md) to prepare a slice, enable automatic builds or stage a pinned binary, and register the dedicated hosts. From the Zavod checkout, queue an update and a smoke query on the named slice with `scripts/deploy-ydb.sh TASK_ID FULL_DELIVERED_REVISION SLICE_NAME`. Check **Activity** for the assignment and result.

For a custom experiment, choose **Schedule experiment → Run on → YDB cluster** and enter literal YQL, or use the CLI.

```sh
python3 -m zavod experiment 12 'SELECT 42 AS answer;' --deployment ydb --slice pair \
  --pass-condition 'One row contains answer equal to 42.'
```

Omit `--slice` to match by minimum host count and capability labels, for example `--min-hosts 2 --label ssd`. The scheduler reserves the smallest healthy match and uses every member. A named slice never falls back to another installation. YDB experiments share the global turn limit and task experiment permission, and consume no local build slots. Agents can request matching capabilities for blocking tests and review follow-ups.

Zavod uses `ydbd_slice update` to deploy the pinned binary and restart services. It checks every endpoint, runs the query once, and gives the recorded results to a read-only evaluator. **The installation and database changes persist.** Use isolated test data and repeatable queries. An interrupted update or uncertain query outcome leaves the reservation held for [operator recovery](scripts/README.md#recovery).

## Verification

```sh
python3 -m unittest discover -s tests -v
node --test tests/test_repository_navigation.mjs
```

The tests use temporary Git repositories, a deterministic substitute for the Codex executable, and a loopback HTTP server. They cover a restart at the review handoff, process death during an active turn, halt and resume, concurrency limits, issue ownership, design review, revision-bound experiments and client authentication.

For browser checks, run `python3 -m http.server --bind 127.0.0.1` from the repository root and open [Review focus](http://127.0.0.1:8000/tests/review_focus.html), [draft creation and recovery](http://127.0.0.1:8000/tests/draft_creation.html), [Activity refresh](http://127.0.0.1:8000/tests/discussion_refresh.html), [merge retry](http://127.0.0.1:8000/tests/merge_retry.html), [experiment recovery](http://127.0.0.1:8000/tests/experiment_submission.html) and [quota footer](http://127.0.0.1:8000/tests/quota_footer.html).
