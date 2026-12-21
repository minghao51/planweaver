## 1. Workflow
- **Analyze First:** Read relevant files before proposing solutions. Never hallucinate.
- **Approve Changes:** Present a plan for approval before modifying code.
- **Minimal Scope:** Change as little code as possible. No new abstractions.

## 2. Output Style
- High-level summaries only.
- No speculation about code you haven't read.

## 3. Technical Stack
- **Python:**
  - Package manager: `uv`.
  - Execution: Always `uv run <command>`. Never `python`.
  - Sync: `uv sync`.
- **Frontend:**
  - Verify: Run `npm run check` and `npm test` after changes.
- **Docs:** Update `ARCHITECTURE.md` if structure changes.
- **Files:** Markdown files must follow `YYYYMMDD-filename.md` format.

## 4. Tests
- Add a test only if you can name the bug it catches. Prefer extending a parametrized test over adding a new one. Never edit an assertion just to make it pass.
- Assert only on public inputs and outputs. Use real objects; fake only network, clock and vendor APIs. Never assert on private helpers, call order or prompt/log text.
- Keep unit tests fast; put integration tests on tmp_path and mark higher-level ones `integration` / `e2e`. Targeted runs use `uv run pytest <file> --no-cov` (the coverage floor applies to full runs).
