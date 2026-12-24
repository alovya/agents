"""
Real CLI, git and process boundaries. Only the external model service is replaced.

Relevant call order:
pytest
-> runner subprocess
-> agent executable (scripted turns instead of live model calls).
"""

import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import termios
import time
from contextlib import suppress
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_DIR / "skills" / "run-implementor-reviewer-loop"
RUNNER_PATH = SKILL_DIR / "run_implementor_reviewer_loop.py"
TOPIC = "widget-fix"
FakeAgent = tuple[Path, Path]

FAKE_AGENT_SCRIPT = """#!/usr/bin/env python3
import json, os, re, signal, subprocess, sys
from pathlib import Path

def find_output_path(text: str, suffix: str) -> Path:
    matches = re.findall(r"[^\\s]*" + re.escape(suffix), text)
    return Path(matches[-1])

calls_path = Path(os.environ["FAKE_AGENT_CALLS"])
existing = calls_path.read_text(encoding="utf-8").splitlines() if calls_path.exists() else []
turn_number = sum(1 for line in existing if json.loads(line)["argv"][:1] != ["create-chat"])
with calls_path.open("a", encoding="utf-8") as calls_file:
    calls_file.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
if sys.argv[1:2] == ["create-chat"]:
    print(f"00000000-0000-4000-8000-{len(existing) + 1:012d}")
    raise SystemExit(0)
actions = json.loads(Path(os.environ["FAKE_AGENT_PLAN"]).read_text(encoding="utf-8"))
action = actions[turn_number]
if "feedback" in action:
    find_output_path(sys.argv[-1], "REVIEWER_FEEDBACK.md").write_text(action["feedback"], encoding="utf-8")
if action.get("verdict") is not None:
    verdict_text = json.dumps({"verdict": action["verdict"]}) + "\\n"
    find_output_path(sys.argv[-1], "verdict.json").write_text(verdict_text, encoding="utf-8")
mutation = action.get("mutate")
if mutation in ("tracked", "staged"):
    tracked = Path("tracked.txt")
    tracked.write_text(tracked.read_text(encoding="utf-8") + "reviewer edit\\n", encoding="utf-8")
    if mutation == "staged":
        subprocess.run(["git", "add", "tracked.txt"], check=True)
elif mutation == "untracked":
    with Path("untracked.txt").open("a") as stream:
        stream.write("reviewer edit\\n")
elif mutation == "symlink":
    Path("untracked.txt").unlink()
    Path("untracked.txt").symlink_to("target")
elif mutation == "ignored":
    Path(".pytest_cache").mkdir(exist_ok=True)
    Path(".pytest_cache/cache.txt").write_text("cache\\n", encoding="utf-8")
if action.get("flood_stderr"):
    os.write(2, b"x" * 1048576)
if action.get("hang"):
    runner_pid = os.getppid()
    pause = [sys.executable, "-c", "import signal; signal.alarm(30); signal.pause()"]
    child = subprocess.Popen(pause)
    detached = subprocess.Popen(pause, start_new_session=True)
    def stop_detached(signum, frame):
        detached.terminate()
        detached.wait(timeout=2)
        if action.get("resist"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            os.kill(runner_pid, signal.SIGINT)
            signal.pause()
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, stop_detached)
    ready = {"type": "agent-ready", "pid": os.getpid(), "child_pid": child.pid, "detached_pid": detached.pid}
    print(json.dumps(ready), flush=True)
    if action.get("flood"):
        os.write(1, b"x" * 1048576)
    signal.pause()
if action.get("leader_exit_holds_pipes"):
    held_child = subprocess.Popen([sys.executable, "-c", "import signal; signal.alarm(30); signal.pause()"])
    held_ready = {"type": "agent-ready", "pid": os.getpid(), "child_pid": held_child.pid}
    print(json.dumps(held_ready), flush=True)
session_id = sys.argv[sys.argv.index("--resume") + 1]
exit_code = action.get("exit_code", 0)
header = json.dumps({"type": "system", "subtype": "init", "session_id": session_id, "cwd": os.getcwd()})
subtype = "success" if exit_code == 0 else "error_during_execution"
result = json.dumps({"type": "result", "subtype": subtype, "is_error": exit_code != 0})
print((header + "\\n" + result).ljust(action.get("output_bytes", 0) - 1), flush=True)
raise SystemExit(exit_code)
"""


@pytest.fixture
def fake_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeAgent:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    agent_path = bin_dir / "agent"
    agent_path.write_text(FAKE_AGENT_SCRIPT, encoding="utf-8")
    agent_path.chmod(0o755)
    plan_path = tmp_path / "fake-agent-plan.json"
    plan_path.write_text("[]\n", encoding="utf-8")
    calls_path = tmp_path / "fake-agent-calls.jsonl"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_AGENT_PLAN", str(plan_path))
    monkeypatch.setenv("FAKE_AGENT_CALLS", str(calls_path))
    return plan_path, calls_path


def _script_actions(fake_agent: FakeAgent, actions: list[dict[str, object]]) -> None:
    fake_agent[0].write_text(json.dumps(actions) + "\n", encoding="utf-8")


def _read_calls(fake_agent: FakeAgent) -> list[dict[str, list[str]]]:
    calls_path = fake_agent[1]
    if not calls_path.exists():
        return []
    return [json.loads(line) for line in calls_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _read_turn_calls(fake_agent: FakeAgent) -> list[dict[str, list[str]]]:
    return [call for call in _read_calls(fake_agent) if call["argv"][:1] != ["create-chat"]]


def _invoke_cli(root_dir: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "AGENTS_REPO_ROOT": str(root_dir)}
    command = [sys.executable, str(RUNNER_PATH), *arguments]
    return subprocess.run(command, env=environment, capture_output=True, text=True, check=False, timeout=20)


def _run_git(working_dir: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(working_dir), *arguments]
    return subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)


def _initialise_git_repository(working_dir: Path) -> None:
    _run_git(working_dir, "init", "-q")
    _run_git(working_dir, "config", "user.email", "tests@example.invalid")
    _run_git(working_dir, "config", "user.name", "Loop Tests")
    (working_dir / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    (working_dir / ".gitignore").write_text(".pytest_cache/\n", encoding="utf-8")
    _run_git(working_dir, "add", ".")
    _run_git(working_dir, "commit", "-qm", "initial")


def _arrange_topic(tmp_path: Path, topic: str = TOPIC, *, git_repository: bool = True) -> tuple[Path, Path, Path]:
    root_dir, working_dir = tmp_path / topic / "agents-root", tmp_path / topic / "working-tree"
    root_dir.mkdir(parents=True)
    working_dir.mkdir(parents=True)
    if git_repository:
        _initialise_git_repository(working_dir)
    prepared = _invoke_cli(root_dir, "prepare", "--topic", topic)
    assert prepared.returncode == 0, prepared.stderr
    topic_dir = root_dir / ".cycles" / topic
    (topic_dir / "SPECIFICATIONS.md").write_text("Widget specification.\n", encoding="utf-8")
    return root_dir, working_dir, topic_dir


def _build_first_run_arguments(working_dir: Path, topic: str = TOPIC, *extra: str) -> list[str]:
    arguments = ["run", "--topic", topic, "--working-dir", str(working_dir)]
    arguments += ["--implementor-cli", "agent", "--implementor-model", "fake-implementor-model"]
    return arguments + ["--reviewer-cli", "agent", "--reviewer-model", "fake-reviewer-model", *extra]


def _run_first(root_dir: Path, working_dir: Path, topic: str = TOPIC, *extra: str) -> subprocess.CompletedProcess[str]:
    return _invoke_cli(root_dir, *_build_first_run_arguments(working_dir, topic, *extra))


def _read_manifest(root_dir: Path, topic: str = TOPIC) -> dict[str, object]:
    return json.loads((root_dir / ".cycles" / topic / "topic.json").read_text(encoding="utf-8"))


def _read_resume_id(call: dict[str, list[str]]) -> str:
    argv = call["argv"]
    return argv[argv.index("--resume") + 1]


def _read_ready_ids(process: subprocess.Popen[str]) -> tuple[int, int, int]:
    assert process.stdout is not None
    readable, _, _ = select.select([process.stdout], [], [], 10)
    assert readable, "Worker did not start"
    ready = json.loads(process.stdout.readline())
    return ready["pid"], ready["child_pid"], ready["detached_pid"]


def _assert_guard_delta(stderr: str, *expected_lines: str) -> None:
    assert "--- before" in stderr and "+++ after" in stderr
    for expected_line in expected_lines:
        assert expected_line in stderr, expected_line


def test_happy_path_implement_then_accept_then_refuses_rerun(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path)
    _script_actions(fake_agent, [{}, {"verdict": "accept", "feedback": "accepted evidence\n"}])

    result = _run_first(root_dir, working_dir)

    feedback_path = topic_dir / "cycle-01" / "REVIEWER_FEEDBACK.md"
    assert result.returncode == 0, result.stderr
    assert f"accepted: topic {TOPIC} cycle 01 feedback {feedback_path}" in result.stdout
    expected_names = {"implement-01.jsonl", "implement-01.stderr.txt", "review-01.jsonl", "review-01.stderr.txt"}
    expected_names.update({"REVIEWER_FEEDBACK.md", "verdict.json"})
    assert {path.name for path in feedback_path.parent.iterdir()} == expected_names
    solo_prompts = [call["argv"][-1] for call in _read_turn_calls(fake_agent)]
    assert len(solo_prompts) == 2 and all("/spawn-subagent" not in prompt for prompt in solo_prompts)
    assert "coupled core edits" in solo_prompts[0] and "orchestrator" not in solo_prompts[0]
    assert "review orchestrator" not in solo_prompts[1]
    assert not (root_dir / ".subagents").exists()
    manifest = _read_manifest(root_dir)
    assert (manifest["next_turn"], manifest["current_cycle"]) == ("accepted", 1)

    calls_before = _read_calls(fake_agent)
    rerun = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert rerun.returncode == 1 and "; topic already accepted" in rerun.stdout
    assert _read_calls(fake_agent) == calls_before


def test_reject_loop_feedback_sessions_and_max_cycles(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path)
    standards_path = root_dir / "AGENTS.md"
    standards_path.write_text("Check the widget contract.")
    head = _run_git(working_dir, "rev-parse", "HEAD").stdout.strip()
    (working_dir / "widget.py").touch()
    actions = [{}, {"verdict": "reject", "feedback": "fix the widget\n"}]
    actions += [{}, {"verdict": "accept", "feedback": "accepted evidence\n"}]
    _script_actions(fake_agent, actions)

    exhausted = _run_first(root_dir, working_dir, TOPIC, "--max-cycles", "1")

    assert exhausted.returncode == 1 and "budget of 1 cycles exhausted" in exhausted.stderr
    manifest = _read_manifest(root_dir)
    assert (manifest["next_turn"], manifest["current_cycle"]) == ("rejected", 1)

    (working_dir / "widget.py").rename(working_dir / "repair.py")
    resumed = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert resumed.returncode == 0, resumed.stderr
    assert f"accepted: topic {TOPIC} cycle 02 feedback" in resumed.stdout
    manifest = _read_manifest(root_dir)
    assert (manifest["next_turn"], manifest["current_cycle"]) == ("accepted", 2)
    calls = _read_turn_calls(fake_agent)
    assert len(calls) == 4 and str(topic_dir / "cycle-01" / "REVIEWER_FEEDBACK.md") in calls[2]["argv"][-1]
    initial, review, repair, reassessment = [call["argv"][-1] for call in calls]
    for prompt in (initial, review, repair, reassessment):
        assert f"Read in order:\n{standards_path}\n{topic_dir / 'SPECIFICATIONS.md'}" in prompt
        assert "/reread-agents-md" in prompt and standards_path.read_text() not in prompt
    assert "Do not stop at planning." in initial and "Do not stop at planning." not in repair
    assert "numbered finding" in repair and "rebut" in repair and "sweep the entire defect class" in repair
    assert head in review and "?? widget.py" in review
    assert "?? repair.py" in reassessment and "?? widget.py" not in reassessment
    resume_ids = [_read_resume_id(call) for call in calls]
    assert resume_ids[0] == resume_ids[2] and resume_ids[1] == resume_ids[3] != resume_ids[0]


def test_blocked_flow_and_resume_blocked_reenters_review(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path)
    actions = [{}, {"verdict": "blocked", "feedback": "blocked evidence\n"}]
    actions += [{"verdict": "accept", "feedback": "accepted evidence\n"}]
    _script_actions(fake_agent, actions)

    blocked = _run_first(root_dir, working_dir)

    assert blocked.returncode == 1, blocked.stderr
    assert f"blocked: topic {TOPIC} cycle 01" in blocked.stderr and _read_manifest(root_dir)["next_turn"] == "blocked"

    turns_before = _read_turn_calls(fake_agent)
    refused = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert refused.returncode == 1 and "blocked:" in refused.stderr
    assert _read_turn_calls(fake_agent) == turns_before

    resumed = _invoke_cli(root_dir, "run", "--topic", TOPIC, "--resume-blocked")

    assert resumed.returncode == 0, resumed.stderr
    assert f"accepted: topic {TOPIC} cycle 01 feedback" in resumed.stdout
    assert _read_manifest(root_dir)["next_turn"] == "accepted"
    turns_after = _read_turn_calls(fake_agent)
    assert len(turns_after) == len(turns_before) + 1
    assert _read_resume_id(turns_after[-1]) == _read_resume_id(turns_before[-1])
    blocked_dir = topic_dir / "cycle-01" / "blocked-01"
    assert (blocked_dir / "REVIEWER_FEEDBACK.md").read_text(encoding="utf-8") == "blocked evidence\n"
    assert (blocked_dir / "verdict.json").is_file()
    assert str(blocked_dir) in turns_after[-1]["argv"][-1]


def test_reviewer_git_guard_and_refuses_non_git(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path, git_repository=False)
    mutations = ["tracked", "staged", "untracked", "untracked", "symlink", "ignored"]
    reviews = [{"verdict": "accept", "feedback": "ok\n", "mutate": mutation} for mutation in mutations]
    _script_actions(fake_agent, [{}, *reviews])

    refused = _run_first(root_dir, working_dir)

    assert refused.returncode == 1 and "is not a git repository" in refused.stderr
    assert _read_manifest(root_dir)["working_dir"] is None and _read_turn_calls(fake_agent) == []

    _initialise_git_repository(working_dir)
    tracked = _run_first(root_dir, working_dir)

    assert tracked.returncode == 1 and "Reviewer mutated the working directory" in tracked.stderr
    _assert_guard_delta(tracked.stderr, "-unstaged ", "+unstaged ")
    assert _read_manifest(root_dir)["next_turn"] == "review"
    assert (working_dir / "tracked.txt").read_text(encoding="utf-8") == "tracked\nreviewer edit\n"

    _run_git(working_dir, "restore", "tracked.txt")
    staged = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert staged.returncode == 1 and "Reviewer mutated the working directory" in staged.stderr
    _assert_guard_delta(staged.stderr, "-staged ", "+staged ")
    assert _read_manifest(root_dir)["next_turn"] == "review"
    assert "tracked.txt" in _run_git(working_dir, "diff", "--cached", "--name-only").stdout

    _run_git(working_dir, "restore", "--staged", "--worktree", "tracked.txt")
    untracked = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert untracked.returncode == 1 and _read_manifest(root_dir)["next_turn"] == "review"
    _assert_guard_delta(untracked.stderr, "+?? untracked.txt")
    untracked_path = working_dir / "untracked.txt"
    assert untracked_path.read_text() == "reviewer edit\n"

    edited = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert edited.returncode == 1 and _read_manifest(root_dir)["next_turn"] == "review"
    _assert_guard_delta(edited.stderr, "-untracked 'untracked.txt'", "+untracked 'untracked.txt'")
    assert untracked_path.read_text() == "reviewer edit\n" * 2

    untracked_path.write_text("target")
    swapped = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert swapped.returncode == 1 and _read_manifest(root_dir)["next_turn"] == "review"
    assert untracked_path.is_symlink()

    untracked_path.unlink()
    ignored = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert ignored.returncode == 0, ignored.stderr
    assert f"accepted: topic {TOPIC} cycle 01 feedback" in ignored.stdout
    assert _read_manifest(root_dir)["next_turn"] == "accepted"
    assert (working_dir / ".pytest_cache" / "cache.txt").is_file()
    assert (topic_dir / "cycle-01" / "REVIEWER_FEEDBACK.md").is_file()


def test_subagent_bypass_is_per_invocation_and_never_persisted(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path, git_repository=False)
    _run_git(working_dir, "init", "-q")
    skill_path = root_dir / "skills/spawn-subagent/SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text("Subagent command templates")
    standards_path = root_dir / "AGENTS.md"
    standards_path.touch()
    actions = [{}, {"verdict": "reject", "feedback": "fix the widget\n"}]
    actions += [{}, {"verdict": "accept", "feedback": "accepted evidence\n"}]
    _script_actions(fake_agent, actions)

    half = _run_first(root_dir, working_dir, TOPIC, "--subagent-cli", "agent")

    assert half.returncode == 1 and "--subagent-cli and --subagent-model must be supplied together" in half.stderr
    assert _read_manifest(root_dir)["working_dir"] is None

    extra = ("--subagent-cli", "agent", "--subagent-model", "fake-subagent-model")
    exhausted = _run_first(root_dir, working_dir, TOPIC, *extra, "--subagent-bypass-permissions", "--max-cycles", "1")

    assert exhausted.returncode == 1 and "budget of 1 cycles exhausted" in exhausted.stderr
    assert _read_manifest(root_dir)["subagent"] == {"cli": "agent", "model": "fake-subagent-model"}
    implementor, reviewer = [call["argv"][-1] for call in _read_turn_calls(fake_agent)]
    assert "HEAD <unborn>" in reviewer
    assert "Writers: bypass authorised" in implementor and "Audits: read-only" in implementor
    assert "implementor and orchestrator" in implementor and "coupled core edits" not in implementor
    assert "small shared types, interfaces or schema definitions" in implementor
    assert "delegate ALL subsystem production code" in implementor
    assert "Writers:" not in reviewer
    assert "Permissions: read-only" in reviewer and "bypass authorised" not in reviewer
    assert "review orchestrator" in reviewer and "raw transcript triage" in reviewer
    assert "do not pull raw transcripts or whole subsystems into your own context" in reviewer
    assert "all substantiated defects in its scope" in reviewer
    assert "without slicing or truncating" in reviewer and "partial\n  rejection" in reviewer
    assert "wasted orchestrator context" in reviewer and "serial bottlenecks or uneven waves" in reviewer
    assert "treat material code or test bloat and AGENTS.md violations as blocking" in reviewer
    for role, prompt in (("implementor", implementor), ("reviewer", reviewer)):
        assert f"Read in order:\n{standards_path}\n{skill_path}\n{topic_dir / 'SPECIFICATIONS.md'}" in prompt
        delegation = prompt.partition("Use /spawn-subagent")[2]
        log_dir = root_dir / ".subagents" / TOPIC / "cycle-01" / role
        assert "CLI: agent" in delegation and "Model: fake-subagent-model" in delegation
        assert f"Workspace: {working_dir}" in delegation and f"Log directory: {log_dir}" in delegation
        assert log_dir.is_dir() and "/reread-agents-md" in delegation and str(standards_path) in delegation
        assert "wall-clock duration" in delegation and "balance parallel waves evenly" in delegation
        assert "per-call seconds-based timeouts" in delegation
        assert "agent -p" not in prompt and skill_path.read_text() not in prompt

    skill_path.unlink()
    for index in range(100):
        (working_dir / f"{index:03d}-{'x' * 180}").touch()
    resumed = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert resumed.returncode == 0, resumed.stderr
    assert f"accepted: topic {TOPIC} cycle 02 feedback" in resumed.stdout
    assert _read_manifest(root_dir)["subagent"] == {"cli": "agent", "model": "fake-subagent-model"}
    repair, review = [call["argv"][-1] for call in _read_turn_calls(fake_agent)[2:]]
    assert "Writers: default" in repair and "Permissions: read-only" in review
    for prompt in (repair, review):
        assert "/spawn-subagent" in prompt and str(skill_path) not in prompt and "bypass authorised" not in prompt
    assert "Truncated" in review and "git status --short --untracked-files=all" in review
    assert (root_dir / ".subagents" / TOPIC / "cycle-02" / "implementor").is_dir()
    assert (root_dir / ".subagents" / TOPIC / "cycle-02" / "reviewer").is_dir()
    assert not any("bypass" in key for key in _read_manifest(root_dir))

    refusals = [
        ("subagent-pi", ("--subagent-cli", "pi", "--subagent-model", "m", "--subagent-bypass-permissions")),
        ("subagent-solo", ("--subagent-bypass-permissions",)),
    ]
    for topic, refusal_extra in refusals:
        other_root, other_working, _ = _arrange_topic(tmp_path, topic=topic)
        refused = _run_first(other_root, other_working, topic, *refusal_extra)
        assert refused.returncode == 1, refused.stderr
        assert "--subagent-bypass-permissions requires a configured CLI other than pi." in refused.stderr
        assert _read_manifest(other_root, topic)["working_dir"] is None


def test_failed_and_invalid_turns_stay_pending(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path)
    actions = [{"exit_code": 1}, {"leader_exit_holds_pipes": True}, {"verdict": "accept", "feedback": ""}]
    actions += [{"verdict": "complete", "feedback": "feedback\n"}, {"verdict": "accept", "feedback": "accepted\n"}]
    _script_actions(fake_agent, actions)

    crashed = _run_first(root_dir, working_dir)

    assert crashed.returncode == 1 and _read_manifest(root_dir)["next_turn"] == "implement"

    blank = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert blank.returncode == 1 and _read_manifest(root_dir)["next_turn"] == "review"
    with pytest.raises(ProcessLookupError):
        os.kill(json.loads(blank.stdout.splitlines()[0])["child_pid"], 0)

    invalid = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert invalid.returncode == 1 and _read_manifest(root_dir)["next_turn"] == "review"

    accepted = _invoke_cli(root_dir, "run", "--topic", TOPIC)

    assert accepted.returncode == 0, accepted.stderr
    assert f"accepted: topic {TOPIC} cycle 01 feedback" in accepted.stdout
    assert _read_manifest(root_dir)["next_turn"] == "accepted"
    calls = _read_turn_calls(fake_agent)
    assert len(calls) == 5 and _read_resume_id(calls[0]) == _read_resume_id(calls[1])
    assert len({_read_resume_id(call) for call in calls[2:]}) == 1


def _wait_for_backpressure(fd: int) -> None:
    capacity = fcntl.fcntl(fd, fcntl.F_GETPIPE_SZ)
    deadline = time.monotonic() + 10
    # Reading the ready line can leave a partially consumed page in a full pipe.
    while int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), sys.byteorder) <= capacity - select.PIPE_BUF:
        assert time.monotonic() < deadline, "Worker did not fill the pipe"
        time.sleep(0.02)


def test_cancellation_cleans_up_children_and_releases_topic_lock(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path)
    interrupted = [{"hang": True, "resist": True}, {"hang": True, "flood": True}]
    mutating_review = {"mutate": "untracked", "flood_stderr": True}
    review = {"verdict": "accept", "feedback": "ok", "output_bytes": 4096}
    _script_actions(fake_agent, [*interrupted, {}, mutating_review, review])
    environment = {**os.environ, "AGENTS_REPO_ROOT": str(root_dir)}

    arguments = _build_first_run_arguments(working_dir)
    for request in (signal.SIGINT, signal.SIGTERM):
        command = [sys.executable, str(RUNNER_PATH), *arguments]
        process = subprocess.Popen(command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        pids = ()
        try:
            pids = _read_ready_ids(process)
            concurrent = _invoke_cli(root_dir, "run", "--topic", TOPIC)
            assert concurrent.returncode == 1 and "already locked" in concurrent.stderr
            if request == signal.SIGTERM:
                _wait_for_backpressure(process.stdout.fileno())

            process.send_signal(request)
            with (topic_dir / "lock").open() as lock:
                deadline = time.monotonic() + (3 if request == signal.SIGTERM else 10)
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        assert time.monotonic() < deadline, "Runner did not release the topic lock"
                        time.sleep(0.02)
                for pid in pids:
                    with pytest.raises(ProcessLookupError):
                        os.kill(pid, 0)
            process.wait(timeout=3)
            _, stderr = process.communicate()

            assert process.returncode == 1 and "Cancelled." in stderr
            assert _read_manifest(root_dir)["next_turn"] == "implement"
        finally:
            for pid in pids:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            if process.poll() is None:
                process.stdout.close()
                process.terminate()
                process.wait(timeout=10)
        arguments = ["run", "--topic", TOPIC]

    command = [sys.executable, str(RUNNER_PATH), *arguments]
    with subprocess.Popen(command, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        _wait_for_backpressure(process.stderr.fileno())
        process.terminate()
        assert process.wait(timeout=3) == 1
    with (topic_dir / "lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert _read_manifest(root_dir)["next_turn"] == "review"
    assert (working_dir / "untracked.txt").is_file()

    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb", buffering=0) as writer:
        os.set_blocking(write_fd, False)
        capacity = fcntl.fcntl(write_fd, fcntl.F_SETPIPE_SZ, 4096)
        writer.write(b"x" * capacity)
        with subprocess.Popen(command, env=environment, stdout=writer) as rerun, os.fdopen(read_fd, "rb", 0) as reader:
            writer.close()
            log_path = topic_dir / "cycle-01" / "review-02.jsonl"
            deadline = time.monotonic() + 10
            while not log_path.exists() or not log_path.stat().st_size:
                assert time.monotonic() < deadline, "Worker did not produce output"
                time.sleep(0.02)
            reader.read(capacity)
            while _read_manifest(root_dir)["next_turn"] != "accepted":
                assert time.monotonic() < deadline, "Review did not finish"
                time.sleep(0.02)
            with pytest.raises(subprocess.TimeoutExpired):
                rerun.wait(timeout=0.2)
            assert reader.read(capacity) == log_path.read_bytes()
            assert rerun.wait(timeout=10) == 0
            output = reader.read(capacity)
    assert f"accepted: topic {TOPIC} cycle 01 feedback".encode() in output
    assert _read_manifest(root_dir)["next_turn"] == "accepted"
    calls = _read_turn_calls(fake_agent)
    assert len(calls) == 5
    assert _read_resume_id(calls[0]) == _read_resume_id(calls[1]) == _read_resume_id(calls[2])
    assert _read_resume_id(calls[3]) == _read_resume_id(calls[4])


def test_legacy_multi_task_manifest_fails_fast_without_modification(tmp_path: Path, fake_agent: FakeAgent) -> None:
    root_dir, working_dir, topic_dir = _arrange_topic(tmp_path)
    manifest_path = topic_dir / "topic.json"
    legacy = {"topic": TOPIC, "current_task": 1, "current_cycle": 1, "next_turn": "plan"}
    legacy.update({"previous_task_final_cycle": None, "implementation_attempt": None, "blocker_attempt": None})
    legacy.update({"working_dir": None, "planner": None, "implementor": None})
    manifest_path.write_text(json.dumps(legacy, indent=2) + "\n", encoding="utf-8")
    bytes_before = manifest_path.read_bytes()

    result = _run_first(root_dir, working_dir)

    assert result.returncode == 1 and "Cannot read topic manifest" in result.stderr
    assert manifest_path.read_bytes() == bytes_before and _read_turn_calls(fake_agent) == []


def test_installer_links_new_skill_and_old_skill_is_absent(tmp_path: Path) -> None:
    agent_home_dir = tmp_path / "agent-home"
    agent_home_dir.mkdir()
    arguments = ["--cursor-only", "--cursor-home", str(agent_home_dir), "--agents-repo-dir", str(REPO_DIR)]

    result = subprocess.run(
        [sys.executable, "install_personal_agent_instructions.py", *arguments],
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    linked_dir = agent_home_dir / "skills" / "run-implementor-reviewer-loop"
    assert linked_dir.is_symlink()
    assert not (linked_dir.parent / "run-planner-implementor-loop").is_symlink()
    assert (linked_dir / "SKILL.md").resolve() == SKILL_DIR / "SKILL.md"
    assert not (REPO_DIR / "skills" / "run-planner-implementor-loop").exists()
