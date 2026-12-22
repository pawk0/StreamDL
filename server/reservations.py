"""Output filenames that download tasks have reserved but may not have written yet."""

from server.utils import get_unique_base, sanitize_filename


class NameReservations:
    """The output filename stem each task reserved, compared case-insensitively.

    Files on disk only show names that a download has already started writing; these
    reservations also cover queued tasks and workers that have not created a file yet,
    so two tasks never pick the same output name. A task holds at most one name.

    Not thread-safe: DownloadManager calls it under its lock and applies these rules:
      - reserve: a task added with a usable title, a failed task that is retried, and
        a worker settling its planned output name (claim);
      - keep: while the task is listed and not cancelled, and until its files are deleted. A completed task's finished
        file has that name. A failed task's retry writes to it again, and its cleanup
        deletes the files under it when it is cleared, so no other task may take it;
      - release: once a cancelled or cleared failed task's files are deleted, and when a
        completed task is removed from the list.
    """

    def __init__(self) -> None:
        self._names: dict[str, str] = {}

    def __contains__(self, task_id: object) -> bool:
        return task_id in self._names

    def get(self, task_id: str) -> str | None:
        """The name a task holds, sanitized and lowercased, or None."""
        return self._names.get(task_id)

    def reserve(self, task_id: str, stem: str) -> None:
        """Make stem the task's name, replacing any name it held."""
        self._names[task_id] = sanitize_filename(stem).lower()

    def release(self, task_id: str) -> None:
        """Give up the task's name; a task without one is ignored."""
        self._names.pop(task_id, None)

    def conflicts(self, task_id: str, stem: str) -> set[str]:
        """Ids of the other tasks that hold stem."""
        name = sanitize_filename(stem).lower()
        return {tid for tid, held in self._names.items() if held == name and tid != task_id}

    def claim(self, task_id: str, download_dir: str, stem: str) -> str:
        """Reserve and return a stem that no other task holds and no file in download_dir uses.

        Returns stem itself when it is free, else stem with a " (n)" counter; the task's
        own current name never counts as taken.
        """
        taken = {held for tid, held in self._names.items() if tid != task_id}
        unique = get_unique_base(download_dir, stem, reserved_names=taken)
        self.reserve(task_id, unique)
        return unique
