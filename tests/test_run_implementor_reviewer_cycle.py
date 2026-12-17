import io
import json
import os
import select
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable

import pytest

SKILL_DIR = (
    Path(__file__).resolve().parents[1] / "skills" / "run-implementor-reviewer-cycle"
)
RUNNER_PATH = SKILL_DIR / "run_implementor_reviewer_cycle.py"
sys.path.insert(0, str(SKILL_DIR))

import run_implementor_reviewer_cycle as runner  # noqa: E402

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
    environment: dict[str, str],
    topic: str,
    *arguments: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RUNNER_PATH), "prepare", "--topic", topic, *arguments],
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
        return invoke(environment, topic, *arguments)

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
    topic_dir = tmp_path / "topic directory"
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

    def _spawn_process(
        self, command: list[str], working_dir: Path
    ) -> subprocess.Popen[bytes]:
        process = self._real_spawn_process(command, working_dir)
        self.children.append(process)
        if self.signal_at_launch is not None:
            os.kill(os.getpid(), self.signal_at_launch)
        return process


@pytest.fixture
def spawn_recorder(monkeypatch: pytest.MonkeyPatch) -> SpawnRecorder:
    return SpawnRecorder(monkeypatch)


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

    result = invoke(environment, "widget")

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
        brief_cycle=1,
    )


def test_prepare_reissues_unused_cycle_and_refuses_started_work_until_abandoned(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    first = invoke_prepare("widget-2")
    topic_dir = root_dir / ".cycles" / "widget-2"
    cycle_dir = topic_dir / "cycle-01"
    brief_path = cycle_dir / "REVIEWER_PROMPT.md"
    original = "# Review this widget\n"
    brief_path.write_text(original)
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
        brief_cycle=1,
    )

    replacement = invoke_prepare("widget-2", "--abandon-incomplete-cycle")

    assert replacement.returncode == 0
    assert Path(replacement.stdout.strip()) == topic_dir / "cycle-02"
    assert brief_path.read_text() == original
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget-2",
        current_cycle=2,
        next_turn="plan",
        brief_cycle=2,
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
    reviewer = runner.Role(
        cli="claude", model="review-model", session_id="review-session"
    )
    implementor = runner.Role(
        cli="codex", model="implement-model", session_id="implement-session"
    )
    started_topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn=next_turn,
        brief_cycle=1,
        feedback_cycle=1,
        implementation_attempt=2,
        working_dir=working_dir,
        reviewer=reviewer,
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
        brief_cycle=2,
        working_dir=working_dir,
        reviewer=reviewer,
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
            brief_cycle=1,
        )
        expected_cycle_dir = topic_dir / "cycle-01"
    else:
        abandoned_cycle_dir = topic_dir / "cycle-01"
        abandoned_cycle_dir.mkdir()
        (abandoned_cycle_dir / "REVIEWER_PROMPT.md").write_text("# Earlier brief\n")
        (abandoned_cycle_dir / "plan-01.jsonl").write_bytes(b"")
        abandoned_snapshot = snapshot_files(abandoned_cycle_dir)
        recorded_topic = runner.Topic(
            topic="widget",
            current_cycle=2,
            next_turn="plan",
            brief_cycle=2,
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
    accepted_topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="accepted",
        brief_cycle=1,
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
        brief_cycle=1,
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
    accepted_topic = runner.Topic(
        topic="widget",
        current_cycle=1,
        next_turn="accepted",
        brief_cycle=1,
    )
    runner.save_topic(topic_dir, accepted_topic)
    brief_path = topic_dir / "cycle-01" / "REVIEWER_PROMPT.md"
    brief_path.parent.mkdir()
    brief_path.write_text("keep")
    occupied_path = topic_dir / "topic.json.tmp"
    occupied_path.symlink_to(brief_path)

    result = invoke_prepare("widget")

    assert result.returncode == 0
    assert Path(result.stdout.strip()) == topic_dir / "cycle-02"
    assert brief_path.read_text() == "keep"
    assert occupied_path.is_symlink()
    manifest_path = topic_dir / "topic.json"
    assert manifest_path.is_file() and not manifest_path.is_symlink()
    assert runner.load_topic(topic_dir) == runner.Topic(
        topic="widget",
        current_cycle=2,
        next_turn="plan",
        brief_cycle=2,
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
    reviewer = runner.Role(
        cli="claude", model="review-model", session_id="review-session"
    )
    implementor = runner.Role(
        cli="codex", model="implement-model", session_id="implement-session"
    )
    finished_topic = runner.Topic(
        topic="widget",
        current_cycle=2,
        next_turn=verdict,
        brief_cycle=2,
        feedback_cycle=2,
        implementation_attempt=1,
        working_dir=working_dir,
        reviewer=reviewer,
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
        brief_cycle=3,
        working_dir=working_dir,
        reviewer=reviewer,
        implementor=implementor,
    )


def test_prepare_numbers_past_ninety_nine(
    invoke_prepare: Callable[..., subprocess.CompletedProcess[str]],
    root_dir: Path,
) -> None:
    topic_dir = root_dir / ".cycles" / "widget"
    topic_dir.mkdir(parents=True)
    runner.save_topic(
        topic_dir,
        runner.Topic(
            topic="widget", current_cycle=99, next_turn="accepted", brief_cycle=99
        ),
    )

    result = invoke_prepare("widget")

    assert result.returncode == 0
    assert Path(result.stdout.strip()) == topic_dir / "cycle-100"
    assert (topic_dir / "cycle-100").is_dir()
    reloaded_topic = runner.load_topic(topic_dir)
    assert reloaded_topic is not None
    assert reloaded_topic.current_cycle == 100
    assert reloaded_topic.brief_cycle == 100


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
    topic_dir = tmp_path / "topic"
    topic_dir.mkdir()
    working_dir = tmp_path / "work tree"
    topic = runner.Topic(
        topic="widget",
        current_cycle=4,
        next_turn="review",
        brief_cycle=3,
        feedback_cycle=2,
        implementation_attempt=7,
        working_dir=working_dir,
        reviewer=runner.Role(
            cli="claude", model="review-model", session_id="review-session"
        ),
        implementor=runner.Role(cli="codex", model="implement-model", session_id=None),
    )

    runner.save_topic(topic_dir, topic)

    assert runner.load_topic(topic_dir) == topic
    raw_topic = json.loads((topic_dir / "topic.json").read_text())
    assert raw_topic["working_dir"] == str(working_dir)
    assert raw_topic["reviewer"] == {
        "cli": "claude",
        "model": "review-model",
        "session_id": "review-session",
    }
    assert raw_topic["implementor"] == {
        "cli": "codex",
        "model": "implement-model",
        "session_id": None,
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
        signal_number: signal.getsignal(signal_number)
        for signal_number in (signal.SIGINT, signal.SIGTERM)
    }
    writer = BackgroundThread(write_and_hold) if abort != "SIGTERM at launch" else None
    observer = (
        BackgroundThread(signal_after_mirror)
        if abort in ("SIGTERM", "SIGINT")
        else None
    )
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
                        on_stdout_line=(
                            raise_from_observer if abort == "observer" else None
                        ),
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
        brief_cycle=1,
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
        pi_session_path = (
            topic_dir / "pi-sessions" / f"2026-01-01T00-00-00_{SESSION_IDS[cli]}.jsonl"
        )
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

    command = runner.build_turn_command(
        role, working_dir, topic_dir, PROMPT, session, False
    )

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

    command = runner.build_turn_command(
        role, working_dir, topic_dir, PROMPT, session, True
    )

    assert command == expand_command(expected_command, working_dir, topic_dir, session)


def test_pi_rejects_permission_bypass() -> None:
    role = runner.Role(cli="pi", model="model-a")

    with pytest.raises(runner.RunnerError) as raised:
        runner.check_bypass_supported("reviewer", role, True)

    assert "--reviewer-bypass-permissions" in str(raised.value)
    assert "no native approval-bypass flag" in str(raised.value)
