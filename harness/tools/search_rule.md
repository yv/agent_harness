Structural search with a full ast-grep rule, for what a single pattern cannot express.

`rule` is YAML for the rule object. Keys: `pattern`, `kind`, `regex`, `inside`, `has`,
`follows`, `precedes`, `all`, `any`, `not`. Relational keys take a sub-rule and usually need
`stopBy: end`. Example, calls to `execute` inside any function whose name starts with `test_`:

    pattern: $C.execute($$$A)
    inside:
      kind: function_definition
      has: {field: name, regex: ^test_}
      stopBy: end

`lang` and `path` are as in `search_pattern`.
