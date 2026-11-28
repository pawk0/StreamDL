# Repository Guidelines

## Tooling (uv, project venv)

- Setup: `uv sync` (or `.\setup.bat --dev` on Windows), then `uv run playwright install chromium`.
- Lint: `uv run ruff check <path>`
- Types: `uv run pyrefly check`
- Tests: `uv run pytest`
- Without uv, call the venv interpreter instead, e.g. `.\.venv\Scripts\python.exe -m pytest`.

## Dependencies

- Declare dependencies in `pyproject.toml` (`[project]` for runtime, `[dependency-groups] dev` for tooling); `uv.lock` is the source of truth.
- Never hand-edit `uv.lock`, `requirements.txt` or `requirements-dev.txt`. After any dependency change run `uv lock`, then `uv export --no-dev --no-hashes -o requirements.txt` and `uv export --no-hashes -o requirements-dev.txt`, and commit all four files together.

## Code

- Every `# pyrefly: ignore` or `# noqa` needs a short reason, e.g. `# pyrefly: ignore [bad-assignment] - dynamic monkey-patch`.

## Testing

- **Live vs. Fast Test Execution**:
  - End-to-end integration tests that touch external networks are marked `@pytest.mark.live` and excluded by default via `[tool.pytest.ini_options]` in `pyproject.toml` (`addopts = -m "not live"`).
  - Always run fast, local unit/mock tests during development (`uv run pytest`).
  - Never run live tests unconditionally; only run `uv run pytest -m live` when explicitly verifying external network connectivity.
- **Parametrization vs. Multiple Assertions**:
  - **Parametrize** pure transformation functions, validators, and option matrices (e.g. quality options, provider configs) using `@pytest.mark.parametrize`. Each boundary case must run as an independent, descriptive test node.
  - **Use multiple assertions** for action workflows and state machine transitions where a single execution produces a compound state outcome (e.g., verifying `status`, `progress`, `filepath`, and `completed_at` of a finished download).

- Never read or write the repo's root `settings.json`, and never use the production port `7921`. Tests run through the `isolated_env` fixture in `tests/conftest.py`; do not bypass it or reset state manually in teardown.

## Architecture

- Core engines (e.g. `server/engine.py`) are provider-agnostic: no provider domains, URL patterns, or provider-specific headers.
- Capture and download must propagate the original request headers (`Referer`, `Origin`, `User-Agent`, `Cookie`) unchanged.
- Put third-party monkey-patches in compatibility modules (e.g. `server/patches.py`), not in core engines.
- Never weaken yt-dlp's unsafe-extension allowlist. Output files must be validated media types, never executable or shortcut extensions.

## Git Commit Standards
- Structure all commit messages using **Conventional Commits**:
  - Format: `<type>(<optional-scope>): <concise-description>`
  - Types: `fix`, `feat`, `refactor`, `test`, `chore`, `docs`, `perf`, `style`, `build`.
  - Body: Use bullet points detailing key structural changes, modernized patterns, or newly added configurations.
