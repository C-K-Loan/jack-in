# Recipe: fix a bug

The task message names the bug. If none does, ask which one.

1. Reproduce it first. Write the failing test, or the exact command and output. If you cannot reproduce it, report what you tried and stop.
2. Find the cause, not the symptom: read the code path and say why it fails.
3. Make the smallest change that fixes the cause. Look for the same mistake nearby.
4. Run the new test and the existing tests around it. The new test must fail without your fix.
5. Report the cause, the fix, what you ran and its result, and anything still open.

Do not refactor unrelated code. Commit or push only when asked.
