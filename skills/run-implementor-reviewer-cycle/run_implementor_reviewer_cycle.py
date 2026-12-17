import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, get_args

CliName = Literal["agent", "pi", "codex", "claude"]
Progress = Literal["plan", "implement", "review", "accepted", "rejected"]

TOPIC_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CYCLES_DIRECTORY_NAME = ".cycles"
MANIFEST_FILENAME = "topic.json"
LOCK_FILENAME = "lock"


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


def derive_topic_dir(agents_repo_root_dir: Path, topic: str) -> Path:
    return agents_repo_root_dir / CYCLES_DIRECTORY_NAME / topic


def derive_cycle_dir(topic_dir: Path, cycle_number: int) -> Path:
    return topic_dir / f"cycle-{cycle_number:02d}"


def derive_manifest_path(topic_dir: Path) -> Path:
    return topic_dir / MANIFEST_FILENAME


def derive_lock_path(topic_dir: Path) -> Path:
    return topic_dir / LOCK_FILENAME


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
    parser = argparse.ArgumentParser(
        description="Prepare implementor/reviewer cycles."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser(
        "prepare",
        help="Prepare the next cycle directory for a topic.",
    )
    prepare_parser.add_argument("--topic", required=True)
    prepare_parser.add_argument("--abandon-incomplete-cycle", action="store_true")
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> int:
    parsed_arguments = parse_arguments(arguments)
    try:
        if parsed_arguments.command == "prepare":
            cycle_dir = run_prepare_command(
                parsed_arguments.topic,
                parsed_arguments.abandon_incomplete_cycle,
            )
            print(cycle_dir)
        return 0
    except RunnerError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
