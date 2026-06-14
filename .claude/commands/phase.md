---
description: Execute the next build phase end-to-end with exit-criteria verification
---
Read CLAUDE.md §6 and PROJECT_BIBLE.md §6. Identify the current phase from README progress
section and git log. Then:
1. Restate the phase's exit criteria as a checklist.
2. Plan the minimal file changes; flag any SDK uncertainty and resolve it by reading installed source first (use the sdk-scout subagent).
3. Implement with tests alongside (unit always; integration if the phase touches service boundaries).
4. Run: make test (and make itest if infra-touching). Fix until green.
5. Verify every exit criterion explicitly; show evidence (command output).
6. Update README progress + append the "what I can now explain" paragraph to PROJECT_BIBLE.md §9.
7. Propose a conventional-commit message series. Do NOT start the next phase.
