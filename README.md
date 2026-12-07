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

## Work across repositories

Use **Add repository** or `python3 -m zavod add-repo /path/to/checkout` to register a Git checkout on the server host. A fresh server starts with an empty list. The server saves changes in its SQLite database and loads the list on restart. Existing installations retain their registered checkouts.

Use **Remove repository** or `python3 -m zavod remove-repo /path/to/checkout` to unregister a checkout. Active turns finish and queued work waits until you register the same path again. Task history, branches and worktrees are preserved. You can remove the last checkout.

Choose the checkout when creating a task. With one registered checkout, Zavod selects it automatically. The CLI accepts the registered path or a unique checkout name. Run `python3 -m zavod repos` to see the paths. Tasks keep their repository through review, retries, experiments and delivery. A standalone helper request can specify its checkout with `--repo`. The CLI defaults to the first registered checkout for these requests.

Use the **Repository** filter on **Tasks** and **Turns**, or run `python3 -m zavod list --repo api` and `python3 -m zavod jobs --repo api`. All checkouts share one priority queue, parallel-agent limit, build-slot pool and helper conversation.

## Use the clients

In **Tasks**, save a draft with its acceptance criteria. Use **Ask helper** on that draft to request advice or ask for specific edits. Requested edits appear in the saved draft and the helper summarizes them in **Discussion**. If you submit the draft or change a field the helper was editing, its proposed edits appear in the thread for review.

Set an optional **Priority** while drafting. Higher numbers run first and a blank priority defaults to 0. **Submit task** queues the saved draft in one click. A blank **Starting revision** uses the latest commit on the checkout’s local `main` branch at the moment you submit. You can also enter a branch, tag or commit. If the repository has no usable commit, the task stays a draft. Set **Require a design review** to review a proposal first.

The **Discussion** tab contains design proposals, review feedback, experiment results and user replies. **Issues** records who opened each finding and its disposition. Only the opener can dismiss a finding. Reviewers can mark verified fixes resolved. Open findings block approval. **Turns** shows assignments, errors, retries and pinned revisions. Sending a reply wakes a turn waiting for human input.

Use **Delete task** in the task details or run `python3 -m zavod delete TASK_ID` to interrupt that task’s active turns and permanently remove its queue entries, discussion and issues. Any Git branch and worktree created for the task stay on the server.

Use **Scheduler** to set the parallel-agent limit, halt, or resume. The default limit is one. Reducing the limit lets existing turns finish. Halt stops new starts and interrupts running agent processes. Resume retries interrupted turns with the partial worktree intact. Suspended tasks consume no agent slots. The browser updates when the server signals a state change.

Choose **Restart server** in **Scheduler** or run `python3 -m zavod restart` to restart the process with its current settings. The browser reconnects at the same address. Active turns return to the queue with their worktrees intact. A halted scheduler stays halted.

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

The author edits a dedicated worktree based on the commit pinned at submission. The server commits its changes. Reviewers inspect the pinned revision in read-only mode. Approval delivers the local branch and commit shown in the task overview. This release retains the branch and worktree for inspection and manual PR publication.

With `--build-slots N`, the server host provides N experiment slots, also subject to the global parallel-agent limit. Each experiment runs in a disposable checkout of its assigned commit. An author or reviewer can request a blocking experiment with a scenario and pass condition. A reviewer can nominate follow-up testing on approval, and a human can schedule an experiment on a delivered task. Follow-ups run after eligible task work. The default of zero build slots keeps experiments queued until the server is started with capacity. A separate pool of remote workers is outside this version.

## Verification

```sh
python3 -m unittest discover -s tests -v
```

The tests use temporary Git repositories, a deterministic substitute for the Codex executable, and a loopback HTTP server. They cover a restart at the review handoff, process death during an active turn, halt and resume, concurrency limits, issue ownership, design review, revision-bound experiments and client authentication.
