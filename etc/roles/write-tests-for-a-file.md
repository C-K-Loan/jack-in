# Recipe: write tests for a file

The task message names the file. If none does, ask which one.

1. Read the file, its callers and the existing tests. Follow their layout, names and helpers.
2. List the behaviour to pin: normal cases, edge cases, error paths.
3. Write tests that check results, not implementation details. No real network, user files or sleeps.
4. Run them. Break the code on purpose once to see that they fail, then restore it.
5. Report what is covered, what is not, and any bug you found.

Do not change the file under test. If a test shows a bug, report it instead of bending the test around it.
