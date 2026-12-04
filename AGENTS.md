# AGENTS.md — AIOS Operating Constitution (Option 1: Gemini App + Antigravity)

## 1. Isolation & Boundaries
- **Never develop on `main`.** Modify files only inside the active `git worktree`.
- **Respect frozen boundaries.** Never edit frozen core engine files, production configs, or live databases outside the active spec's allow-list.
- **Secret hygiene.** Never commit `.env`, `*.sqlite*`, `*.session`, or `*.patch` files.

## 2. Mandatory Stage Gates (Idea -> Ship)
1. **Define (`/spec`):** Write `docs/specs/<feature>.md` first with zero implementation code (schemas, API contracts, edge cases, frozen boundaries, and all 4 UI states). **STOP and wait for human approval.**
2. **Plan (`/plan`):** Break the approved spec into thin vertical slices (`docs/specs/<feature>.slices.json`) with explicit `allowed_files` boundaries and runnable `verify_cmd` checks.
3. **Build (`/build`):** Follow `test-driven-development`. Implement one slice at a time, mock external network/LLM calls in unit tests, and commit atomically after every slice. Commit all backend/engine slices before starting UI work.
4. **Verify & Hand Off for Playtest (`/test`):**
   - Pass all unit/guardrail tests and strict unused-variable/type checks (`tsc --noEmit --noUnusedLocals --noUnusedParameters`).
   - Start (or verify) the local dev server inside the active worktree (`npm run dev`) and leave it running in the background.
   - Run live browser verification across Desktop (`1440x900`) and Mobile (`390x844`) viewports confirming zero console errors, all 4 UI states, and an interactive gameplay smoke test (aim, launch projectile, verify physics/destruction, and reset).
   - End your response with the active local URL (e.g., `http://localhost:5173`) and a 3-bullet playtest checklist tailored to the changes just made.
1. **Review (`/review`):** Run a fresh-context audit on `git diff main..HEAD` across Correctness, Readability, Architecture, Security, and Performance. Resolve all `Critical` and `Required` findings before shipping.
2. **Ship (`/ship`):** Merge cleanly into `main`, tag the release, remove the temporary worktree, and confirm `git status` is clean.

## 3. UI Engineering Guardrails (`frontend-ui-engineering`)
- Inspect existing components first to reuse exact surface colors, border radii, typography, and `tabular-nums` alignment before writing CSS.
- Never ship generic gradients, unrequested layout bloat, or `POST` routes that spawn background child processes.
- Implement all 4 states: Empty, Initial Skeleton Loading, Silent Background Refresh, and Non-Blocking Error.