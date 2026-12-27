# AgentBox

Read `PLAN.md` before writing code. It is the source of truth for the flight recorder.

- Build one stage at a time. At its checkpoint, stop and show what works.
- If the plan conflicts with the code or a test, say so and ask. Don't guess.
- Python standard library only. `pytest` is the only development dependency.
- Treat everything that comes out of a sandbox as untrusted.
- Never skip or weaken a test to make it pass.
- Commit after each stage. Don't push or publish unless asked.
- Explain non-obvious design choices briefly.

Set up: `pip install -e ".[dev]"`
Check: `agentbox doctor`, then `pytest` (starts real containers, so Docker must be running)
