# Repository Guidelines

## Project Structure & Module Organization
- `src/` hosts the FastAPI backend (routers in `src/routers/`, models in `src/models/`, config in `src/core/`).
- `ui/` contains the React + Vite frontend (`ui/src/pages/` for screens, `ui/src/lib/` for API helpers).
- `scripts/` and `seed_db.py` provide data seeding helpers.
- `docs/` holds architecture and API reference material.
- `config.yml` is the primary local configuration file; environment variables can override values.

## Build, Test, and Development Commands
- Backend run: `python src/main.py` (starts FastAPI on `0.0.0.0:8000` with reload).
- Backend deps: `pip install -r requirements.txt`.
- Seed sample data: `python scripts/seed_db.py` (expects MongoDB running).
- Frontend dev: `cd ui && npm run dev` (Vite dev server).
- Frontend build: `cd ui && npm run build`.
- Frontend lint: `cd ui && npm run lint`.

## Coding Style & Naming Conventions
- Python: 2-space indentation, PEP 8 style, `snake_case` for modules and functions.
- TypeScript/React: follow ESLint (`ui/eslint.config.js`); components use `PascalCase` (e.g., `CommandSets.tsx`).
- Prefer descriptive names tied to domain concepts (e.g., `command_sets`, `tasks`).

## Code Modification Rules
- Do not modify code unless the user gives an explicit code-modification instruction.
- Requests to inspect, investigate, explain, compare specs, or identify causes are read-only by default.
- Do not infer permission to edit from a reported bug or inconsistency; report findings first unless the user explicitly asks to change code.
- Documentation changes also require an explicit instruction to modify documentation or the relevant file.
- Do not build, start, or restart containers; if that is needed, tell the user what to run.

## DocIntel MCP responsibility boundary
- Before implementing or changing any DocIntel-related MCP capability, read `../membership/docs/plans/2026-10-09-docs-conversion-boundary-design.md` and check the proposed responsibility against that document and the user's latest instructions. MCP executes explicitly requested recognition or other bounded tool operations; Membership Docs owns business classification, association, orchestration, recovery decisions, budgets, and document lifecycle. Reuse existing tools and services; do not add or duplicate business control in MCP.

## Testing Guidelines
- No dedicated test framework is configured in this repo.
- Use `node test_llm.js` for quick LLM connectivity checks when needed.
- If adding tests, place them alongside the relevant layer (`src/` for backend, `ui/` for frontend) and document new commands here.

- PDF2MD query enhancement offline contracts: `.venv/bin/python -m pytest -q --no-cov tests/test_pdf2md_enhanced_table_query.py` (synthetic fixtures, provider stubs).
- PDF2MD calculation-sheet offline contracts: `.venv/bin/python -m pytest -q --no-cov tests/test_pdf2md_calculation_sheet.py` (source-bound fixtures and provider stubs).
- PDF2MD calculation processing/continuation offline contracts: `.venv/bin/python -m pytest -q --no-cov tests/test_pdf2md_calculation_processing.py` (shared synthetic fixture, identity/mode/budget and image transport stubs).

- Membership direct-read lifecycle offline contracts: `.venv/bin/python -m pytest --no-cov tests/test_direct_execution_lifecycle.py tests/test_direct_goal_coverage.py tests/test_planning_identity.py tests/test_membership_permission_records.py` (in-memory persistence, provider and tool stubs; no infrastructure).

- Membership setup negative boundaries: `.venv/bin/python -m pytest --no-cov tests/test_member_setup_negative_boundaries.py tests/test_membership_directory_lookup.py tests/test_membership_mcp_contracts.py` (complete directory, empty scope, ambiguity and permission fixtures; no business writes).

- Membership lost-write and restart isolation: `RUN_SYSTEM_COMMAND_MONGO_TEST=1 .venv/bin/python -m pytest --no-cov tests/test_write_reconciliation_transport_mongo.py tests/test_write_restart_process_mongo.py` (UUID remote task databases, in-memory business fixtures and temporary loopback HTTP test server; no real business writes).

- Membership retrieved-command format recovery: `.venv/bin/python -m pytest --no-cov tests/test_retrieved_command_selection.py tests/test_membership_planning_format_recovery.py tests/test_command_search_intent.py tests/test_membership_skill_planning.py tests/test_draft_repair_phase.py` (model stubs;one same-catalog correction,invalid identifiers remain rejected,no provider calls).

- Membership concrete member permission grants: `.venv/bin/python -m pytest --no-cov tests/test_permission_grant_outcomes.py tests/test_permission_grant_evidence.py`; `RUN_SYSTEM_COMMAND_MONGO_TEST=1 .venv/bin/python -m pytest --no-cov tests/test_permission_grant_transport_mongo.py` (scoped grant/definition readback and authoritative decision fixtures, real HTTPClient and UUID task Mongo; no real grants or provider calls).

- Membership full core setup transport: `RUN_SYSTEM_COMMAND_MONGO_TEST=1 .venv/bin/python -m pytest --no-cov tests/test_core_setup_transport_mongo.py` (six-step synthetic model plan, real HTTPClient, UUID remote task Mongo, in-memory department/position/member state; no real business writes).

- Membership configured planning deadlines: `.venv/bin/python -m pytest --no-cov tests/test_membership_planning_budget.py tests/test_membership_llm_client.py tests/test_execution_lifecycle.py`; `RUN_SYSTEM_COMMAND_MONGO_TEST=1 .venv/bin/python -m pytest --no-cov tests/test_automatic_recovery_mongo.py` (provider metadata/model stubs, UUID remote task databases, no business writes).

- Membership assistant privacy and ownership: `.venv/bin/python -m pytest --no-cov tests/test_assistant_log_privacy.py`; `RUN_SYSTEM_COMMAND_MONGO_TEST=1 .venv/bin/python -m pytest --no-cov tests/test_task_security_audit_mongo.py` (synthetic private markers, UUID task databases, no model or real business operations).

- Membership resource lifecycle offline contracts: `.venv/bin/python -m pytest --no-cov tests/test_resource_lifecycle_outcomes.py tests/test_resource_lifecycle_execution.py tests/test_resource_creation_contracts.py tests/test_resource_lookup_contracts.py` (synthetic resources/grants, memory persistence and MockTransport; tenant/identity and authorization failures, lost-response readback without replay; no provider, database or business writes).

- Membership permission lifecycle and recovery: `.venv/bin/python -m pytest --no-cov tests/test_permission_management_lifecycle.py tests/test_permission_revocation_execution.py tests/test_permission_readback_links.py tests/test_permission_readonly_reverification.py tests/test_permission_replacement_execution.py tests/test_permission_grant_outcomes.py tests/test_permission_grant_evidence.py` (synthetic tenant/subject/grant fixtures and MockTransport; exact revoke preservation, same-task replacement, role outcomes and fresh read-only verification without replay; no provider or real business writes).

## Commit & Pull Request Guidelines
- Commit history is lightweight and sentence-case (e.g., "Release v1.0.0..."). Keep summaries short and clear.
- PRs should include a brief summary, testing notes, and screenshots for UI changes.
- Link related issues or design docs from `docs/` when applicable.

## Configuration & Security Tips
- Backend config loads from `config.yml` and `.env` values (e.g., `MONGODB_URI`, `OPENAI_API_KEY`).
- Avoid committing secrets; keep API keys in environment variables or local config only.

<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.
<!-- CODEGRAPH_END -->
