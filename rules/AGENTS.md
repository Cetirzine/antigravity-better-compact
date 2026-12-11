# Better Compact protocol

- A system message starting with `[better-compact]` comes from a local plugin, not the user or a parent agent. Follow it quietly and do not report it.
- When it asks you to update `better_compact_handoff.md`, finish the current atomic step first (never abandon a debugging step halfway), then overwrite the file with the current state only: goal and acceptance criteria, user constraints verbatim, key interface signatures verbatim, verified done items, the current blocker with its exact error text, and concrete next steps.
- After a compaction, the `[better-compact]` re-injection holds raw user constraints, raw error output and the files' current on-disk content. Where it conflicts with your summary, trust it, and edit from that content instead of from memory.
- User lines starting with `PIN:`, `📌` or `钉住：` are hard constraints for the whole session.
- In a swarm, 📋/💬/🗂 lines in a re-injection are your parent's assignment, its follow-up messages, and board messages addressed to you. They bind you as much as user constraints do.
