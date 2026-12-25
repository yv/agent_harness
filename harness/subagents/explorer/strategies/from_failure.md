A stack trace or failing test was supplied. Its frames inside the repository were resolved for
you below, innermost last.

1. `read_span` the innermost frame first, then walk outward until you find where the wrong
   value or state is produced. The failing line is often not where the fault is.
2. For a failing test, read the test to learn the expected behaviour, then find the code under
   test with `find_symbol`.
