import io
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
import tracemalloc
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Literal

import pytest

SKILL_DIR = Path(__file__).resolve().parents[1] / "skills" / "run-planner-implementor-loop"
RUNNER_PATH = SKILL_DIR / "run_planner_implementor_loop.py"
sys.path.insert(0, str(SKILL_DIR))

import run_planner_implementor_loop as runner  # noqa: E402

pytestmark = pytest.mark.filterwarnings(
    "error::ResourceWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
)


@pytest.fixture
def root_dir(tmp_path: Path) -> Path:
    root_dir = tmp_path / "agents repo"
    root_dir.mkdir()
    return root_dir


def invoke(
    runner_path: Path,
    environment: dict[str, str],
    *arguments: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(runner_path), *arguments],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


@pytest.fixture
def invoke_prepare(root_dir: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    def prepare(topic: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment["AGENTS_REPO_ROOT"] = str(root_dir)
        return invoke(RUNNER_PATH, environment, "prepare", "--topic", topic, *arguments)

    return prepare


@pytest.fixture
def working_dir(tmp_path: Path) -> Path:
    working_dir = tmp_path / "work tree"
    working_dir.mkdir()
    return working_dir


@pytest.fixture
def cycle_dir(tmp_path: Path) -> Path:
    cycle_dir = tmp_path / "cycle-01"
    cycle_dir.mkdir()
    return cycle_dir


@pytest.fixture
def topic_dir(tmp_path: Path) -> Path:
    topic_dir = tmp_path / "widget"
    topic_dir.mkdir()
    return topic_dir


@dataclass(frozen=True)
class RunResult:
    attempt: runner.Attempt
    exit_status: int
    live_stdout: bytes
    live_stderr: bytes


class BackgroundThread:
    """Run one blocking step concurrently and report its failure to the test."""

    def __init__(self, target: Callable[..., None], *arguments: object) -> None:
        self._failure: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            args=(target, *arguments),
            daemon=True,
        )
        self._thread.start()

    def _run(self, target: Callable[..., None], *arguments: object) -> None:
        try:
            target(*arguments)
        except BaseException as failure:
            self._failure = failure

    def join(self) -> None:
        self._thread.join(timeout=10)
        assert not self._thread.is_alive(), "The helper did not finish in ten seconds."
        if self._failure is not None:
            raise self._failure


def build_invocation(
    stdout: BinaryIO,
    stderr: BinaryIO,
    cancellation: runner.Cancellation,
) -> runner.Invocation:
    return runner.Invocation(runner.LiveOutput(stdout, stderr), cancellation)


def run_attempt(
    command: list[str],
    working_dir: Path,
    cycle_dir: Path,
    *,
    mirror_stdout: bool = True,
    on_stdout_line: Callable[[bytes], None] | None = None,
) -> RunResult:
    attempt = runner.allocate_attempt(cycle_dir, "plan")
    live_stdout = io.BytesIO()
    live_stderr = io.BytesIO()
    with runner.defer_cancellation() as cancellation:
        invocation = build_invocation(live_stdout, live_stderr, cancellation)
        exit_status = runner.run_process(
            command,
            working_dir,
            attempt.transcript_path,
            attempt.stderr_path,
            invocation,
            mirror_stdout=mirror_stdout,
            on_stdout_line=on_stdout_line,
        )
    return RunResult(
        attempt=attempt,
        exit_status=exit_status,
        live_stdout=live_stdout.getvalue(),
        live_stderr=live_stderr.getvalue(),
    )


class SpawnRecorder:
    """Wraps the real spawn_process so tests can inspect every child and signal the runner at launch."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.children: list[subprocess.Popen[bytes]] = []
        self.signal_at_launch: signal.Signals | None = None
        self._real_spawn_process = runner.spawn_process
        monkeypatch.setattr(runner, "spawn_process", self._spawn_process)

    def _spawn_process(self, command: list[str], working_dir: Path) -> subprocess.Popen[bytes]:
        process = self._real_spawn_process(command, working_dir)
        self.children.append(process)
        if self.signal_at_launch is not None:
            os.kill(os.getpid(), self.signal_at_launch)
        return process


@pytest.fixture
def spawn_recorder(monkeypatch: pytest.MonkeyPatch) -> SpawnRecorder:
    return SpawnRecorder(monkeypatch)


@dataclass(frozen=True)
class AgentOutcome:
    """One arranged external invocation, consumed in order by every spawn (including agent create-chat)."""

    writes: tuple[tuple[Path, str | bytes], ...] = ()
    stdout: bytes | Callable[[list[str]], bytes] | None = None
    completion: Literal["succeeded", "failed", "absent"] = "succeeded"
    exit_status: Literal[0, 1] = 0
    creates_pi_session: bool = True
    codex_thread_id: str = "codex-thread-1"
    reports_working_dir: Path | None = None
    hold_open_path: Path | None = None
    signal_runner_at_launch: signal.Signals | None = None


@dataclass(frozen=True)
class AgentRequest:
    command: list[str]
    working_dir: Path
    handoff: dict | None


class ExternalAgents:
    """Replaces only spawn_process, replaying native records through cat or a live xargs group."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root_dir: Path) -> None:
        self.requests: list[AgentRequest] = []
        self.children: list[subprocess.Popen[bytes]] = []
        self._seen_handoff_paths: set[Path] = set(root_dir.rglob("*.handoff.json"))
        self._root_dir = root_dir
        self._outcomes: list[AgentOutcome] = []
        self._real_spawn_process = runner.spawn_process
        monkeypatch.setattr(runner, "spawn_process", self._spawn_process)

    def queue(self, *outcomes: AgentOutcome) -> None:
        self._outcomes.extend(outcomes)

    def turns(self) -> list[str]:
        return [request.handoff["turn"] for request in self.requests if request.handoff is not None]

    def _spawn_process(self, command: list[str], working_dir: Path) -> subprocess.Popen[bytes]:
        outcome = self._outcomes.pop(0)
        self.requests.append(AgentRequest(command, working_dir, self._find_handoff(command)))
        for file_path, content in outcome.writes:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                file_path.write_bytes(content)
            else:
                file_path.write_text(content)
        self._create_pi_session_file(command, working_dir, outcome)
        replay_path = self._write_replay(command, working_dir, outcome)
        process = self._real_spawn_process(self._build_replay_command(outcome, replay_path), working_dir)
        self.children.append(process)
        if outcome.signal_runner_at_launch is not None:
            os.kill(os.getpid(), outcome.signal_runner_at_launch)
        return process

    def _find_handoff(self, command: list[str]) -> dict | None:
        if command[:2] == ["agent", "create-chat"]:
            return None
        current = set(self._root_dir.rglob("*.handoff.json"))
        new_paths = sorted(current - self._seen_handoff_paths)
        self._seen_handoff_paths = current
        if not new_paths:
            return None
        return json.loads(new_paths[-1].read_text())

    def _create_pi_session_file(self, command: list[str], working_dir: Path, outcome: AgentOutcome) -> None:
        if command[0] != "pi" or "--session-id" not in command or not outcome.creates_pi_session:
            return
        sessions_dir = Path(read_option_value(command, "--session-dir"))
        session_id = read_option_value(command, "--session-id")
        sessions_dir.mkdir(parents=True, exist_ok=True)
        session_path = sessions_dir / f"2026-01-01T00-00-00_{session_id}.jsonl"
        session_path.write_bytes(native_records("pi", session_id, working_dir, outcome.completion))

    def _write_replay(self, command: list[str], working_dir: Path, outcome: AgentOutcome) -> Path:
        if callable(outcome.stdout):
            content = outcome.stdout(command)
        elif outcome.stdout is not None:
            content = outcome.stdout
        elif command[:2] == ["agent", "create-chat"]:
            content = f"{uuid.uuid4()}\n".encode()
        else:
            content = native_records(
                command[0],
                self._launch_session_id(command, outcome),
                outcome.reports_working_dir or working_dir,
                outcome.completion,
            )
        replay_path = self._root_dir / f"replay-{len(self.requests):03d}.txt"
        replay_path.write_bytes(content)
        return replay_path

    def _launch_session_id(self, command: list[str], outcome: AgentOutcome) -> str:
        if command[0] == "pi":
            if "--session" in command:
                session_path = Path(read_option_value(command, "--session"))
                header = json.loads(session_path.read_text().splitlines()[0])
                return header["id"]
            return read_option_value(command, "--session-id")
        if command[0] in ("agent", "claude"):
            option = "--resume" if "--resume" in command else "--session-id"
            return read_option_value(command, option)
        if "resume" in command:
            return read_option_value(command, "resume")
        return outcome.codex_thread_id

    def _build_replay_command(self, outcome: AgentOutcome, replay_path: Path) -> list[str]:
        index = len(self.requests)
        missing_path = self._root_dir / f"missing-{index:03d}.txt"
        if outcome.hold_open_path is not None:
            arguments_path = self._root_dir / f"hold-{index:03d}.txt"
            arguments_path.write_text(f"{outcome.hold_open_path}\n")
            command = ["xargs", "-d", "\n", "-a", str(arguments_path), "cat"]
        else:
            command = ["cat", str(replay_path)]
        if outcome.exit_status == 1:
            command.append(str(missing_path))
        return command


def native_records(
    cli: runner.CliName,
    session_id: str,
    working_dir: Path,
    completion: str,
) -> bytes:
    records: list[dict[str, object]] = []
    if cli == "pi":
        records.append({"type": "session", "id": session_id, "cwd": str(working_dir)})
        if completion != "absent":
            stop_reason = "stop" if completion == "succeeded" else "error"
            records.append(
                {
                    "type": "message_end",
                    "message": {"role": "assistant", "stopReason": stop_reason},
                }
            )
    elif cli in ("agent", "claude"):
        records.append(
            {
                "type": "system",
                "subtype": "init",
                "session_id": session_id,
                "cwd": str(working_dir),
            }
        )
        if completion != "absent":
            succeeded = completion == "succeeded"
            records.append(
                {
                    "type": "result",
                    "subtype": "success" if succeeded else "error_during_execution",
                    "is_error": not succeeded,
                }
            )
    else:
        records.append({"type": "thread.started", "thread_id": session_id})
        if completion != "absent":
            records.append({"type": "turn.completed" if completion == "succeeded" else "turn.failed"})
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


def arrange_fifo_cat(tmp_path: Path) -> tuple[list[str], Path]:
    fifo_path = tmp_path / "stream.fifo"
    os.mkfifo(fifo_path)
    arguments_path = tmp_path / "arguments.txt"
    arguments_path.write_text(f"{fifo_path}\n")
    return ["xargs", "-d", "\n", "-a", str(arguments_path), "cat"], fifo_path


def wait_until_recorded(cancellation: runner.Cancellation) -> None:
    readable, _, _ = select.select([cancellation.wakeup_fd], [], [], 10)
    assert readable, "The signal was not recorded within ten seconds."


def snapshot_files(directory_path: Path) -> dict[str, bytes]:
    return {
        str(file_path.relative_to(directory_path)): file_path.read_bytes()
        for file_path in directory_path.rglob("*")
        if file_path.is_file()
    }


def read_option_value(command: list[str], option: str) -> str:
    return command[command.index(option) + 1]


def front_matter_name(skill_path: Path) -> str:
    lines = skill_path.read_text(encoding="utf-8").splitlines()
    end_index = lines.index("---", 1)
    fields = dict(line.split(": ", 1) for line in lines[1:end_index])
    return fields["name"]


@pytest.mark.parametrize("topic", ["Widget", "a--b", "../x", "a/b", "a b", ""])
def test_prepare_rejects_invalid_topics_without_allocation(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
    topic: str,
) -> None:
    result = invoke_prepare(topic)

    assert result.returncode == 1
    assert not (root_dir / ".cycles").exists()


@pytest.mark.parametrize("environment_value", [None, "", "   "])
def test_prepare_requires_a_non_empty_agents_repo_root(
    environment_value: str | None,
) -> None:
    environment = os.environ.copy()
    if environment_value is None:
        environment.pop("AGENTS_REPO_ROOT", None)
    else:
        environment["AGENTS_REPO_ROOT"] = environment_value

    result = invoke(RUNNER_PATH, environment, "prepare", "--topic", "widget")

    assert result.returncode == 1
    assert "AGENTS_REPO_ROOT" in result.stderr


def test_prepare_records_the_first_cycle_and_prints_only_its_absolute_directory(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    result = invoke_prepare("widget-2")

    topic_dir = root_dir / ".cycles" / "widget-2"
    expected_cycle_dir = topic_dir / "cycle-01"
    assert result.returncode == 0
    assert result.stdout == f"{expected_cycle_dir}\n"
    assert result.stderr == ""
    assert expected_cycle_dir.is_dir()
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget-2",
        current_cycle=1,
        next_turn="plan",
        specifications_cycle=1,
    )


def test_prepare_reissues_unused_cycle_and_refuses_started_work_until_abandoned(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    first = invoke_prepare("widget-2")
    topic_dir = root_dir / ".cycles" / "widget-2"
    cycle_dir = topic_dir / "cycle-01"
    specifications_path = cycle_dir / "SPECIFICATIONS.md"
    original = "# Review this widget\n"
    specifications_path.write_text(original)
    (cycle_dir / "plan-notes").mkdir()

    reissued = invoke_prepare("widget-2")
    (cycle_dir / "plan-01.jsonl").write_bytes(b"")
    refused = invoke_prepare("widget-2")

    assert reissued.returncode == 0
    assert reissued.stdout == first.stdout
    assert refused.returncode == 1
    assert first.stdout.strip() in refused.stderr
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget-2",
        current_cycle=1,
        next_turn="plan",
        specifications_cycle=1,
    )

    replacement = invoke_prepare("widget-2", "--abandon-incomplete-cycle")

    assert replacement.returncode == 0
    assert Path(replacement.stdout.strip()) == topic_dir / "cycle-02"
    assert specifications_path.read_text() == original
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget-2",
        current_cycle=2,
        next_turn="plan",
        specifications_cycle=2,
    )


@pytest.mark.parametrize("next_turn", ["implement", "review"])
def test_prepare_protects_a_started_cycle_without_plan_attempts(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
    next_turn: runner.Progress,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    working_dir = root_dir / "work tree"
    working_dir.mkdir()
    planner = runner.Role(cli="claude", model="review-model", session_id="review-session")
    implementor = runner.Role(cli="codex", model="implement-model", session_id="implement-session")
    started_topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn=next_turn,
        specifications_cycle=1,
        feedback_cycle=None,
        implementation_attempt=2 if next_turn == "review" else None,
        working_dir=working_dir,
        planner=planner,
        implementor=implementor,
    )
    runner.save_topic(topic_dir, started_topic)

    refused = invoke_prepare("widget")

    assert refused.returncode == 1
    assert str(topic_dir / "cycle-01") in refused.stderr
    assert runner.load_topic(topic_dir) == started_topic
    assert not (topic_dir / "cycle-02").exists()

    replacement = invoke_prepare("widget", "--abandon-incomplete-cycle")

    assert replacement.returncode == 0
    assert Path(replacement.stdout.strip()) == topic_dir / "cycle-02"
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget",
        current_cycle=2,
        next_turn="plan",
        specifications_cycle=2,
        working_dir=working_dir,
        planner=planner,
        implementor=implementor,
    )


@pytest.mark.parametrize("interrupted", ["initial", "replacement"])
def test_prepare_completes_an_interrupted_preparation(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
    interrupted: str,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    abandoned_snapshot: dict[str, bytes] | None = None
    if interrupted == "initial":
        recorded_topic = runner.Topic(
            topic="widget",
            current_cycle=1,
            next_turn="plan",
            specifications_cycle=1,
        )
        expected_cycle_dir = topic_dir / "cycle-01"
    else:
        abandoned_cycle_dir = topic_dir / "cycle-01"
        abandoned_cycle_dir.mkdir()
        (abandoned_cycle_dir / "SPECIFICATIONS.md").write_text("# Earlier brief\n")
        (abandoned_cycle_dir / "plan-01.jsonl").write_bytes(b"")
        abandoned_snapshot = snapshot_files(abandoned_cycle_dir)
        recorded_topic = runner.Topic(
            topic="widget",
            current_cycle=2,
            next_turn="plan",
            specifications_cycle=2,
        )
        expected_cycle_dir = topic_dir / "cycle-02"
    runner.save_topic(topic_dir, recorded_topic)

    result = invoke_prepare("widget")

    assert result.returncode == 0
    assert Path(result.stdout.strip()) == expected_cycle_dir
    assert expected_cycle_dir.is_dir()
    assert runner.load_topic(topic_dir) == recorded_topic
    if abandoned_snapshot is not None:
        assert snapshot_files(topic_dir / "cycle-01") == abandoned_snapshot


@pytest.mark.parametrize("obstruction", ["directory", "dangling-link"])
def test_prepare_refuses_an_unrecorded_next_directory_without_recording(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
    obstruction: str,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    working_dir = root_dir / "work tree"
    working_dir.mkdir(exist_ok=True)
    accepted_topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="accepted",
        specifications_cycle=1,
        implementation_attempt=1,
        working_dir=working_dir,
        planner=runner.Role("claude", "model-r", session_id="rev-1"),
        implementor=runner.Role("codex", "model-i", session_id="imp-1"),
    )
    runner.save_topic(topic_dir, accepted_topic)
    next_cycle_dir = topic_dir / "cycle-02"
    if obstruction == "directory":
        next_cycle_dir.mkdir()
        marker_path = next_cycle_dir / "marker.txt"
        marker_path.write_text("keep")
    else:
        next_cycle_dir.symlink_to(topic_dir / "missing-target")

    refused = invoke_prepare("widget")

    assert refused.returncode == 1
    assert str(next_cycle_dir) in refused.stderr
    assert runner.load_topic(topic_dir) == accepted_topic
    if obstruction == "directory":
        assert marker_path.read_text() == "keep"
    else:
        assert next_cycle_dir.is_symlink()


def test_prepare_reports_an_obstructed_recorded_cycle(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    recorded_topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="plan",
        specifications_cycle=1,
    )
    runner.save_topic(topic_dir, recorded_topic)
    cycle_path = topic_dir / "cycle-01"
    cycle_path.write_text("keep")

    result = invoke_prepare("widget")

    assert result.returncode == 1
    assert result.stdout == ""
    stderr_lines = result.stderr.splitlines()
    assert len(stderr_lines) == 1
    assert str(cycle_path) in stderr_lines[0]
    assert runner.load_topic(topic_dir) == recorded_topic
    assert cycle_path.read_text() == "keep"


def test_prepare_does_not_reissue_an_unreadable_started_cycle(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    first = invoke_prepare("widget")
    assert first.returncode == 0
    topic_dir = root_dir / ".cycles" / "widget"
    cycle_dir = topic_dir / "cycle-01"
    attempt_path = cycle_dir / "plan-01.jsonl"
    attempt_path.write_bytes(b"keep")
    manifest_path = topic_dir / "topic.json"
    manifest_bytes = manifest_path.read_bytes()
    original_mode = cycle_dir.stat().st_mode
    cycle_dir.chmod(0o300)
    try:
        if os.access(cycle_dir, os.R_OK):
            pytest.skip("Cannot make a directory unreadable for this user.")
        refused = invoke_prepare("widget")

        assert refused.returncode == 1
        assert refused.stdout == ""
        stderr_lines = refused.stderr.splitlines()
        assert len(stderr_lines) == 1
        assert str(cycle_dir) in stderr_lines[0]
        assert manifest_path.read_bytes() == manifest_bytes
        assert attempt_path.read_bytes() == b"keep"
        assert not (topic_dir / "cycle-02").exists()
    finally:
        cycle_dir.chmod(original_mode)


def test_prepare_preserves_an_earlier_brief_when_a_temporary_name_is_occupied(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    working_dir = root_dir / "work tree"
    working_dir.mkdir(exist_ok=True)
    planner = runner.Role("claude", "model-r", session_id="rev-1")
    implementor = runner.Role("codex", "model-i", session_id="imp-1")
    accepted_topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="accepted",
        specifications_cycle=1,
        implementation_attempt=1,
        working_dir=working_dir,
        planner=planner,
        implementor=implementor,
    )
    runner.save_topic(topic_dir, accepted_topic)
    specifications_path = topic_dir / "cycle-01" / "SPECIFICATIONS.md"
    specifications_path.parent.mkdir()
    specifications_path.write_text("keep")
    occupied_path = topic_dir / "topic.json.tmp"
    occupied_path.symlink_to(specifications_path)

    result = invoke_prepare("widget")

    assert result.returncode == 0
    assert Path(result.stdout.strip()) == topic_dir / "cycle-02"
    assert specifications_path.read_text() == "keep"
    assert occupied_path.is_symlink()
    manifest_path = topic_dir / "topic.json"
    assert manifest_path.is_file() and not manifest_path.is_symlink()
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget",
        current_cycle=2,
        next_turn="plan",
        specifications_cycle=2,
        working_dir=working_dir,
        planner=planner,
        implementor=implementor,
    )


def test_prepare_preserves_a_dangling_manifest(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    manifest_path = topic_dir / "topic.json"
    missing_target_path = topic_dir / "missing-manifest.json"
    manifest_path.symlink_to(missing_target_path)

    result = invoke_prepare("widget")

    assert result.returncode == 1
    assert result.stdout == ""
    stderr_lines = result.stderr.splitlines()
    assert len(stderr_lines) == 1
    assert "topic.json" in stderr_lines[0]
    assert manifest_path.is_symlink()
    assert os.readlink(manifest_path) == str(missing_target_path)
    assert not (topic_dir / "cycle-01").exists()


@pytest.mark.parametrize("manifest_contents", [b"{", b"{}", b"null", b"\xff"])
def test_prepare_reports_invalid_manifest_contents(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
    manifest_contents: bytes,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    manifest_path = topic_dir / "topic.json"
    manifest_path.write_bytes(manifest_contents)

    result = invoke_prepare("widget")

    assert result.returncode == 1
    assert result.stdout == ""
    stderr_lines = result.stderr.splitlines()
    assert len(stderr_lines) == 1
    assert "topic.json" in stderr_lines[0]
    assert manifest_path.read_bytes() == manifest_contents
    assert not (topic_dir / "cycle-01").exists()


@pytest.mark.parametrize(
    ("field", "value", "extra_arguments"),
    [
        ("current_cycle", None, ()),
        ("current_cycle", 0, ()),
        ("next_turn", "revie", ("--abandon-incomplete-cycle",)),
    ],
)
def test_prepare_reports_invalid_manifest_values(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
    field: str,
    value: object,
    extra_arguments: tuple[str, ...],
) -> None:
    first = invoke_prepare("widget")
    assert first.returncode == 0
    topic_dir = root_dir / ".cycles" / "widget"
    manifest_path = topic_dir / "topic.json"
    raw_topic = json.loads(manifest_path.read_text())
    raw_topic[field] = value
    manifest_path.write_text(json.dumps(raw_topic))
    manifest_bytes = manifest_path.read_bytes()

    result = invoke_prepare("widget", *extra_arguments)

    assert result.returncode == 1
    assert result.stdout == ""
    stderr_lines = result.stderr.splitlines()
    assert len(stderr_lines) == 1
    assert "topic.json" in stderr_lines[0]
    assert field in stderr_lines[0]
    assert manifest_path.read_bytes() == manifest_bytes
    assert sorted(path.name for path in topic_dir.glob("cycle-*")) == ["cycle-01"]


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("topic", "different"),
        ("specifications_cycle", 1),
        ("feedback_cycle", 1),
        ("working_dir", "relative"),
        ("planner", None),
        ("planner.cli", "other"),
        ("planner.model", " "),
        ("planner.session_id", 123),
        ("implementation_attempt", True),
    ],
)
def test_invalid_new_plan_preserves_history(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    field: str,
    bad_value: object,
) -> None:
    """Reject any corrupt manifest field before touching files or launching agents."""
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    cycle_one_dir = runner.derive_cycle_dir(topic_dir, 1)
    sentinel_path = cycle_one_dir / runner.IMPLEMENTOR_PROMPT_FILENAME
    sentinel_path.write_text("earlier plan sentinel\n")
    cycle_two_dir = runner.derive_cycle_dir(topic_dir, 2)
    cycle_two_dir.mkdir()
    (cycle_two_dir / runner.SPECIFICATIONS_FILENAME).write_text("second brief\n")
    valid_topic = runner.Topic(
        topic="widget",
        current_cycle=2,
        next_turn="plan",
        specifications_cycle=2,
        working_dir=working_dir,
        planner=runner.Role("claude", "model-r", session_id="rev-1"),
        implementor=runner.Role("claude", "model-i", session_id="imp-1"),
    )
    runner.save_topic(topic_dir, valid_topic)
    manifest_path = runner.derive_manifest_path(topic_dir)
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if "." in field:
        parent, child = field.split(".", 1)
        raw[parent][child] = bad_value
    else:
        raw[field] = bad_value
    manifest_path.write_text(json.dumps(raw), encoding="utf-8")
    before = {
        path.relative_to(topic_dir): path.read_bytes()
        for path in sorted(topic_dir.rglob("*"))
        if path.is_file() and path.name != runner.LOCK_FILENAME
    }
    agents = ExternalAgents(monkeypatch, topic_dir)
    capfd.readouterr()

    for argv in (["run", "--topic", "widget"], ["prepare", "--topic", "widget"]):
        status = runner.main(argv)
        stderr = capfd.readouterr().err
        assert status == 1
        assert "topic.json" in stderr
        after = {
            path.relative_to(topic_dir): path.read_bytes()
            for path in sorted(topic_dir.rglob("*"))
            if path.is_file() and path.name != runner.LOCK_FILENAME
        }
        assert after == before
        assert not agents.requests


@pytest.mark.parametrize("bad_working_dir", ["", "   "])
def test_blank_working_dir_is_refused_before_pinning(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    bad_working_dir: str,
) -> None:
    """Reject blank or whitespace --working-dir before Path.resolve()."""
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    argv = [
        "run",
        "--topic",
        "widget",
        "--working-dir",
        bad_working_dir,
        "--planner-cli",
        "claude",
        "--planner-model",
        "model-r",
        "--implementor-cli",
        "claude",
        "--implementor-model",
        "model-i",
    ]
    status = runner.main(argv)
    stderr = capfd.readouterr().err
    assert status == 1
    assert "configuration not pinned" in stderr
    assert runner.load_topic(topic_dir).working_dir is None


@pytest.mark.parametrize("verdict", ["accepted", "rejected"])
def test_prepare_advances_from_both_terminal_states(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
    verdict: runner.Progress,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    working_dir = root_dir / "work tree"
    working_dir.mkdir()
    planner = runner.Role(cli="claude", model="review-model", session_id="review-session")
    implementor = runner.Role(cli="codex", model="implement-model", session_id="implement-session")
    finished_topic = runner.Topic(
        topic="widget",
        current_cycle=2,
        next_turn=verdict,
        specifications_cycle=2,
        feedback_cycle=None,
        implementation_attempt=1,
        working_dir=working_dir,
        planner=planner,
        implementor=implementor,
    )
    runner.save_topic(topic_dir, finished_topic)

    result = invoke_prepare("widget")

    assert result.returncode == 0
    assert Path(result.stdout.strip()) == topic_dir / "cycle-03"
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget",
        current_cycle=3,
        next_turn="plan",
        specifications_cycle=3,
        working_dir=working_dir,
        planner=planner,
        implementor=implementor,
    )


def test_prepare_numbers_past_ninety_nine(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    working_dir = root_dir / "work tree"
    working_dir.mkdir(exist_ok=True)
    runner.save_topic(
        topic_dir,
        runner.Topic(
            topic="widget",
            current_cycle=99,
            next_turn="accepted",
            specifications_cycle=99,
            implementation_attempt=1,
            working_dir=working_dir,
            planner=runner.Role("claude", "model-r", session_id="rev-1"),
            implementor=runner.Role("codex", "model-i", session_id="imp-1"),
        ),
    )

    result = invoke_prepare("widget")

    assert result.returncode == 0
    assert Path(result.stdout.strip()) == topic_dir / "cycle-100"
    assert (topic_dir / "cycle-100").is_dir()
    reloaded_topic = runner.load_topic(topic_dir)
    assert reloaded_topic is not None
    assert reloaded_topic.current_cycle == 100
    assert reloaded_topic.specifications_cycle == 100


def test_prepare_honours_a_held_topic_lock(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    first = invoke_prepare("widget")
    topic_dir = root_dir / ".cycles" / "widget"
    with runner.lock_topic(topic_dir):
        refused = invoke_prepare("widget")
        other_topic = invoke_prepare("other-widget")

    accepted = invoke_prepare("widget")

    assert refused.returncode == 1
    assert "widget" in refused.stderr
    assert other_topic.returncode == 0
    assert accepted.returncode == 0
    assert accepted.stdout == first.stdout


def test_save_and_load_topic_round_trip_every_field(tmp_path: Path) -> None:
    topic_dir = tmp_path / "widget"
    topic_dir.mkdir()
    working_dir = tmp_path / "work tree"
    topic = runner.Topic(
        topic="widget",
        current_cycle=4,
        next_turn="review",
        specifications_cycle=3,
        feedback_cycle=3,
        implementation_attempt=7,
        working_dir=working_dir,
        planner=runner.Role(cli="claude", model="review-model", session_id="review-session"),
        implementor=runner.Role(cli="codex", model="implement-model", session_id="implement-session"),
    )

    runner.save_topic(topic_dir, topic)

    assert runner.load_topic(topic_dir) == topic
    raw_topic = json.loads((topic_dir / "topic.json").read_text())
    assert raw_topic["working_dir"] == str(working_dir)
    assert raw_topic["planner"] == {
        "cli": "claude",
        "model": "review-model",
        "session_id": "review-session",
    }
    assert raw_topic["implementor"] == {
        "cli": "codex",
        "model": "implement-model",
        "session_id": "implement-session",
    }
    assert runner.load_topic(tmp_path / "missing") is None


def test_allocate_attempt_numbers_past_history_per_turn_and_cycle(
    cycle_dir: Path,
) -> None:
    first = runner.allocate_attempt(cycle_dir, "plan")
    first.transcript_path.write_bytes(b"first transcript")
    second = runner.allocate_attempt(cycle_dir, "plan")
    second.transcript_path.write_bytes(b"second transcript")
    interrupted = cycle_dir / "plan-03.jsonl"
    interrupted.write_bytes(b"interrupted transcript")

    next_attempt = runner.allocate_attempt(cycle_dir, "plan")
    implement_attempt = runner.allocate_attempt(cycle_dir, "implement")
    other_cycle_dir = cycle_dir.parent / "cycle-02"
    other_cycle_dir.mkdir()
    other_cycle_attempt = runner.allocate_attempt(other_cycle_dir, "plan")

    assert (first.number, second.number, next_attempt.number) == (1, 2, 4)
    assert implement_attempt.number == 1
    assert other_cycle_attempt.number == 1
    assert first.transcript_path.name == "plan-01.jsonl"
    assert first.stderr_path.name == "plan-01.stderr.txt"
    assert first.handoff_path.name == "plan-01.handoff.json"
    assert first.chat_stdout_path.name == "plan-01.create-chat.stdout.txt"
    assert first.chat_stderr_path.name == "plan-01.create-chat.stderr.txt"
    assert first.transcript_path.read_bytes() == b"first transcript"
    assert second.transcript_path.read_bytes() == b"second transcript"
    assert interrupted.read_bytes() == b"interrupted transcript"
    assert next_attempt.transcript_path.read_bytes() == b""
    assert next_attempt.stderr_path.read_bytes() == b""


def test_run_process_captures_a_non_zero_exit_and_both_streams(
    tmp_path: Path,
    working_dir: Path,
    cycle_dir: Path,
) -> None:
    output_path = tmp_path / "output.txt"
    expected_output = b"captured stdout\n"
    output_path.write_bytes(expected_output)
    missing_path = tmp_path / "missing-input.txt"

    result = run_attempt(
        ["cat", str(output_path), str(missing_path)],
        working_dir,
        cycle_dir,
    )

    assert result.exit_status == 1
    assert result.attempt.transcript_path.read_bytes() == expected_output
    stderr_bytes = result.attempt.stderr_path.read_bytes()
    assert missing_path.name.encode() in stderr_bytes
    assert result.live_stdout == expected_output
    assert result.live_stderr == stderr_bytes


def test_run_process_observes_stdout_lines_before_the_stream_ends(
    tmp_path: Path,
    working_dir: Path,
    cycle_dir: Path,
) -> None:
    command, fifo_path = arrange_fifo_cat(tmp_path)
    first_line_observed = threading.Event()
    observed_lines: list[bytes] = []

    def observe_line(line: bytes) -> None:
        observed_lines.append(line)
        first_line_observed.set()

    def stream_two_lines() -> None:
        with fifo_path.open("wb") as fifo_file:
            fifo_file.write(b"first\n")
            fifo_file.flush()
            assert first_line_observed.wait(timeout=10)
            fifo_file.write(b"second\n")
            fifo_file.flush()

    writer = BackgroundThread(stream_two_lines)

    result = run_attempt(
        command,
        working_dir,
        cycle_dir,
        on_stdout_line=observe_line,
    )
    writer.join()

    assert result.exit_status == 0
    assert observed_lines == [b"first", b"second"]
    assert result.attempt.transcript_path.read_bytes() == b"first\nsecond\n"


def test_run_process_keeps_both_streams_flowing_under_pressure(
    tmp_path: Path,
    working_dir: Path,
    cycle_dir: Path,
) -> None:
    big_path = tmp_path / "big.txt"
    big_content = b"streamed stdout line " * 8192
    big_path.write_bytes(big_content)
    missing_paths = [tmp_path / f"missing-{number:04d}.txt" for number in range(2000)]
    command = [
        "cat",
        str(big_path),
        *(str(missing_path) for missing_path in missing_paths),
        str(big_path),
    ]

    result = run_attempt(command, working_dir, cycle_dir)

    assert result.exit_status == 1
    expected_stdout = big_content * 2
    stderr_bytes = result.attempt.stderr_path.read_bytes()
    assert len(expected_stdout) > 65536
    assert len(stderr_bytes) > 65536
    assert result.attempt.transcript_path.read_bytes() == expected_stdout
    assert result.live_stdout == expected_stdout
    assert result.live_stderr == stderr_bytes
    assert stderr_bytes.count(b"\n") == len(missing_paths)
    for missing_path in missing_paths:
        assert missing_path.name.encode() in stderr_bytes


def test_run_process_can_keep_stdout_out_of_the_live_sink(
    tmp_path: Path,
    working_dir: Path,
    cycle_dir: Path,
) -> None:
    output_path = tmp_path / "output.txt"
    expected_output = b"file contents\n"
    output_path.write_bytes(expected_output)

    result = run_attempt(
        ["cat", str(output_path)],
        working_dir,
        cycle_dir,
        mirror_stdout=False,
    )

    assert result.exit_status == 0
    assert result.live_stdout == b""
    assert result.attempt.transcript_path.read_bytes() == expected_output


def test_run_process_frames_an_unterminated_final_line(
    tmp_path: Path,
    working_dir: Path,
    cycle_dir: Path,
) -> None:
    output_path = tmp_path / "output.txt"
    expected_output = b"first line\nsecond line"
    output_path.write_bytes(expected_output)
    observed_lines: list[bytes] = []

    result = run_attempt(
        ["cat", str(output_path)],
        working_dir,
        cycle_dir,
        on_stdout_line=observed_lines.append,
    )

    assert result.exit_status == 0
    assert observed_lines == [b"first line", b"second line"]
    assert result.attempt.transcript_path.read_bytes() == expected_output


@pytest.mark.parametrize("signal_number", [signal.SIGTERM, signal.SIGINT])
def test_run_process_honours_a_signal_recorded_before_launch(
    working_dir: Path,
    cycle_dir: Path,
    spawn_recorder: SpawnRecorder,
    signal_number: signal.Signals,
) -> None:
    """Honour a recorded signal before any process is launched.

    Relevant call order:
    test
    -> defer_cancellation (real: install the signal handlers)
    -> os.kill (real: record SIGTERM or SIGINT before the turn)
    -> run_process (real: behaviour under test)
    -> spawn_process (wrapped by SpawnRecorder: prove that no child is started).
    """
    attempt = runner.allocate_attempt(cycle_dir, "plan")
    with runner.defer_cancellation() as cancellation:
        os.kill(os.getpid(), signal_number)
        wait_until_recorded(cancellation)
        invocation = build_invocation(io.BytesIO(), io.BytesIO(), cancellation)

        with pytest.raises(runner.Cancelled, match=signal_number.name):
            runner.run_process(
                ["cat"],
                working_dir,
                attempt.transcript_path,
                attempt.stderr_path,
                invocation,
            )

    assert spawn_recorder.children == []
    assert attempt.transcript_path.read_bytes() == b""


@pytest.mark.parametrize("disconnected", [None, "stdout", "stderr", "both"])
def test_process_retains_both_streams_after_disconnect(
    tmp_path: Path,
    working_dir: Path,
    cycle_dir: Path,
    disconnected: str | None,
) -> None:
    """Keep every captured byte after a live reader disconnects.

    Relevant call order:
    test
    -> defer_cancellation (real: no signal is sent)
    -> run_process (real: behaviour under test)
    -> spawn_process (real) -> cat (real: writes stdout and stderr).
    """
    output_path = tmp_path / "output.txt"
    expected_output = b"retained stdout\n"
    output_path.write_bytes(expected_output)
    missing_path = tmp_path / "missing-input.txt"
    attempt = runner.allocate_attempt(cycle_dir, "plan")
    sinks: dict[str, BinaryIO] = {}
    reader_fds: list[int] = []
    for name in ("stdout", "stderr"):
        read_fd, write_fd = os.pipe()
        if disconnected in (name, "both"):
            os.close(read_fd)
        else:
            reader_fds.append(read_fd)
        sinks[name] = os.fdopen(write_fd, "wb")
    try:
        with runner.defer_cancellation() as cancellation:
            invocation = build_invocation(
                sinks["stdout"],
                sinks["stderr"],
                cancellation,
            )
            exit_status = runner.run_process(
                ["cat", str(output_path), str(missing_path)],
                working_dir,
                attempt.transcript_path,
                attempt.stderr_path,
                invocation,
            )
    finally:
        for sink in sinks.values():
            sink.close()
        for reader_fd in reader_fds:
            os.close(reader_fd)

    assert exit_status == 1
    assert attempt.transcript_path.read_bytes() == expected_output
    assert missing_path.name.encode() in attempt.stderr_path.read_bytes()


def test_child_cannot_read_operator_input(
    working_dir: Path,
    cycle_dir: Path,
) -> None:
    original_stdin_fd = os.dup(0)
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"operator input\n")
    os.close(write_fd)
    os.dup2(read_fd, 0)
    try:
        result = run_attempt(["cat"], working_dir, cycle_dir)
    finally:
        os.dup2(original_stdin_fd, 0)
        os.close(original_stdin_fd)

    assert result.exit_status == 0
    assert result.attempt.transcript_path.read_bytes() == b""
    assert os.read(read_fd, 100) == b"operator input\n"
    os.close(read_fd)


ABORT_EXCEPTIONS: dict[str, type[BaseException]] = {
    "SIGTERM at launch": runner.Cancelled,
    "SIGTERM": runner.Cancelled,
    "SIGINT": runner.Cancelled,
    "disk": OSError,
    "observer": RuntimeError,
}


@pytest.mark.parametrize(
    "abort",
    ["SIGTERM at launch", "SIGTERM", "SIGINT", "disk", "observer"],
)
def test_abort_empties_the_process_group_and_keeps_captured_output(
    tmp_path: Path,
    working_dir: Path,
    cycle_dir: Path,
    spawn_recorder: SpawnRecorder,
    abort: str,
) -> None:
    """Stop one attempt without leaving any descendant of its group behind.

    Relevant call order:
    test
    -> defer_cancellation (real: record the first SIGINT/SIGTERM)
    -> run_process (real: behaviour under test)
    -> spawn_process (wrapped by SpawnRecorder: record the child; the at-launch
       case signals the runner immediately after the real spawn returns)
    -> xargs (real: group leader) -> cat (real: grandchild reading the FIFO)
    -> abort_process_group (real: SIGTERM, bounded grace, SIGKILL, reap)
    -> empty_process_group (real: wait until the group holds no process).
    """
    command, fifo_path = arrange_fifo_cat(tmp_path)
    captured_line = b"captured before the abort\n"
    attempt = runner.allocate_attempt(cycle_dir, "plan")
    stdout_path = Path("/dev/full") if abort == "disk" else attempt.transcript_path
    stop_writing = threading.Event()
    stdout_read_fd, stdout_write_fd = os.pipe()
    stdout_sink = os.fdopen(stdout_write_fd, "wb")

    def write_and_hold() -> None:
        with fifo_path.open("wb") as fifo_file:
            fifo_file.write(captured_line)
            fifo_file.flush()
            assert stop_writing.wait(timeout=10)

    def signal_after_mirror() -> None:
        observed = b""
        while captured_line not in observed:
            readable, _, _ = select.select([stdout_read_fd], [], [], 10)
            assert readable, "The mirrored line did not arrive in ten seconds."
            chunk = os.read(stdout_read_fd, 4096)
            assert chunk, "The live stdout sink closed before the line arrived."
            observed += chunk
        os.kill(os.getpid(), signal.Signals[abort])

    def raise_from_observer(line: bytes) -> None:
        raise RuntimeError("The stdout observer failed.")

    if abort == "SIGTERM at launch":
        spawn_recorder.signal_at_launch = signal.SIGTERM
    previous_handlers = {
        signal_number: signal.getsignal(signal_number) for signal_number in (signal.SIGINT, signal.SIGTERM)
    }
    writer = BackgroundThread(write_and_hold) if abort != "SIGTERM at launch" else None
    observer = BackgroundThread(signal_after_mirror) if abort in ("SIGTERM", "SIGINT") else None
    try:
        with runner.defer_cancellation() as cancellation:
            invocation = build_invocation(
                stdout_sink,
                io.BytesIO(),
                cancellation,
            )
            try:
                with pytest.raises(ABORT_EXCEPTIONS[abort]) as raised:
                    runner.run_process(
                        command,
                        working_dir,
                        stdout_path,
                        attempt.stderr_path,
                        invocation,
                        on_stdout_line=(raise_from_observer if abort == "observer" else None),
                    )
            finally:
                stop_writing.set()
        if writer is not None:
            writer.join()
        if observer is not None:
            observer.join()

        child = spawn_recorder.children[0]
        assert child.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.killpg(child.pid, 0)
        if abort in ("SIGTERM", "SIGINT"):
            assert signal.Signals[abort].name in str(raised.value)
        if abort in ("SIGTERM", "SIGINT", "observer"):
            assert attempt.transcript_path.read_bytes() == captured_line
        for signal_number, previous_handler in previous_handlers.items():
            assert signal.getsignal(signal_number) == previous_handler
    finally:
        stdout_sink.close()
        os.close(stdout_read_fd)


@contextmanager
def _child_closed_pipes(group_path_str: str, ready_path_str: str) -> None:
    Path(group_path_str).write_text(str(os.getpgrp()), encoding="utf-8")
    os.close(1)
    os.close(2)
    Path(ready_path_str).write_text("ready", encoding="utf-8")
    time.sleep(30)


def _child_stalled_stream(group_path_str: str, ready_path_str: str, stream_fd_str: str) -> None:
    Path(group_path_str).write_text(str(os.getpgrp()), encoding="utf-8")
    pending = memoryview(b"x" * 262144)
    stream_fd = int(stream_fd_str)
    while pending:
        pending = pending[os.write(stream_fd, pending) :]
    Path(ready_path_str).write_text("ready", encoding="utf-8")
    time.sleep(30)


def _child_exits_with_stalled_stdout(group_path_str: str) -> None:
    Path(group_path_str).write_text(str(os.getpgrp()), encoding="utf-8")
    pending = memoryview(b"x" * 262144)
    while pending:
        pending = pending[os.write(1, pending) :]


def _child_fork_retains_pipe(group_path_str: str) -> None:
    Path(group_path_str).write_text(str(os.getpgrp()), encoding="utf-8")
    os.write(1, b"leader output\n")
    if os.fork() == 0:
        time.sleep(30)
        os._exit(0)
    raise SystemExit(7)


def _child_trap_sigterm(group_path_str: str, ready_path_str: str, trapped_path_str: str, release_path_str: str) -> None:
    Path(group_path_str).write_text(str(os.getpgrp()), encoding="utf-8")

    def on_term(_signum: int, _frame: object) -> None:
        Path(trapped_path_str).write_text("trapped", encoding="utf-8")
        while not Path(release_path_str).exists():
            time.sleep(0.01)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    Path(ready_path_str).write_text("ready", encoding="utf-8")
    while True:
        time.sleep(0.1)


def _build_helper_command(function_name: str, *arguments: str) -> list[str]:
    test_dir = str(Path(__file__).resolve().parent)
    code = f"import sys; sys.path.insert(0, {test_dir!r}); import test_run_planner_implementor_loop as mod; mod.{function_name}(*sys.argv[1:])"
    return [sys.executable, "-c", code, *arguments]


def _driver_run_process(
    working_dir_str: str,
    transcript_path_str: str,
    stderr_path_str: str,
    child_function_name: str,
    *child_arguments: str,
) -> None:
    command = _build_helper_command(child_function_name, *child_arguments)
    with runner.defer_cancellation() as cancellation:
        live_output = runner.LiveOutput(sys.stdout.buffer, sys.stderr.buffer)
        live_output.attach_cancellation(cancellation)
        invocation = runner.Invocation(live_output, cancellation)
        try:
            exit_status = runner.run_process(
                command,
                Path(working_dir_str),
                Path(transcript_path_str),
                Path(stderr_path_str),
                invocation,
            )
            raise SystemExit(exit_status)
        except runner.Cancelled as error:
            live_output.report(str(error), nonblocking_best_effort=True)
            raise SystemExit(1)


def _driver_run_cli_with_trap(
    working_dir_str: str,
    group_path_str: str,
    ready_path_str: str,
    trapped_path_str: str,
    release_path_str: str,
) -> None:
    real_spawn = runner.spawn_process
    trap_command = _build_helper_command(
        "_child_trap_sigterm",
        group_path_str,
        ready_path_str,
        trapped_path_str,
        release_path_str,
    )
    runner.spawn_process = lambda _cmd, working_dir: real_spawn(trap_command, working_dir)
    status = runner.main(build_run_arguments(Path(working_dir_str)))
    raise SystemExit(status)


@contextmanager
def isolated_driver(
    command: list[str], environment: dict[str, str], child_group_path: Path | None = None
) -> Iterator[subprocess.Popen[bytes]]:
    driver = subprocess.Popen(
        command,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield driver
    finally:
        if driver.poll() is None:
            try:
                os.killpg(driver.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            driver.wait(timeout=5)
        if child_group_path is not None and child_group_path.is_file():
            group_text = child_group_path.read_text(encoding="utf-8").strip()
            if group_text.isdecimal():
                try:
                    os.killpg(int(group_text), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for stream in (driver.stdout, driver.stderr):
            if stream is not None:
                stream.close()


def wait_for_file_text(file_path: Path, timeout_seconds: float = 5.0) -> str:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if file_path.is_file():
            content = file_path.read_text(encoding="utf-8").strip()
            if content:
                return content
        time.sleep(0.01)
    raise AssertionError(f"Timed out waiting for {file_path}")


@pytest.mark.parametrize("scenario", ["closed pipes", "stalled stdout", "stalled stderr"])
def test_cancel_while_child_is_alive(tmp_path: Path, working_dir: Path, cycle_dir: Path, scenario: str) -> None:
    """Cancel a live child even when its pipes are closed or a live mirror is full."""
    ready_path, group_path = tmp_path / "ready.txt", tmp_path / "group.txt"
    transcript_path, stderr_path = cycle_dir / "plan-01.jsonl", cycle_dir / "plan-01.stderr.txt"
    transcript_path.touch()
    stderr_path.touch()
    if scenario == "closed pipes":
        child_args = ("_child_closed_pipes", str(group_path), str(ready_path))
        expected = b""
    else:
        stream_fd = "1" if scenario == "stalled stdout" else "2"
        child_args = ("_child_stalled_stream", str(group_path), str(ready_path), stream_fd)
        expected = b"x" * 262144
    driver_command = _build_helper_command(
        "_driver_run_process", str(working_dir), str(transcript_path), str(stderr_path), *child_args
    )
    with isolated_driver(driver_command, os.environ.copy(), group_path) as driver:
        assert wait_for_file_text(ready_path) == "ready"
        group_id = int(wait_for_file_text(group_path))
        capture_path = stderr_path if scenario == "stalled stderr" else transcript_path
        deadline = time.monotonic() + 5.0
        while capture_path.stat().st_size < len(expected):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        os.kill(driver.pid, signal.SIGTERM)
        assert driver.wait(timeout=5) == 1
        assert capture_path.read_bytes() == expected
        with pytest.raises(ProcessLookupError):
            os.killpg(group_id, 0)


def test_leader_exit_does_not_wait_for_descendant(tmp_path: Path, working_dir: Path, cycle_dir: Path) -> None:
    """Exit promptly when the leader exits even if a descendant retains its pipes."""
    group_path = tmp_path / "group.txt"
    transcript_path, stderr_path = cycle_dir / "plan-01.jsonl", cycle_dir / "plan-01.stderr.txt"
    transcript_path.touch()
    stderr_path.touch()
    driver_command = _build_helper_command(
        "_driver_run_process",
        str(working_dir),
        str(transcript_path),
        str(stderr_path),
        "_child_fork_retains_pipe",
        str(group_path),
    )
    with isolated_driver(driver_command, os.environ.copy(), group_path) as driver:
        assert driver.wait(timeout=5) == 7
        group_id = int(wait_for_file_text(group_path))
        assert transcript_path.read_bytes() == b"leader output\n"
        with pytest.raises(ProcessLookupError):
            os.killpg(group_id, 0)


def test_lock_spans_abort_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, root_dir: Path, working_dir: Path
) -> None:
    """Keep the real run() topic lock held until abort cleanup empties the process group."""
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    group_path, ready_path = tmp_path / "group.txt", tmp_path / "ready.txt"
    trapped_path, release_path = tmp_path / "trapped.txt", tmp_path / "release.txt"
    environment = {**os.environ, "AGENTS_REPO_ROOT": str(root_dir)}
    driver_command = _build_helper_command(
        "_driver_run_cli_with_trap",
        str(working_dir),
        str(group_path),
        str(ready_path),
        str(trapped_path),
        str(release_path),
    )
    try:
        with isolated_driver(driver_command, environment, group_path) as driver:
            assert wait_for_file_text(ready_path) == "ready"
            os.kill(driver.pid, signal.SIGINT)
            assert wait_for_file_text(trapped_path) == "trapped"
            for cmd in (("prepare", "--topic", "widget"), ("run", "--topic", "widget")):
                refusal = invoke(RUNNER_PATH, environment, *cmd)
                assert refusal.returncode == 1 and "already locked" in refusal.stderr
            release_path.write_text("go", encoding="utf-8")
            assert driver.wait(timeout=5) == 1
            with runner.lock_topic(topic_dir):
                pass
    finally:
        release_path.write_text("go", encoding="utf-8")


def test_cancel_after_leader_exit_with_stalled_mirror(tmp_path: Path, working_dir: Path, cycle_dir: Path) -> None:
    """Abandon stalled live mirroring on SIGTERM after the child has already exited."""
    group_path = tmp_path / "group.txt"
    transcript_path = cycle_dir / "plan-01.jsonl"
    stderr_path = cycle_dir / "plan-01.stderr.txt"
    transcript_path.touch()
    stderr_path.touch()
    expected = b"x" * 262144
    driver_command = _build_helper_command(
        "_driver_run_process",
        str(working_dir),
        str(transcript_path),
        str(stderr_path),
        "_child_exits_with_stalled_stdout",
        str(group_path),
    )
    with isolated_driver(driver_command, os.environ.copy(), group_path) as driver:
        group_id = int(wait_for_file_text(group_path))
        deadline = time.monotonic() + 5.0
        while transcript_path.stat().st_size < len(expected):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        while time.monotonic() < deadline:
            try:
                os.killpg(group_id, 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        os.kill(driver.pid, signal.SIGTERM)
        assert driver.wait(timeout=5) == 0
        assert transcript_path.read_bytes() == expected


def test_cancellation_unblocks_full_stderr_diagnostic() -> None:
    """A full stderr pipe must not block cancellation during lifecycle diagnostics."""
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    try:
        while True:
            try:
                os.write(write_fd, b"z" * 4096)
            except BlockingIOError:
                break
        os.set_blocking(write_fd, True)
        with os.fdopen(write_fd, "wb") as stderr_stream, runner.defer_cancellation() as cancellation:
            live_output = runner.LiveOutput(io.BytesIO(), stderr_stream)
            live_output.attach_cancellation(cancellation)
            timer = threading.Timer(0.05, lambda: os.kill(os.getpid(), signal.SIGTERM))
            timer.start()
            try:
                with pytest.raises(runner.Cancelled, match="SIGTERM"):
                    live_output.report("widget cycle 1: plan attempt 01 via claude")
            finally:
                timer.cancel()
    finally:
        os.close(read_fd)


def test_observer_abort_drains_live_mirror(tmp_path: Path, working_dir: Path, cycle_dir: Path) -> None:
    """Deliver the triggering stdout line to a connected live mirror on observer failure."""
    attempt = runner.allocate_attempt(cycle_dir, "plan")
    read_fd, write_fd = os.pipe()
    source_path = tmp_path / "line.txt"
    source_path.write_bytes(b"triggering line\n")

    def fail_on_line(line: bytes) -> None:
        raise RuntimeError("observer failed")

    with os.fdopen(write_fd, "wb") as stdout_sink, runner.defer_cancellation() as cancellation:
        invocation = build_invocation(stdout_sink, io.BytesIO(), cancellation)
        with pytest.raises(RuntimeError, match="observer failed"):
            runner.run_process(
                ["cat", str(source_path)],
                working_dir,
                attempt.transcript_path,
                attempt.stderr_path,
                invocation,
                on_stdout_line=fail_on_line,
            )
    try:
        mirrored = os.read(read_fd, 4096)
    finally:
        os.close(read_fd)
    assert mirrored == b"triggering line\n"
    assert attempt.transcript_path.read_bytes() == b"triggering line\n"


def test_supervision_setup_failure_aborts_child_and_restores_descriptor(
    monkeypatch: pytest.MonkeyPatch, working_dir: Path, cycle_dir: Path
) -> None:
    """Abort the spawned child and restore mirror FD blocking mode if setup fails.

    Relevant call order:
    run_process
    -> spawn_process (wrapped: record spawned child process for assertions)
    -> supervise_process (real: behaviour under test)
    -> PipeMirror (wrapped: fail on stderr mirror after stdout mirror succeeds).
    """
    attempt = runner.allocate_attempt(cycle_dir, "plan")
    stdout_read_fd, stdout_write_fd = os.pipe()
    stderr_read_fd, stderr_write_fd = os.pipe()
    spawned: list[subprocess.Popen[bytes]] = []
    real_spawn = runner.spawn_process
    real_mirror = runner.PipeMirror
    mirror_calls = 0

    def recording_spawn(command: list[str], cwd: Path) -> subprocess.Popen[bytes]:
        process = real_spawn(command, cwd)
        spawned.append(process)
        return process

    def failing_second_mirror(sink: runner.LiveSink, capture_path: Path) -> runner.PipeMirror:
        nonlocal mirror_calls
        mirror_calls += 1
        if mirror_calls == 2:
            raise OSError("too many open files")
        return real_mirror(sink, capture_path)

    monkeypatch.setattr(runner, "spawn_process", recording_spawn)
    monkeypatch.setattr(runner, "PipeMirror", failing_second_mirror)
    try:
        with (
            os.fdopen(stdout_write_fd, "wb") as stdout_sink,
            os.fdopen(stderr_write_fd, "wb") as stderr_sink,
            runner.defer_cancellation() as cancellation,
        ):
            invocation = build_invocation(stdout_sink, stderr_sink, cancellation)
            with pytest.raises(OSError, match="too many open files"):
                runner.run_process(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    working_dir,
                    attempt.transcript_path,
                    attempt.stderr_path,
                    invocation,
                )
            assert os.get_blocking(stdout_sink.fileno()) is True
        assert len(spawned) == 1
        assert spawned[0].poll() is not None
        with pytest.raises(ProcessLookupError):
            os.killpg(spawned[0].pid, 0)
    finally:
        for process in spawned:
            if process.poll() is None:
                runner.abort_process_group(process)
        os.close(stdout_read_fd)
        os.close(stderr_read_fd)


def test_ordinary_failure_exits_with_saturated_stderr_pipe(root_dir: Path) -> None:
    """An ordinary RunnerError must still exit 1 even when stderr is full and unread."""
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    try:
        while True:
            try:
                os.write(write_fd, b"z" * 4096)
            except BlockingIOError:
                break
        os.set_blocking(write_fd, True)
        environment = {**os.environ, "AGENTS_REPO_ROOT": str(root_dir)}
        process = subprocess.Popen(
            [sys.executable, str(RUNNER_PATH), "run", "--topic", "missing-topic"],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=write_fd,
        )
        try:
            assert process.wait(timeout=2.0) == 1
            assert process.stdout is not None and process.stdout.read() == b""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2.0)
            if process.stdout is not None:
                process.stdout.close()
    finally:
        os.close(write_fd)
        os.close(read_fd)


def test_oversized_integer_in_native_stream_does_not_traceback(
    monkeypatch: pytest.MonkeyPatch, root_dir: Path, working_dir: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """An oversized JSON integer in native stdout must not leak a ValueError traceback."""
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("Integer string digit limit is disabled")
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    agents = ExternalAgents(monkeypatch, topic_dir)
    huge_line = f'{{"type": "unrelated", "value": {"9" * (limit + 10)}}}\n'.encode("utf-8")
    agents.queue(AgentOutcome(stdout=huge_line))
    status = runner.main(build_run_arguments(working_dir, planner_cli="claude"))
    stderr = capfd.readouterr().err
    assert status == 1
    assert "Traceback" not in stderr


def test_write_all_handles_short_writes_and_zero_progress() -> None:
    """Complete short writes to attempt files and fail on zero write progress."""

    class ShortWriter:
        def __init__(self, fail_after: int | None = None) -> None:
            self.written = bytearray()
            self.fail_after = fail_after

        def write(self, chunk: memoryview) -> int:
            if self.fail_after is not None and len(self.written) >= self.fail_after:
                return 0
            count = min(3, len(chunk))
            self.written.extend(chunk[:count])
            return count

    writer = ShortWriter()
    runner.write_all(writer, b"first\nsecond\n")  # type: ignore[arg-type]
    assert bytes(writer.written) == b"first\nsecond\n"

    stalled_writer = ShortWriter(fail_after=3)
    with pytest.raises(OSError, match="no write progress"):
        runner.write_all(stalled_writer, b"first\nsecond\n")  # type: ignore[arg-type]
    assert bytes(stalled_writer.written) == b"fir"


def test_prepare_survives_disconnected_stdout_and_stderr(root_dir: Path) -> None:
    environment = os.environ.copy()
    environment["AGENTS_REPO_ROOT"] = str(root_dir)
    process = subprocess.Popen(
        [sys.executable, str(RUNNER_PATH), "prepare", "--topic", "widget"],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    process.stdout.close()
    process.stderr.close()

    returncode = process.wait(timeout=10)

    topic_dir = root_dir / ".cycles" / "widget"
    assert returncode == 0
    assert (topic_dir / "cycle-01").is_dir()
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="plan",
        specifications_cycle=1,
    )


SESSION_IDS: dict[runner.CliName, str] = {
    "agent": "chat-1",
    "pi": "pi-session-1",
    "claude": "claude-session-1",
    "codex": "codex-thread-1",
}
PROMPT = "Implement the widget fix, then report the verification results."


def arrange_native_session(
    cli: runner.CliName,
    established: bool,
    topic_dir: Path,
) -> runner.NativeSession:
    if cli == "codex" and not established:
        return runner.NativeSession(session_id=None, established=False)
    pi_session_path = None
    if cli == "pi" and established:
        pi_session_path = topic_dir / "pi-sessions" / f"2026-01-01T00-00-00_{SESSION_IDS[cli]}.jsonl"
    return runner.NativeSession(
        session_id=SESSION_IDS[cli],
        established=established,
        pi_session_path=pi_session_path,
    )


def arrange_role(cli: runner.CliName, session: runner.NativeSession) -> runner.Role:
    return runner.Role(cli=cli, model="model-a", session_id=session.session_id)


def expand_command(
    expected_command: list[str],
    working_dir: Path,
    topic_dir: Path,
    session: runner.NativeSession,
) -> list[str]:
    replacements = {
        "{working_dir}": str(working_dir),
        "{topic_dir}": str(topic_dir),
        "{prompt}": PROMPT,
    }
    if session.session_id is not None:
        replacements["{session_id}"] = session.session_id
    if session.pi_session_path is not None:
        replacements["{pi_session_path}"] = str(session.pi_session_path)
    expanded_command = []
    for argument in expected_command:
        for placeholder, value in replacements.items():
            argument = argument.replace(placeholder, value)
        expanded_command.append(argument)
    return expanded_command


@pytest.mark.parametrize(
    ("cli", "established", "expected_command"),
    [
        (
            "agent",
            True,
            [
                "agent",
                "-p",
                "--output-format",
                "stream-json",
                "--model",
                "model-a",
                "--workspace",
                "{working_dir}",
                "--add-dir",
                "{topic_dir}",
                "--resume",
                "chat-1",
                "{prompt}",
            ],
        ),
        (
            "pi",
            False,
            [
                "pi",
                "-p",
                "--mode",
                "json",
                "--model",
                "model-a",
                "--session-dir",
                "{topic_dir}/pi-sessions",
                "--session-id",
                "pi-session-1",
                "{prompt}",
            ],
        ),
        (
            "pi",
            True,
            [
                "pi",
                "-p",
                "--mode",
                "json",
                "--model",
                "model-a",
                "--session-dir",
                "{topic_dir}/pi-sessions",
                "--session",
                "{pi_session_path}",
                "{prompt}",
            ],
        ),
        (
            "claude",
            False,
            [
                "claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--model",
                "model-a",
                "--add-dir",
                "{topic_dir}",
                "--session-id",
                "claude-session-1",
                "{prompt}",
            ],
        ),
        (
            "claude",
            True,
            [
                "claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--model",
                "model-a",
                "--add-dir",
                "{topic_dir}",
                "--resume",
                "claude-session-1",
                "{prompt}",
            ],
        ),
        (
            "codex",
            False,
            [
                "codex",
                "exec",
                "--json",
                "--model",
                "model-a",
                "--cd",
                "{working_dir}",
                "--sandbox",
                "workspace-write",
                "--add-dir",
                "{topic_dir}",
                "{prompt}",
            ],
        ),
        (
            "codex",
            True,
            [
                "codex",
                "exec",
                "--json",
                "--model",
                "model-a",
                "--cd",
                "{working_dir}",
                "--sandbox",
                "workspace-write",
                "--add-dir",
                "{topic_dir}",
                "resume",
                "codex-thread-1",
                "{prompt}",
            ],
        ),
    ],
)
def test_launch_phase_contract(
    working_dir: Path,
    topic_dir: Path,
    cli: runner.CliName,
    established: bool,
    expected_command: list[str],
) -> None:
    session = arrange_native_session(cli, established, topic_dir)
    role = arrange_role(cli, session)

    command = runner.build_turn_command(role, working_dir, topic_dir, PROMPT, session, False)

    assert command == expand_command(expected_command, working_dir, topic_dir, session)


@pytest.mark.parametrize(
    ("cli", "established", "expected_command"),
    [
        (
            "agent",
            True,
            [
                "agent",
                "-p",
                "--output-format",
                "stream-json",
                "--model",
                "model-a",
                "--workspace",
                "{working_dir}",
                "--add-dir",
                "{topic_dir}",
                "--force",
                "--resume",
                "chat-1",
                "{prompt}",
            ],
        ),
        (
            "claude",
            False,
            [
                "claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--model",
                "model-a",
                "--add-dir",
                "{topic_dir}",
                "--permission-mode",
                "bypassPermissions",
                "--session-id",
                "claude-session-1",
                "{prompt}",
            ],
        ),
        (
            "codex",
            False,
            [
                "codex",
                "exec",
                "--json",
                "--model",
                "model-a",
                "--cd",
                "{working_dir}",
                "--dangerously-bypass-approvals-and-sandbox",
                "{prompt}",
            ],
        ),
    ],
)
def test_permission_bypass_contract(
    working_dir: Path,
    topic_dir: Path,
    cli: runner.CliName,
    established: bool,
    expected_command: list[str],
) -> None:
    session = arrange_native_session(cli, established, topic_dir)
    role = arrange_role(cli, session)

    command = runner.build_turn_command(role, working_dir, topic_dir, PROMPT, session, True)

    assert command == expand_command(expected_command, working_dir, topic_dir, session)


def test_pi_rejects_permission_bypass() -> None:
    role = runner.Role(cli="pi", model="model-a")

    with pytest.raises(runner.RunnerError) as raised:
        runner.check_bypass_supported("planner", role, True)

    assert "--planner-bypass-permissions" in str(raised.value)
    assert "no native approval-bypass flag" in str(raised.value)


@dataclass(frozen=True)
class ActiveSession:
    invocation: runner.Invocation
    live_stdout: io.BytesIO
    live_stderr: io.BytesIO


@contextmanager
def active_session() -> Iterator[ActiveSession]:
    live_stdout = io.BytesIO()
    live_stderr = io.BytesIO()
    with runner.defer_cancellation() as cancellation:
        yield ActiveSession(
            build_invocation(live_stdout, live_stderr, cancellation),
            live_stdout,
            live_stderr,
        )


def arrange_session_topic(
    topic_dir: Path,
    working_dir: Path,
    cli: runner.CliName,
    *,
    role_name: runner.RoleName = "implementor",
    session_id: str | None = None,
    model: str = "model-a",
) -> runner.Topic:
    role = runner.Role(cli=cli, model=model, session_id=session_id)
    other_planner = runner.Role(cli="claude", model="model-r", session_id="planner-established")
    other_implementor = runner.Role(cli="claude", model="model-i")
    topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="plan" if role_name == "planner" else "implement",
        specifications_cycle=1,
        working_dir=working_dir,
        planner=role if role_name == "planner" else other_planner,
        implementor=role if role_name == "implementor" else other_implementor,
    )
    runner.save_topic(topic_dir, topic)
    return topic


def allocate_session_attempt(topic_dir: Path, turn: runner.TurnName = "implement") -> runner.Attempt:
    cycle_dir = topic_dir / "cycle-01"
    cycle_dir.mkdir(exist_ok=True)
    return runner.allocate_attempt(cycle_dir, turn)


def run_role_session(
    topic_dir: Path,
    attempt: runner.Attempt,
    invocation: runner.Invocation,
    role_name: runner.RoleName = "implementor",
    bypass_permissions: bool = False,
) -> None:
    runner.run_session(
        topic_dir,
        runner.load_topic(topic_dir),
        role_name,
        PROMPT,
        attempt,
        bypass_permissions,
        invocation,
    )


def load_session_id(topic_dir: Path, role_name: runner.RoleName = "implementor") -> str | None:
    return getattr(runner.load_topic(topic_dir), role_name).session_id


def arrange_pi_session_file(topic_dir: Path, working_dir: Path, session_id: str) -> Path:
    sessions_dir = topic_dir / "pi-sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_path = sessions_dir / f"2026-01-01T00-00-00_{session_id}.jsonl"
    session_path.write_bytes(native_records("pi", session_id, working_dir, "succeeded"))
    return session_path


def build_expected_resume_arguments(cli: runner.CliName, session_id: str, topic_dir: Path) -> list[str]:
    match cli:
        case "agent" | "claude":
            return ["--resume", session_id]
        case "pi":
            session_path = topic_dir / "pi-sessions" / f"2026-01-01T00-00-00_{session_id}.jsonl"
            return ["--session", str(session_path)]
        case "codex":
            return ["resume", session_id]


def arrange_first_launch(cli: runner.CliName, first_failure: str) -> list[AgentOutcome]:
    if first_failure == "before_native_creation":
        return [AgentOutcome(exit_status=1, stdout=b"", creates_pi_session=False)]
    if cli == "agent":
        return [AgentOutcome(), AgentOutcome(exit_status=1, stdout=b"")]
    if cli == "pi":
        return [AgentOutcome(completion="failed", exit_status=0)]
    return [AgentOutcome(exit_status=1)]


def arrange_retry(cli: runner.CliName, first_failure: str) -> list[AgentOutcome]:
    if cli == "agent" and first_failure == "before_native_creation":
        return [AgentOutcome(), AgentOutcome()]
    if cli == "codex" and first_failure == "before_native_creation":
        return [AgentOutcome(codex_thread_id="codex-thread-2")]
    return [AgentOutcome()]


def arrange_expected_retry(
    cli: runner.CliName,
    first_failure: str,
    established_id: str | None,
    first_command: list[str],
    retry_command: list[str],
    second_attempt: runner.Attempt,
    topic_dir: Path,
) -> tuple[int, list[str], str]:
    """Predict the retry's request count, session arguments and saved ID."""
    if first_failure == "after_native_creation":
        return (
            1,
            build_expected_resume_arguments(cli, established_id, topic_dir),
            established_id,
        )
    match cli:
        case "agent":
            created_id = second_attempt.chat_stdout_path.read_text().strip()
            return 2, ["--resume", created_id], created_id
        case "pi" | "claude":
            reserved_id = read_option_value(retry_command, "--session-id")
            assert reserved_id != read_option_value(first_command, "--session-id")
            return 1, ["--session-id", reserved_id], reserved_id
        case "codex":
            return 1, ["--add-dir", str(topic_dir)], "codex-thread-2"


@pytest.mark.parametrize("cli", ["agent", "pi", "codex", "claude"])
@pytest.mark.parametrize("first_failure", ["before_native_creation", "after_native_creation"])
def test_failed_first_launch_keeps_only_a_resumable_session(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    cli: runner.CliName,
    first_failure: str,
) -> None:
    """Retry either starts afresh or resumes the exact natively evidenced session.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay arranged native records
       through the real cat, so the real stream pump and group cleanup stay in test)
    -> run_session (real: behaviour under test)
    -> select_native_session (real: create-chat, reservation or resume)
    -> run_process (real) -> spawn_process (substituted) -> cat (real)
    -> record_session_evidence (real) -> save_topic (real)
    -> confirm_native_success (real: exit status, identity and completion)
    -> run_session again for the retry.
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, cli)
    first_attempt = allocate_session_attempt(topic_dir)
    agents.queue(*arrange_first_launch(cli, first_failure))

    with active_session() as session:
        with pytest.raises(runner.RunnerError):
            run_role_session(topic_dir, first_attempt, session.invocation)

    first_request_count = len(agents.requests)
    established_id = load_session_id(topic_dir)
    assert (established_id is None) == (first_failure == "before_native_creation")

    agents.queue(*arrange_retry(cli, first_failure))
    second_attempt = allocate_session_attempt(topic_dir)
    with active_session() as session:
        run_role_session(topic_dir, second_attempt, session.invocation)

    retry_requests = agents.requests[first_request_count:]
    retry_command = retry_requests[-1].command
    expected_request_count, expected_retry_arguments, expected_session_id = arrange_expected_retry(
        cli,
        first_failure,
        established_id,
        agents.requests[0].command,
        retry_command,
        second_attempt,
        topic_dir,
    )
    assert len(retry_requests) == expected_request_count
    assert retry_command[-3:-1] == expected_retry_arguments
    assert load_session_id(topic_dir) == expected_session_id


def arrange_lost_session(
    cli: runner.CliName,
    loss: str,
    topic_dir: Path,
    working_dir: Path,
    established_id: str,
) -> list[AgentOutcome]:
    if cli == "pi" and loss == "resume_fails":
        return []
    if cli == "pi":
        arrange_pi_session_file(topic_dir, working_dir, established_id)
    if loss == "resume_fails":
        return [AgentOutcome(exit_status=1, stdout=b"")]
    other_dir = topic_dir / "other work"
    other_dir.mkdir()
    return [AgentOutcome(stdout=native_records(cli, "other-session", other_dir, "succeeded"))]


@pytest.mark.parametrize("cli", ["agent", "pi", "codex", "claude"])
@pytest.mark.parametrize("loss", ["resume_fails", "other_identity"])
def test_lost_established_session_is_reported_and_never_replaced(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    cli: runner.CliName,
    loss: str,
) -> None:
    """Keep a persisted session ID when its native session cannot be resumed.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay arranged native records
       through the real cat, so the real stream pump and group cleanup stay in test)
    -> run_session (real: behaviour under test)
    -> select_native_session (real: Pi file lookup or native resume)
    -> run_process (real) -> spawn_process (substituted) -> cat (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    established_id = f"{cli}-established"
    arrange_session_topic(topic_dir, working_dir, cli, session_id=established_id)
    outcomes = arrange_lost_session(cli, loss, topic_dir, working_dir, established_id)
    agents.queue(*outcomes)
    attempt = allocate_session_attempt(topic_dir)

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            run_role_session(topic_dir, attempt, session.invocation)

    message = str(raised.value)
    assert established_id in message
    assert "implementor" in message
    assert cli in message
    assert load_session_id(topic_dir) == established_id
    assert len(agents.requests) == len(outcomes)
    for child in agents.children:
        with pytest.raises(ProcessLookupError):
            os.killpg(child.pid, 0)


def test_replaced_pi_session_is_terminated_before_its_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Stop a Pi resume on its first record when Pi began another session.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay a FIFO through the real
       xargs and cat, so the launch stays live until the runner stops it)
    -> run_session (real: behaviour under test)
    -> find_pi_session_path (real: the established file exists)
    -> run_process (real) -> stream observer (real: rejects the replacement header)
    -> abort_process_group (real: terminate the live group before the reply).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "pi", session_id="pi-established")
    arrange_pi_session_file(topic_dir, working_dir, "pi-established")
    fifo_path = tmp_path / "pi-stream.fifo"
    os.mkfifo(fifo_path)
    agents.queue(AgentOutcome(hold_open_path=fifo_path))
    runner_finished = threading.Event()

    def write_replacement_and_hold() -> None:
        with fifo_path.open("wb") as fifo_file:
            fifo_file.write(native_records("pi", "pi-replacement", working_dir, "succeeded"))
            fifo_file.flush()
            assert runner_finished.wait(timeout=10)

    writer = BackgroundThread(write_replacement_and_hold)
    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            run_role_session(topic_dir, allocate_session_attempt(topic_dir), session.invocation)
    runner_finished.set()
    writer.join()

    assert "pi-established" in str(raised.value)
    assert load_session_id(topic_dir) == "pi-established"
    with pytest.raises(ProcessLookupError):
        os.killpg(agents.children[-1].pid, 0)


def test_cancelled_pi_start_saves_its_session_evidence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Save a started Pi session even when the turn is cancelled mid-launch.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: write the Pi session file and
       hold a live xargs and cat group open on a FIFO until the runner stops it)
    -> run_session (real: behaviour under test)
    -> run_process (real) -> stream pump (real: honours the recorded SIGTERM)
    -> abort_process_group (real: empty the live group)
    -> record_session_evidence (real: finds the Pi session file and saves its ID).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "pi")
    fifo_path = tmp_path / "pi-stream.fifo"
    os.mkfifo(fifo_path)
    agents.queue(AgentOutcome(hold_open_path=fifo_path))
    runner_finished = threading.Event()

    def cancel_while_held_open() -> None:
        with fifo_path.open("wb"):
            os.kill(os.getpid(), signal.SIGTERM)
            assert runner_finished.wait(timeout=10)

    canceller = BackgroundThread(cancel_while_held_open)
    with active_session() as session:
        with pytest.raises(runner.Cancelled):
            run_role_session(topic_dir, allocate_session_attempt(topic_dir), session.invocation)
    runner_finished.set()
    canceller.join()

    reserved_id = read_option_value(agents.requests[0].command, "--session-id")
    assert load_session_id(topic_dir) == reserved_id
    with pytest.raises(ProcessLookupError):
        os.killpg(agents.children[-1].pid, 0)


@pytest.mark.parametrize("cli", ["agent", "pi", "codex", "claude"])
@pytest.mark.parametrize("completion", ["failed", "absent"])
def test_zero_exit_without_native_success_fails(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    cli: runner.CliName,
    completion: str,
) -> None:
    """Never confirm a turn from exit status alone.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay arranged native records
       through the real cat, so the real stream pump and group cleanup stay in test)
    -> run_session (real: behaviour under test)
    -> run_process (real) -> spawn_process (substituted) -> cat (real)
    -> NativeStream (real: identity and completion) -> confirm_native_success (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    established_id = f"{cli}-established"
    if cli == "pi":
        arrange_pi_session_file(topic_dir, working_dir, established_id)
    arrange_session_topic(topic_dir, working_dir, cli, session_id=established_id)
    agents.queue(AgentOutcome(completion=completion, exit_status=0))
    attempt = allocate_session_attempt(topic_dir)

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            run_role_session(topic_dir, attempt, session.invocation)

    message = str(raised.value)
    assert established_id in message
    assert "exit status 0" in message
    assert str(attempt.stderr_path) in message
    assert load_session_id(topic_dir) == established_id


@pytest.mark.parametrize("chat_stdout", [None, b"", b"not-a-uuid\n", b"<uuid>\n<uuid>\n"])
def test_unusable_create_chat_output_names_the_helper_files(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    chat_stdout: bytes | None,
) -> None:
    """Refuse an agent session without one canonical create-chat UUID.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay arranged create-chat
       output through the real cat, so the real stream pump stays in test)
    -> run_session (real: behaviour under test)
    -> create_agent_chat (real) -> run_process (real) -> spawn_process (substituted)
    -> read_created_chat_id (real: validate the retained chat stdout).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "agent", role_name="planner")
    if chat_stdout is None:
        outcome = AgentOutcome(exit_status=1, stdout=b"")
    elif chat_stdout == b"<uuid>\n<uuid>\n":
        outcome = AgentOutcome(stdout=f"{uuid.uuid4()}\n{uuid.uuid4()}\n".encode())
    else:
        outcome = AgentOutcome(stdout=chat_stdout)
    agents.queue(outcome)
    attempt = allocate_session_attempt(topic_dir)

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            run_role_session(topic_dir, attempt, session.invocation, role_name="planner")

    message = str(raised.value)
    assert str(attempt.chat_stdout_path) in message
    assert str(attempt.chat_stderr_path) in message
    assert str(attempt.transcript_path) not in message
    assert len(agents.requests) == 1
    assert load_session_id(topic_dir, "planner") is None


def test_roles_keep_separate_sessions_across_reload(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Persist each role's own session ID and model independently.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay arranged native records
       through the real cat, so the real stream pump stays in test)
    -> run_session for the planner and then the implementor (real: behaviour under test).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="plan",
        specifications_cycle=1,
        working_dir=working_dir,
        planner=runner.Role(cli="claude", model="review-model"),
        implementor=runner.Role(cli="codex", model="implement-model"),
    )
    runner.save_topic(topic_dir, topic)
    agents.queue(AgentOutcome(), AgentOutcome(codex_thread_id="codex-thread-7"))

    with active_session() as session:
        run_role_session(
            topic_dir,
            allocate_session_attempt(topic_dir, "plan"),
            session.invocation,
            role_name="planner",
        )
    with active_session() as session:
        run_role_session(topic_dir, allocate_session_attempt(topic_dir), session.invocation)

    assert load_session_id(topic_dir, "planner") == read_option_value(agents.requests[0].command, "--session-id")
    assert load_session_id(topic_dir) == "codex-thread-7"
    assert "review-model" in agents.requests[0].command
    assert "implement-model" in agents.requests[1].command


def test_bypass_applies_only_to_the_call_it_was_passed_to(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Build each launch from the bypass flag of that invocation alone.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay arranged native records
       through the real cat, so the real stream pump stays in test)
    -> run_session with bypass, then without (real: behaviour under test)
    -> build_turn_command (real: launch permissions).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "claude", session_id="claude-established")
    agents.queue(AgentOutcome(), AgentOutcome())

    with active_session() as session:
        run_role_session(
            topic_dir,
            allocate_session_attempt(topic_dir),
            session.invocation,
            bypass_permissions=True,
        )
    with active_session() as session:
        run_role_session(topic_dir, allocate_session_attempt(topic_dir), session.invocation)

    assert "--permission-mode" in agents.requests[0].command
    assert "bypassPermissions" in agents.requests[0].command
    assert "--permission-mode" not in agents.requests[1].command
    assert "bypassPermissions" not in agents.requests[1].command


def test_pi_bypass_fails_before_spawning(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Refuse Pi bypass support before any external program starts.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: prove no child is launched)
    -> run_session (real: behaviour under test)
    -> check_bypass_supported (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "pi")

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            run_role_session(
                topic_dir,
                allocate_session_attempt(topic_dir),
                session.invocation,
                bypass_permissions=True,
            )

    assert "no native approval-bypass flag" in str(raised.value)
    assert agents.requests == []


def test_create_chat_id_is_retained_but_not_mirrored(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Keep create-chat stdout in its helper file without writing it live.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay a create-chat UUID and
       then a silent failed turn through the real cat)
    -> run_session (real: behaviour under test)
    -> create_agent_chat (real) -> run_process with mirror_stdout False (real)
    -> run_process for the turn (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "agent")
    agents.queue(AgentOutcome(), AgentOutcome(exit_status=1, stdout=b""))
    attempt = allocate_session_attempt(topic_dir)

    with active_session() as session:
        with pytest.raises(runner.RunnerError):
            run_role_session(topic_dir, attempt, session.invocation)
        live_stdout = session.live_stdout.getvalue()

    session_id = load_session_id(topic_dir)
    assert session_id is not None
    assert str(uuid.UUID(session_id)) == session_id
    assert attempt.chat_stdout_path.read_text().strip() == session_id
    assert live_stdout == b""


def test_codex_start_adopts_the_observed_thread_id(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Adopt the thread ID reported by a starting Codex launch.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay a starting Codex stream
       through the real cat)
    -> run_session (real: behaviour under test)
    -> run_process (real) -> NativeStream (real) -> record_session_evidence (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "codex")
    agents.queue(AgentOutcome(codex_thread_id="codex-thread-9"))

    with active_session() as session:
        run_role_session(topic_dir, allocate_session_attempt(topic_dir), session.invocation)

    assert load_session_id(topic_dir) == "codex-thread-9"
    assert "resume" not in agents.requests[0].command


def test_mismatched_identity_working_dir_fails_without_saving_a_session(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Reject a starting identity record whose working directory differs.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay a starting Claude
       identity record carrying another working directory through the real cat)
    -> run_session (real: behaviour under test)
    -> run_process (real) -> NativeStream (real) -> record_session_evidence (real:
       no evidence) -> confirm_native_success (real: mismatched identity).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "claude")
    other_dir = topic_dir / "other work"
    other_dir.mkdir()
    agents.queue(AgentOutcome(reports_working_dir=other_dir))
    manifest_path = topic_dir / "topic.json"
    manifest_before = manifest_path.read_bytes()
    attempt = allocate_session_attempt(topic_dir)

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            run_role_session(topic_dir, attempt, session.invocation)

    reserved_id = read_option_value(agents.requests[0].command, "--session-id")
    assert reserved_id in str(raised.value)
    assert load_session_id(topic_dir) is None
    assert manifest_path.read_bytes() == manifest_before


def test_duplicate_pi_session_files_are_refused_before_spawning(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Refuse ambiguous Pi session evidence instead of choosing one file.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: prove no child is launched)
    -> run_session (real: behaviour under test)
    -> find_pi_session_path (real: detect two matching session files).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    arrange_session_topic(topic_dir, working_dir, "pi", session_id="pi-established")
    arrange_pi_session_file(topic_dir, working_dir, "pi-established")
    duplicate_path = topic_dir / "pi-sessions" / "2026-01-02T00-00-00_pi-established.jsonl"
    duplicate_path.write_bytes(native_records("pi", "pi-established", working_dir, "succeeded"))

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            run_role_session(
                topic_dir,
                allocate_session_attempt(topic_dir),
                session.invocation,
            )

    assert "Found 2" in str(raised.value)
    assert "implementor" in str(raised.value)
    assert "pi" in str(raised.value)
    assert "pi-established" in str(raised.value)
    assert agents.requests == []
    assert load_session_id(topic_dir) == "pi-established"


def test_pi_success_without_file_stays_pending(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
) -> None:
    """A successful Pi stream without its session file cannot confirm the turn."""
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    plan_writes = ((cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME, "Implement the widget.\n"),)
    agents.queue(AgentOutcome(creates_pi_session=False, writes=plan_writes))

    first_status = runner.main(build_run_arguments(working_dir, planner_cli="pi"))

    saved = runner.load_topic(topic_dir)
    assert first_status == 1
    assert (saved.next_turn, saved.planner.session_id) == ("plan", None)
    assert agents.turns() == ["plan"]

    queue_successful_cycle(agents, cycle_dir)
    second_status = runner.main(["run", "--topic", "widget"])

    assert second_status == 0
    plan_requests = [req for req in agents.requests if req.handoff is not None and req.handoff["turn"] == "plan"]
    assert len(plan_requests) == 2
    assert "--session-id" in plan_requests[1].command


@pytest.mark.parametrize(
    ("cli", "scenario"),
    [
        ("claude", "expected ID without cwd"),
        ("agent", "wrong ID then expected ID without cwd"),
        ("claude", "wrong ID then complete matching init"),
        ("codex", "blank thread ID"),
        ("codex", "thread A then thread B"),
        ("pi", "message_end without message"),
        ("pi", "message_end with null message"),
    ],
)
def test_invalid_native_evidence_cannot_advance(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    cli: runner.CliName,
    scenario: str,
) -> None:
    """Reject incomplete, conflicting or malformed native events before advancing."""
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    plan_writes = ((cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME, "Implement the widget.\n"),)

    def build_records(command: list[str]) -> bytes:
        eid = (
            read_option_value(command, "--resume")
            if "--resume" in command
            else (read_option_value(command, "--session-id") if "--session-id" in command else "thread-a")
        )
        cwd = str(working_dir)
        ok = {"type": "result", "subtype": "success", "is_error": False}
        cases: dict[str, list[dict[str, object]]] = {
            "expected ID without cwd": [{"type": "system", "subtype": "init", "session_id": eid}, ok],
            "wrong ID then expected ID without cwd": [
                {"type": "system", "subtype": "init", "session_id": "wrong-id", "cwd": cwd},
                {"type": "system", "subtype": "init", "session_id": eid},
                ok,
            ],
            "wrong ID then complete matching init": [
                {"type": "system", "subtype": "init", "session_id": "wrong-id", "cwd": cwd},
                {"type": "system", "subtype": "init", "session_id": eid, "cwd": cwd},
                ok,
            ],
            "blank thread ID": [{"type": "thread.started", "thread_id": "   "}, {"type": "turn.completed"}],
            "thread A then thread B": [
                {"type": "thread.started", "thread_id": "thread-a"},
                {"type": "thread.started", "thread_id": "thread-b"},
                {"type": "turn.completed"},
            ],
            "message_end without message": [{"type": "session", "id": eid, "cwd": cwd}, {"type": "message_end"}],
            "message_end with null message": [
                {"type": "session", "id": eid, "cwd": cwd},
                {"type": "message_end", "message": None},
            ],
        }
        return "".join(json.dumps(item) + "\n" for item in cases[scenario]).encode("utf-8")

    if cli == "agent":
        agents.queue(AgentOutcome())
    agents.queue(AgentOutcome(stdout=build_records, writes=plan_writes))
    status = runner.main(build_run_arguments(working_dir, planner_cli=cli))
    stderr = capfd.readouterr().err
    assert status == 1 and "Traceback" not in stderr and cli in stderr and "planner" in stderr
    saved = runner.load_topic(topic_dir)
    assert saved.next_turn == "plan"
    if cli != "agent":
        assert saved.planner.session_id not in ("wrong-id", "thread-b", "   ")
    assert agents.turns() == ["plan"]


def arrange_turn_topic(
    topic_dir: Path,
    working_dir: Path,
    next_turn: runner.Progress,
    **fields: object,
) -> runner.Topic:
    planner_id = None if next_turn == "plan" else "rev-session"
    needs_implementor = next_turn in ("review", "accepted", "rejected") or fields.get("feedback_cycle") is not None
    implementor_id = "imp-session" if needs_implementor else None
    topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn=next_turn,
        specifications_cycle=1,
        working_dir=working_dir,
        planner=runner.Role("claude", "model-r", session_id=planner_id),
        implementor=runner.Role("claude", "model-i", session_id=implementor_id),
    )
    topic = replace(topic, **fields)
    runner.save_topic(topic_dir, topic)
    return topic


def write_cycle_files(cycle_dir: Path, *filenames: str) -> None:
    cycle_dir.mkdir(parents=True, exist_ok=True)
    for filename in filenames:
        (cycle_dir / filename).write_text('{"arranged": true}\n')


@pytest.mark.parametrize(
    "transcript",
    [
        None,
        b"",
        b"\n\n",
        b"{}\nnot json\n",
        b"NaN\n",
        b'{"a": Infinity}\n',
        "{}".encode("utf-16-le"),
        "{}".encode("utf-16"),
        b"\xef\xbb\xbf{}\n",
        b"\xff{}\n",
    ],
)
def test_invalid_implementation_transcript_fails(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    transcript: bytes | None,
) -> None:
    """Refuse a confirmed implement transcript that is missing or not strict JSONL.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: prove no child is launched)
    -> execute_turn (real: behaviour under test)
    -> check_turn_inputs (real) -> validate_jsonl (real: reject the transcript).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    write_cycle_files(cycle_dir, "SPECIFICATIONS.md", "IMPLEMENTOR_PROMPT.md")
    arrange_turn_topic(
        topic_dir,
        working_dir,
        "review",
        specifications_cycle=1,
        implementation_attempt=1,
    )
    attempt = runner.Attempt(cycle_dir, "implement", 1)
    if transcript is not None:
        attempt.transcript_path.write_bytes(transcript)
    manifest_before = runner.derive_manifest_path(topic_dir).read_bytes()

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert str(attempt.transcript_path) in str(raised.value)
    assert agents.requests == []
    assert not list(cycle_dir.glob("review-*"))
    assert runner.derive_manifest_path(topic_dir).read_bytes() == manifest_before


IMPLEMENT_TRANSCRIPT = b'{"type": "arranged"}\n[1, 2]\n"text"\nnull\n'


def arrange_review_cycle(topic_dir: Path, working_dir: Path) -> Path:
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    write_cycle_files(cycle_dir, "SPECIFICATIONS.md", "IMPLEMENTOR_PROMPT.md", "FEEDBACK.md")
    (cycle_dir / "implement-01.jsonl").write_bytes(IMPLEMENT_TRANSCRIPT)
    (cycle_dir / "implement-01.stderr.txt").write_bytes(b"")
    arrange_turn_topic(topic_dir, working_dir, "review", implementation_attempt=1)
    return cycle_dir


def build_expected_evidence(cycle_dir: Path, number: int, *, confirmed: bool, stderr: bool) -> dict[str, object]:
    return {
        "number": number,
        "outcome": "confirmed" if confirmed else "unconfirmed",
        "transcript_path": str(cycle_dir / f"implement-{number:02d}.jsonl"),
        "stderr_path": (str(cycle_dir / f"implement-{number:02d}.stderr.txt") if stderr else None),
    }


@pytest.mark.parametrize(
    "verdict_text",
    [
        None,
        "{",
        "[]",
        "NaN",
        '{"verdict":"maybe"}',
        '{"verdict":true}',
        '{"verdict":"reject","extra":1}',
        '{"verdict":"accept","verdict":"reject"}',
    ],
)
def test_invalid_verdict_fails_naming_its_path(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    verdict_text: str | None,
) -> None:
    """Refuse anything but the one exact accept or reject verdict record.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay the arranged feedback and
       verdict through the real cat)
    -> execute_turn (real: behaviour under test)
    -> run_session (real) -> validate_turn_outputs (real) -> read_verdict (real: reject
       the verdict while the feedback itself is accepted).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = arrange_review_cycle(topic_dir, working_dir)
    verdict_path = cycle_dir / "verdict.json"
    writes = [(cycle_dir / "FEEDBACK.md", "Fix X.\n")]
    if verdict_text is not None:
        writes.append((verdict_path, verdict_text))
    agents.queue(AgentOutcome(writes=tuple(writes)))

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert str(verdict_path) in str(raised.value)


@pytest.mark.parametrize("verdict", ["accept", "reject"])
def test_review_handoff_sent_names_exact_inputs_and_attempt_evidence(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    verdict: str,
) -> None:
    """Send the planner one handoff naming this cycle's inputs and implement evidence.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay the arranged verdict and
       feedback through the real cat)
    -> execute_turn (real: behaviour under test)
    -> check_turn_inputs (real) -> remove_stale_outputs (real) -> allocate_attempt (real)
    -> write_handoff (real: handoff under test) -> run_session (real)
    -> validate_turn_outputs (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_01_dir = runner.derive_cycle_dir(topic_dir, 1)
    write_cycle_files(cycle_01_dir, "SPECIFICATIONS.md", "IMPLEMENTOR_PROMPT.md", "FEEDBACK.md")
    cycle_02_dir = runner.derive_cycle_dir(topic_dir, 2)
    write_cycle_files(cycle_02_dir, "FEEDBACK.md", "verdict.json")
    (cycle_02_dir / "implement-01.jsonl").write_bytes(IMPLEMENT_TRANSCRIPT)
    (cycle_02_dir / "implement-01.stderr.txt").write_text("warn\n")
    (cycle_02_dir / "implement-02.jsonl").write_bytes(IMPLEMENT_TRANSCRIPT)
    (cycle_02_dir / "implement-03.jsonl").write_bytes(IMPLEMENT_TRANSCRIPT)
    (cycle_02_dir / "implement-03.stderr.txt").write_text("warn\n")
    decoy_dir = runner.derive_cycle_dir(topic_dir, 3)
    write_cycle_files(decoy_dir, "SPECIFICATIONS.md", "FEEDBACK.md")
    arrange_turn_topic(
        topic_dir,
        working_dir,
        "review",
        current_cycle=2,
        specifications_cycle=1,
        feedback_cycle=1,
        implementation_attempt=3,
    )
    agents.queue(
        AgentOutcome(
            writes=(
                (cycle_02_dir / "FEEDBACK.md", "Fix X.\n"),
                (cycle_02_dir / "verdict.json", f'{{"verdict": "{verdict}"}}'),
            )
        )
    )

    with active_session() as session:
        result = runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert agents.requests[-1].handoff == {
        "turn": "review",
        "cycle": 2,
        "working_dir": str(working_dir),
        "read_paths": {
            "specifications_path": str(cycle_01_dir / "SPECIFICATIONS.md"),
            "previous_feedback_path": str(cycle_01_dir / "FEEDBACK.md"),
        },
        "implementation_attempts": [
            build_expected_evidence(cycle_02_dir, 1, confirmed=False, stderr=True),
            build_expected_evidence(cycle_02_dir, 2, confirmed=False, stderr=False),
            build_expected_evidence(cycle_02_dir, 3, confirmed=True, stderr=True),
        ],
        "write_paths": {
            "feedback_path": str(cycle_02_dir / "FEEDBACK.md"),
            "verdict_path": str(cycle_02_dir / "verdict.json"),
        },
    }
    assert f"Also read {cycle_01_dir / 'FEEDBACK.md'} and verify every issue in it independently." in agents.requests[-1].command[-1]
    assert result.verdict == verdict
    assert result.attempt.number == 1
    assert str(cycle_01_dir / "SPECIFICATIONS.md") in agents.requests[-1].command[-1]
    assert str(cycle_02_dir / "FEEDBACK.md") in agents.requests[-1].command[-1]
    assert str(cycle_02_dir / "verdict.json") in agents.requests[-1].command[-1]
    assert len(agents.requests) == 1
    assert (cycle_02_dir / "FEEDBACK.md").read_text() == "Fix X.\n"


def test_implement_handoff_names_the_applicable_brief_after_a_newer_brief(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Follow the newest brief rather than an earlier one or a directory listing.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay a successful implement
       turn through the real cat)
    -> execute_turn (real: behaviour under test)
    -> check_turn_inputs (real) -> write_handoff (real: handoff under test)
    -> run_session (real) -> validate_turn_outputs (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    for cycle_number in (1, 3):
        write_cycle_files(
            runner.derive_cycle_dir(topic_dir, cycle_number),
            "SPECIFICATIONS.md",
            "IMPLEMENTOR_PROMPT.md",
        )
    arrange_turn_topic(topic_dir, working_dir, "implement", current_cycle=3, specifications_cycle=3)
    agents.queue(AgentOutcome())

    with active_session() as session:
        result = runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    cycle_03_dir = runner.derive_cycle_dir(topic_dir, 3)
    handoff = agents.requests[-1].handoff
    assert handoff["read_paths"] == {
        "implementor_prompt_path": str(cycle_03_dir / "IMPLEMENTOR_PROMPT.md"),
    }
    assert handoff["write_paths"] == {}
    assert "implementation_attempts" not in handoff
    assert f"Read {cycle_03_dir / 'IMPLEMENTOR_PROMPT.md'}." in agents.requests[-1].command[-1]
    assert str(result.attempt.handoff_path) not in agents.requests[-1].command[-1]
    assert json.loads(result.attempt.handoff_path.read_text()) == handoff


@pytest.mark.parametrize("input_state", ["missing", "blank"])
@pytest.mark.parametrize(
    "next_turn, omitted_filename, feedback_cycle",
    [
        ("plan", "SPECIFICATIONS.md", None),
        ("implement", "IMPLEMENTOR_PROMPT.md", None),
        ("review", "SPECIFICATIONS.md", None),
        ("implement", "FEEDBACK.md", 1),
        ("review", "SPECIFICATIONS.md", 1),
        ("review", "FEEDBACK.md", 1),
    ],
)
def test_missing_or_blank_turn_input_fails_before_spawning(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    input_state: str,
    next_turn: runner.Progress,
    omitted_filename: str,
    feedback_cycle: int | None,
) -> None:
    """Refuse a turn whose resolved input is unusable before anything is launched.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: prove no child is launched)
    -> execute_turn (real: behaviour under test)
    -> check_turn_inputs (real) -> require_non_blank_file (real: reject the input).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    current_cycle = 2 if feedback_cycle is not None else 1
    cycle_dir = runner.derive_cycle_dir(topic_dir, current_cycle)
    specifications_dir = runner.derive_cycle_dir(topic_dir, 1)
    write_cycle_files(specifications_dir, "SPECIFICATIONS.md", "IMPLEMENTOR_PROMPT.md", "FEEDBACK.md")
    cycle_dir.mkdir(parents=True, exist_ok=True)
    implementation_attempt = None
    if next_turn == "review":
        implementation_attempt = 1
        confirmed = runner.Attempt(cycle_dir, "implement", 1)
        confirmed.transcript_path.write_text('{"ok": true}\n')
        confirmed.stderr_path.write_text("stderr\n")
    omitted_path = specifications_dir / omitted_filename
    if input_state == "blank":
        omitted_path.write_text("  \n")
    else:
        omitted_path.unlink()
    arrange_turn_topic(
        topic_dir,
        working_dir,
        next_turn,
        current_cycle=current_cycle,
        feedback_cycle=feedback_cycle,
        implementation_attempt=implementation_attempt,
    )
    manifest_before = runner.derive_manifest_path(topic_dir).read_bytes()

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert str(omitted_path) in str(raised.value)
    assert agents.requests == []
    assert not list(cycle_dir.glob(f"{next_turn}-01.*"))
    assert runner.derive_manifest_path(topic_dir).read_bytes() == manifest_before


@pytest.mark.parametrize(
    "next_turn, stale_filenames",
    [
        ("plan", ("IMPLEMENTOR_PROMPT.md",)),
        ("review", ("FEEDBACK.md", "verdict.json")),
    ],
)
def test_stale_outputs_alone_cannot_pass_a_retry(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    next_turn: runner.Progress,
    stale_filenames: tuple[str, ...],
) -> None:
    """Require this attempt's outputs, never an earlier attempt's leftovers.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay an agent that writes
       nothing through the real cat)
    -> execute_turn (real: behaviour under test)
    -> check_turn_inputs (real) -> remove_stale_outputs (real) -> allocate_attempt (real)
    -> run_session (real) -> validate_turn_outputs (real: report the missing output).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    write_cycle_files(cycle_dir, "SPECIFICATIONS.md", "IMPLEMENTOR_PROMPT.md", "FEEDBACK.md")
    if next_turn == "review":
        (cycle_dir / "implement-01.jsonl").write_bytes(IMPLEMENT_TRANSCRIPT)
        (cycle_dir / "implement-01.stderr.txt").write_bytes(b"")
    for stale_filename in stale_filenames:
        (cycle_dir / stale_filename).write_text('{"stale": true}\n')
    (cycle_dir / f"{next_turn}-01.jsonl").write_bytes(IMPLEMENT_TRANSCRIPT)
    arrange_turn_topic(
        topic_dir,
        working_dir,
        next_turn,
        implementation_attempt=1 if next_turn == "review" else None,
    )
    agents.queue(AgentOutcome())

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert (cycle_dir / f"{next_turn}-02.handoff.json").exists()
    reported_paths = [path for path in stale_filenames if str(cycle_dir / path) in str(raised.value)]
    assert reported_paths == [stale_filenames[0]]
    for stale_filename in stale_filenames:
        assert not (cycle_dir / stale_filename).exists()
    assert len(agents.requests) == 1


@pytest.mark.parametrize("verdict", ["accept", "reject"])
def test_feedback_is_required_for_both_verdicts(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    verdict: str,
) -> None:
    """Refuse a review that writes a verdict but no feedback.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay the arranged verdict
       through the real cat)
    -> execute_turn (real: behaviour under test)
    -> run_session (real) -> validate_turn_outputs (real) -> require_non_blank_file
       (real: reject the missing feedback before the verdict is read).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = arrange_review_cycle(topic_dir, working_dir)
    agents.queue(AgentOutcome(writes=((cycle_dir / "verdict.json", f'{{"verdict": "{verdict}"}}'),)))

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert str(cycle_dir / "FEEDBACK.md") in str(raised.value)


@pytest.mark.parametrize("content", [b"", b" \t\n", "\u00a0\u2003".encode("utf-8"), b"\xff"])
def test_unreadable_feedback_cannot_accept(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
    content: bytes,
) -> None:
    """Reject blank, Unicode-whitespace or invalid-UTF-8 feedback before accepting."""
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = arrange_review_cycle(topic_dir, working_dir)
    feedback_path = cycle_dir / runner.FEEDBACK_FILENAME
    agents.queue(
        AgentOutcome(
            writes=(
                (feedback_path, content),
                (cycle_dir / runner.VERDICT_FILENAME, '{"verdict": "accept"}'),
            )
        )
    )

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert str(feedback_path) in str(raised.value)
    assert runner.load_topic(topic_dir).next_turn == "review"


def test_review_requires_confirmed_stderr(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Refuse to start review when the confirmed implementation stderr file is missing."""
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = arrange_review_cycle(topic_dir, working_dir)
    confirmed_stderr_path = runner.Attempt(cycle_dir, "implement", 1).stderr_path
    confirmed_stderr_path.unlink()
    before = snapshot_files(topic_dir)

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert str(confirmed_stderr_path) in str(raised.value)
    assert snapshot_files(topic_dir) == before
    assert not agents.requests


def test_validate_jsonl_scales_with_record_size_not_transcript_size(
    tmp_path: Path,
) -> None:
    """Validate JSONL incrementally so peak memory does not scale with line count."""
    record_line = json.dumps({"payload": "a" * 512}) + "\n"
    peaks: list[int] = []
    for line_count in (200, 4000):
        transcript_path = tmp_path / f"transcript-{line_count}.jsonl"
        with transcript_path.open("w", encoding="utf-8") as handle:
            for _ in range(line_count):
                handle.write(record_line)
        tracemalloc.start()
        try:
            runner.validate_jsonl(transcript_path)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        peaks.append(peak)

    assert peaks[1] < peaks[0] * 4

    bad_path = tmp_path / "transcript-4000.jsonl"
    with bad_path.open("a", encoding="utf-8") as handle:
        handle.write("{not valid\n")
    with pytest.raises(runner.RunnerError, match=str(bad_path)):
        runner.validate_jsonl(bad_path)


def test_native_failure_fails_even_when_outputs_are_valid(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Never accept a turn whose native completion record reports failure.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay a failed completion with
       exit status 0 through the real cat)
    -> execute_turn (real: behaviour under test)
    -> run_session (real) -> run_process (real) -> NativeStream (real)
    -> confirm_native_success (real: fail before the valid transcript is validated).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    write_cycle_files(cycle_dir, "SPECIFICATIONS.md", "IMPLEMENTOR_PROMPT.md")
    arrange_turn_topic(topic_dir, working_dir, "implement")
    agents.queue(AgentOutcome(completion="failed", exit_status=0))

    with active_session() as session:
        with pytest.raises(runner.RunnerError) as raised:
            runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    assert "completion failed" in str(raised.value)
    runner.validate_jsonl(cycle_dir / "implement-01.jsonl")


def test_plan_handoff_asks_only_for_the_implementor_prompt(
    monkeypatch: pytest.MonkeyPatch,
    topic_dir: Path,
    working_dir: Path,
) -> None:
    """Send the planner a plan handoff that reads the brief and writes one prompt.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay the arranged implementor
       prompt through the real cat)
    -> execute_turn (real: behaviour under test)
    -> check_turn_inputs (real) -> write_handoff (real: handoff under test)
    -> run_session (real) -> validate_turn_outputs (real).
    """
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    write_cycle_files(cycle_dir, "SPECIFICATIONS.md")
    arrange_turn_topic(topic_dir, working_dir, "plan")
    agents.queue(AgentOutcome(writes=((cycle_dir / "IMPLEMENTOR_PROMPT.md", "Implement the fix.\n"),)))

    with active_session() as session:
        result = runner.execute_turn(topic_dir, runner.load_topic(topic_dir), False, session.invocation)

    handoff = agents.requests[-1].handoff
    assert handoff["read_paths"] == {"specifications_path": str(cycle_dir / "SPECIFICATIONS.md")}
    assert handoff["write_paths"] == {"implementor_prompt_path": str(cycle_dir / "IMPLEMENTOR_PROMPT.md")}
    assert "implementation_attempts" not in handoff
    assert result.verdict is None
    assert (cycle_dir / "IMPLEMENTOR_PROMPT.md").read_text() == "Implement the fix.\n"
    assert len(agents.requests) == 1


def create_prepared_topic(root_dir: Path) -> Path:
    assert runner.main(["prepare", "--topic", "widget"]) == 0
    topic_dir = runner.derive_topic_dir(root_dir, "widget")
    specifications_path = runner.derive_cycle_dir(topic_dir, 1) / runner.SPECIFICATIONS_FILENAME
    specifications_path.write_text("# Review the widget\nImplement it carefully.\n")
    return topic_dir


def build_run_arguments(
    working_dir: Path | None,
    *,
    planner_cli: str = "claude",
    planner_model: str = "review-model",
    implementor_cli: str = "claude",
    implementor_model: str = "implement-model",
    planner_bypass: bool = False,
    implementor_bypass: bool = False,
    max_cycles: int | str | None = None,
) -> list[str]:
    arguments = ["run", "--topic", "widget"]
    if max_cycles is not None:
        arguments += ["--max-cycles", str(max_cycles)]
    if working_dir is not None:
        arguments += ["--working-dir", str(working_dir)]
    arguments += [
        "--planner-cli",
        planner_cli,
        "--planner-model",
        planner_model,
        "--implementor-cli",
        implementor_cli,
        "--implementor-model",
        implementor_model,
    ]
    if planner_bypass:
        arguments.append("--planner-bypass-permissions")
    if implementor_bypass:
        arguments.append("--implementor-bypass-permissions")
    return arguments


def queue_successful_continuation(agents: ExternalAgents, cycle_dir: Path, verdict: str = "accept") -> None:
    agents.queue(
        AgentOutcome(),
        AgentOutcome(
            writes=(
                (cycle_dir / runner.FEEDBACK_FILENAME, "The checks pass.\n"),
                (cycle_dir / runner.VERDICT_FILENAME, f'{{"verdict": "{verdict}"}}'),
            )
        ),
    )


def queue_successful_cycle(agents: ExternalAgents, cycle_dir: Path, verdict: str = "accept") -> None:
    agents.queue(
        AgentOutcome(
            writes=(
                (
                    cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME,
                    "Implement the widget.\n",
                ),
            )
        )
    )
    queue_successful_continuation(agents, cycle_dir, verdict)


def queue_cycles(agents: ExternalAgents, topic_dir: Path, decisions: list[str]) -> list[Path]:
    cycle_dirs = [runner.derive_cycle_dir(topic_dir, number) for number in range(1, len(decisions) + 1)]
    queue_successful_cycle(agents, cycle_dirs[0], verdict=decisions[0])
    for cycle_dir, decision in zip(cycle_dirs[1:], decisions[1:]):
        queue_successful_continuation(agents, cycle_dir, verdict=decision)
    return cycle_dirs


def snapshot_attempt_files(cycle_dir: Path) -> dict[str, bytes]:
    return {
        file_path.name: file_path.read_bytes()
        for file_path in cycle_dir.iterdir()
        if file_path.is_file() and file_path.name.startswith(("plan-", "implement-", "review-"))
    }


def assert_attempt_files_unchanged(cycle_dir: Path, snapshot: dict[str, bytes]) -> None:
    for filename, content in snapshot.items():
        assert (cycle_dir / filename).read_bytes() == content


def assert_cycle_artefacts_complete(cycle_dir: Path) -> None:
    for turn in ("plan", "implement", "review"):
        attempt = runner.Attempt(cycle_dir, turn, 1)
        assert attempt.transcript_path.is_file()
        assert attempt.stderr_path.is_file()
        assert attempt.handoff_path.is_file()
    plan_attempt = runner.Attempt(cycle_dir, "plan", 1)
    assert plan_attempt.chat_stdout_path.is_file()
    assert plan_attempt.chat_stderr_path.is_file()
    assert (cycle_dir / runner.FEEDBACK_FILENAME).is_file()
    assert (cycle_dir / runner.VERDICT_FILENAME).is_file()


def find_requests_with_turn(agents: ExternalAgents, turn: str, cycle: int | None = None) -> list[AgentRequest]:
    return [
        request
        for request in agents.requests
        if request.handoff is not None
        and request.handoff["turn"] == turn
        and (cycle is None or request.handoff["cycle"] == cycle)
    ]


def find_request_with_turn(agents: ExternalAgents, turn: str, cycle: int | None = None) -> AgentRequest:
    return find_requests_with_turn(agents, turn, cycle)[0]


def arrange_text_pipe(disconnected: bool) -> tuple[io.TextIOWrapper, int | None]:
    read_fd, write_fd = os.pipe()
    if disconnected:
        os.close(read_fd)
        read_fd = None
    return io.TextIOWrapper(os.fdopen(write_fd, "wb"), encoding="utf-8"), read_fd


def finish_text_pipe(wrapper: io.TextIOWrapper, read_fd: int | None) -> bytes:
    wrapper.close()
    if read_fd is None:
        return b""
    chunks = []
    while chunk := os.read(read_fd, 65536):
        chunks.append(chunk)
    os.close(read_fd)
    return b"".join(chunks)


class CapturedBinaryStdout:
    """Point sys.stdout at a real pipe so a helper can observe mirrored JSONL."""

    def __init__(self) -> None:
        self.read_fd, write_fd = os.pipe()
        self._original_stdout = sys.stdout
        self._wrapper = io.TextIOWrapper(os.fdopen(write_fd, "wb"), encoding="utf-8")
        sys.stdout = self._wrapper

    def restore(self) -> bytes:
        sys.stdout = self._original_stdout
        return finish_text_pipe(self._wrapper, self.read_fd)


def test_run_without_a_topic_refuses_before_creating_the_cycles_directory(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))

    status = runner.main(build_run_arguments(working_dir))

    assert status == 1
    assert "prepare" in capfd.readouterr().err
    assert not (root_dir / ".cycles").exists()


@pytest.mark.parametrize(
    "failure",
    [
        "working dir omitted",
        "working dir missing",
        "invalid cli",
        "blank model",
        "planner pi bypass",
        "implementor pi bypass",
        "missing brief",
        "blank brief",
    ],
)
def test_first_use_refusals_pin_nothing_and_a_corrected_command_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    """Refuse an incomplete first use before pinning or launching anything.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: prove no child is launched)
    -> main (real: behaviour under test) -> run_run_command (real)
    -> pin_configuration (real: validate working dir, CLIs, models and bypasses)
    -> check_turn_inputs (real: report a missing or blank first brief)
    -> ExternalAgents again for the corrected command (substituted for spawn_process:
       replay arranged native records through the real cat).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    specifications_path = cycle_dir / runner.SPECIFICATIONS_FILENAME
    if failure == "missing brief":
        specifications_path.unlink()
    if failure == "blank brief":
        specifications_path.write_text("  \n")
    arguments = build_run_arguments(working_dir)
    corrected_arguments = list(arguments)
    match failure:
        case "working dir omitted":
            arguments = build_run_arguments(None)
        case "working dir missing":
            arguments = build_run_arguments(root_dir / "missing work tree")
        case "invalid cli":
            arguments = build_run_arguments(working_dir, planner_cli="unknown")
        case "blank model":
            arguments = build_run_arguments(working_dir, planner_model="   ")
        case "planner pi bypass":
            arguments = build_run_arguments(working_dir, planner_cli="pi", planner_bypass=True)
            corrected_arguments = build_run_arguments(working_dir, planner_cli="pi")
        case "implementor pi bypass":
            arguments = build_run_arguments(working_dir, implementor_cli="pi", implementor_bypass=True)
            corrected_arguments = build_run_arguments(working_dir, implementor_cli="pi")
    agents = ExternalAgents(monkeypatch, topic_dir)

    first_status = runner.main(arguments)

    first_stderr = capfd.readouterr().err
    assert first_status == 1
    assert "configuration not pinned" in first_stderr
    assert len(first_stderr.splitlines()) == 1
    assert agents.requests == []
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.working_dir is None
    assert loaded_topic.planner is None
    assert loaded_topic.implementor is None

    if failure in ("missing brief", "blank brief"):
        specifications_path.write_text("# Corrected brief\n")
    queue_successful_cycle(agents, cycle_dir)

    corrected_status = runner.main(corrected_arguments)

    assert corrected_status == 0
    assert agents.turns() == ["plan", "implement", "review"]


def test_first_launch_pins_configuration_and_a_bare_rerun_resumes_it(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Pin configuration once, then refuse changes and resume a bare rerun.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay each arranged turn and
       fail the first plan after writing a valid-looking implementor prompt)
    -> main with every configuration option and a planner bypass (real: first use)
    -> pin_configuration (real: one save) -> run_cycle (real) -> execute_turn (real)
    -> main again with configuration options (real: launch nothing)
    -> main with a bare rerun (real: reuse the pinned configuration without bypass).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    manifest_path = runner.derive_manifest_path(topic_dir)
    agents = ExternalAgents(monkeypatch, topic_dir)
    agents.queue(
        AgentOutcome(
            writes=(
                (
                    cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME,
                    "Stale but valid-looking instructions.\n",
                ),
            ),
            completion="failed",
        )
    )

    first_status = runner.main(build_run_arguments(working_dir, planner_bypass=True))

    assert first_status == 1
    capfd.readouterr()
    first_plan_request = find_request_with_turn(agents, "plan")
    assert "--permission-mode" in first_plan_request.command
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.working_dir == working_dir
    assert loaded_topic.planner.cli == "claude"
    assert loaded_topic.planner.model == "review-model"
    assert loaded_topic.planner.session_id is not None
    assert loaded_topic.implementor.cli == "claude"
    assert loaded_topic.implementor.model == "implement-model"
    assert loaded_topic.next_turn == "plan"
    manifest_text = manifest_path.read_text()
    assert "bypass" not in manifest_text.lower()

    requests_before_refusal = len(agents.requests)
    refused_status = runner.main(build_run_arguments(working_dir, planner_model="another-model"))

    refused_stderr = capfd.readouterr().err
    assert refused_status == 1
    assert str(working_dir) in refused_stderr
    assert "review-model" in refused_stderr
    assert "implement-model" in refused_stderr
    assert len(agents.requests) == requests_before_refusal

    queue_successful_cycle(agents, cycle_dir)
    resumed_status = runner.main(["run", "--topic", "widget"])

    assert resumed_status == 0
    assert agents.turns() == ["plan", "plan", "implement", "review"]
    for request in agents.requests[requests_before_refusal:]:
        assert "--permission-mode" not in request.command
        assert "bypassPermissions" not in request.command
    retry_plan_request = agents.requests[requests_before_refusal]
    assert read_option_value(retry_plan_request.command, "--model") == "review-model"
    assert read_option_value(retry_plan_request.command, "--resume") == loaded_topic.planner.session_id
    assert "bypass" not in manifest_path.read_text().lower()


@pytest.mark.parametrize("interrupted", ["plan", "implement", "review"])
def test_restart_repeats_only_unconfirmed_work(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    interrupted: str,
) -> None:
    """Repeat only the unconfirmed turn and keep every earlier attempt file.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay successful turns, then a
       failed native completion on the chosen turn)
    -> main with the full first-use arguments (real: pin configuration, then run)
    -> run_cycle (real) -> execute_turn (real) -> run_session (real)
    -> main with a bare rerun (real: resume the established sessions).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    successful_plan = AgentOutcome(
        writes=(
            (
                cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME,
                "Implement the widget.\n",
            ),
        )
    )
    accepting_review_writes = (
        (cycle_dir / runner.FEEDBACK_FILENAME, "The checks pass.\n"),
        (cycle_dir / runner.VERDICT_FILENAME, '{"verdict": "accept"}'),
    )
    match interrupted:
        case "plan":
            agents.queue(AgentOutcome(completion="failed"))
            rerun_outcomes = [
                successful_plan,
                AgentOutcome(),
                AgentOutcome(writes=accepting_review_writes),
            ]
        case "implement":
            agents.queue(successful_plan, AgentOutcome(completion="failed"))
            rerun_outcomes = [
                AgentOutcome(),
                AgentOutcome(writes=accepting_review_writes),
            ]
        case "review":
            agents.queue(
                successful_plan,
                AgentOutcome(),
                AgentOutcome(completion="failed", writes=accepting_review_writes),
            )
            rerun_outcomes = [AgentOutcome(writes=accepting_review_writes)]

    first_status = runner.main(build_run_arguments(working_dir))

    assert first_status == 1
    capfd.readouterr()
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.next_turn == interrupted
    attempt_snapshot = snapshot_attempt_files(cycle_dir)
    first_request_count = len(agents.requests)

    agents.queue(*rerun_outcomes)
    second_status = runner.main(["run", "--topic", "widget"])

    assert second_status == 0
    expected_turns = {
        "plan": ["plan", "plan", "implement", "review"],
        "implement": ["plan", "implement", "implement", "review"],
        "review": ["plan", "implement", "review", "review"],
    }[interrupted]
    assert agents.turns() == expected_turns
    assert_attempt_files_unchanged(cycle_dir, attempt_snapshot)
    role_name = runner.TURN_ROLES[interrupted]
    established_session_id = getattr(loaded_topic, role_name).session_id
    assert established_session_id is not None
    retry_request = agents.requests[first_request_count]
    assert read_option_value(retry_request.command, "--resume") == established_session_id
    assert "--session-id" not in retry_request.command


def test_valid_looking_outputs_with_pending_progress_are_replaced_by_the_retry(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Never infer completion from a valid-looking file left by a failed attempt.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay a plan stream without a
       completion record after writing a valid-looking implementor prompt)
    -> main (real: pin configuration and run) -> run_cycle (real)
    -> execute_turn (real) -> confirm_native_success (real: missing completion)
    -> main with a bare rerun (real: allocate the next plan attempt and replace the
       prompt output).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    implementor_prompt_path = cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME
    agents = ExternalAgents(monkeypatch, topic_dir)
    agents.queue(
        AgentOutcome(
            writes=((implementor_prompt_path, "Stale instructions.\n"),),
            completion="absent",
        )
    )

    first_status = runner.main(build_run_arguments(working_dir))

    assert first_status == 1
    capfd.readouterr()
    assert runner.load_topic(topic_dir).next_turn == "plan"
    assert implementor_prompt_path.read_text() == "Stale instructions.\n"

    agents.queue(
        AgentOutcome(writes=((implementor_prompt_path, "Fresh instructions.\n"),)),
        AgentOutcome(),
        AgentOutcome(
            writes=(
                (cycle_dir / runner.FEEDBACK_FILENAME, "The checks pass.\n"),
                (cycle_dir / runner.VERDICT_FILENAME, '{"verdict": "accept"}'),
            )
        ),
    )
    second_status = runner.main(["run", "--topic", "widget"])

    assert second_status == 0
    assert agents.turns() == ["plan", "plan", "implement", "review"]
    assert implementor_prompt_path.read_text() == "Fresh instructions.\n"
    assert (cycle_dir / "plan-02.handoff.json").is_file()
    assert (cycle_dir / "plan-01.handoff.json").is_file()


def test_pi_failed_reply_with_zero_exit_leaves_its_turn_pending(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Treat Pi's unsuccessful reply as a failed turn even though it exits zero.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay Pi's failed reply and the
       session file through the real cat)
    -> main (real: pin configuration and run) -> run_cycle (real)
    -> execute_turn (real) -> run_session (real) -> confirm_native_success (real).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    agents.queue(
        AgentOutcome(
            writes=(
                (
                    cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME,
                    "This reply failed.\n",
                ),
            ),
            completion="failed",
            exit_status=0,
        )
    )

    first_status = runner.main(build_run_arguments(working_dir, planner_cli="pi"))

    first_stderr = capfd.readouterr().err
    assert first_status == 1
    assert "completion failed" in first_stderr
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.next_turn == "plan"
    assert loaded_topic.implementation_attempt is None
    assert agents.turns() == ["plan"]
    assert not list(cycle_dir.glob("implement-*"))
    assert (cycle_dir / "plan-01.jsonl").read_bytes() == native_records(
        "pi",
        loaded_topic.planner.session_id,
        working_dir,
        "failed",
    )


@pytest.mark.parametrize("active", ["planner create-chat", "implement turn"])
def test_cancelled_child_is_emptied_and_the_rerun_retries_correctly(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    active: str,
) -> None:
    """Cancel a live helper or turn group, retain its files and retry cleanly.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: hold a FIFO open through the
       real xargs and cat group; the helper signals once cat reads the FIFO)
    -> main (real: pin configuration, then run) -> run_cycle (real)
    -> execute_turn (real) -> run_session (real: create-chat or implement launch)
    -> run_process (real: pump sees the recorded SIGTERM)
    -> abort_process_group (real: empty the two-process group)
    -> record_session_evidence (real: save the observed implementor session)
    -> main with a bare rerun (real: retry the unconfirmed turn).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    fifo_path = tmp_path / "held-stream.fifo"
    os.mkfifo(fifo_path)
    runner_finished = threading.Event()
    agents = ExternalAgents(monkeypatch, topic_dir)
    implementor_prompt_path = cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME
    stdout_capture: CapturedBinaryStdout | None = None
    if active == "planner create-chat":
        agents.queue(AgentOutcome(hold_open_path=fifo_path))

        def hold_fifo_and_signal() -> None:
            with fifo_path.open("wb"):
                os.kill(os.getpid(), signal.SIGTERM)
                assert runner_finished.wait(timeout=10)

    else:
        agents.queue(
            AgentOutcome(),
            AgentOutcome(writes=((implementor_prompt_path, "Implement it.\n"),)),
            AgentOutcome(hold_open_path=fifo_path),
        )
        stdout_capture = CapturedBinaryStdout()

        def hold_fifo_and_signal() -> None:
            with fifo_path.open("wb") as fifo_file:
                session_id = read_option_value(agents.requests[-1].command, "--session-id")
                identity = native_records("claude", session_id, working_dir, "absent")
                fifo_file.write(identity)
                fifo_file.flush()
                observed = bytearray()
                while identity not in observed:
                    readable, _, _ = select.select([stdout_capture.read_fd], [], [], 10)
                    assert readable, "The identity record did not arrive."
                    chunk = os.read(stdout_capture.read_fd, 65536)
                    assert chunk, "The runner stdout pipe closed before the record."
                    observed.extend(chunk)
                os.kill(os.getpid(), signal.SIGTERM)
                assert runner_finished.wait(timeout=10)

    helper = BackgroundThread(hold_fifo_and_signal)
    try:
        first_status = runner.main(build_run_arguments(working_dir, planner_cli="agent"))
    finally:
        if stdout_capture is not None:
            stdout_capture.restore()
        runner_finished.set()
    helper.join()

    first_stderr = capfd.readouterr().err
    assert first_status == 1
    assert "cancelled by SIGTERM" in first_stderr
    with pytest.raises(ProcessLookupError):
        os.killpg(agents.children[-1].pid, 0)
    with runner.lock_topic(topic_dir):
        pass
    loaded_topic = runner.load_topic(topic_dir)
    if active == "planner create-chat":
        create_chat_attempt = runner.Attempt(cycle_dir, "plan", 1)
        assert create_chat_attempt.chat_stdout_path.is_file()
        assert create_chat_attempt.chat_stderr_path.is_file()
        assert loaded_topic.planner.session_id is None
        assert loaded_topic.next_turn == "plan"
        assert [request.handoff for request in agents.requests] == [None]
        agents.queue(AgentOutcome())
        queue_successful_cycle(agents, cycle_dir)
        second_status = runner.main(["run", "--topic", "widget"])
        assert second_status == 0
        create_chat_requests = [request for request in agents.requests if request.handoff is None]
        assert len(create_chat_requests) == 2
        assert agents.turns() == ["plan", "implement", "review"]
    else:
        implement_request = find_request_with_turn(agents, "implement")
        reserved_session_id = read_option_value(implement_request.command, "--session-id")
        assert loaded_topic.next_turn == "implement"
        assert loaded_topic.implementor.session_id == reserved_session_id
        assert (cycle_dir / "implement-01.jsonl").read_bytes() == native_records(
            "claude", reserved_session_id, working_dir, "absent"
        )
        request_count = len(agents.requests)
        agents.queue(
            AgentOutcome(),
            AgentOutcome(
                writes=(
                    (cycle_dir / runner.FEEDBACK_FILENAME, "The checks pass.\n"),
                    (cycle_dir / runner.VERDICT_FILENAME, '{"verdict": "accept"}'),
                )
            ),
        )
        second_status = runner.main(["run", "--topic", "widget"])
        assert second_status == 0
        assert agents.turns() == ["plan", "implement", "implement", "review"]
        retry_command = agents.requests[request_count].command
        assert read_option_value(retry_command, "--resume") == reserved_session_id
        assert "--session-id" not in retry_command


def test_cancellation_between_turns_keeps_the_confirmed_turn(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Save a confirmed turn before honouring a signal raised at the next launch.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay plan and implement, then
       signal the runner immediately after the real review helper spawns)
    -> main (real: pin configuration and run) -> run_cycle (real)
    -> execute_turn for plan and implement (real: one save each)
    -> execute_turn for review (real) -> run_process (real: honours the recorded signal)
    -> main with a bare rerun (real: start at the recorded review turn).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    agents.queue(
        AgentOutcome(
            writes=(
                (
                    cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME,
                    "Implement the widget.\n",
                ),
            )
        ),
        AgentOutcome(),
        AgentOutcome(
            writes=(
                (cycle_dir / runner.FEEDBACK_FILENAME, "The checks pass.\n"),
                (cycle_dir / runner.VERDICT_FILENAME, '{"verdict": "accept"}'),
            ),
            signal_runner_at_launch=signal.SIGTERM,
        ),
    )

    first_status = runner.main(build_run_arguments(working_dir))

    first_stderr = capfd.readouterr().err
    assert first_status == 1
    assert "cancelled by SIGTERM" in first_stderr
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.next_turn == "review"
    assert loaded_topic.implementation_attempt == 1
    review_attempt = runner.Attempt(cycle_dir, "review", 1)
    assert review_attempt.transcript_path.is_file()
    assert review_attempt.stderr_path.is_file()
    assert review_attempt.handoff_path.is_file()

    agents.queue(
        AgentOutcome(
            writes=(
                (cycle_dir / runner.FEEDBACK_FILENAME, "The checks pass.\n"),
                (cycle_dir / runner.VERDICT_FILENAME, '{"verdict": "accept"}'),
            )
        )
    )
    second_status = runner.main(["run", "--topic", "widget"])

    assert second_status == 0
    assert agents.turns() == ["plan", "implement", "review", "review"]
    assert not (topic_dir / "cycle-02").exists()


def test_cancellation_during_progress_save_keeps_confirmed_turn(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Honour a signal arriving during progress save without starting the next turn.

    Relevant call order:
    test
    -> save_topic (wrapped: send SIGTERM after the real save records review)
    -> ExternalAgents (substituted for spawn_process: replay plan and implement)
    -> main (real: saves review, honours SIGTERM before launching review)
    -> main with a bare rerun (real: starts at review and accepts).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    real_save_topic = runner.save_topic

    def signal_on_review_save(saved_topic_dir: Path, topic: runner.Topic) -> None:
        real_save_topic(saved_topic_dir, topic)
        if topic.next_turn == "review":
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(runner, "save_topic", signal_on_review_save)
    agents.queue(
        AgentOutcome(
            writes=(
                (
                    cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME,
                    "Implement the widget.\n",
                ),
            )
        ),
        AgentOutcome(),
    )

    first_status = runner.main(build_run_arguments(working_dir))

    first_stderr = capfd.readouterr().err
    assert first_status == 1
    assert "cancelled by SIGTERM" in first_stderr
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.next_turn == "review"
    assert loaded_topic.implementation_attempt == 1
    assert not runner.Attempt(cycle_dir, "review", 1).transcript_path.exists()
    assert agents.turns() == ["plan", "implement"]

    monkeypatch.setattr(runner, "save_topic", real_save_topic)
    agents.queue(
        AgentOutcome(
            writes=(
                (cycle_dir / runner.FEEDBACK_FILENAME, "The checks pass.\n"),
                (cycle_dir / runner.VERDICT_FILENAME, '{"verdict": "accept"}'),
            )
        )
    )
    second_status = runner.main(["run", "--topic", "widget"])

    assert second_status == 0
    assert agents.turns() == ["plan", "implement", "review"]


@pytest.mark.parametrize("disconnected", ["stdout", "stderr", "both"])
def test_disconnected_readers_do_not_change_an_accepted_run(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    disconnected: str,
) -> None:
    """Keep every artefact and the accepted outcome when live readers vanish.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay an agent planner and a
       Codex implementor through the real cat)
    -> main with sys.stdout and sys.stderr over real pipes whose selected readers are
       closed (real: pin configuration and run every turn)
    -> run_cycle (real) -> execute_turn (real) -> run_process (real)
    -> create_agent_chat (real: its output stays out of stdout).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    agents.queue(AgentOutcome())
    queue_successful_cycle(agents, cycle_dir)
    stdout_wrapper, stdout_read_fd = arrange_text_pipe(disconnected in ("stdout", "both"))
    stderr_wrapper, stderr_read_fd = arrange_text_pipe(disconnected in ("stderr", "both"))
    original_stdout = sys.stdout
    original_stderr = sys.stderr
    sys.stdout = stdout_wrapper
    sys.stderr = stderr_wrapper
    try:
        status = runner.main(build_run_arguments(working_dir, planner_cli="agent", implementor_cli="codex"))
    finally:
        sys.stdout = original_stdout
        sys.stderr = original_stderr
    captured_stdout = finish_text_pipe(stdout_wrapper, stdout_read_fd)
    captured_stderr = finish_text_pipe(stderr_wrapper, stderr_read_fd)

    assert status == 0
    assert agents.turns() == ["plan", "implement", "review"]
    assert_cycle_artefacts_complete(cycle_dir)
    assert runner.load_topic(topic_dir).next_turn == "accepted"
    feedback_path = cycle_dir / runner.FEEDBACK_FILENAME
    if disconnected == "stderr":
        expected_stdout = b"".join(
            runner.Attempt(cycle_dir, turn, 1).transcript_path.read_bytes() for turn in ("plan", "implement", "review")
        )
        assert captured_stdout == expected_stdout
    if disconnected == "stdout":
        assert f"accepted: topic widget cycle 01 feedback {feedback_path}" in captured_stderr.decode()
        assert feedback_path.is_file()


def test_acceptance_diagnostic_names_the_readable_feedback(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Report acceptance once with the absolute, readable feedback path.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay an accepting cycle)
    -> main (real: pin configuration and run every turn) -> run_cycle (real)
    -> report (real: one accepted diagnostic on stderr).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    queue_successful_cycle(agents, cycle_dir)

    status = runner.main(build_run_arguments(working_dir))

    stderr = capfd.readouterr().err
    feedback_path = cycle_dir / runner.FEEDBACK_FILENAME
    assert status == 0
    assert f"accepted: topic widget cycle 01 feedback {feedback_path}" in stderr
    assert feedback_path.read_text() == "The checks pass.\n"
    assert runner.load_topic(topic_dir).next_turn == "accepted"


@pytest.mark.parametrize(
    ("decisions", "budget", "expected_status", "expected_turns", "cycle_names"),
    [
        (["accept"], 1, 0, ["plan", "implement", "review"], ["cycle-01"]),
        (["reject"], 1, 1, ["plan", "implement", "review"], ["cycle-01"]),
        (
            ["reject", "accept"],
            2,
            0,
            ["plan", "implement", "review", "implement", "review"],
            ["cycle-01", "cycle-02"],
        ),
        (
            ["reject", "reject"],
            2,
            1,
            ["plan", "implement", "review", "implement", "review"],
            ["cycle-01", "cycle-02"],
        ),
    ],
)
def test_review_outcome_and_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    decisions: list[str],
    budget: int,
    expected_status: int,
    expected_turns: list[str],
    cycle_names: list[str],
) -> None:
    """Continue rejected work until an acceptance or the invocation budget ends.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay each arranged cycle)
    -> main (real: pin configuration, then run the budget) -> run_topic (real)
    -> continue_rejected_cycle (real between cycles) -> run_cycle (real)
    -> report_cycle_verdict and report_budget_exhausted (real diagnostics).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dirs = queue_cycles(agents, topic_dir, decisions)

    status = runner.main(build_run_arguments(working_dir, max_cycles=budget))

    stderr = capfd.readouterr().err
    assert status == expected_status
    assert agents.turns() == expected_turns
    assert sorted(path.name for path in topic_dir.glob("cycle-*")) == cycle_names
    assert len(agents.requests) == len(expected_turns)
    assert [json.loads((cycle_dir / runner.VERDICT_FILENAME).read_text()) for cycle_dir in cycle_dirs] == [
        {"verdict": decision} for decision in decisions
    ]
    assert all((cycle_dir / runner.FEEDBACK_FILENAME).read_text().strip() for cycle_dir in cycle_dirs)
    last_feedback_path = cycle_dirs[-1] / runner.FEEDBACK_FILENAME
    if expected_status == 0:
        assert f"accepted: topic widget cycle {len(cycle_dirs):02d} feedback {last_feedback_path}" in stderr
    else:
        assert stderr.splitlines()[-2:] == [
            f"rejected: topic widget cycle {len(cycle_dirs):02d} feedback {last_feedback_path}",
            f"budget of {budget} cycles exhausted: topic widget last cycle {len(cycle_dirs):02d} rejected, feedback {last_feedback_path}",
        ]


def test_rejected_work_survives_interrupted_continuation(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Retry a continuation that failed inside the invocation that rejected its cycle.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay an accepting retry and
       fail the continuation implementation inside the first invocation)
    -> main with a budget of two (real: pin configuration, reject cycle 01, then
       record and start continuation cycle 02)
    -> run_cycle (real) -> execute_turn (real) -> run_session (real: the failed
       implementation leaves its unconfirmed attempt files)
    -> main with a bare rerun (real: resume cycle 02 from its unconfirmed
       implementation and accept it).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_01_dir = runner.derive_cycle_dir(topic_dir, 1)
    cycle_02_dir = runner.derive_cycle_dir(topic_dir, 2)
    cycle_01_feedback_path = cycle_01_dir / runner.FEEDBACK_FILENAME
    agents = ExternalAgents(monkeypatch, topic_dir)
    queue_successful_cycle(agents, cycle_01_dir, verdict="reject")
    agents.queue(AgentOutcome(completion="failed"))

    first_status = runner.main(build_run_arguments(working_dir, max_cycles=2))

    interrupted_topic = runner.load_topic(topic_dir)
    interrupted_snapshot = snapshot_attempt_files(cycle_02_dir)
    queue_successful_continuation(agents, cycle_02_dir)
    resumed_status = runner.main(["run", "--topic", "widget"])

    assert (first_status, resumed_status) == (1, 0)
    assert agents.turns() == [
        "plan",
        "implement",
        "review",
        "implement",
        "implement",
        "review",
    ]
    assert (
        interrupted_topic.current_cycle,
        interrupted_topic.next_turn,
        interrupted_topic.feedback_cycle,
    ) == (2, "implement", 1)
    continuation_read_paths = [
        request.handoff["read_paths"]
        for request in find_requests_with_turn(agents, "implement", cycle=2)
    ]
    assert continuation_read_paths == [{"previous_feedback_path": str(cycle_01_feedback_path)}] * 2
    review_handoff = find_request_with_turn(agents, "review", cycle=2).handoff
    assert [item["outcome"] for item in review_handoff["implementation_attempts"]] == [
        "unconfirmed",
        "confirmed",
    ]
    assert_attempt_files_unchanged(cycle_02_dir, interrupted_snapshot)
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.next_turn == "accepted"
    assert loaded_topic.planner.session_id == interrupted_topic.planner.session_id
    assert loaded_topic.implementor.session_id == interrupted_topic.implementor.session_id


def test_unrecorded_next_directory_leaves_the_confirmed_rejection_untouched(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Refuse an unrecorded next directory before recording or launching anything.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: reject cycle 01)
    -> main with budget one (real: pin configuration and reject cycle 01)
    -> test creates cycle-02 independently
    -> main with a bare rerun (real) -> continue_rejected_cycle (real)
    -> allocate_cycle (real: refuses the unrecorded directory before saving).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_01_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    queue_successful_cycle(agents, cycle_01_dir, verdict="reject")
    assert runner.main(build_run_arguments(working_dir, max_cycles=1)) == 1
    capfd.readouterr()
    rejected_topic = runner.load_topic(topic_dir)
    rejected_snapshot = snapshot_files(cycle_01_dir)
    requests_before = len(agents.requests)
    cycle_02_dir = runner.derive_cycle_dir(topic_dir, 2)
    cycle_02_dir.mkdir()
    marker_path = cycle_02_dir / "marker.txt"
    marker_path.write_text("keep")

    status = runner.main(["run", "--topic", "widget"])

    stderr = capfd.readouterr().err
    assert status == 1
    assert str(cycle_02_dir) in stderr
    assert runner.load_topic(topic_dir) == rejected_topic
    assert snapshot_files(cycle_01_dir) == rejected_snapshot
    assert marker_path.read_text() == "keep"
    assert len(agents.requests) == requests_before


def test_recorded_continuation_with_missing_directory_resumes_from_confirmed_rejection(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Recreate a recorded-but-missing continuation and consume its rejection.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: reject cycle 01, then accept
       the recorded continuation)
    -> main with budget one (real: pin configuration and reject cycle 01)
    -> save_topic (real: record what continue_rejected_cycle records before mkdir)
    -> main with a bare rerun (real) -> run_cycle (real) -> execute_turn (real)
    -> ensure_current_cycle_dir (real: recreate cycle 02 without planning).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_01_dir = runner.derive_cycle_dir(topic_dir, 1)
    cycle_02_dir = runner.derive_cycle_dir(topic_dir, 2)
    cycle_01_feedback_path = cycle_01_dir / runner.FEEDBACK_FILENAME
    agents = ExternalAgents(monkeypatch, topic_dir)
    queue_successful_cycle(agents, cycle_01_dir, verdict="reject")
    assert runner.main(build_run_arguments(working_dir, max_cycles=1)) == 1
    capfd.readouterr()
    rejected_topic = runner.load_topic(topic_dir)
    runner.save_topic(
        topic_dir,
        replace(
            rejected_topic,
            current_cycle=2,
            next_turn="implement",
            feedback_cycle=1,
            implementation_attempt=None,
        ),
    )

    queue_successful_continuation(agents, cycle_02_dir)
    status = runner.main(["run", "--topic", "widget"])

    assert status == 0
    assert agents.turns()[-2:] == ["implement", "review"]
    implement_request = find_request_with_turn(agents, "implement", cycle=2)
    assert implement_request.handoff["read_paths"] == {"previous_feedback_path": str(cycle_01_feedback_path)}
    assert sorted(path.name for path in topic_dir.glob("cycle-*")) == [
        "cycle-01",
        "cycle-02",
    ]
    assert not (cycle_02_dir / runner.SPECIFICATIONS_FILENAME).exists()
    assert list(cycle_02_dir.glob("plan-*")) == []
    loaded_topic = runner.load_topic(topic_dir)
    assert loaded_topic.planner.session_id == rejected_topic.planner.session_id
    assert loaded_topic.implementor.session_id == rejected_topic.implementor.session_id


def test_default_budget_stops_after_five_rejections_and_a_fresh_run_resumes(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Exhaust the default five cycles, then continue at cycle six without planning.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: reject five cycles, then
       accept the fresh invocation's continuation)
    -> main (real: pin configuration and exhaust the default budget)
    -> run_topic (real) -> continue_rejected_cycle (real between cycles)
    -> report_budget_exhausted (real diagnostic)
    -> main with a bare rerun (real: record cycle 06 and finish it).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    agents = ExternalAgents(monkeypatch, topic_dir)
    cycle_dirs = queue_cycles(agents, topic_dir, ["reject"] * 5)

    first_status = runner.main(build_run_arguments(working_dir))

    first_stderr = capfd.readouterr().err
    last_feedback_path = cycle_dirs[-1] / runner.FEEDBACK_FILENAME
    assert first_status == 1
    assert first_stderr.splitlines()[-1] == (
        f"budget of 5 cycles exhausted: topic widget last cycle 05 rejected, feedback {last_feedback_path}"
    )
    assert agents.turns() == ["plan", "implement", "review"] + ["implement", "review"] * 4
    assert sorted(path.name for path in topic_dir.glob("cycle-*")) == [f"cycle-{number:02d}" for number in range(1, 6)]
    exhausted_topic = runner.load_topic(topic_dir)
    assert (exhausted_topic.current_cycle, exhausted_topic.next_turn) == (5, "rejected")
    cycle_06_dir = runner.derive_cycle_dir(topic_dir, 6)
    assert not cycle_06_dir.exists()

    queue_successful_continuation(agents, cycle_06_dir)
    second_status = runner.main(["run", "--topic", "widget"])

    assert second_status == 0
    assert agents.turns()[-2:] == ["implement", "review"]
    assert cycle_06_dir.is_dir()
    assert list(cycle_06_dir.glob("plan-*")) == []
    assert not (cycle_06_dir / runner.SPECIFICATIONS_FILENAME).exists()
    resumed_topic = runner.load_topic(topic_dir)
    assert resumed_topic.current_cycle == 6
    assert resumed_topic.planner.session_id == exhausted_topic.planner.session_id
    assert resumed_topic.implementor.session_id == exhausted_topic.implementor.session_id


def test_bare_rerun_after_acceptance_refuses_and_names_the_feedback(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Refuse a rerun on an accepted cycle and direct the operator to prepare.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay an accepting cycle)
    -> main (real: pin configuration and run every turn)
    -> main with a bare rerun (real: report the accepted cycle, launch nothing).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    queue_successful_cycle(agents, cycle_dir)
    assert runner.main(build_run_arguments(working_dir)) == 0
    capfd.readouterr()

    status = runner.main(["run", "--topic", "widget"])

    stderr = capfd.readouterr().err
    assert status == 1
    assert "cycle 01" in stderr
    assert str(cycle_dir / runner.FEEDBACK_FILENAME) in stderr
    assert "prepare" in stderr
    assert agents.turns() == ["plan", "implement", "review"]
    assert sorted(path.name for path in topic_dir.glob("cycle-*")) == ["cycle-01"]


@pytest.mark.parametrize("budget", ["0", "-1", "two", ""])
def test_invalid_budget_launches_nothing(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    budget: str,
) -> None:
    """Reject an invalid budget before pinning or launching anything.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: prove no child is launched)
    -> main (real) -> parse_max_cycles (real: refuse before loading the manifest).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    agents = ExternalAgents(monkeypatch, topic_dir)
    prepared_topic = runner.load_topic(topic_dir)

    status = runner.main(build_run_arguments(working_dir, max_cycles=budget))

    stderr = capfd.readouterr().err
    assert status == 1
    assert "--max-cycles" in stderr
    assert len(stderr.splitlines()) == 1
    assert runner.load_topic(topic_dir) == prepared_topic
    assert agents.requests == []


@pytest.mark.parametrize(
    (
        "verdict",
        "trailing_outcomes",
        "first_max_cycles",
        "first_status",
        "prepare_arguments",
        "new_cycle_number",
    ),
    [
        pytest.param("reject", (), 1, 1, (), 2, id="rejected"),
        pytest.param("accept", (), 1, 0, (), 2, id="accepted"),
        pytest.param(
            "reject",
            (AgentOutcome(completion="failed"),),
            2,
            1,
            ("--abandon-incomplete-cycle",),
            3,
            id="abandoned continuation",
        ),
    ],
)
def test_prepare_after_a_finished_or_abandoned_cycle_plans_anew_in_the_same_sessions(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
    verdict: str,
    trailing_outcomes: tuple[AgentOutcome, ...],
    first_max_cycles: int,
    first_status: int,
    prepare_arguments: tuple[str, ...],
    new_cycle_number: int,
) -> None:
    """Plan from only the new brief after a finished or abandoned cycle, reusing both sessions.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay the first cycle and,
       for an abandoned continuation, fail its second implementation)
    -> main with the arranged budget (real: pin configuration and leave the
       arranged history)
    -> main prepare with the arranged arguments (real: allocate the next cycle and
       clear feedback_cycle)
    -> main with a bare rerun (real: plan from the new brief in the same sessions).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_01_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    queue_successful_cycle(agents, cycle_01_dir, verdict=verdict)
    agents.queue(*trailing_outcomes)

    status = runner.main(build_run_arguments(working_dir, max_cycles=first_max_cycles))

    assert status == first_status
    capfd.readouterr()
    finished_topic = runner.load_topic(topic_dir)
    earlier_cycle_dirs = [
        runner.derive_cycle_dir(topic_dir, number) for number in range(1, finished_topic.current_cycle + 1)
    ]
    earlier_snapshots = {cycle_dir: snapshot_files(cycle_dir) for cycle_dir in earlier_cycle_dirs}

    assert runner.main(["prepare", "--topic", "widget", *prepare_arguments]) == 0
    capfd.readouterr()

    for cycle_dir, snapshot in earlier_snapshots.items():
        assert snapshot_files(cycle_dir) == snapshot
    prepared_topic = runner.load_topic(topic_dir)
    new_cycle_dir = runner.derive_cycle_dir(topic_dir, new_cycle_number)
    second_specifications_path = new_cycle_dir / runner.SPECIFICATIONS_FILENAME
    assert prepared_topic.current_cycle == new_cycle_number
    assert prepared_topic.specifications_cycle == new_cycle_number
    assert prepared_topic.feedback_cycle is None
    assert prepared_topic.planner.session_id == finished_topic.planner.session_id
    assert prepared_topic.implementor.session_id == finished_topic.implementor.session_id
    second_specifications_path.write_text("# The new brief\n")
    queue_successful_cycle(agents, new_cycle_dir)

    second_status = runner.main(["run", "--topic", "widget"])

    assert second_status == 0
    assert agents.turns()[-3:] == ["plan", "implement", "review"]
    plan_request = find_request_with_turn(agents, "plan", cycle=new_cycle_number)
    implement_request = find_request_with_turn(agents, "implement", cycle=new_cycle_number)
    review_request = find_request_with_turn(agents, "review", cycle=new_cycle_number)
    assert plan_request.handoff["read_paths"] == {"specifications_path": str(second_specifications_path)}
    assert implement_request.handoff["read_paths"] == {
        "implementor_prompt_path": str(new_cycle_dir / runner.IMPLEMENTOR_PROMPT_FILENAME)
    }
    assert review_request.handoff["read_paths"] == {"specifications_path": str(second_specifications_path)}
    assert read_option_value(plan_request.command, "--resume") == finished_topic.planner.session_id
    assert read_option_value(implement_request.command, "--resume") == finished_topic.implementor.session_id


def test_prepared_cycle_without_a_brief_refuses_before_spawning(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Report the missing brief of a prepared cycle and launch nothing.

    Relevant call order:
    test
    -> ExternalAgents (substituted for spawn_process: replay an accepting cycle)
    -> main (real: pin configuration and run the first cycle)
    -> main prepare (real: allocate cycle-02 without a brief)
    -> main with a bare rerun (real) -> check_turn_inputs (real: missing brief).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)
    queue_successful_cycle(agents, cycle_dir)
    assert runner.main(build_run_arguments(working_dir)) == 0
    capfd.readouterr()
    assert runner.main(["prepare", "--topic", "widget"]) == 0
    capfd.readouterr()

    status = runner.main(["run", "--topic", "widget"])

    stderr = capfd.readouterr().err
    second_cycle_dir = runner.derive_cycle_dir(topic_dir, 2)
    assert status == 1
    assert str(second_cycle_dir / runner.SPECIFICATIONS_FILENAME) in stderr
    assert agents.turns() == ["plan", "implement", "review"]
    assert sorted(path.name for path in topic_dir.glob("cycle-*")) == [
        "cycle-01",
        "cycle-02",
    ]


def test_run_and_prepare_refuse_while_the_topic_lock_is_held(
    monkeypatch: pytest.MonkeyPatch,
    root_dir: Path,
    working_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Refuse both commands while another invocation holds the topic lock.

    Relevant call order:
    test
    -> lock_topic (real: hold the topic lock)
    -> ExternalAgents (substituted for spawn_process: prove no child is launched)
    -> main run and main prepare (real: both fail to lock)
    -> main run after release (real: pin configuration and finish the cycle).
    """
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    topic_dir = create_prepared_topic(root_dir)
    capfd.readouterr()
    cycle_dir = runner.derive_cycle_dir(topic_dir, 1)
    agents = ExternalAgents(monkeypatch, topic_dir)

    with runner.lock_topic(topic_dir):
        run_status = runner.main(build_run_arguments(working_dir))
        prepare_status = runner.main(["prepare", "--topic", "widget"])

    refused_stderr = capfd.readouterr().err
    assert (run_status, prepare_status) == (1, 1)
    assert refused_stderr.count("already locked") == 2
    assert agents.requests == []

    queue_successful_cycle(agents, cycle_dir)
    accepted_status = runner.main(build_run_arguments(working_dir))

    assert accepted_status == 0
    assert agents.turns() == ["plan", "implement", "review"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["run"],
        ["unknown"],
        ["prepare", "--topic"],
        ["run", "--topic", "widget", "--unknown"],
    ],
)
def test_usage_error_is_one_diagnostic(root_dir: Path, arguments: list[str]) -> None:
    """Report every CLI usage error as exit 1 with one bounded stderr line."""
    environment = os.environ.copy()
    environment["AGENTS_REPO_ROOT"] = str(root_dir)
    result = invoke(RUNNER_PATH, environment, *arguments)
    assert result.returncode == 1 and result.stdout == ""
    assert len(result.stderr.splitlines()) == 1
    assert "Traceback" not in result.stderr


def test_huge_max_cycles_is_rejected_cleanly(monkeypatch: pytest.MonkeyPatch, root_dir: Path) -> None:
    """Reject --max-cycles exceeding Python's integer conversion limit as exit 1."""
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("Integer string digit limit is disabled")
    monkeypatch.setenv("AGENTS_REPO_ROOT", str(root_dir))
    create_prepared_topic(root_dir)
    environment = {**os.environ, "AGENTS_REPO_ROOT": str(root_dir)}
    huge = "9" * (limit + 10)
    result = invoke(RUNNER_PATH, environment, "run", "--topic", "widget", "--max-cycles", huge)
    assert result.returncode == 1 and result.stdout == ""
    assert len(result.stderr.splitlines()) == 1
    assert "--max-cycles" in result.stderr
    assert "Traceback" not in result.stderr


def test_deeply_nested_json_is_rejected_cleanly(tmp_path: Path) -> None:
    """Reject deeply nested JSON in manifest, transcript and verdict without traceback."""
    nested = b"[" * 20000 + b"]" * 20000
    topic_dir = tmp_path / "widget"
    topic_dir.mkdir()
    manifest_path = runner.derive_manifest_path(topic_dir)
    manifest_path.write_bytes(nested)
    with pytest.raises(runner.RunnerError, match=str(manifest_path)):
        runner.load_topic(topic_dir)

    transcript_path = tmp_path / "implement-01.jsonl"
    transcript_path.write_bytes(nested + b"\n")
    with pytest.raises(runner.RunnerError, match=str(transcript_path)):
        runner.validate_jsonl(transcript_path)

    verdict_path = tmp_path / "verdict.json"
    verdict_path.write_bytes(nested)
    with pytest.raises(runner.RunnerError, match=str(verdict_path)):
        runner.read_verdict(verdict_path)


def test_prepare_new_brief_ignores_unreadable_terminal_cycle(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    """Preparing a new brief from a terminal cycle must not scan that cycle directory."""
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    working_dir = root_dir / "work tree"
    working_dir.mkdir()
    cycle_one_dir = topic_dir / "cycle-01"
    cycle_one_dir.mkdir()
    runner.save_topic(
        topic_dir,
        runner.Topic(
            topic="widget",
            current_cycle=1,
            next_turn="accepted",
            specifications_cycle=1,
            implementation_attempt=1,
            working_dir=working_dir,
            planner=runner.Role("claude", "model-r", session_id="rev-1"),
            implementor=runner.Role("codex", "model-i", session_id="imp-1"),
        ),
    )
    original_mode = cycle_one_dir.stat().st_mode
    cycle_one_dir.chmod(0)
    try:
        result = invoke_prepare("widget")
        assert result.returncode == 0
        assert Path(result.stdout.strip()) == topic_dir / "cycle-02"
    finally:
        cycle_one_dir.chmod(original_mode)


def test_installed_skill_link_runs_its_companion(root_dir: Path) -> None:
    """Install the real skill link and drive its companion through the linked path."""
    repository_root_dir = Path(__file__).resolve().parents[1]
    cursor_home_dir = root_dir / "cursor-home"
    cursor_home_dir.mkdir()

    installation = subprocess.run(
        [
            sys.executable,
            "install_personal_agent_instructions.py",
            "--cursor-only",
            "--cursor-home",
            str(cursor_home_dir),
            "--agents-repo-dir",
            str(repository_root_dir),
        ],
        cwd=repository_root_dir,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    linked_dir = cursor_home_dir / "skills" / "run-planner-implementor-loop"
    assert installation.returncode == 0
    assert linked_dir.is_symlink()
    assert linked_dir.resolve() == SKILL_DIR
    assert front_matter_name(linked_dir / "SKILL.md") == "run-planner-implementor-loop"

    environment = os.environ.copy()
    environment["AGENTS_REPO_ROOT"] = str(root_dir)
    linked_runner_path = linked_dir / "run_planner_implementor_loop.py"

    prepare_help = invoke(linked_runner_path, environment, "prepare", "--help")
    run_help = invoke(linked_runner_path, environment, "run", "--help")
    prepared = invoke(linked_runner_path, environment, "prepare", "--topic", "widget-fix")

    assert prepare_help.returncode == 0
    assert run_help.returncode == 0
    assert prepared.returncode == 0
    assert Path(prepared.stdout.strip()) == (root_dir / ".cycles" / "widget-fix" / "cycle-01")
