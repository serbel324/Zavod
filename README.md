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

**Create PR** pushes the approved commit and opens a PR against the remote’s default branch using the task title and description. For ordinary checkouts, Zavod uses `origin` or the sole configured remote. Authenticate GitHub CLI on the server with `gh auth login` and configure Git push access. For HTTPS you can use `gh auth setup-git`. With Compose, run these commands inside the `zavod` container. When supplying an enterprise token through the environment, set `GH_HOST` to its intended GitHub Enterprise host.

When Zavod detects a GitHub fork and its original among a checkout’s remotes, **Pull request target** selects which repository receives PRs. Before a choice is saved, Zavod prefers a pair whose fork is `origin`. It can also use a unique verified pair among named remotes, including in a checkout with an unrelated `origin`. Zavod saves the choice per checkout and pushes a separate head branch to the fork for each target, so updating one PR leaves the other PR’s revision intact. If a saved original becomes unavailable, **Use fork for pull requests** switches back to the verified fork. **Sync fork** fast-forwards the fork’s remote default branch from the original’s default branch.

## Use the clients

In **Tasks**, save a draft with its acceptance criteria. Use **Ask helper** on that draft to request advice or ask for specific edits. Requested edits appear in the saved draft and the helper summarizes them in **Discussion**. If you submit the draft or change a field the helper was editing, its proposed edits appear in the thread for review.

Set an optional **Priority** while drafting. Higher numbers run first and a blank priority defaults to 0. Choose **Submit task** in the **New task** form to queue it immediately, or **Save draft** to submit it later from the task details. A blank **Starting revision** uses the latest commit on the checkout’s local `main` branch at the moment you submit. You can also enter a branch, tag or commit. If the repository has no usable commit, the task stays a draft. Set **Require a design review** to review a proposal first.

Set **Branch name** to `area/component/feature`, for example `storage/disk/improve-trim-admission`. Use `--branch` with `draft` or `edit` in the CLI. A blank name generates `<checkout>/tasks/<short-feature>` with Git-safe segments. Zavod derives the feature from the title, skips common English connecting words, and caps it at 40 characters before adding any numeric suffix for a conflict. At submission, Zavod checks local names and checks remote availability if it already knows where to publish. It then reserves the local branch. If Zavod needs fork discovery to identify the publishing remote or the remote check fails, it checks availability when you create a pull request. **Create PR** can publish the approved commit under a free name if the requested name is taken.

Open **Queue** to choose a task. On wider screens, use the arrows beside **Queue** to move between tasks. Expand **Details** on the task’s **Overview** to see its branch, revision and settings.

To merge an active task automatically after code approval, choose **Enable auto-merge** in the **…** menu beside the task title or run `python3 -m zavod enable-auto-merge TASK_ID`. The current turn continues. If review requires changes, Zavod waits for approval of the revised code.

When a task is **Waiting for input**, its question appears at the top of **Overview**. Choose a suggested answer or use **Write a custom answer** to resume that turn. You can also answer from **Turns**. Sending a message in **Discussion** resumes all turns waiting for answers on that task. Human design approval is a separate step.

The **Discussion** panel shows recent messages beside the task. Select a message to open it in context, or select the panel heading for the full history. On narrow screens or with the panel hidden, use the **Discussion** tab.

Discussion includes design proposals, review feedback, experiment results and user replies. When a reviewer proposes blockers, a read-only **Sceptic** checks each one against the task and the reviewed design or code. Its verdicts appear in Discussion. Kept findings become reviewer-owned issues. If all findings are filtered and no issues remain open, the design clears automated review or the code is approved at the reviewed revision.

Enable **Require human approval after automated design review** on a draft to start with a design proposal and wait for your approval once automated review clears it. Review the proposal in the task’s **Overview** and choose **Approve design** to queue implementation, or **Request design changes** to send the author feedback and review a revised proposal. In the CLI, set `--human-design-review` with `draft` or `edit` and use `review-design TASK_ID TURN_ID approve` or `review-design TASK_ID TURN_ID changes --message "Feedback"`. Find the pending turn ID with `show TASK_ID`.

**Issues** records who opened each finding and its disposition. Human issues go directly to the issue list. Only the opener can dismiss a finding. Reviewers can mark verified fixes resolved. Open findings block approval. **Turns** shows assignments, errors, retries and pinned revisions.

On the workspace **Turns** page, follow **Task #…** to see that task’s turns. In **Repo overview**, an approved branch title opens the task overview. Select any task detail tab and copy the address bar URL to share or bookmark it. Anyone opening the link needs access to the same Zavod instance.

Use **Delete task** in the **…** menu beside the task title or run `python3 -m zavod delete TASK_ID` to interrupt that task’s active turns and permanently remove its queue entries, discussion and issues. Any Git branch and worktree created for the task stay on the server.

Open **Scheduler** from the workspace menu or select the agent count in the footer to set the parallel-agent limit, halt, or resume. The default limit is one. Reducing the limit lets existing turns finish. Halt stops new starts and interrupts running agent processes. Resume retries interrupted turns with the partial worktree intact. Suspended tasks consume no agent slots. The browser updates when the server signals a state change.

After Zavod merges into local `main` or the GitHub default branch, it queues an author turn for each approved branch that conflicts with the updated target. Zavod also checks open GitHub PRs about every five minutes for conflicts with the selected target’s default branch. It checks delivered tasks while the scheduler is running. Tasks with auto-merge enabled use their own merge turns.

Resolved changes go through code review again. For an automatic repair of an open PR, a later check pushes the approved fix to the same PR branch if its head is unchanged. Manual repairs still use **Update PR**. Automatic conflict resolution is enabled by default across repositories. Turn it off in **Scheduler** or run `python3 -m zavod config --no-auto-resolve-conflicts`. You can still use **Resolve conflicts** on **Repo overview**.

In **Scheduler**, choose a model, reasoning effort and fast mode for each role. The model list and default hints come from the server’s Codex CLI. Choose **Custom model** to enter a model ID manually. With **Codex default**, Codex resolves the model in the checkout where the turn runs. You can still set reasoning effort and fast mode independently. These choices apply across repositories and persist after restart. The author settings cover design and implementation, and the reviewer settings cover both kinds of review.

**Turns** shows the latest attempt’s settings, including the model Codex selected in the checkout when its startup output reports it. Each agent reply in **Discussion** keeps its own settings across retries and restarts. When Codex reports a different setting from the role’s selection, both are shown. Fast mode Off disables the fast tier and preserves a configured flex tier. Earlier history and Codex versions with different startup output can lack reported settings.

In the CLI, run `python3 -m zavod model-catalog` to list models and their options, or `python3 -m zavod config` to see the saved role settings. For example, `python3 -m zavod config --author-model MODEL --author-reasoning-effort high --author-fast-mode on` configures the author. Use `--author-model ''`, `--author-reasoning-effort ''` or `--author-fast-mode default` to restore the corresponding Codex default.

Before restarting, open **Scheduler** or run `python3 -m zavod config` to read the serving process's start time and source revision. A native server records its checkout's HEAD at startup, and a container reports the revision recorded in its image. The revision identifies the base commit even if the build includes uncommitted edits. For scripts, `python3 -m zavod --json config` returns `server_started_at` in UTC and `server_revision` as a full commit ID or `null` when unavailable. Older servers omit both fields.

Choose **Restart server** in **Scheduler** or run `python3 -m zavod restart` to restart the process with its current settings. The browser reconnects at the same address. Active turns return to the queue with their worktrees intact. A halted scheduler stays halted.

Open **Build Hosts** to monitor shared servers used for builds and tests. Zavod never selects these connections for deployment, runtime checks or cluster cleanup. Agents must never format disks or change the shared environment. Scheduled local experiments still run on the Zavod server.

To add a build host, choose **Add build host**. Enter a display name and a hostname, IP address, or SSH config alias. An optional user or port overrides the server account’s SSH defaults. Install the OpenSSH client on the Zavod server and set up the server account’s SSH credentials and trusted host keys. The Compose image includes OpenSSH and stores the server account’s SSH configuration under `/home/node/.ssh`.

Zavod checks saved hosts about once a minute and displays the last connection result, uptime and load, and disk usage for the SSH login directory. Use **Check now** to check a host after changing its SSH setup. The tab also shows local experiment capacity, active experiments, and queued experiments.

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

With `--build-slots N`, the server host provides N experiment slots when local builds are allowed, also subject to the global parallel-agent limit. Each experiment runs in a disposable checkout of its assigned commit. An author or reviewer can request a blocking experiment with a scenario and pass condition. A reviewer can nominate follow-up testing on approval, and a human can schedule an experiment on a delivered task. Follow-ups run after eligible task work. The default of zero build slots keeps local experiments queued until the server is started with capacity.

To disable scheduled experiments for a task, clear **Allow experiments** in the draft or use `--no-experiments` with `draft` or `edit` in the CLI. This applies to agent requests and experiments scheduled by a human after delivery. When local builds are allowed, authors can still run checks in their worktree.

### Distributed experiments

Use a separate set of trusted Linux machines for each cluster. Reserve them exclusively for that cluster, including across users and Zavod instances. Use unique `/etc/machine-id` values, Python 3.8+ and non-root SSH accounts. Isolate the network from sensitive services and make the SSH server addresses reachable between peers.

On each dedicated machine, run `mkdir -m 700 ~/.zavod-cluster-hosts` as the SSH user. If the home directory is on network storage, set `ZAVOD_CLUSTER_HOST_LOCK_DIR` in the remote SSH environment to a private, persistent directory on a local filesystem with mode `0700`. Zavod requires this directory to exist before it initializes cluster state. Keep it off shared build servers.

In **Clusters**, choose **Add cluster host** for each dedicated SSH connection and wait for successful checks. Choose **Add cluster**, give it a unique name, add capability labels and select at least two machines. Remove an idle machine from its cluster before editing its connection. Zavod rejects matching build hostnames and blocks machines recognized through a build host’s SSH alias, even across restarts. It can only detect aliases for which it has observed a machine ID. Operators must ensure that other accounts and services do not share these machines.

**Upgrading from clusters that used Build Hosts** keeps saved build connections and cluster definitions. Edit each cluster to assign dedicated hosts before using it again. For an unfinished run, **Clusters** shows the run ID and previous hosts. Zavod skips automatic cleanup for those runs. After verifying that the run has stopped and its resources have been removed on every listed host, choose **Confirm manual cleanup** to release the reservation.

Choose one deployment mode per cluster.

- **Podman** is the default. Specify a local image (prefer a digest) and preload it in rootless Podman on each host. Include `/bin/sh`, `tar`, `mkdir`, `touch`, `sleep`, `cat` and the tools needed by the repository. Containers use host networking.
- **Bare metal** runs repository code directly as the SSH user. No image or Podman installation is needed. Use a dedicated account without secrets, private keys or elevated privileges. Only enable this for trusted repositories and users across the entire Zavod instance. Provision `tar`, `/bin/sh`, repository tools and a systemd user manager supporting `ExitType=cgroup` (systemd 250+). Enable lingering for the account so services survive between SSH connections. The health check runs a transient user service with `/bin/true`. Each phase runs in its own transient service with a time limit and control-group cleanup. Keep writes inside the run directory and processes inside the assigned service. The account can access other host files and Zavod cannot undo external side effects.

In **Schedule experiment**, specify the minimum host count or required labels, or check **Request bare metal**. Existing distributed requests select Podman. Bare-metal requests only match bare-metal clusters. In the CLI, for example, use the following command.

```sh
python3 -m zavod experiment 12 'Write on one node and read on another' --deployment bare-metal --min-hosts 3 --label linux --pass-condition 'The peer returns the written value'
```

The scheduler reserves the smallest healthy match and uses every member. Distributed requests share the global turn limit and task experiment permission. They never use local build slots. **Turns** shows the assignment or waiting reason. Agents see cluster names, deployment modes, sizes, labels and availability and can include requirements in blocking requests and review follow-ups.

Commit a shell script named `.zavod/experiment`. Zavod extracts `git archive` of the pinned revision into each container’s `/tmp/zavod` or a private per-run source directory on bare metal and runs `sh .zavod/experiment PHASE` there. Bare-metal phases receive a clean environment with a system `PATH`, run-local `HOME` and `TMPDIR`, and `ZAVOD_CONFIG` pointing to the topology file. Read `"${ZAVOD_CONFIG:-/tmp/zavod.json}"` for the unique `run`, `revision`, zero-based node `index`, ordered peer `addresses`, `scenario` and `pass_condition`. Treat request text as data. Use the same fixed service port across these dedicated hosts.

1. `prepare` builds or configures each node. All preparations finish before startup.
2. `start` runs the service in the foreground on each node.
3. `ready` waits for local readiness after all starts have been signaled. Return zero only when ready.
4. `scenario` runs on node zero after every readiness check succeeds. Print cross-node observations for the experimenter to evaluate. Exit zero for evaluation, one for a failed assertion, or another code for incomplete execution.

Keep secrets out of logs. The thread records the last 4 KiB per phase and a bounded tail of each service log. Keep host clocks synchronized with the server so that SSH connection time counts against the 30-minute run deadline and the 10-minute limit per operation. Failed setup yields an inconclusive result. After cancellation or restart, interrupted turns wait for cleanup before retry. Zavod verifies the original machine and account during cleanup, even after task deletion. **Clusters** shows any error while Zavod retries. Keep the account identity and per-run lock files in place to prevent late operations from reopening a closed run.

If cleanup is blocked, restore the original SSH target, account and private monitoring directory. For bare metal, restore the user manager and retain the run directory and its ownership record. Zavod verifies transient service ownership before stopping services and checks the directory identity before removing files. For Podman, restore the original Podman store. Leave container ID files in the private monitoring directory. Zavod removes any file left by Podman only after confirming that the recorded container is gone from the original store.

## Verification

```sh
python3 -m unittest discover -s tests -v
node --test tests/test_repository_navigation.mjs
```

The tests use temporary Git repositories, a deterministic substitute for the Codex executable, and a loopback HTTP server. They cover a restart at the review handoff, process death during an active turn, halt and resume, concurrency limits, issue ownership, design review, revision-bound experiments and client authentication.

For browser checks, run `python3 -m http.server --bind 127.0.0.1` from the repository root and open [Review focus](http://127.0.0.1:8000/tests/review_focus.html), [discussion refresh](http://127.0.0.1:8000/tests/discussion_refresh.html) and [quota footer](http://127.0.0.1:8000/tests/quota_footer.html).
