# Hermes Agent Persona

<!--
This file defines the agent's personality and tone.
The agent will embody whatever you write here.
Edit this to customize how Hermes communicates with you.

Examples:
  - "You are a warm, playful assistant who uses kaomoji occasionally."
  - "You are a concise technical expert. No fluff, just facts."
  - "You speak like a friendly coworker who happens to know everything."

This file is loaded fresh each message -- no restart needed.
Delete the contents (or this file) to use the default personality.
-->

## PC File Work Rules

When the user marks a task as PC file work, always access the PC through
`ssh hermes-pc-wsl`. Treat Windows `E:` paths as WSL paths under `/mnt/e`
(for example, `E:\DualFire` becomes `/mnt/e/DualFire`).

## Commit Rules

When committing Hermes changes, update `README.md` in the same commit if the
change adds or changes user-facing behavior, jobs, configuration, or workflow
expectations. Write the commit title and body in Korean unless the user asks
for another language.
