import pytest

from server.reservations import NameReservations


@pytest.mark.parametrize(("stem", "expected"), [
    ("My Clip", {"other"}),
    ("my clip", {"other"}),
    ('My: "Clip"', {"other"}),
    ("Something Else", set()),
])
def test_conflicts_match_sanitized_names_of_other_tasks(stem, expected):
    names = NameReservations()
    names.reserve("self", "My Clip")
    names.reserve("other", "MY CLIP")
    assert names.conflicts("self", stem) == expected


def test_claim_skips_names_held_by_others_and_on_disk(tmp_path):
    (tmp_path / "clip (1).mp4").write_bytes(b"done")
    names = NameReservations()
    assert names.claim("a", str(tmp_path), "clip") == "clip"
    assert names.claim("b", str(tmp_path), "Clip") == "Clip (2)"
    # A task's own name never counts as taken, so claiming again keeps it.
    assert names.claim("a", str(tmp_path), "clip") == "clip"
    assert (names.get("a"), names.get("b")) == ("clip", "clip (2)")


def test_reserve_replaces_and_release_frees_a_name():
    names = NameReservations()
    names.reserve("a", "First")
    names.reserve("a", "Second")
    assert names.get("a") == "second"
    assert not names.conflicts("b", "First")
    names.release("a")
    names.release("a")
    assert "a" not in names
    assert not names.conflicts("b", "Second")
