"""Shared support for YoutubeDL fakes."""

import functools
from typing import Any


class ReplaysExtraction:
    """For fakes that simulate the download inside extract_info(url, download=True).

    The engine downloads by handing its pre-extraction result to process_ie_result
    instead of extracting again. This mixin answers that call by replaying the fake's
    own extract_info with the URL it was last given, so each fake keeps one download path.
    """

    _replay_url: str | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        inner = cls.__dict__.get("extract_info")
        if inner is None:
            return

        @functools.wraps(inner)
        def extract_info(self: Any, url: str, *args: Any, **kw: Any) -> Any:
            self._replay_url = url
            return inner(self, url, *args, **kw)

        # Set dynamically, so the mixin itself declares no extract_info for the fakes to override.
        type.__setattr__(cls, "extract_info", extract_info)

    @staticmethod
    def sanitize_info(info: dict[str, Any], remove_private_keys: bool = False) -> dict[str, Any]:
        return dict(info)

    def process_ie_result(self, info: dict[str, Any], download: bool = True) -> Any:
        return self.extract_info(self._replay_url, download=download)  # pyrefly: ignore [missing-attribute] - provided by the fake
