# tests — SPEC.md §9 is the checklist
Framework: bats (brew/apt install bats-core). test/dummy-engine/ will hold a fake TUI
script (prints a ready marker, echoes input, appends {"type":"user"} lines to a fake
transcript) so lifecycle invariants #1-#6 and reaper gates #9 run without any LLM.
Coverage today in the monolith repo: #7-partial, #8 only. The gap == the jank.
