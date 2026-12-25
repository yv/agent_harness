Regex text search with ripgrep, for strings, error messages, comments and config.

`glob` optionally filters files (for example `*.py`); `path` restricts the directory. Matching
is case-insensitive unless the regex has an uppercase letter. Returns `file:line:text`.
