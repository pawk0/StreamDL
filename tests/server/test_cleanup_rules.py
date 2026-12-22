"""Which files cleanup deletes for a stopped task, decided without touching the disk."""

from pathlib import Path

import pytest

from server.cleanup import _Candidate, _should_remove

FOLDER = Path("downloads").absolute()
STARTED_AT = 1000.0
BEFORE, DURING = STARTED_AT - 60, STARTED_AT + 60


def should_remove(name, *, mtime=BEFORE, staged=False, target=None, title=None):
    """The decision for a file next to the task's one known output, or for a task with only a title."""
    folder = Path(str(FOLDER).lower())
    targets = {folder / target} if target else set()
    return _should_remove(_Candidate(FOLDER / name, folder / name, mtime, staged), targets, title, STARTED_AT)


@pytest.mark.parametrize(("name", "expected"), [
    ("clip.mp4.part", True),
    ("clip.mp4.ytdl", True),
    ("clip.mp4.part-frag3.part", True),
    ("clip.f137.mp4", True),
    ("clip.fhls-720p.mp4.part", True),
    ("clip.temp.mp4", True),
    ("clip.s01e01.mp4", False),
    ("clip (1).mp4.part", False),
    ("clip 2.mp4", False),
    ("other.mp4.part", False),
])
def test_unfinished_files_of_a_known_output_are_removed_whatever_their_age(name, expected):
    assert should_remove(name, target="clip.mp4") is expected


@pytest.mark.parametrize(("mtime", "staged", "expected"), [
    pytest.param(BEFORE, False, False, id="finished-before-the-task"),
    pytest.param(DURING, False, True, id="written-by-the-task"),
    pytest.param(STARTED_AT - 2, False, True, id="within-timestamp-tolerance"),
    pytest.param(STARTED_AT - 2.5, False, False, id="outside-timestamp-tolerance"),
    pytest.param(BEFORE, True, True, id="staging-folder-holds-no-finished-files"),
])
def test_the_output_itself_is_kept_only_when_it_predates_the_task(mtime, staged, expected):
    assert should_remove("clip.mp4", mtime=mtime, staged=staged, target="clip.mp4") is expected


@pytest.mark.parametrize(("name", "mtime", "expected"), [
    ("show.mp4.part", BEFORE, True),
    ("show.mp4.part-frag3.part", BEFORE, True),
    ("show.f137.mp4", BEFORE, True),
    ("show.temp.mp4", BEFORE, True),
    # An extension yt-dlp seldom writes counts only while the task could have written it.
    ("show.xyz.part", BEFORE, False),
    ("show.xyz.part", DURING, True),
    # Finished files, and other downloads whose name starts with this title.
    ("show.mp4", DURING, False),
    ("show.s01e01.mp4", DURING, False),
    ("show.s01e01.mp4.part", DURING, False),
    ("show 2.mp4.part", DURING, False),
])
def test_a_title_alone_matches_only_unfinished_files(name, mtime, expected):
    assert should_remove(name, mtime=mtime, title="show") is expected


def test_nothing_is_removed_for_a_task_without_output_or_title():
    assert should_remove("clip.mp4.part", mtime=DURING) is False
