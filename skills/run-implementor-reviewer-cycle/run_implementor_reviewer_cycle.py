import argparse
import fcntl
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import Any, BinaryIO, Literal, get_args

CliName = Literal["agent", "pi", "codex", "claude"]
RoleName = Literal["reviewer", "implementor"]
Progress = Literal["plan", "implement", "review", "accepted", "rejected"]
TurnName = Literal["plan", "implement", "review"]

TOPIC_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CANONICAL_UUID_LINE_PATTERN = re.compile(
    rb"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\n"
)
CYCLES_DIRECTORY_NAME = ".cycles"
MANIFEST_FILENAME = "topic.json"
LOCK_FILENAME = "lock"
PI_SESSIONS_DIRECTORY_NAME = "pi-sessions"
STREAM_READ_SIZE = 65536
ABORT_GRACE_SECONDS = 3.0
PROCESS_GROUP_EMPTY_TIMEOUT_SECONDS = 5.0
PROCESS_GROUP_POLL_SECONDS = 0.01


@dataclass
class Role:
    cli: CliName
    model: str
    session_id: str | None = None


@dataclass
class Topic:
    topic: str
    current_cycle: int
    next_turn: Progress
    brief_cycle: int
    feedback_cycle: int | None = None
    implementation_attempt: int | None = None
    working_dir: Path | None = None
    reviewer: Role | None = None
    implementor: Role | None = None


class RunnerError(Exception):
    """An expected failure: main reports it as one concise stderr line and returns 1."""


class Cancelled(RunnerError):
    """SIGINT or SIGTERM was honoured at a safe point; the message names the signal."""


def derive_topic_dir(agents_repo_root_dir: Path, topic: str) -> Path:
    return agents_repo_root_dir / CYCLES_DIRECTORY_NAME / topic


def derive_cycle_dir(topic_dir: Path, cycle_number: int) -> Path:
    return topic_dir / f"cycle-{cycle_number:02d}"


def derive_manifest_path(topic_dir: Path) -> Path:
    return topic_dir / MANIFEST_FILENAME


def derive_lock_path(topic_dir: Path) -> Path:
    return topic_dir / LOCK_FILENAME


def derive_pi_sessions_dir(topic_dir: Path) -> Path:
    return topic_dir / PI_SESSIONS_DIRECTORY_NAME


def serialise_role(role: Role | None) -> dict[str, object] | None:
    if role is None:
        return None
    return {
        "cli": role.cli,
        "model": role.model,
        "session_id": role.session_id,
    }


def deserialise_role(raw_role: Any) -> Role | None:
    if raw_role is None:
        return None
    return Role(
        cli=raw_role["cli"],
        model=raw_role["model"],
        session_id=raw_role["session_id"],
    )


def serialise_topic(topic: Topic) -> dict[str, object]:
    return {
        "topic": topic.topic,
        "current_cycle": topic.current_cycle,
        "next_turn": topic.next_turn,
        "brief_cycle": topic.brief_cycle,
        "feedback_cycle": topic.feedback_cycle,
        "implementation_attempt": topic.implementation_attempt,
        "working_dir": None if topic.working_dir is None else str(topic.working_dir),
        "reviewer": serialise_role(topic.reviewer),
        "implementor": serialise_role(topic.implementor),
    }


def deserialise_topic(raw_topic: dict[str, Any]) -> Topic:
    current_cycle = raw_topic["current_cycle"]
    if type(current_cycle) is not int or current_cycle < 1:
        raise ValueError(
            f"current_cycle must be a positive integer, got {current_cycle!r}."
        )
    next_turn = raw_topic["next_turn"]
    if next_turn not in get_args(Progress):
        raise ValueError(
            f"next_turn must be one of {get_args(Progress)}, got {next_turn!r}."
        )
    raw_working_dir = raw_topic["working_dir"]
    return Topic(
        topic=raw_topic["topic"],
        current_cycle=current_cycle,
        next_turn=next_turn,
        brief_cycle=raw_topic["brief_cycle"],
        feedback_cycle=raw_topic["feedback_cycle"],
        implementation_attempt=raw_topic["implementation_attempt"],
        working_dir=None if raw_working_dir is None else Path(raw_working_dir),
        reviewer=deserialise_role(raw_topic["reviewer"]),
        implementor=deserialise_role(raw_topic["implementor"]),
    )


def save_topic(topic_dir: Path, topic: Topic) -> None:
    manifest_path = derive_manifest_path(topic_dir)
    serialised_topic = json.dumps(serialise_topic(topic), indent=2)
    temporary_file = tempfile.NamedTemporaryFile(
        dir=topic_dir,
        mode="w",
        encoding="utf-8",
        delete=False,
    )
    temporary_path = Path(temporary_file.name)
    try:
        with temporary_file:
            temporary_file.write(f"{serialised_topic}\n")
        os.replace(temporary_path, manifest_path)
    finally:
        temporary_path.unlink(missing_ok=True)


def load_topic(topic_dir: Path) -> Topic | None:
    manifest_path = derive_manifest_path(topic_dir)
    if not os.path.lexists(manifest_path):
        return None
    try:
        raw_topic = json.loads(manifest_path.read_text(encoding="utf-8"))
        return deserialise_topic(raw_topic)
    except (ValueError, KeyError, TypeError) as error:
        raise RunnerError(
            f"Cannot read topic manifest {manifest_path}: {error}"
        ) from error


@contextmanager
def lock_topic(topic_dir: Path) -> Iterator[None]:
    lock_path = derive_lock_path(topic_dir)
    with lock_path.open("a", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RunnerError(f"Topic {topic_dir.name!r} is already locked.") from error
        yield


def ensure_current_cycle_dir(topic_dir: Path, topic: Topic) -> Path:
    cycle_dir = derive_cycle_dir(topic_dir, topic.current_cycle)
    cycle_dir.mkdir(exist_ok=True)
    return cycle_dir


def allocate_cycle(topic_dir: Path, topic: Topic) -> Path:
    cycle_dir = derive_cycle_dir(topic_dir, topic.current_cycle)
    if os.path.lexists(cycle_dir):
        raise RunnerError(
            f"Cycle directory {cycle_dir} already exists; "
            f"refusing to record cycle {topic.current_cycle}."
        )
    save_topic(topic_dir, topic)
    cycle_dir.mkdir()
    return cycle_dir


def build_first_topic(topic: str) -> Topic:
    return Topic(
        topic=topic,
        current_cycle=1,
        next_turn="plan",
        brief_cycle=1,
    )


def has_plan_attempts(cycle_dir: Path) -> bool:
    try:
        entries = os.scandir(cycle_dir)
    except FileNotFoundError:
        return False
    with entries:
        return any(
            entry.name.startswith("plan-") and entry.is_file() for entry in entries
        )


def is_current_cycle_unused(topic: Topic, cycle_dir: Path) -> bool:
    return topic.next_turn == "plan" and not has_plan_attempts(cycle_dir)


def is_current_cycle_terminal(topic: Topic) -> bool:
    return topic.next_turn in ("accepted", "rejected")


def allocate_next_cycle(topic_dir: Path, topic: Topic) -> Path:
    next_cycle_number = topic.current_cycle + 1
    next_topic = replace(
        topic,
        current_cycle=next_cycle_number,
        next_turn="plan",
        brief_cycle=next_cycle_number,
        feedback_cycle=None,
        implementation_attempt=None,
    )
    return allocate_cycle(topic_dir, next_topic)


def prepare_topic(topic_dir: Path, abandon_incomplete_cycle: bool) -> Path:
    """Requires an existing topic directory whose lock the caller already holds."""
    topic = load_topic(topic_dir)
    if topic is None:
        return allocate_cycle(topic_dir, build_first_topic(topic_dir.name))

    current_cycle_dir = derive_cycle_dir(topic_dir, topic.current_cycle)
    if is_current_cycle_unused(topic, current_cycle_dir):
        return ensure_current_cycle_dir(topic_dir, topic)
    if is_current_cycle_terminal(topic) or abandon_incomplete_cycle:
        return allocate_next_cycle(topic_dir, topic)
    raise RunnerError(
        f"Cycle directory {current_cycle_dir} contains started work; "
        "pass --abandon-incomplete-cycle to allocate the next cycle."
    )


def derive_attempt_path(
    cycle_dir: Path, turn: TurnName, number: int, suffix: str
) -> Path:
    return cycle_dir / f"{turn}-{number:02d}{suffix}"


@dataclass(frozen=True)
class Attempt:
    cycle_dir: Path
    turn: TurnName
    number: int

    @property
    def transcript_path(self) -> Path:
        return derive_attempt_path(self.cycle_dir, self.turn, self.number, ".jsonl")

    @property
    def stderr_path(self) -> Path:
        return derive_attempt_path(
            self.cycle_dir, self.turn, self.number, ".stderr.txt"
        )

    @property
    def handoff_path(self) -> Path:
        return derive_attempt_path(
            self.cycle_dir, self.turn, self.number, ".handoff.json"
        )

    @property
    def chat_stdout_path(self) -> Path:
        return derive_attempt_path(
            self.cycle_dir, self.turn, self.number, ".create-chat.stdout.txt"
        )

    @property
    def chat_stderr_path(self) -> Path:
        return derive_attempt_path(
            self.cycle_dir, self.turn, self.number, ".create-chat.stderr.txt"
        )


def find_next_attempt_number(cycle_dir: Path, turn: TurnName) -> int:
    """One past every attempt file of this turn already in the cycle directory."""
    prefix = f"{turn}-"
    highest_number = 0
    with os.scandir(cycle_dir) as entries:
        for entry in entries:
            if not entry.name.startswith(prefix) or not entry.is_file():
                continue
            number_text, separator, _ = entry.name[len(prefix) :].partition(".")
            if not separator or not number_text.isdecimal():
                continue
            highest_number = max(highest_number, int(number_text))
    return highest_number + 1


def allocate_attempt(cycle_dir: Path, turn: TurnName) -> Attempt:
    """Reserve the next attempt number by creating its transcript, then its stderr.

    An interruption between the two creations leaves a lone transcript that still
    consumes the number, so history is never overwritten.
    """
    attempt = Attempt(
        cycle_dir=cycle_dir,
        turn=turn,
        number=find_next_attempt_number(cycle_dir, turn),
    )
    for attempt_path in (attempt.transcript_path, attempt.stderr_path):
        attempt_path.touch(exist_ok=False)
    return attempt


class LiveSink:
    """A binary sink that stops writing and points at /dev/null once its reader leaves."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._is_open = True

    def write(self, chunk: bytes) -> None:
        if not self._is_open:
            return
        try:
            self._stream.write(chunk)
            self._stream.flush()
        except BrokenPipeError:
            self._disable()

    def _disable(self) -> None:
        self._is_open = False
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull_fd, self._stream.fileno())
        finally:
            os.close(devnull_fd)


class LiveOutput:
    """Invocation-scoped live sinks over binary stdout and stderr; see the failure policy."""

    def __init__(self, stdout: BinaryIO, stderr: BinaryIO) -> None:
        self._stdout = LiveSink(stdout)
        self._stderr = LiveSink(stderr)

    def write_stdout(self, chunk: bytes) -> None:
        self._stdout.write(chunk)

    def write_stderr(self, chunk: bytes) -> None:
        self._stderr.write(chunk)

    def report(self, message: str) -> None:
        self.write_stderr(f"{message}\n".encode())


class Cancellation:
    """Records SIGINT/SIGTERM without interrupting Python code and exposes a wakeup descriptor."""

    def __init__(self, wakeup_fd: int, wakeup_write_fd: int) -> None:
        self.wakeup_fd = wakeup_fd
        self._wakeup_write_fd = wakeup_write_fd
        self._recorded_signal: str | None = None

    def record(self, signal_number: int) -> None:
        if self._recorded_signal is not None:
            return
        self._recorded_signal = signal.Signals(signal_number).name
        os.write(self._wakeup_write_fd, b"\x00")

    def raise_if_requested(self) -> None:
        if self._recorded_signal is None:
            return
        raise Cancelled(f"{self._recorded_signal} received; stopped at a safe point.")


@dataclass(frozen=True)
class Invocation:
    live_output: LiveOutput
    cancellation: Cancellation


@contextmanager
def defer_cancellation() -> Iterator[Cancellation]:
    """Record SIGINT and SIGTERM for the enclosing body instead of interrupting it."""
    wakeup_read_fd, wakeup_write_fd = os.pipe()
    os.set_blocking(wakeup_read_fd, False)
    os.set_blocking(wakeup_write_fd, False)
    cancellation = Cancellation(wakeup_read_fd, wakeup_write_fd)

    def record_signal(signal_number: int, frame: FrameType | None) -> None:
        cancellation.record(signal_number)

    previous_handlers = {
        signal_number: signal.signal(signal_number, record_signal)
        for signal_number in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        yield cancellation
    finally:
        for signal_number, previous_handler in previous_handlers.items():
            signal.signal(signal_number, previous_handler)
        os.close(wakeup_read_fd)
        os.close(wakeup_write_fd)


class LineFramer:
    """Splits raw stdout chunks into lines without interpreting their bytes."""

    def __init__(self, on_line: Callable[[bytes], None] | None) -> None:
        self._on_line = on_line
        self._pending = bytearray()

    def feed(self, chunk: bytes) -> None:
        self._pending.extend(chunk)
        while (newline_index := self._pending.find(b"\n")) >= 0:
            line = bytes(self._pending[:newline_index])
            del self._pending[: newline_index + 1]
            self._deliver(line)

    def finish(self) -> None:
        if not self._pending:
            return
        line = bytes(self._pending)
        self._pending.clear()
        self._deliver(line)

    def _deliver(self, line: bytes) -> None:
        if self._on_line is not None:
            self._on_line(line)


def spawn_process(command: list[str], working_dir: Path) -> subprocess.Popen[bytes]:
    """The only place that starts an external program; no child can read operator input."""
    return subprocess.Popen(
        command,
        cwd=working_dir,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def empty_process_group(process_group_id: int) -> None:
    """Kill whatever remains of the group and wait, bounded, until it disappears."""
    try:
        os.killpg(process_group_id, signal.SIGKILL)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + PROCESS_GROUP_EMPTY_TIMEOUT_SECONDS
    while True:
        try:
            os.killpg(process_group_id, 0)
        except ProcessLookupError:
            return
        if time.monotonic() >= deadline:
            raise RunnerError(
                f"Process group {process_group_id} did not empty within "
                f"{PROCESS_GROUP_EMPTY_TIMEOUT_SECONDS} seconds."
            )
        time.sleep(PROCESS_GROUP_POLL_SECONDS)


def abort_process_group(process: subprocess.Popen[bytes]) -> None:
    """Stop the child's whole group, reap its leader and wait until the group empties."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=ABORT_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
    empty_process_group(process.pid)


def pump_streams(
    process: subprocess.Popen[bytes],
    stdout_file: BinaryIO,
    stderr_file: BinaryIO,
    invocation: Invocation,
    mirror_stdout: bool,
    on_stdout_line: Callable[[bytes], None] | None,
) -> None:
    stdout_fd = process.stdout.fileno()
    stderr_fd = process.stderr.fileno()
    wakeup_fd = invocation.cancellation.wakeup_fd
    selector = selectors.DefaultSelector()
    selector.register(stdout_fd, selectors.EVENT_READ)
    selector.register(stderr_fd, selectors.EVENT_READ)
    selector.register(wakeup_fd, selectors.EVENT_READ)
    framer = LineFramer(on_stdout_line)
    remaining_stream_fds = {stdout_fd, stderr_fd}
    try:
        while remaining_stream_fds:
            for key, _ in selector.select():
                if key.fd == wakeup_fd:
                    invocation.cancellation.raise_if_requested()
                    continue
                chunk = os.read(key.fd, STREAM_READ_SIZE)
                if not chunk:
                    selector.unregister(key.fd)
                    remaining_stream_fds.discard(key.fd)
                elif key.fd == stdout_fd:
                    stdout_file.write(chunk)
                    if mirror_stdout:
                        invocation.live_output.write_stdout(chunk)
                    framer.feed(chunk)
                else:
                    stderr_file.write(chunk)
                    invocation.live_output.write_stderr(chunk)
        framer.finish()
    finally:
        selector.close()


def run_process(
    command: list[str],
    working_dir: Path,
    stdout_path: Path,
    stderr_path: Path,
    invocation: Invocation,
    *,
    mirror_stdout: bool = True,
    on_stdout_line: Callable[[bytes], None] | None = None,
) -> int:
    """Run one attempt to completion, retaining both streams and leaving no descendant.

    Cancellation is honoured before the spawn and on every selector pass; any abort
    while the child exists stops its whole process group before the exception leaves.
    """
    invocation.cancellation.raise_if_requested()
    with (
        stdout_path.open("ab", buffering=0) as stdout_file,
        stderr_path.open("ab", buffering=0) as stderr_file,
        spawn_process(command, working_dir) as process,
    ):
        try:
            pump_streams(
                process,
                stdout_file,
                stderr_file,
                invocation,
                mirror_stdout,
                on_stdout_line,
            )
        except BaseException:
            abort_process_group(process)
            raise
        exit_status = process.wait()
        empty_process_group(process.pid)
        return exit_status


@dataclass(frozen=True)
class NativeSession:
    session_id: str | None  # absent only when Codex starts: it reports its own ID
    established: bool  # True: resume this exact session
    pi_session_path: Path | None = None  # Pi resume only: the established session file


def check_bypass_supported(
    role_name: RoleName, role: Role, bypass_permissions: bool
) -> None:
    if bypass_permissions and role.cli == "pi":
        raise RunnerError(
            f"Cannot bypass permissions for the {role_name}: pi has no native "
            f"approval-bypass flag; rerun without --{role_name}-bypass-permissions."
        )


def build_create_chat_command() -> list[str]:
    return ["agent", "create-chat"]


def build_turn_command(
    role: Role,
    working_dir: Path,
    topic_dir: Path,
    prompt: str,
    session: NativeSession,
    bypass_permissions: bool,
) -> list[str]:
    match role.cli:
        case "agent":
            options = build_agent_options(
                role, working_dir, topic_dir, session, bypass_permissions
            )
        case "pi":
            options = build_pi_options(role, topic_dir, session)
        case "claude":
            options = build_claude_options(role, topic_dir, session, bypass_permissions)
        case "codex":
            options = build_codex_options(
                role, working_dir, topic_dir, session, bypass_permissions
            )
    return [*options, prompt]


def build_agent_options(
    role: Role,
    working_dir: Path,
    topic_dir: Path,
    session: NativeSession,
    bypass_permissions: bool,
) -> list[str]:
    options = ["agent", "-p", "--output-format", "stream-json", "--model", role.model]
    options += ["--workspace", str(working_dir), "--add-dir", str(topic_dir)]
    if bypass_permissions:
        options.append("--force")
    return [*options, "--resume", require_session_id(role, session)]


def build_pi_options(role: Role, topic_dir: Path, session: NativeSession) -> list[str]:
    """Pi resumes by exact session file so a vanished session cannot silently fork."""
    options = ["pi", "-p", "--mode", "json", "--model", role.model]
    options += ["--session-dir", str(derive_pi_sessions_dir(topic_dir))]
    if session.established:
        return [*options, "--session", str(require_pi_session_path(role, session))]
    return [*options, "--session-id", require_session_id(role, session)]


def build_claude_options(
    role: Role, topic_dir: Path, session: NativeSession, bypass_permissions: bool
) -> list[str]:
    """Claude's --add-dir is variadic, so another option must always follow it."""
    options = ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    options += ["--model", role.model, "--add-dir", str(topic_dir)]
    if bypass_permissions:
        options += ["--permission-mode", "bypassPermissions"]
    session_option = "--resume" if session.established else "--session-id"
    return [*options, session_option, require_session_id(role, session)]


def build_codex_options(
    role: Role,
    working_dir: Path,
    topic_dir: Path,
    session: NativeSession,
    bypass_permissions: bool,
) -> list[str]:
    """Codex rejects sandbox options after resume, so every option precedes it."""
    options = ["codex", "exec", "--json", "--model", role.model]
    options += ["--cd", str(working_dir)]
    if bypass_permissions:
        options.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        options += ["--sandbox", "workspace-write", "--add-dir", str(topic_dir)]
    if session.established:
        options += ["resume", require_session_id(role, session)]
    return options


def require_session_id(role: Role, session: NativeSession) -> str:
    if session.session_id is None:
        raise RunnerError(f"Cannot build a {role.cli} launch without a session ID.")
    return session.session_id


def require_pi_session_path(role: Role, session: NativeSession) -> Path:
    if session.pi_session_path is None:
        raise RunnerError(
            f"Cannot resume {role.cli} without its established session file."
        )
    return session.pi_session_path


def decode_json_object(line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return record if isinstance(record, dict) else None


def is_pi_session_header(
    record: dict[str, Any] | None, session_id: str, working_dir: Path
) -> bool:
    return (
        record is not None
        and record.get("type") == "session"
        and record.get("id") == session_id
        and record.get("cwd") == str(working_dir)
    )


def find_pi_session_path(
    topic_dir: Path, session_id: str, working_dir: Path
) -> Path | None:
    sessions_dir = derive_pi_sessions_dir(topic_dir)
    if not sessions_dir.is_dir():
        return None
    matching_paths = []
    for session_path in sorted(sessions_dir.iterdir()):
        if not session_path.is_file():
            continue
        with session_path.open("rb") as session_file:
            first_line = session_file.readline()
        record = decode_json_object(first_line)
        if is_pi_session_header(record, session_id, working_dir):
            matching_paths.append(session_path)
    if len(matching_paths) > 1:
        raise RunnerError(
            f"Found {len(matching_paths)} pi session files for {session_id} "
            f"in {sessions_dir}."
        )
    return matching_paths[0] if matching_paths else None


@dataclass
class NativeStream:
    """What a turn's stdout reported, from lines that decode as strict UTF-8 JSON
    objects; other lines are ignored."""

    first_record: dict[str, Any] | None = None
    session_id: str | None = None
    working_dir: Path | None = None
    completion: Literal["succeeded", "failed"] | None = None

    def observe_line(self, cli: CliName, line: bytes) -> None:
        record = decode_json_object(line)
        if record is None:
            return
        if self.first_record is None:
            self.first_record = record
        match (cli, record.get("type")):
            case ("pi", "session"):
                self._remember_identity(record.get("id"), record.get("cwd"))
            case ("agent" | "claude", "system") if record.get("subtype") == "init":
                self._remember_identity(record.get("session_id"), record.get("cwd"))
            case ("codex", "thread.started"):
                self._remember_identity(record.get("thread_id"), None)
            case ("pi", "message_end") if record["message"].get("role") == "assistant":
                self._remember_completion(record["message"].get("stopReason") == "stop")
            case ("agent" | "claude", "result"):
                self._remember_completion(
                    record.get("subtype") == "success"
                    and record.get("is_error") is False
                )
            case ("codex", "turn.completed" | "turn.failed"):
                self._remember_completion(record["type"] == "turn.completed")

    def _remember_identity(self, session_id: Any, working_dir: Any) -> None:
        if isinstance(session_id, str):
            self.session_id = session_id
        if isinstance(working_dir, str):
            self.working_dir = Path(working_dir)

    def _remember_completion(self, succeeded: bool) -> None:
        self.completion = "succeeded" if succeeded else "failed"


def save_role_session(
    topic_dir: Path, topic: Topic, role: Role, session_id: str
) -> None:
    role.session_id = session_id
    save_topic(topic_dir, topic)


def read_created_chat_id(chat_stdout_path: Path) -> str | None:
    match = CANONICAL_UUID_LINE_PATTERN.fullmatch(chat_stdout_path.read_bytes())
    return match[1].decode() if match else None


def create_agent_chat(
    working_dir: Path, attempt: Attempt, invocation: Invocation
) -> str:
    exit_status = run_process(
        build_create_chat_command(),
        working_dir,
        attempt.chat_stdout_path,
        attempt.chat_stderr_path,
        invocation,
        mirror_stdout=False,
    )
    session_id = read_created_chat_id(attempt.chat_stdout_path)
    if exit_status != 0 or session_id is None:
        raise RunnerError(
            f"agent create-chat exited {exit_status} without one canonical session "
            f"ID; see {attempt.chat_stdout_path} and {attempt.chat_stderr_path}."
        )
    return session_id


def resume_native_session(
    topic_dir: Path, role_name: RoleName, role: Role, working_dir: Path
) -> NativeSession:
    if role.cli != "pi":
        return NativeSession(session_id=role.session_id, established=True)
    pi_session_path = find_pi_session_path(topic_dir, role.session_id, working_dir)
    if pi_session_path is None:
        raise RunnerError(
            f"Cannot resume the {role_name} {role.cli} session {role.session_id}: "
            f"no session file in {derive_pi_sessions_dir(topic_dir)}."
        )
    return NativeSession(
        session_id=role.session_id, established=True, pi_session_path=pi_session_path
    )


def select_native_session(
    topic_dir: Path,
    topic: Topic,
    role_name: RoleName,
    role: Role,
    working_dir: Path,
    attempt: Attempt,
    invocation: Invocation,
) -> NativeSession:
    if role.session_id is not None:
        return resume_native_session(topic_dir, role_name, role, working_dir)
    match role.cli:
        case "agent":
            session_id = create_agent_chat(working_dir, attempt, invocation)
            save_role_session(topic_dir, topic, role, session_id)
            return NativeSession(session_id=session_id, established=True)
        case "pi" | "claude":
            return NativeSession(session_id=str(uuid.uuid4()), established=False)
        case "codex":
            return NativeSession(session_id=None, established=False)


def build_stream_observer(
    role_name: RoleName,
    role: Role,
    working_dir: Path,
    native_session: NativeSession,
    stream: NativeStream,
) -> Callable[[bytes], None]:
    def observe_line(line: bytes) -> None:
        stream.observe_line(role.cli, line)
        if role.cli != "pi" or not native_session.established:
            return
        if stream.first_record is None:
            return
        session_id = require_session_id(role, native_session)
        if is_pi_session_header(stream.first_record, session_id, working_dir):
            return
        raise RunnerError(
            f"The {role_name} pi session {session_id} was replaced: its stream "
            f"began with {stream.first_record!r}."
        )

    return observe_line


def reports_identity(stream: NativeStream, session_id: str, working_dir: Path) -> bool:
    return stream.session_id == session_id and (
        stream.working_dir is None or stream.working_dir == working_dir
    )


def record_session_evidence(
    topic_dir: Path,
    topic: Topic,
    role: Role,
    working_dir: Path,
    native_session: NativeSession,
    stream: NativeStream,
) -> None:
    if native_session.established:
        return
    session_id = native_session.session_id or stream.session_id
    if session_id is None:
        return
    if role.cli == "pi":
        started = find_pi_session_path(topic_dir, session_id, working_dir) is not None
    else:
        started = reports_identity(stream, session_id, working_dir)
    if started:
        save_role_session(topic_dir, topic, role, session_id)


def confirm_native_success(
    role_name: RoleName,
    role: Role,
    working_dir: Path,
    native_session: NativeSession,
    stream: NativeStream,
    exit_status: int,
    attempt: Attempt,
) -> None:
    expected_session_id = native_session.session_id or stream.session_id
    if (
        exit_status == 0
        and stream.completion == "succeeded"
        and expected_session_id is not None
        and reports_identity(stream, expected_session_id, working_dir)
    ):
        return
    raise RunnerError(
        f"The {role_name} {role.cli} session "
        f"{expected_session_id or '<unestablished>'} did not succeed: "
        f"exit status {exit_status}, "
        f"completion {stream.completion or 'missing'}, "
        f"identity {stream.session_id or 'missing'}; see {attempt.stderr_path}."
    )


def run_session(
    topic_dir: Path,
    topic: Topic,
    role_name: RoleName,
    prompt: str,
    attempt: Attempt,
    bypass_permissions: bool,
    invocation: Invocation,
) -> None:
    role = topic.reviewer if role_name == "reviewer" else topic.implementor
    check_bypass_supported(role_name, role, bypass_permissions)
    working_dir = topic.working_dir
    stream = NativeStream()
    native_session = select_native_session(
        topic_dir, topic, role_name, role, working_dir, attempt, invocation
    )
    try:
        command = build_turn_command(
            role, working_dir, topic_dir, prompt, native_session, bypass_permissions
        )
        exit_status = run_process(
            command,
            working_dir,
            attempt.transcript_path,
            attempt.stderr_path,
            invocation,
            on_stdout_line=build_stream_observer(
                role_name, role, working_dir, native_session, stream
            ),
        )
    finally:
        record_session_evidence(
            topic_dir, topic, role, working_dir, native_session, stream
        )
    confirm_native_success(
        role_name, role, working_dir, native_session, stream, exit_status, attempt
    )


def validate_topic_slug(topic: str) -> None:
    if TOPIC_SLUG_PATTERN.fullmatch(topic) is None:
        raise RunnerError(
            f"Invalid topic {topic!r}: expected a lowercase hyphen-separated slug."
        )


def resolve_agents_repo_root_dir() -> Path:
    agents_repo_root_value = os.environ.get("AGENTS_REPO_ROOT", "")
    if not agents_repo_root_value.strip():
        raise RunnerError("AGENTS_REPO_ROOT must be set to a non-empty path.")
    return Path(agents_repo_root_value).resolve()


def run_prepare_command(topic: str, abandon_incomplete_cycle: bool) -> Path:
    validate_topic_slug(topic)
    try:
        agents_repo_root_dir = resolve_agents_repo_root_dir()
        topic_dir = derive_topic_dir(agents_repo_root_dir, topic)
        topic_dir.mkdir(parents=True, exist_ok=True)
        with lock_topic(topic_dir):
            return prepare_topic(topic_dir, abandon_incomplete_cycle)
    except OSError as error:
        raise RunnerError(f"Cannot prepare topic {topic!r}: {error}") from error


def parse_arguments(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Prepare implementor/reviewer cycles.")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser(
        "prepare",
        help="Prepare the next cycle directory for a topic.",
    )
    prepare_parser.add_argument("--topic", required=True)
    prepare_parser.add_argument("--abandon-incomplete-cycle", action="store_true")
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> int:
    live_output = LiveOutput(sys.stdout.buffer, sys.stderr.buffer)
    parsed_arguments = parse_arguments(arguments)
    try:
        if parsed_arguments.command == "prepare":
            cycle_dir = run_prepare_command(
                parsed_arguments.topic,
                parsed_arguments.abandon_incomplete_cycle,
            )
            live_output.write_stdout(f"{cycle_dir}\n".encode())
        return 0
    except RunnerError as error:
        live_output.report(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
