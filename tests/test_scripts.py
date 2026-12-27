"""Scripts in the command line, classified by their text (permissions/scripts.py)."""

import dataclasses
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from agent_harness.permissions import (
    ClassifierConfig,
    CredentialSources,
    PolicyError,
    classify,
    default_policy,
    load_policy,
)
from agent_harness.permissions.lookups import DiskLook, split_statements
from agent_harness.permissions.scripts import Push, ScriptRules, Text, analyse, default_script_rules


def python(code, *argv, **options):
    return analyse(code, "python", argv, **options)


def javascript(code, *argv):
    return analyse(code, "javascript", argv)


def values(texts):
    return [t.value for t in texts]


# --- Python ------------------------------------------------------------------------------

PYTHON_READS = {
    "json table": """
import json, sys
from collections import Counter, defaultdict
rows = [json.loads(line) for line in open("runs.jsonl") if line.strip()]
by = defaultdict(list)
for r in rows:
    by[r["kind"]].append(r.get("score", 0))
for kind, scores in sorted(by.items(), key=lambda kv: -len(kv[1])):
    print(f"{kind:<20} {len(scores):>4} {sum(scores) / max(1, len(scores)):.2f}")
print(Counter(r["kind"] for r in rows).most_common(3))
""",
    "standard input": "import sys, json\nd = json.load(sys.stdin)\nprint(d['a'][0].keys())",
    "regex and slices": """
import re
from pathlib import Path
text = Path("src/app.py").read_text(encoding="utf-8")
for m in re.finditer(r"def (\\w+)", text):
    print(m.group(1), text[:m.start()].count("\\n") + 1)
""",
    "csv": "import csv\nfor row in csv.DictReader(open('a.csv', newline='')):\n    print(row['x'])",
    "try and format": """
try:
    print("{:>5} {}".format(1, "x"))
except (ValueError, KeyError) as e:
    print(type(e).__name__, e)
""",
}


@pytest.mark.parametrize("name", PYTHON_READS)
def test_analyses_in_python_only_read(name):
    script = python(PYTHON_READS[name])
    assert script.reasons == () and script.writes == () and not script.project
    assert None not in values(script.reads)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("import os; os.system('x')", "os.system"),
        ("import subprocess", "imports `subprocess`"),
        ("import urllib.request", "urllib.request"),
        ("from os import *", "imports `*`"),
        ("exec('1')", "`exec`"),
        ("getattr(1, 'x')", "getattr"),
        ("__import__('os')", "__import__"),
        ("__builtins__.exec('1')", "__builtins__"),
        # Modules lead to other modules.
        ("import json; json.codecs.builtins.exec('1')", "exec"),
        ("import re; re.enum.sys", "re.enum"),
        ("import random; random._os.remove('x')", "random._os"),
        ("from random import _os", "_os"),
        ("import sys; sys.modules['os']", "sys.modules"),
        # What leads from a value to the interpreter.
        ("(lambda: 0).__globals__", "__globals__"),
        ("g = (x for x in [1]); g.gi_frame.f_builtins", "f_builtins"),
        ("print.__self__", "__self__"),
        ("'{0.__class__}'.format(1)", "`.format`"),
        ("s = '{0.x}'\ns.format(1)", "`.format`"),
        ("str.format('{0.x}', 1)", "`.format`"),
        # A name that means something else in one place.
        ("def f(exec): pass\nexec('1')", "another meaning"),
        ("import json\njson.load = 1", "sets `json.load`"),
        # `open` by another name or with options that change it.
        ("o = open\no('x', 'w')", "`open` as a value"),
        ("print(*map(open, ['a']))", "`open` as a value"),
        ("open('x', mode=str(1))", "whether to write"),
        ("open('x', 'w', opener=print)", "options"),
        ("type(open('a'))('b', 'w')", "`type`"),
        ("from pathlib import Path\nf = Path('a').write_text\nf('x')", "as a value"),
        ("from pathlib import Path\nPath('a').unlink()", "unlink"),
        ("from pathlib import Path\nPath('a').replace('b')", "may move a file"),
        ("import yaml; yaml.load('x')", "yaml.load"),
        ("import sqlite3\nsqlite3.connect('a').executescript('drop')", "executescript"),
        ("import sqlite3\nsqlite3.connect('file:a?mode=rwc', uri=True)", "options"),
        ("import os; print(os.environ)", "os.environ"),
        ("class A: pass", "ClassDef"),
        ("@print\ndef f(): pass", "decorator"),
        ("match 1:\n case open: pass", "Match"),
        ("print(", "cannot be parsed"),
    ],
)
def test_python_that_is_not_accepted(code, reason):
    script = python(code)
    assert reason in " ".join(map(str, script.reasons))


@pytest.mark.parametrize(
    ("code", "paths"),
    [
        ("open('a', 'w')", ["a"]),
        ("p = 'src/' + 'a.py'\ns = open(p).read()\nopen(p, 'w').write(s)", ["src/a.py"]),
        ("from pathlib import Path\nr = Path('src')\n(r / 'a.py').write_text('x')", ["src/a.py"]),
        ("for p in ['a', 'b']:\n    open(p, 'w')", ["a", "b"]),
        (
            "fs = {'a': 1, 'b': 2}\nfor p, n in fs.items():\n    open(p, 'w').write(str(n))",
            ["a", "b"],
        ),
        ("def put(p, s):\n    open(p, 'w').write(s)\nput('a', '1')\nput(s='2', p='b')", ["a", "b"]),
        ("import sys\nopen(sys.argv[1], 'w')", ["first"]),
        ("import os\nos.makedirs('d', exist_ok=True)\nopen(f'{\"d\"}/x', 'a')", ["d", "d/x"]),
        # Another value of the name, by any way, makes the target unknown.
        ("p = 'a'\np += input_ if (input_ := 'b') else ''\nopen(p, 'w')", ["a", None]),
        ("l = ['a']\nm = l\nm.append('.env')\nfor p in l: open(p, 'w')", [None]),
        ("def f(p): open(p, 'w')\ng = f\ng('.env')\nf('a')", [None]),
        ("def f(p='x'): open(p, 'w')\nf()", [None]),
        ("import json\nopen(json.load(open('c.json'))['out'], 'w')", [None]),
        ("import sys\nopen(sys.argv[2], 'w')", [None]),
    ],
)
def test_files_that_python_writes(code, paths):
    script = python(code, "first", None)
    assert script.reasons == () and values(script.writes) == paths


def test_a_name_that_is_made_from_itself_does_not_take_long():
    code = "s = ''\n" + "s = s + 'x' + s\n" * 200 + "open(s)"
    begin = time.monotonic()
    assert values(python(code).reads) == [None]
    code = "let s = '';\n" + "function f(a) { return g(a + a); }\n" * 100 + "f('x')"
    javascript(code)
    assert time.monotonic() - begin < 2


def test_code_of_the_project_is_named_as_such():
    code = "from app.models import User\nprint(User('x').frobnicate())"
    script = python(code, is_project=lambda name: name == "app")
    assert script.project and script.reasons == ()
    assert "frobnicate" in str(python(code).reasons)
    # What the script itself does still counts.
    script = python(code + "\nimport socket", is_project=lambda name: name == "app")
    assert "socket" in str(script.reasons)


# --- JavaScript ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        """
const fs = require("fs");
const rows = fs.readFileSync("runs.jsonl", "utf8").trim().split("\\n").map((l) => JSON.parse(l));
const by = {};
for (const r of rows) (by[r.kind] ??= []).push(r.score);
console.table(Object.entries(by).map(([k, v]) => ({ k, n: v.length, max: Math.max(...v) })));
""",
        """
let s = "";
process.stdin.on("data", (c) => (s += c)).on("end", () => {
  const d = JSON.parse(s);
  console.log(d.items.filter((i) => /x/.test(i.name)).length, new Date(d.at).toISOString());
});
""",
        "const p = require('./package.json'); console.log(Object.keys(p.dependencies ?? {}))",
        "import { readFileSync } from 'node:fs'; console.log(readFileSync(0, 'utf8').length)",
        "class_ = 1; try { JSON.parse('{') } catch (e) { console.log(e.constructor.name) }",
    ],
)
def test_analyses_in_javascript_only_read(code):
    script = javascript(code)
    assert script.reasons == () and script.writes == () and not script.project


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("require('child_process').execSync('ls')", "child_process"),
        ("child_process.execSync('ls')", "child_process"),
        ("fetch('http://x')", "fetch"),
        ("import('fs')", "import"),
        ("const r = require; r('fs')", "`require` as a value"),
        ("(0, require)('fs')", "`require` as a value"),
        ("module.require('fs')", "module"),
        ("eval('1')", "eval"),
        ("new Function('1')()", "Function"),
        ("[].constructor.constructor('1')()", "constructor"),
        ("[]['constructor']['constructor']('1')()", "does not name"),
        ("const { constructor: C } = []; C", "constructor"),
        ("const { kill } = process; kill(1)", "`process` as a value"),
        ("const p = process; p.kill(1)", "`process` as a value"),
        ("process['binding']('fs')", "`process` as a value"),
        ("process.env.HOME", "process.env"),
        ("globalThis.process", "globalThis"),
        ("function f() { return this } f()", "`this`"),
        ("fs.rmSync('x')", "fs.rmSync"),
        ("const fs = require('fs'); fs['rmSync']('x')", "`fs` as a value"),
        ("const { promises: p } = require('fs'); p.rm('a')", "fs.promises"),
        ("const { rmSync } = require('fs'); rmSync('x')", "fs.rmSync"),
        ("import { rmSync as r } from 'fs'; r('x')", "fs.rmSync"),
        ("for (const fs of [1]) {} fs.unlinkSync('a')", "fs.unlinkSync"),
        ("{ const fetch = 1 } fetch('x')", "fetch"),
        ("JSON.parse = 1", "sets `JSON.parse`"),
        ("require('fs').readFileSync('x', { flag: 'w' })", "options"),
        ("const { DatabaseSync: D } = require('node:sqlite'); new D('a').exec('drop')", ".exec"),
        ("const { DatabaseSync: D } = require('node:sqlite'); const d = new D('a'); f(d)", "`d`"),
        ("require('left-pad')", "left-pad"),
        ("with (process) { kill(1) }", "with"),
        ("class A {}", "class"),
        ("console.log(", "cannot be parsed"),
    ],
)
def test_javascript_that_is_not_accepted(code, reason):
    assert reason in " ".join(map(str, javascript(code).reasons))


@pytest.mark.parametrize(
    ("code", "paths"),
    [
        ("const { writeFileSync: w } = require('fs'); w('x', '1')", ["x"]),
        ("fs.writeFileSync(`src/${'a'}.ts`, '')", ["src/a.ts"]),
        ("for (const p of ['a', 'b']) fs.appendFileSync(p, '')", ["a", "b"]),
        ("['a', 'b'].forEach((p) => fs.writeFileSync(p, ''))", ["a", "b"]),
        ("const put = (p) => fs.writeFileSync(p, ''); put('a'); put('b')", ["a", "b"]),
        ("fs.writeFileSync(process.argv[1], '')", ["first"]),
        ("const path = require('path'); fs.mkdirSync(path.join('a', 'b'))", ["a/b"]),
        ("let p = 'a'; p = '.env'; fs.writeFileSync(p, '')", [None]),
        (
            "const a = ['x']; const b = a; b.push('y'); for (const p of a) fs.writeFileSync(p, '')",
            [None],
        ),
        ("fs.writeFileSync('\\x2eenv', '')", [None]),
    ],
)
def test_files_that_javascript_writes(code, paths):
    script = javascript(code, "first")
    assert script.reasons == () and values(script.writes) == paths


def test_a_name_that_yaml_reads_as_something_else_is_an_error():
    with pytest.raises(ValueError, match="quotes"):
        ScriptRules.from_dict({"javascript": {"methods": [True]}})
    assert "on" in default_script_rules().javascript["methods"]


# --- databases -----------------------------------------------------------------------------


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "app.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        create table articles (id integer primary key, title text, score real);
        create table users (id integer primary key, name text, password_hash text);
        create table usage (id integer primary key, input_tokens integer, api_token text);
        create view people as select id, password_hash as h from users;
        """
    )
    connection.close()
    return str(path)


def query(database, *pieces, rules=None):
    rules = rules or default_script_rules().databases
    return DiskLook(os.path.dirname(database)).query(database, Text(pieces), rules)


@pytest.mark.parametrize(
    "sql",
    [
        "select * from articles",
        "with a as (select title t from articles) select t, count(*) from a group by 1",
        "select count(*) from users where id = ?",
        "select sum(input_tokens) from usage",
        "pragma table_info(users)",
        "select sql from sqlite_master",
        "/* why */ -- first\nselect max(score) from articles",
    ],
)
def test_queries_that_read(database, sql):
    result = query(database, sql)
    assert result.problem == "" and result.sensitive == ()


@pytest.mark.parametrize(
    ("sql", "columns"),
    [
        ("select * from users", ("users.password_hash",)),
        ("select u.password_hash as x from users u", ("users.password_hash",)),
        ("with a as (select * from users) select name from a where 1", None),
        ("select h from people", ("users.password_hash",)),
        ("select id from users where password_hash like 'a%'", ("users.password_hash",)),
        ("select * from usage", ("usage.api_token",)),
    ],
)
def test_queries_that_read_a_sensitive_column(database, sql, columns):
    result = query(database, sql)
    assert result.problem == ""
    # What SQLite leaves out of a subquery differs between versions.
    assert columns is None or result.sensitive == columns


@pytest.mark.parametrize(
    "sql",
    [
        "delete from articles",
        "with a as (select 1) insert into articles (title) select 'x' from a",
        "update articles set title = 'x' returning *",
        "select 1; drop table articles",
        "attach 'other.db' as o",
        "vacuum into 'copy.db'",
        "pragma journal_mode = wal",
        "pragma writable_schema = 1",
        "select load_extension('x')",
        "select writefile('x', 'y')",
        "create temp table t (a)",
        "select nothing from articles",
        "",
    ],
)
def test_queries_that_do_more_than_read(database, sql):
    before = Path(database).read_bytes()
    assert query(database, sql).problem
    assert Path(database).read_bytes() == before


def test_a_query_with_a_gap_is_tried_with_every_table(database):
    assert query(database, "select count(*) from ", None).problem == ""
    assert query(database, 'select count(*) from "', None, '" where id > 1').problem == ""
    assert query(database, "select * from ", None).sensitive
    assert query(database, "select ", None, " from articles").problem
    assert query(database, None).problem


def test_looking_at_a_database_leaves_no_files(database, tmp_path):
    with sqlite3.connect(database) as connection:
        connection.execute("pragma journal_mode = wal")
    connection.close()
    look = DiskLook(str(tmp_path))
    assert look.needs_writing(database) and query(database, "select 1").problem == ""
    assert "does not exist" in query(str(tmp_path / "missing.db"), "select 1").problem
    assert sorted(os.listdir(tmp_path)) == ["app.db"]


def test_statements_are_split_like_sqlite_does():
    assert split_statements("select ';'; select 2;\n") == ["select ';';", " select 2;"]


# --- in a command line -----------------------------------------------------------------------


class NoLook:
    """A disk on which nothing is found."""

    def shadowed(self, directory, modules):
        return None

    def is_project_module(self, directory, name):
        return name == "app"

    def is_module(self, directory, name):
        return directory == "/tmp/stub" and name == "stub"

    def push_target(self, directory, name):
        return Push(name)

    def needs_writing(self, database):
        return False

    def query(self, database, sql, rules):
        raise AssertionError


CREDENTIALS = CredentialSources(("/ws/.env", "/ws/deploy/.env"))


def line(command, look=None):
    config = ClassifierConfig(workspace="/ws", look=look or NoLook(), credentials=CREDENTIALS)
    return classify(command, "/ws", config)


@pytest.mark.parametrize(
    ("effect", "command"),
    [
        ("read", "python3 -c 'print(1)'"),
        ("read", "python3 - <<'EOF'\nprint(1)\nEOF"),
        ("read", "python3 <<EOF\nprint(1)\nEOF"),
        ("read", "python3 - <<'EOF' 2>&1\nprint(1)\nEOF"),
        (
            "read",
            "cd src && python3 - a.txt <<'EOF' | head -3\nimport sys\nopen(sys.argv[1])\nEOF",
        ),
        ("read", "python3 - <<'EOF'\nprint(1)\nEOF\nls"),
        ("read", "node -e 'console.log(1)' a.json"),
        ("read", "node --input-type=module <<'EOF'\nconsole.log(1)\nEOF"),
        ("read", "for f in a b; do python3 -c \"open('$f')\"; done"),
        ("read", "bash -c \"python3 -c 'print(1)'\""),
        ("read", "timeout 5 python3 -c 'print(1)'"),
        ("write", 'python3 -c \'open("a", "w")\''),
        ("write", 'python3 -c \'open("/tmp/a", "w")\''),
        ("write", "python3 -c 'print(1)' > a.txt"),
        ("write", "uv run python -c 'print(1)'"),
        ("write", "python3 -c 'from app import x; x()'"),
        ("write", "node -e 'require(\"./src/x.js\")()'"),
        ("destructive", 'python3 -c \'open("/etc/a", "w")\''),
        ("destructive", 'cd .. && python3 -c \'open("a", "w")\''),
        ("unknown", "python3 -c 'import sys; open(sys.argv[1], \"w\")' $X"),
        ("unknown", "python3 -c 'import sys; open(sys.argv[2], \"w\")' *.txt a"),
        ("unknown", 'python3 -c \'import glob\nfor f in glob.glob("*"): open(f, "w")\''),
        ("unknown", 'python3 -c "print($X)"'),
        ("unknown", 'python3 -c "print(1)\\\nimport os"'),
        ("unknown", "cd $X && python3 -c 'import json'"),
        ("unknown", "node -e 1 -r ./x.js"),
        ("unknown", "node -e 1 $X"),
        ("unknown", "node -e 'require(\"/other/x.js\")'"),
        # What the sandbox sets for scripts would be gone.
        ("unknown", "env -i node -e 1"),
        ("unknown", "NODE_OPTIONS= node -e 1"),
        ("write", "PYTHONPATH=x python3 -c 'print(1)'"),
        ("unknown", "PYTHONPATH=/x python3 -c 'print(1)'"),
        ("unknown", "PYTHONPATH=$X python3 -c 'print(1)'"),
        # Here-documents that are not, or may not be, what the program gets.
        ("unknown", "python3 - <<EOF\nprint($X)\nEOF"),
        ("unknown", "python3 - <<'EOF' < other.py\nprint(1)\nEOF"),
        ("unknown", "python3 - <<'A' <<'B'\nprint(1)\nA\nimport os\nB"),
        ("unknown", "python3 <<'EOF' - b\nprint(1)\nEOF"),
        ("unknown", "python3 other.py; bash <<'EOF'\nprint(1)\nEOF"),
        ("unknown", "python3 - <<-'EOF'\n\tprint(1)\n\tEOF"),
        ("unknown", "{ python3 -; } <<'EOF'\nprint(1)\nEOF"),
        ("unknown", "bash -c \"python3 -c 'print(1)'; touch a\""),
        ("unknown", "find . -exec python3 -c 'print(1)' ';'"),
        ("unknown", "echo a | xargs python3 -c 'print(1)'"),
    ],
)
def test_the_class_of_a_line_with_a_script(effect, command):
    assert line(command).effect == effect, line(command).parts


# --- scripts that delete ---------------------------------------------------------------------

PYTHON_DELETES = [
    ("import os; os.remove('data/a.json')", "line 1: it calls `os.remove`"),
    ("import os\nfor f in os.listdir('d'):\n    os.unlink('d/' + f)", "line 3"),
    ("from os import remove as r\nr('a')", "os.remove"),
    ("from shutil import *\nrmtree('a')", "shutil.rmtree"),
    ("import os as o\nlist(map(o.remove, ['a']))", "os.remove"),
    ("import os\nrm = os.remove\nrm('a')", "os.remove"),
    ("__import__('shutil').rmtree('a')", "shutil.rmtree"),
    ("import shutil\nshutil.rmtree(path='a')", "shutil.rmtree"),
    ("from pathlib import Path\nPath('a').unlink(missing_ok=True)", "`.unlink`"),
    ("from pathlib import Path\nfor p in Path('.').glob('*.py'): p.unlink()", "`.unlink`"),
    ("from pathlib import Path\nPath.unlink(Path('a'))", "`.unlink`"),
    ("from app import x\nimport os\nos.remove('a')", "os.remove"),
    ("import os\nos.remove('/etc/a')", "outside the workspace"),
    # Some targets are temporary, or it cannot be told.
    ("import os\nfor p in ['/tmp/a', 'b']: os.remove(p)", "os.remove"),
    ("import os, sys\nos.remove(sys.stdin.read())", "os.remove"),
    ("import os\nos.chdir('/ws/x')\nos.remove('a')", "os.remove"),
    ("import os, tempfile\nos.remove(tempfile.mkdtemp(dir='.') + '/a')", "os.remove"),
    # Commands.
    ("import os\nos.system('git reset --hard')", "it runs `git reset --hard`"),
    ("import subprocess\nsubprocess.run(['git', 'reset', '--hard'])", "git reset --hard"),
    ("import subprocess as s\ns.check_call('ls; rm -r a', shell=True)", "it runs `rm -r a`"),
    ("from subprocess import run\nc = ['rm', '-r']\nrun(c + ['a'])", "rm -r a"),
    ("import subprocess\nd = input()\nsubprocess.run(['rm', '-r', d])", "rm -r"),
    ("import subprocess\nd = input()\nsubprocess.run(f'rm -r {d}/x', shell=True)", "rm -r"),
    ("import subprocess\nsubprocess.run(args=['rm', 'a'], cwd='/ws/x')", "rm a"),
    ("import subprocess\nsubprocess.run(['rm', 'a'], cwd=input())", "rm a"),
    ("import subprocess\nsubprocess.run(['bash', '-c', 'rm a'])", "bash -c"),
    (
        "import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'import os; os.remove(\"a\")'])",
        "os.remove",
    ),
]

JAVASCRIPT_DELETES = [
    ("require('fs').unlinkSync('a')", "line 1: it calls `fs.unlinkSync`"),
    ("fs.rmSync('a', {recursive: true})", "fs.rmSync"),
    ("const {unlinkSync: u} = require('node:fs')\nu('a')", "line 2: it calls `fs.unlinkSync`"),
    ("const fs = require('fs/promises')\nfs.rm('a')", "fs.rm"),
    ("const {rm} = require('fs').promises\nfs.promises.rm('a')", "fs.rm"),
    ("import {unlink} from 'node:fs/promises'\nawait unlink('a')", "fs.unlink"),
    ("import * as f from 'fs/promises'\nawait f.unlink('a')", "fs.unlink"),
    ("['a'].forEach(fs.unlinkSync)", "fs.unlinkSync"),
    ("fs.rmdirSync('a', {recursive: true})", "fs.rmdirSync"),
    ("process.chdir('/ws/x'); fs.unlinkSync('a')", "fs.unlinkSync"),
    ("require('child_process').execSync('git reset --hard')", "it runs `git reset --hard`"),
    ("const {execSync: e} = require('child_process')\ne(`rm -r ${process.argv[1]}`)", "rm -r"),
    ("import {spawnSync} from 'child_process'\nspawnSync('rm', ['-r', 'a'])", "rm -r a"),
    ("const cp = require('child_process')\ncp.spawn('rm', process.argv)", "rm"),
    ("child_process.execFileSync('git', ['clean', '-fd'], {cwd: '/ws/x'})", "git clean -fd"),
]


@pytest.mark.parametrize(
    ("program", "code", "reason"),
    [("python3 -", *c) for c in PYTHON_DELETES] + [("node -", *c) for c in JAVASCRIPT_DELETES],
)
def test_a_script_that_deletes_is_destructive(program, code, reason):
    result = line(f"{program} <<'EOF'\n{code}\nEOF")
    assert result.effect == "destructive" and reason in result.parts[0].rule, result.parts


@pytest.mark.parametrize(
    ("effect", "program", "code"),
    [
        # Temporary files, as for `rm`.
        ("unknown", "python3 -", "import os\nos.remove('/tmp/a')"),
        (
            "unknown",
            "python3 -",
            "import shutil, tempfile\nd = tempfile.mkdtemp()\nshutil.rmtree(d)",
        ),
        (
            "unknown",
            "python3 -",
            "import os, tempfile\nfd, p = tempfile.mkstemp(suffix='.x')\nos.unlink(p)",
        ),
        (
            "unknown",
            "python3 -",
            "import os, tempfile\nwith tempfile.NamedTemporaryFile(delete=False) as f: pass\nos.unlink(f.name)",
        ),
        (
            "unknown",
            "python3 -",
            "import os, tempfile\nwith tempfile.TemporaryDirectory() as d: os.remove(d + '/a')",
        ),
        ("unknown", "node -", "fs.rmSync('/tmp/a', {recursive: true})"),
        (
            "unknown",
            "node -",
            "const os = require('os')\nfs.rmSync(fs.mkdtempSync(path.join(os.tmpdir(), 'x-')))",
        ),
        # Like `mv` and `rmdir`, and commands that are not destructive.
        ("unknown", "python3 -", "import os\nos.rename('a', 'b')\nos.rmdir('c')"),
        ("unknown", "python3 -", "import subprocess\nsubprocess.run(['git', 'status'])"),
        ("unknown", "python3 -", "import subprocess\nsubprocess.run(input())"),
        ("unknown", "python3 -", "import subprocess\nsubprocess.run(['rm', 'a'], cwd='/tmp/x')"),
        ("unknown", "node -", "fs.rmdirSync('a')"),
        ("unknown", "node -", "require('child_process').execSync('git status')"),
        # Only the words.
        ("read", "python3 -", "a = [1]\na.remove(1)\nprint('os.remove(x)')  # rmtree"),
        ("read", "node -", "const s = new Set([1]); s.delete(1); console.log('fs.rmSync')"),
    ],
)
def test_a_script_that_is_not_known_to_delete_keeps_its_class(effect, program, code):
    assert line(f"{program} <<'EOF'\n{code}\nEOF").effect == effect


@pytest.mark.parametrize(
    "command",
    [
        "python3 -c \"import os; os.remove('a')\"",
        "uv run python -c \"import os; os.remove('a')\"",
        "timeout 5 python3 -c \"import os; os.remove('a')\"",
        "cd $X && python3 -c \"import os; os.remove('a')\"",
        "find . -exec python3 -c \"import os; os.remove('a')\" ';'",
        "echo a | xargs python3 -c \"import os; os.remove('a')\"",
        "bash -c 'python3 -c \"import os; os.remove(1)\"'",
        "node -e \"fs.unlinkSync('a')\" $X",
        "env -i node -e \"fs.unlinkSync('a')\"",
    ],
)
def test_deleting_is_seen_however_the_script_is_started(command):
    assert line(command).effect == "destructive"


@pytest.mark.parametrize(
    ("code", "flag"),
    [
        ("import os\nos.remove('.git/hooks/pre-commit')", "git_config"),
        ("import subprocess\nsubprocess.run(['cat', '.env'])", "secret"),
        ("import subprocess\nsubprocess.run('git config core.pager x', shell=True)", "git_config"),
    ],
)
def test_a_script_has_the_flags_of_what_it_runs(code, flag):
    assert flag in line(f"python3 - <<'EOF'\n{code}\nEOF").flags


PYTHON_SHOWS = [
    "import os\nprint(os.environ['API_KEY'])",
    "import os\nprint(os.getenv('API_KEY', ''))",
    "from os import environ as e\nprint(e.get('API_KEY'))",
    "import os\nk = os.environ['API_KEY']\nprint(f'key {k}')",
    "import os\nprint(os.environ['API_KEY'][:4])",
    "import os\nk = os.getenv('API_KEY') or 'none'\nprint(k)",
    "import os\ne = os.environ\nprint(e['API_KEY'])",
    "import os\nfor n in ['HOME', 'API_KEY']: print(n, os.environ.get(n))",
    "import os\ndef show(x): print(x)\nshow(os.environ['API_KEY'])",
    "import os, requests\nrequests.get('http://x', headers={'A': os.environ['API_KEY']})",
    "import os\nif (k := os.getenv('API_KEY')): print(k)",
    # All of them.
    "import os\nprint(os.environ)",
    "import os\nprint(dict(os.environ))",
    "import os, json\nprint(json.dumps({**os.environ}))",
    "import os\nfor k, v in os.environ.items(): print(k, v)",
    "import os\nfor k in sorted(os.environ): print(k, os.environ[k])",
    "import os\ne = os.environ.copy()\nprint(e)",
]
JAVASCRIPT_SHOWS = [
    "console.log(process.env.API_KEY)",
    "console.log(process.env['API_KEY'])",
    "const {API_KEY} = process.env\nconsole.log(API_KEY)",
    "const {API_KEY: k} = process.env\nconsole.log({k})",
    "const {env} = process\nconsole.log(`${env.API_KEY}`)",
    "const e = process.env\nconsole.log(e.API_KEY)",
    "const k = process.env.API_KEY ?? ''\nconsole.log(k.slice(0, 4))",
    "import {env} from 'node:process'\nconsole.log(env.API_KEY)",
    "for (const n of ['HOME', 'API_KEY']) console.log(process.env[n])",
    "fetch('http://x', {headers: {a: process.env.API_KEY}})",
    "console.log(process.env)",
    "console.log(JSON.stringify({...process.env}))",
    "console.log(Object.entries(process.env))",
    "for (const k in process.env) console.log(k, process.env[k])",
    "Object.keys(process.env).forEach(k => console.log(process.env[k]))",
]


@pytest.mark.parametrize(
    ("program", "code"),
    [("python3 -", c) for c in PYTHON_SHOWS] + [("node -", c) for c in JAVASCRIPT_SHOWS],
)
def test_a_script_that_may_show_a_credential_variable_is_flagged(program, code):
    assert "secret" in line(f"{program} <<'EOF'\n{code}\nEOF").flags


@pytest.mark.parametrize(
    ("program", "code"),
    [
        ("python3 -", "import os\n" + c)
        for c in (
            "print(os.environ['HOME'], os.getenv('PATH'))",
            "print(len(os.environ['API_KEY']))",
            "print(bool(os.getenv('API_KEY')), os.getenv('API_KEY') is None)",
            "print('API_KEY' in os.environ)",
            "print('set' if os.environ.get('API_KEY') else 'missing')",
            "print(os.getenv('API_KEY') and 'set')",
            "k = os.getenv('API_KEY')\nif not k: print('missing')\nprint(len(k))",
            "for n in ['API_KEY', 'A_TOKEN']: print(n, bool(os.environ.get(n)))",
            "assert os.environ['API_KEY'], 'missing'",
            "os.environ['API_KEY'] = 'test'",
            "os.environ.setdefault('API_KEY', 'test')",
            "for k in sorted(os.environ): print(k)",
            "print([k for k in os.environ if 'KEY' in k])",
            "import subprocess\nsubprocess.run(['ls'], env={**os.environ, 'A': '1'})",
            "import subprocess\ne = os.environ.copy()\ne['A'] = '1'\nsubprocess.run(['ls'], env=e)",
            "import subprocess\nsubprocess.run(['ls'], env=dict(os.environ, A='1'))",
            "print(\"os.environ['API_KEY']\")",
        )
    ]
    + [
        ("node -", c)
        for c in (
            "console.log(process.env.HOME)",
            "console.log(!!process.env.API_KEY, process.env.API_KEY?.length)",
            "console.log(process.env.API_KEY ? 'set' : 'missing')",
            "if (!process.env.API_KEY) console.log('missing')",
            "if (process.env.API_KEY) console.log('set')",
            "const k = process.env.API_KEY\nconsole.log(Boolean(k), typeof k, k === undefined)",
            "const {API_KEY} = process.env\nconsole.log(API_KEY && 'set')",
            "process.env.API_KEY = 'test'",
            "console.log(Object.keys(process.env), 'API_KEY' in process.env)",
            "require('child_process').execSync('ls', {env: {...process.env, A: '1'}})",
            "const env = {...process.env, A: '1'}\nrequire('child_process').execSync('ls', {env})",
        )
    ],
)
def test_a_script_that_only_looks_whether_a_variable_is_set_is_not_flagged(program, code):
    assert line(f"{program} <<'EOF'\n{code}\nEOF").flags == frozenset()


def test_the_decision_about_a_script_that_shows_a_credential_variable(tmp_path):
    command = "python3 -c \"import os; print(os.environ['API_KEY'])\""
    for setting, decision in (("auto", "ask"), ("strict", "refuse"), ("liberal", "refuse")):
        gate = default_policy().orchestrator_gate(setting, tmp_path, sandboxed=True)
        assert gate.check(command).decision == decision == gate.check("echo $API_KEY").decision


def test_a_script_that_uses_a_login_is_asked_for_in_auto(tmp_path):
    gate = default_policy().orchestrator_gate("auto", tmp_path)
    code = 'import subprocess; subprocess.run(["gh", "pr", "{}", "1"])'
    assert gate.check(f"python3 -c '{code.format('merge')}'").decision == "ask"
    assert gate.check(f"python3 -c '{code.format('view')}'").decision == "allow"


def test_the_decision_about_a_script_that_deletes(tmp_path):
    command = "python3 -c \"import os; os.remove('data/orders.json')\""
    for setting, decision in (("accept_edits", "ask"), ("auto", "ask"), ("strict", "refuse")):
        gate = default_policy().orchestrator_gate(
            setting, tmp_path, contained=setting != "strict", sandboxed=True, trial=True
        )
        verdict = gate.check(command)
        assert verdict.decision == decision == gate.check("rm data/orders.json").decision
        assert "it calls `os.remove`" in verdict.reason
        # Not tried first, not remembered, and no advice to do the same from a file.
        assert not verdict.trial and verdict.keys == ()
        assert "Put the code in a file" not in verdict.refusal_text()


def test_without_look_ups_scripts_are_not_analysed():
    config = ClassifierConfig(workspace="/ws")
    result = classify("python3 -c 'print(1)'", "/ws", config)
    assert result.effect == "unknown" and result.parts[0].rule == "python3 -c: inline code"


@pytest.mark.parametrize(
    ("code", "flagged"),
    [
        ("open('.env')", True),
        ("import json\njson.load(open('./deploy/../.env'))", True),
        ("import glob\n[open(f) for f in glob.glob('.e*')]", True),
        ("from pathlib import Path\n[p.read_text() for p in Path('.').rglob('*')]", True),
        ("from pathlib import Path\n[p.read_text() for p in Path('.').rglob('*.py')]", False),
        ("import glob\n[open(f) for f in glob.glob('*')]", False),
        ("open('.env.example')", False),
    ],
)
def test_credentials_that_a_script_reads(code, flagged):
    result = line(f"python3 - <<'EOF'\n{code}\nEOF")
    assert result.effect == "read" and ("secret" in result.flags) == flagged


def test_an_unknown_file_is_fine_if_its_ending_is_no_credential():
    code = "import sys\nfor n in sys.stdin: open(n.strip() + '{}')"
    assert line(f'python3 -c "{code.format(".json")}"').effect == "read"
    for ending in (".env", ".pem", "/.env", "/id_rsa"):
        result = line(f'python3 -c "{code.format(ending)}"')
        assert result.effect == "unknown" and "like a credential" in result.parts[0].rule
    result = line(f'python3 -c "{code.format("")}"')
    assert result.effect == "unknown" and "does not name" in result.parts[0].rule


def test_a_script_that_changes_git_hooks_or_the_policy_is_flagged():
    command = 'python3 -c \'open(".git/hooks/pre-commit", "w")\''
    assert line(command).flags == {"git_config"}


def test_a_module_in_the_directory_is_not_the_one_on_the_list(tmp_path):
    look = DiskLook(str(tmp_path))
    config = ClassifierConfig(workspace=str(tmp_path), look=look)
    command = "python3 -c 'import json'"
    (tmp_path / "test").mkdir()
    (tmp_path / "json").mkdir()
    assert classify(command, tmp_path, config).effect == "read"
    (tmp_path / "decimal.py").touch()
    result = classify(command, tmp_path, config)
    assert result.effect == "unknown" and "decimal.py" in result.parts[0].rule


def test_modules_of_the_project(tmp_path):
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "x.py").touch()
    (tmp_path / "helper.py").touch()
    (tmp_path / "data").mkdir()
    look = DiskLook(str(tmp_path))
    found = [n for n in ("app", "helper", "data", "os") if look.is_project_module(tmp_path, n)]
    assert found == ["app", "helper"]


@pytest.mark.parametrize(
    ("effect", "command"),
    [
        ("read", "sqlite3 app.db 'select count(*) from users'"),
        ("read", "sqlite3 -header -csv app.db 'select title from articles; select 1'"),
        ("read", "node -e 'const {{DatabaseSync: D}} = require(\"node:sqlite\"); console.log(new D(\"app.db\").prepare(\"select 1\").all())'"),
        ("read", "python3 -c 'import sqlite3; print(sqlite3.connect(\"app.db\").execute(\"select 1\").fetchall())'"),
        ("unknown", "python3 -c 'import sqlite3; sqlite3.connect(\"app.db\").execute(\"delete from users\")'"),
        ("unknown", "python3 -c 'import sqlite3; sqlite3.connect(\":memory:\").execute(\"select 1\")'"),
        ("unknown", "sqlite3 app.db 'select 1; delete from users'"),
        ("unknown", "sqlite3 app.db '.shell ls'"),
        ("unknown", "sqlite3 app.db"),
        ("unknown", "sqlite3 -cmd '.shell ls' app.db 'select 1'"),
        ("unknown", "sqlite3 /other/app.db 'select 1'"),
    ],
)  # fmt: skip
def test_databases_in_a_command_line(database, effect, command):
    workspace = os.path.dirname(database)
    config = ClassifierConfig(workspace=workspace, look=DiskLook(workspace))
    command = command.replace("{{", "{").replace("}}", "}")
    assert classify(command, workspace, config).effect == effect


# --- decisions -------------------------------------------------------------------------------

READS = "python3 -c 'print(open(\"a.txt\").read())'"
WRITES = 'python3 -c \'open("a.txt", "w").write("x")\''
UNCLEAR = "python3 -c 'import socket'"


@pytest.mark.parametrize(
    ("setting", "decisions"),
    [
        ("ask", ("allow", "ask", "ask")),
        ("accept_edits", ("allow", "allow", "ask")),
        ("strict", ("allow", "allow", "refuse")),
    ],
)
def test_the_decision_about_a_script(tmp_path, setting, decisions):
    interactive = setting != "strict"
    gate = default_policy().orchestrator_gate(
        setting, tmp_path, contained=interactive, sandboxed=True
    )
    verdicts = [gate.check(c) for c in (READS, WRITES, UNCLEAR)]
    assert tuple(v.decision for v in verdicts) == decisions
    if setting == "accept_edits":
        # The edit runs in the sandbox like a test would, not beside it like `mkdir`.
        assert [bool(v.code) for v in verdicts[:2]] == [False, True]
        assert gate.check(f"npm test && {READS}").code
        # And asking for more is still a question.
        assert gate.check(READS, frozenset({"network"})).decision == "ask"


@pytest.fixture
def elsewhere():
    """Not below /tmp, which `bwrap` replaces as a whole."""
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        yield Path(directory).resolve()


UNNAMED = "python3 -c 'import sys; print(open(sys.stdin.readline().strip()).read())'"


def test_scripts_without_a_sandbox(tmp_path):
    """Accepted ones run; a file that cannot be named or hidden is still asked about."""
    commands = (READS, WRITES, UNCLEAR, UNNAMED)
    gate = default_policy().orchestrator_gate("accept_edits", tmp_path)
    assert [gate.check(c).decision for c in commands] == ["allow", "allow", "ask", "ask"]
    gate = default_policy().orchestrator_gate("strict", tmp_path)
    assert [gate.check(c).decision for c in commands] == ["allow", "allow", "refuse", "refuse"]


def test_an_unnamed_file_is_a_read_only_where_the_line_stays_inside(tmp_path):
    def check(setting, command, *access):
        gate = default_policy().orchestrator_gate(
            setting, tmp_path, contained=setting != "strict", sandboxed=True
        )
        return gate.check(command, frozenset(access))

    assert check("accept_edits", UNNAMED).decision == "allow"
    assert check("strict", UNNAMED).decision == "allow"
    # Approved, these run outside or with more, so the script is part of the question.
    for verdict in (
        check("accept_edits", f"rm x; {UNNAMED}"),
        check("accept_edits", UNNAMED, "outside"),
        check("accept_edits", UNNAMED, "credentials"),
    ):
        assert verdict.decision == "ask"
        assert any("does not name" in p.rule for p in verdict.asked)


def test_a_script_does_not_leave_the_sandbox_with_a_command_that_uses_its_login(
    tmp_path, elsewhere
):
    (elsewhere / "gh").write_text("#!/bin/sh\n")
    (elsewhere / "gh").chmod(0o755)
    gate = default_policy().orchestrator_gate(
        "accept_edits", tmp_path, contained=True, sandboxed=True, path=str(elsewhere)
    )
    alone = gate.check("gh pr view 1 --json title")
    assert alone.decision == "allow" and alone.outside
    for script in (READS, UNNAMED):
        verdict = gate.check(f"gh pr view 1 --json title | {script}")
        assert verdict.decision == "ask" and not verdict.outside


def test_a_subagent_that_may_read_may_run_a_script_that_reads(tmp_path):
    policy = dataclasses.replace(default_policy(), subagents={"helper": "read"})
    gate = policy.subagent_gate("helper", tmp_path, sandboxed=True)
    assert [gate.check(c).decision for c in (READS, WRITES)] == ["allow", "refuse"]


def test_a_sensitive_column_is_named_in_the_question(database, tmp_path):
    gate = default_policy().orchestrator_gate("accept_edits", tmp_path, sandboxed=True)
    verdict = gate.check("sqlite3 app.db 'select * from users'")
    assert verdict.decision == "ask" and "users.password_hash" in verdict.reason
    assert "instead of `*`" in verdict.rejection_text()


def test_the_user_can_add_sensitive_columns(database, tmp_path):
    file = tmp_path / "permissions.yaml"
    file.write_text("sensitive_columns: [articles.title]\n")
    policy = load_policy(file)
    assert policy.hash != default_policy().hash
    gate = policy.orchestrator_gate("auto", tmp_path, sandboxed=True)
    assert gate.classify("sqlite3 app.db 'select title from articles'").flags == {"secret"}
    assert gate.classify("sqlite3 app.db 'select * from users'").flags == {"secret"}
    file.write_text("sensitive_columns: title\n")
    with pytest.raises(PolicyError, match="table.column"):
        load_policy(file)


# --- in the sandbox --------------------------------------------------------------------------


@pytest.fixture
def run(tmp_path):
    from agent_harness.runtime.permissions import PermissionMiddleware
    from agent_harness.runtime.sandbox import (
        SandboxedShellBackend,
        available_sandbox,
        make_sandbox,
        shell_access,
    )

    if available_sandbox() is None:
        pytest.skip("no sandbox on this machine")
    workspace = os.path.realpath(tmp_path)
    shell = SandboxedShellBackend(
        root_dir=workspace, sandbox=make_sandbox(workspace), inherit_env=True
    )

    def run(command, setting="accept_edits"):
        gate = default_policy().orchestrator_gate(
            setting, workspace, contained=setting != "strict", sandboxed=True
        )
        middleware = PermissionMiddleware(gate, asked=setting != "strict")
        verdict = gate.check(command)
        assert verdict.decision == "allow", verdict.reason
        with shell_access(middleware._access(verdict)):
            return middleware._access(verdict), shell.execute(command).output

    return run


@pytest.mark.parametrize("setting", ["accept_edits", "strict"])
def test_a_script_that_reads_cannot_write(run, tmp_path, setting, monkeypatch):
    (tmp_path / "a.txt").write_text("content")
    access, output = run(READS, setting)
    assert access.read_only and access.hardened and "content" in output
    # If the analysis is wrong, the sandbox holds.
    monkeypatch.setattr(
        "agent_harness.permissions.classifier.analyse",
        lambda *args: analyse("print(1)", "python"),
    )
    _, output = run(WRITES, setting)
    assert (tmp_path / "a.txt").read_text() == "content"
    assert "ermitted" in output or "Read-only" in output


def test_a_file_that_the_text_does_not_name_is_no_credential(monkeypatch, elsewhere):
    from agent_harness.runtime import sandbox as module
    from agent_harness.runtime.permissions import PermissionMiddleware

    if module.available_sandbox() is None:
        pytest.skip("no sandbox on this machine")
    home, workspace = elsewhere / "home", elsewhere / "ws"
    (home / ".ssh").mkdir(parents=True)
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # A name that no pattern knows: only the directory says what it is.
    (home / ".ssh" / "work").write_text("PRIVATE")
    (workspace / ".env").write_text("PRIVATE")
    (workspace / "a.txt").write_text("content")
    box = module.make_sandbox(workspace, unreadable=(str(workspace / ".env"),))
    shell = module.SandboxedShellBackend(root_dir=workspace, sandbox=box, inherit_env=True)
    gate = default_policy().orchestrator_gate(
        "accept_edits", workspace, contained=True, sandboxed=True
    )
    middleware = PermissionMiddleware(gate, asked=True)
    (workspace / "names").mkdir()
    # Other reads are not kept from it, so it is the option that closes it.
    assert "PRIVATE" in shell.execute(f"cat {home}/.ssh/work").output
    for path, shown in (("a.txt", True), (".env", False), (f"{home}/.ssh/work", False)):
        (workspace / "names" / "x").write_text(path)
        command = f"cat names/x | {UNNAMED}"
        verdict = gate.check(command)
        assert verdict.decision == "allow"
        with module.shell_access(middleware._access(verdict)):
            output = shell.execute(command).output
        assert ("content" in output) == shown and "PRIVATE" not in output
        assert shown or "write its path in the script" in output


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_without_a_sandbox_node_makes_no_code_from_strings_either(tmp_path):
    from agent_harness.runtime.permissions import PermissionMiddleware
    from agent_harness.runtime.sandbox import PlainShellBackend, shell_access

    gate = default_policy().orchestrator_gate("accept_edits", tmp_path)
    shell = PlainShellBackend(root_dir=tmp_path, inherit_env=True)
    code = 'const k = "constructor"; const F = [][k][k]; const f = F("return 7"); console.log(f())'
    command = f"node -e '{code}'"
    verdict = gate.check(command)
    assert verdict.decision == "allow"
    with shell_access(PermissionMiddleware(gate, asked=True)._access(verdict)):
        assert "EvalError" in shell.execute(command).output
    assert shell.execute(command).output.strip() == "7"


def test_a_script_that_edits_writes_in_the_sandbox(run, tmp_path):
    access, _ = run(WRITES)
    assert not access.outside and access.hardened and not access.read_only
    assert (tmp_path / "a.txt").read_text() == "x"
    (tmp_path / "x.py").touch()
    access, _ = run(f"python3 x.py; {READS}")
    assert not access.hardened


def test_a_database_in_wal_mode_can_be_read(run, database):
    with sqlite3.connect(database) as connection:
        connection.execute("pragma journal_mode = wal")
        connection.execute("insert into articles (title) values ('found')")
    connection.close()
    code = 'import sqlite3; print(sqlite3.connect("app.db").execute("select title from articles").fetchall())'
    access, output = run(f"python3 -c '{code}'")
    assert not access.read_only and "found" in output


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_node_makes_no_code_from_strings(run):
    code = 'const k = "constructor"; const F = [][k][k]; const f = F("return 7"); console.log(f())'
    access, output = run(f"node -e '{code}'")
    assert access.hardened and "7\n" not in output and "EvalError" in output
    _, output = run("node -p '[1, 2].map((x) => x * 2).join()'")
    assert output.strip() == "2,4"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_arguments_are_counted_as_the_programs_count_them():
    show = "console.log(JSON.stringify(process.argv[2]))"
    out = subprocess.run(["node", "-", "a"], input=show, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == "a"
    command = "node - a.txt <<'EOF'\nrequire('fs').writeFileSync(process.argv[2], '')\nEOF"
    assert line(command).effect == "write"
