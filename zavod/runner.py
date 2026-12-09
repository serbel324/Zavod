import fcntl
from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

from .protocol import ROLES, Invalid, result_schema, validate_result
from .workspace import git


DIRECTIONS = {
    "help": "Assist the human with the current request in turn.request.",
    "design": "Write the design proposal or revision directly in your message for the reviewer.",
    "implement": "Implement the task and address feedback in this private worktree. Run relevant checks. "
                 "If the work warrants a design review first, choose propose_design with the proposal "
                 "in your message. The harness commits your work. Leave the branch selected. Explain changes and checks.",
    "design_review": "Review the author's latest design proposal in the task thread.",
    "code_review": "Review the full diff from the task base to your assigned revision and verify the "
                   "acceptance criteria. Inspect relevant callers and tests.",
    "experiment": "Run the requested scenario here at the assigned commit. Compare observations with "
                  "the pass condition. Report the commands and evidence, including any limitations.",
}


class Interrupted(Exception):
    pass


class Control:
    def __init__(self):
        self.lock = threading.Lock()
        self.stopped = False
        self.cancel_pipe = None

    def cancel(self):
        with self.lock:
            self.stopped = True
            if self.cancel_pipe:
                self.cancel_pipe.close()

    def check(self):
        if self.stopped:
            raise Interrupted()

    def run(self, kind, args, *, pass_fds, **kwargs):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
            with self.lock:
                self.check()
                self.cancel_pipe = writer
            try:
                # Only the server holds the write end. Cancellation and server death both
                # signal EOF, including when either races with starting the guard.
                command = [sys.executable, str(Path(__file__).with_name("guard.py")),
                           str(reader.fileno()), kind, *args]
                return subprocess.run(command, pass_fds=(*pass_fds, reader.fileno()),
                                      start_new_session=True, **kwargs)
            finally:
                with self.lock:
                    self.cancel_pipe = None


def prompt(context):
    stage = context["turn"]["stage"]
    task = context["task"]
    instructions = DIRECTIONS[stage]
    if stage == "help" and task is not None and task["state"] == "draft":
        instructions += (
            " The task object contains the saved draft. When the current request asks you to change it, "
            "choose edit_draft and put replacements for the requested fields in draft_changes. "
            "Use null for untouched fields and an empty revision string to select the tip of main. "
            "Summarize your edits in message. For questions or suggestions, reply with draft_changes null."
        )
    if ROLES[stage] == "reviewer":
        instructions += (
            " Assess correctness, complexity and scope. List new blocking findings in open_issues. "
            "Use resolve_issues only for verified fixes. Use dismiss_issues only for issues you "
            "opened and explicitly agree to dismiss. Explain each disposition in the message. "
            "Choose changes for a revision and approve when all findings have been dealt with."
        )
    if stage not in ("help", "experiment"):
        instructions += (
            " Use input for a material question requiring the human. A resumed turn receives the answer in the thread. "
            "After interruption, inspect any partial work before continuing."
        )
        if task["experiments"]:
            instructions += (
                " Use experiment when evidence is needed: put the scenario in message and its pass condition "
                "in pass_condition. Leave pass_condition empty for actions that request no testing. "
                "When build_slots is zero, an experiment waits for a configured build host."
            )
            if stage == "code_review":
                instructions += (
                    " On approval you may nominate a nonblocking follow-up experiment on the delivered commit. "
                    "Supply followup_scenario and pass_condition together, or leave followup_scenario empty."
                )
        else:
            instructions += " Scheduled experiments are disabled for this task."
    return (f"You are the {ROLES[stage]} for Zavod. {instructions}\n"
            "Use the supplied response schema. Write messages for the human-readable task thread.\n"
            + json.dumps(context, ensure_ascii=False))


class Runner:
    def __init__(self, workspace, codex):
        self.workspace = workspace
        self.codex = codex

    def run(self, context, control):
        job = context["turn"]
        state = self.workspace.state
        # Each command's guard inherits this lock. Recovery waits for an interrupted writer to exit
        # before re-entering the same turn after the server dies.
        lock_dir = state / "locks"
        lock_dir.mkdir(exist_ok=True)
        with (lock_dir / str(job["id"])).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            control.check()
            run_git = partial(git, run=partial(control.run, "git"), pass_fds=(lock.fileno(),))
            temp = state / "scratch" / str(job["id"])
            if temp.exists():
                # This same turn was interrupted during a previous server lifetime.
                shutil.rmtree(temp)
            temp.mkdir(mode=0o700, parents=True)
            try:
                stage = job["stage"]
                repo = self.workspace.checkout(job["repository"], run_git)
                if stage == "help":
                    path = repo
                elif stage == "experiment":
                    path = temp / "build"
                    run_git(repo, "clone", "--local", "--no-checkout", "--quiet",
                            "--", str(repo), str(path))
                    run_git(path, "checkout", "--detach", job["revision"])
                else:
                    path = self.workspace.prepare(context["task"], job, run_git)
                result = self.invoke(path, temp, context, control, lock.fileno())
                control.check()
                revision = job["revision"]
                if stage == "implement":
                    revision = self.workspace.checkpoint(path, context["task"], job, run_git)
                elif stage in ("code_review", "design_review", "design"):
                    self.workspace.check(path, context["task"], job, run_git)
                return result, revision
            finally:
                shutil.rmtree(temp)

    def invoke(self, path, temp, context, control, lock_fd):
        stage = context["turn"]["stage"]
        schema = temp / "schema.json"
        request = temp / "prompt"
        output = temp / "answer.json"
        log = temp / "agent.log"
        task = context["task"]
        editable = stage == "help" and task is not None and task["state"] == "draft"
        experiments = task is None or bool(task["experiments"])
        schema.write_text(json.dumps(result_schema(stage, editable_draft=editable, experiments=experiments)))
        request.write_text(prompt(context), encoding="utf-8")
        sandbox = "workspace-write" if stage in ("implement", "experiment") else "read-only"
        command = [self.codex, "exec", "--ephemeral", "--sandbox", sandbox,
                   "--output-schema", str(schema), "-o", str(output), "-"]
        with request.open("rb") as prompt_file, log.open("wb") as stream:
            process = control.run("agent", command, cwd=path, pass_fds=(lock_fd,), stdin=prompt_file, stdout=stream,
                                  stderr=subprocess.STDOUT,
                                  env={k: v for k, v in os.environ.items() if k != "ZAVOD_TOKEN"})
        control.check()
        if process.returncode:
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 3000))
                detail = stream.read().decode(errors="replace").strip()
            raise Invalid(f"Agent exited with code {process.returncode}. {detail}")
        if not output.is_file():
            raise Invalid("Agent exited without a result")
        result = json.loads(output.read_text(encoding="utf-8"))
        validate_result(stage, result, editable_draft=editable, experiments=experiments)
        return result
