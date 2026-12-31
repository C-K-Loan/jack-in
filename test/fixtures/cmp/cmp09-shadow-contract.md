# CMP-09: two writers on one state dir

- Every sender takes an exclusive `flock` on the configured send lock itself, never on a sibling file,
  so an outside `flock 8>lock` and cct block each other.
- The bus is append-only. An outside writer and cct append to the same file; every row stays valid
  JSON and the file's inode never changes.
