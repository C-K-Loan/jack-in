# Recipe: refactor safely

The task message names what to refactor and why. If none does, ask.

1. Run the tests first and note the result. Where the code is not covered, add tests that pin its current behaviour.
2. Change structure only, in small steps, running the tests after each.
3. Keep public names, outputs and error messages unless the task says otherwise.
4. A bug you notice is reported, not fixed in the same change.
5. Report what changed, what you ran before and after, and what could still differ.

Stop and ask if behaviour has to change. Commit or push only when asked.
