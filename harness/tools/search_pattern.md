Structural code search with ast-grep.

`pattern` is code in language `lang` with metavariables: `$NAME` matches one node, `$$$ARGS`
matches zero or more. Examples: `$OBJ.connect($$$A)`, `raise $E($$$A)`, `import $M`. The pattern
must be valid code in that language. `lang` is e.g. python, typescript, javascript, go, rust,
java. `path` optionally restricts the search to a file or directory.
