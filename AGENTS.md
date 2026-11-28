# Repository Guidelines

## Tooling (uv, project venv)

- Setup: `uv sync --locked` (or `.\setup.bat --dev` on Windows), then `uv run playwright install chromium`.
- Lint: `uv run ruff check <path>`
- Types: `uv run pyrefly check`
- Tests: `uv run pytest`
- Without uv, call the venv interpreter instead, e.g. `.\.venv\Scripts\python.exe -m pytest`.

## Dependencies

- Declare dependencies in `pyproject.toml` (`[project]` for runtime, `[dependency-groups] dev` for tooling); `uv.lock` is the source of truth.
- Never hand-edit `uv.lock`, `requirements.txt` or `requirements-dev.txt`. After any dependency change run `uv lock`, then `uv export --no-dev --no-hashes -o requirements.txt` and `uv export --no-hashes -o requirements-dev.txt`, and commit all four files together.
- `setup.bat` deliberately upgrades yt-dlp past the locked version because sites change often. Do not treat that drift as a bug.

## Code

- Every `# pyrefly: ignore` or `# noqa` needs a short reason, e.g. `# pyrefly: ignore [bad-assignment] - dynamic monkey-patch`.

## Testing

- Network tests are marked `@pytest.mark.live` and excluded by default. Run `uv run pytest -m live` only when asked to verify external connectivity.
- Parametrize pure functions, validators and option matrices; use several assertions in one test for workflows that produce a compound end state (e.g. a finished download's `status`, `progress`, `filepath` and `completed_at`).
- Never read or write the repo's root `settings.json`, and never use the production port `7921`. Tests run through the `isolated_env` fixture in `tests/conftest.py`; do not bypass it or reset state manually in teardown.

## Architecture

- Core engines (e.g. `server/engine.py`) are provider-agnostic: no provider domains, URL patterns, or provider-specific headers.
- Capture and download must never drop or overwrite caller-supplied `Referer`, `Origin`, `User-Agent` or cookies. Defaults may only fill gaps (e.g. deriving a missing `Origin` from `Referer`).
- Put third-party monkey-patches in compatibility modules (e.g. `server/patches.py`), not in core engines.
- Never weaken yt-dlp's unsafe-extension allowlist. Output files must be validated media types, never executable or shortcut extensions.

## Git Commit Standards

- Use **Conventional Commits**: `<type>(<optional-scope>): <concise-description>`.
- Types: `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `style`, `build`, `ci`, `chore`, `revert`.
- Mark breaking changes with `!` after the type/scope or a `BREAKING CHANGE:` footer.
- Add a bulleted body when the change is not obvious from the subject line.
