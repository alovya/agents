import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest

SKILL_DIR = Path(__file__).resolve().parents[1] / "skills" / "run-implementor-reviewer-cycle"
RUNNER_PATH = SKILL_DIR / "run_implementor_reviewer_cycle.py"
sys.path.insert(0, str(SKILL_DIR))

import run_implementor_reviewer_cycle as runner  # noqa: E402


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
    reviewer = runner.Role(cli="claude", model="review-model", session_id="review-session")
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
    reviewer = runner.Role(cli="claude", model="review-model", session_id="review-session")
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
        runner.Topic(topic="widget", current_cycle=99, next_turn="accepted", brief_cycle=99),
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
        reviewer=runner.Role(cli="claude", model="review-model", session_id="review-session"),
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
