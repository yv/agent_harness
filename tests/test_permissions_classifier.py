import json
import subprocess
from pathlib import Path

import pytest

from agent_harness.permissions import (
    ClassifierConfig,
    CredentialSources,
    Effect,
    Tables,
    classify,
    default_policy,
    default_tables,
    find_credentials,
)

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = ClassifierConfig(workspace="/ws", home="/home/u")


def _corpus():
    return list(_corpus_lines())


def _corpus_lines():
    for number, line in enumerate((FIXTURES / "shell_corpus.tsv").read_text().splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        effect, rule, command = line.split("\t", 2)
        yield pytest.param(effect, rule, command.replace("⏎", "\n"), id=f"{number}:{command}")


@pytest.mark.parametrize(("effect", "rule", "command"), _corpus())
def test_corpus(effect, rule, command):
    result = classify(command, "/ws", CONFIG)
    shown = [(p.text, p.effect.value, p.rule) for p in result.parts]
    assert result.effect == effect, shown
    if rule != "-":
        assert rule in result.deciding.rule, shown


def _trace():
    lines = (FIXTURES / "shell_trace_962d851e.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_recorded_session_has_the_classes_of_the_proposal():
    config = ClassifierConfig(workspace="/home/me/app", home="/home/me")
    counts: dict[str, int] = {}
    for row in _trace():
        result = classify(row["command"], config.workspace, config)
        assert result.effect == row["effect"], (row["call"], result.deciding)
        assert row["rule"] in result.deciding.rule, (row["call"], result.deciding)
        counts[result.effect.value] = counts.get(result.effect.value, 0) + 1
    assert counts == {"read": 22, "write": 1, "unknown": 13}


def test_deciding_part_names_the_command_not_the_line():
    result = classify("cd /ws && ls -la && rm -rf build | head", "/ws", CONFIG)
    assert result.effect == Effect.DESTRUCTIVE
    assert result.deciding.text == "rm -rf build"
    assert [p.text for p in result.parts] == ["cd /ws", "ls -la", "rm -rf build", "head"]


def test_read_line_has_no_part_above_read():
    result = classify("grep -rn foo src | sort | head -3", "/ws", CONFIG)
    assert {p.effect for p in result.parts} == {Effect.READ}
    assert result.flags == frozenset()


def test_empty_line_is_read():
    assert classify("", "/ws", CONFIG).effect == Effect.READ
    assert classify("# only a comment", "/ws", CONFIG).parts == ()


@pytest.mark.parametrize(
    ("command", "confined"),
    [
        ("rm -rf build", True),
        ("rm -rf build/*", True),
        ("rm -rf /ws/build", True),
        ("rm -rf ../build", False),
        ("rm -rf /var/x", False),
        ('rm -rf "$DIR"', False),
        ("rm -rf .*", False),
        ("cd sub && rm -rf ../build", True),
        ("cd sub; rm -rf ../build", False),
        ("cd /tmp || true; rm x", False),
        ("ls | xargs rm", False),
        ("find build -name '*.o' -delete", True),
        ("find /tmp -delete", False),
        ("for d in build dist; do rm -rf $d; done", True),
        ("for d in build ../dist; do rm -rf $d; done", False),
        ("bash -c 'rm -rf build'", True),
    ],
)
def test_destructive_part_says_whether_its_targets_stay_in_the_workspace(command, confined):
    result = classify(command, "/ws", CONFIG)
    assert result.effect == Effect.DESTRUCTIVE
    destructive = [p for p in result.parts if p.effect == Effect.DESTRUCTIVE]
    assert all(p.confined for p in destructive) is confined


def test_parts_after_a_change_of_the_shell_are_unknown():
    result = classify("alias ll=ls; cat a; rm b", "/ws", CONFIG)
    assert [(p.text, p.effect.value) for p in result.parts] == [
        ("alias ll=ls", "unknown"),
        ("cat a", "unknown"),
        ("rm b", "destructive"),
    ]
    assert "after `alias`" in result.parts[1].rule
    result = classify('export PATH="/x:$PATH"; (ls); ls', "/ws", CONFIG)
    assert [p.effect.value for p in result.parts] == ["unknown", "unknown"]


def test_cd_in_a_loop_makes_later_targets_unresolved():
    result = classify("while true; do touch x; cd ..; done", "/ws", CONFIG)
    assert result.effect == Effect.UNKNOWN


def test_cd_in_a_pipeline_keeps_both_directories():
    # `ls | cd /tmp` runs cd in a subshell: `touch x` still runs in the workspace, but the
    # grammar does not say so, so both directories count.
    result = classify("ls | cd /etc && touch x", "/ws", CONFIG)
    assert result.effect == Effect.DESTRUCTIVE


def test_workspace_below_the_directory():
    config = ClassifierConfig(workspace="/ws", home="/home/u")
    assert classify("touch x", "/ws/sub", config).effect == Effect.WRITE
    assert classify("touch ../x", "/ws/sub", config).effect == Effect.WRITE
    assert classify("touch ../../x", "/ws/sub", config).effect == Effect.DESTRUCTIVE
    assert classify("touch /wsx/a", "/ws", config).effect == Effect.DESTRUCTIVE


@pytest.mark.parametrize(
    ("command", "effect", "confined"),
    [
        ("echo x > /tmp/x", "write", False),
        ("touch /tmp/x", "write", False),
        ("touch a /tmp/x", "write", False),
        ("touch a", "write", True),
        ("rm /tmp/x", "write", False),
        ("rm a /tmp/x", "destructive", False),
        ("touch /tmp/x /etc/y", "destructive", False),
    ],
)
def test_temporary_files_are_a_write_but_not_inside_the_workspace(command, effect, confined):
    result = classify(command, "/ws", CONFIG)
    assert result.effect == effect
    assert result.deciding.confined is confined


def test_without_home_a_tilde_is_not_literal():
    assert classify("touch ~/x", "/ws").effect == Effect.UNKNOWN


def test_tables_reject_bad_entries():
    with pytest.raises(ValueError):
        Tables.from_dict({"commands": {"x": {"effect": "safe"}}})
    with pytest.raises(ValueError):
        Tables.from_dict({"commands": {"x": {"efect": "read"}}})
    with pytest.raises(ValueError):
        Tables.from_dict(
            {"commands": {"x": {"effect": "read"}}, "runners": {"x": {"runner": True}}}
        )


def test_every_read_entry_has_a_corpus_line():
    """A `read` entry is a silent allow, so none is added without a tested example."""
    commands = [
        line.split("\t", 2)[2]
        for line in (FIXTURES / "shell_corpus.tsv").read_text().splitlines()
        if line.startswith("read\t")
    ]
    words = {word for command in commands for word in command.replace("/bin/", "").split()}
    missing = [
        name
        for name, entry in default_tables().commands.items()
        if entry.get("effect") == "read" and "subcommands" not in entry and name not in words
    ]
    assert missing == []


# --- credentials -------------------------------------------------------------------------

SOURCES = ("/ws/.env", "/ws/conf/server.key")
WITH_SOURCES = ClassifierConfig(
    workspace="/ws", home="/home/u", credentials=CredentialSources(SOURCES)
)


def _credential_lines():
    lines = (FIXTURES / "shell_credentials.tsv").read_text().splitlines()
    for number, line in enumerate(lines, 1):
        if not line.startswith("#"):
            expected, command = line.split("\t", 1)
            yield pytest.param(expected, command.replace("⏎", "\n"), id=f"{number}:{command}")


@pytest.mark.parametrize(("expected", "command"), list(_credential_lines()))
def test_credentials(expected, command):
    result = classify(command, "/ws", WITH_SOURCES)
    found = "secret" if "secret" in result.flags else "masked" if result.masked else "-"
    assert found == expected, [(p.text, p.exposure) for p in result.parts]
    for part in result.parts:
        assert ("secret" in part.flags) == (part.exposure is not None)


def test_files_ignored_by_git_are_not_reached_by_ripgrep():
    config = ClassifierConfig(
        workspace="/ws", credentials=CredentialSources(SOURCES, frozenset(SOURCES))
    )
    for command, flags in {
        "rg --hidden KEY": set(),
        "git grep KEY": set(),
        "rg --hidden --no-ignore KEY": {"secret"},
        "rg KEY .env": {"secret"},
        # grep does not read .gitignore.
        "grep -rn KEY .": {"secret"},
    }.items():
        assert classify(command, "/ws", config).flags == flags, command


def test_exposure_says_how_to_mask_or_leave_out():
    def hint(command):
        return classify(command, "/ws", WITH_SOURCES).parts[0].exposure.hint

    assert "`cut -d= -f1 .env`" in hint("cat .env")
    assert "cut" not in hint("cat conf/server.key")
    assert "`--exclude=.env`" in hint("grep -rn KEY . --exclude-dir=conf")
    assert "`-g '!.env'`" in hint("rg --hidden KEY -g '!conf'")
    assert "`${API_KEY:+set}`" in hint("echo $API_KEY")
    assert "`env | cut -d= -f1`" in hint("env")


def test_recommended_commands_are_accepted():
    """What a refusal tells the model to do must not be refused in turn."""
    for command in (
        "cut -d= -f1 .env",
        "sed 's/=.*/=<redacted>/' .env",
        "ls -l conf/server.key",
        "env | cut -d= -f1",
        "env | sed 's/=.*/=<redacted>/'",
        "echo ${API_KEY:+set}",
        "grep -rn KEY . --exclude=.env --exclude=server.key",
        "grep -rn -l KEY .",
        "grep -rn KEY . --exclude=server.key | cut -d= -f1",
        "grep -rn KEY . --exclude=server.key | sed 's/=.*/=<redacted>/'",
        "rg --hidden KEY -g '!.env' -g '!server.key'",
        "git grep KEY -- ':!.env' ':!server.key'",
    ):
        result = classify(command, "/ws", WITH_SOURCES)
        assert result.effect == Effect.READ and not result.flags, command


def test_find_credentials(tmp_path):
    workspace, home = tmp_path / "ws", tmp_path / "home"
    for path in (
        workspace / ".env",
        workspace / ".env.example",
        workspace / "conf" / "a.key",
        workspace / ".venv" / "cacert.pem",
        workspace / "src" / "a.py",
        home / ".netrc",
        home / ".ssh" / "id_ed25519",
        home / ".ssh" / "id_ed25519.pub",
        home / ".aws" / "credentials",
        home / ".aws" / "sso" / "cache" / "a.json",
        home / ".git-credentials",
        home / ".kube" / "config",
        home / ".kube" / "cache" / "x",
        home / ".config" / "gh" / "hosts.yml",
        home / ".config" / "gh" / "config.yml",
        home / ".config" / "gcloud" / "legacy_credentials" / "me" / "adc.json",
        home / ".ssh" / "id_ecdsa",
        home / ".ssh" / "config",
        home / "other" / ".env",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    (workspace / ".gitignore").write_text(".env\n")
    found = find_credentials(workspace, default_tables().credentials, home)
    root = tmp_path.resolve()
    assert {str(Path(p).relative_to(root)) for p in found.paths} == {
        "ws/.env",
        "ws/conf/a.key",
        "home/.netrc",
        "home/.ssh/id_ed25519",
        "home/.aws/credentials",
        "home/.aws/sso/cache/a.json",
        "home/.git-credentials",
        "home/.kube/config",
        "home/.config/gh/hosts.yml",
        "home/.config/gcloud/legacy_credentials/me/adc.json",
        "home/.ssh/id_ecdsa",
    }
    assert found.ignored == {str(root / "ws/.env")}


def test_every_login_has_files_that_are_asked_for():
    """What the sandbox closes with the network on must not be readable without a question."""
    rules = default_tables().credentials
    keys = {"~/.ssh": "id_rsa"}
    for login in rules.logins:
        inside = [p for p in rules.files if p == login or p.startswith(login + "/")]
        assert inside or rules.is_file(f"{login}/{keys.get(login, '')}".rstrip("/")), login


@pytest.mark.parametrize(
    ("command", "key"),
    [
        ("git commit -m x", "git commit"),
        ("git --no-pager push origin", "git push"),
        ("cargo build --release", "cargo build"),
        ("npm run build", "npm run build"),
        ("timeout 9 ./gradlew clean test --offline", "gradlew clean test"),
        ("./gradlew publishToMavenLocal", "gradlew publishToMavenLocal"),
        ("./gradlew $TASK", None),
        ("javac -d out A.java", "javac"),
        ("npx eslint src", "npx eslint"),
        ("./node_modules/.bin/eslint src", "eslint"),
        ("./node_modules/.bin/next build", "./node_modules/.bin/next"),
        ("touch a b", "touch"),
        ("terraform plan", "terraform plan"),
        ("node -e 'x'", "node -e"),
        ("node /tmp/a.mjs", "node /tmp/a.mjs"),
        ("uv run pytest -q", "uv run pytest"),
        ("timeout 5 make all", "make all"),
        ("ls | xargs touch", "xargs touch"),
        ("echo x > a", "> FILE"),
        ('PATH="/x:$PATH"', "PATH="),
        ("$CMD x", None),
        ("bash -c 'touch a'", None),
        ("eval 'touch a'", None),
        ("find . -exec touch {} +", None),
        ("foo $X", None),
        ("curl -m 10 https://x.y", "curl x.y"),
        ("python -m pip install x", "python -m pip"),
        ("sed -i 's/a/b/' f", "sed"),
    ],
)
def test_key_of_a_command(command, key):
    assert classify(command, "/ws", CONFIG).deciding.key == key


@pytest.mark.parametrize(
    ("command", "name"),
    [
        ("kubectl get pods", "kubectl get"),
        ("kubectl -n shop get pods -o wide", "kubectl get"),
        ("kubectl -nshop get pods", "kubectl get"),
        ("kubectl --context dev get pods", "kubectl --context dev get"),
        ("kubectl get pods --context=dev", "kubectl --context dev get"),
        ("kubectl -n shop rollout restart deploy/web", "kubectl rollout restart"),
        ("kubectl -v 3 --unlisted x get pods", None),
        ("kubectl get pods -Ashttp://other", None),
        ("kubectl get --raw /api", None),
        ("kubectl get pods $X", None),
        ("kubectl -n shop delete deployment web", None),
        ("kubectl exec web-1 -- ls", None),
        ("kubectl foo", None),
        ("KUBECONFIG=other kubectl get pods", None),
        ("export KUBECONFIG=other; kubectl get pods", None),
        ("source env.sh; kubectl get pods", None),
        ("echo pods | xargs kubectl get", None),
        ("aws s3 ls", "aws s3 ls"),
        ("aws --output json ec2 describe-instances --max-items 3", "aws ec2 describe-instances"),
        ("aws --profile prod s3 ls", "aws --profile prod s3 ls"),
        ("aws s3 ls --prof prod", None),
        ("aws s3 rm s3://b --recursive", None),
        ("aws ec2 terminate-instances --instance-ids i-1", None),
        ("env AWS_PROFILE=prod aws s3 ls", None),
        ("gh pr diff 5 --web", "gh pr diff"),
        ("gh pr merge 5", "gh pr merge"),
        ("gh pr merge 5 --admin", None),
        ("gh pr view 5 -R a/b", "gh -R a/b pr view"),
        ("gh api repos/a/b", None),
        ("gh repo delete a/b", None),
        ("fly machine list", "fly machine list"),
        ("fly machine list --json", "fly machine list"),
        ("fly -a shop machine destroy x", None),
        ("/opt/bin/fly -a shop machine destroy x", None),
        ("./manage.sh -v clean", "./manage.sh"),
        ("echo x | xargs fly machine", None),
        ("git push origin main", "git push"),
        ("git -C /other push", None),
        ("uv run kubectl -n shop delete pod x", None),
        ("curl -s https://x.y", "curl x.y"),
        ("curl -sSL -H 'Accept: a/b' 'https://X.y:8443/a?b=c'", "curl x.y:8443"),
        ("curl -s https://x.y/$path", None),
        # The name says what is sent, and where.
        ("curl -d a=b https://x.y/", "curl POST x.y"),
        ("curl -X DELETE https://x.y/1", "curl DELETE x.y"),
        ("curl -T f https://x.y/", "curl PUT x.y"),
        # What a name would hide.
        ("curl -L -d a=b https://x.y/", None),
        ("curl -G -d @f https://x.y/", None),
        ("curl -X GET -d @f https://x.y/", None),
        ("curl https://x.y https://z.y", None),
        ("curl http://localhost:3000/ https://x.y", None),
        ("curl https://{x,z}.y/", None),
        ("curl https://x.y@z.y/", None),
        ("curl -o f https://x.y/", None),
        ("curl -K f https://x.y/", None),
        ("curl -x http://z.y https://x.y/", None),
        ("https_proxy=http://z.y curl https://x.y/", None),
        ("echo https://z.y | xargs curl https://x.y", None),
        ("curl --unix-socket /var/run/docker.sock http://localhost/", None),
        ("fly " + "x" * 90, None),
        ("terraform plan -out=tf.plan", "terraform plan"),
        ("terraform state list", "terraform state list"),
        ("terraform -chdir=prod plan", None),
        ("npx cdk diff", "npx cdk diff"),
        ("npx -y aws-cdk@2 diff --all", "npx aws-cdk diff"),
        ("npx -p aws-cdk cdk diff", None),
        ("npx --unlisted cdk diff", None),
        ("pnpm exec cdk diff", "pnpm exec cdk diff"),
        ("npx fly machine list", "npx fly machine list"),
        ("npx fly -a shop machine destroy", None),
        ("npx eslint src", "npx eslint"),
        ("npm run build", "npm run build"),
    ],
)
def test_name_for_always_allow(command, name):
    """The name has to say what the command does, and to whom."""
    part = classify(command, "/ws", CONFIG).parts[-1]
    assert (None if part.once else part.key) == name


@pytest.mark.parametrize(
    "command", ["kubectl -n shop delete pod x", "aws --profile prod s3 rm s3://b", "gh api x"]
)
def test_a_command_without_a_name_to_remember_still_uses_the_network(command):
    part = classify(command, "/ws", CONFIG).deciding
    assert part.once and default_policy().access.uses_network(part)


@pytest.mark.parametrize(
    "command",
    [
        "git grep -n x $(git rev-list --all) -- .",
        "git grep -n x $(git rev-list --all 2>/dev/null | head -20)",
        "git diff $(git merge-base main HEAD)",
        "git diff $(git merge-base main HEAD)..HEAD --stat",
        "git log -$(ls -a | wc -l) $(git rev-parse HEAD)",
        "git show $(git log -1 --format=%H -- src/a.py)",
        'git log -- "$(git rev-parse --show-toplevel)"',
        'git diff "src/$name"',
        'git diff "HEAD~$n"',
        'git show "HEAD:$(cat list | head -1)"',
        'ls "$x"; tree "src/$x"',
        "git diff $(cd sub && git rev-parse HEAD)",
        "git diff HEAD~${#x} $#",
    ],
)
def test_an_expansion_that_cannot_be_an_option(command):
    # `git log -$(...)` is the exception in the list: a number after a literal dash.
    expected = "unknown" if command.startswith("git log -$") else "read"
    assert classify(command, "/ws", CONFIG).effect == expected


@pytest.mark.parametrize(
    "command",
    [
        "git grep x $(cat revs)",
        "git grep x $(ls)",
        "git grep x $(git ls-files)",
        "git grep x $(git rev-list --all --format=%s)",
        "git grep x $(git rev-list --all --pretty=oneline)",
        "git grep x $(git rev-parse $1)",
        "git grep x $(git rev-parse -Ox)",
        # A cloned repository can have a branch or a tag with the name `-Ox`.
        "git log $(git branch --show-current)",
        "git log $(git rev-parse --abbrev-ref HEAD)",
        "git log $(git describe --tags)",
        "IFS=a; git log $(git rev-parse HEAD)",
        "git grep x $(git log -1 --format=%s)",
        "git grep x $(git rev-list --all 2>&1)",
        "git grep x $(git rev-list --all; cat f)",
        "git grep x $(git rev-list --all || cat f)",
        "git grep x $(git rev-list --all | sed s/^/-O/)",
        "git grep x $(git rev-list --all | xargs echo)",
        "git grep x $(wc -l f)",
        "git grep x $(wc -l *)",
        # Unquoted, a name with a blank becomes two words.
        "git grep x $(pwd)",
        "git grep x src/$y",
        'git grep x "$y"',
        'git grep x "$(pwd)$y" "$y$(pwd)"',
        'git grep x " $y"$z',
        'git grep x "-$(git rev-parse HEAD)"',
        "git grep x -$(git rev-parse HEAD)",
        "git grep x {-Oy,$(git rev-parse HEAD)}",
        "git grep x $((1-2))",
        # The names mean something else.
        "git() { echo -Ox; }; git grep x $(git rev-parse HEAD)",
        "export PATH=/x:$PATH; git grep x $(git rev-parse HEAD)",
        "alias git=y; git grep x $(git rev-parse HEAD)",
        "GIT_DIR=x git grep x $(git rev-parse HEAD)",
        # No option, but the text itself or the number of words matters.
        'jq ".a | $x" f',
        "uniq $(git rev-list --all)",
        'awk "{print $x}" f',
    ],
)
def test_an_expansion_that_may_be_an_option(command):
    assert classify(command, "/ws", CONFIG).effect == "unknown"


def test_what_a_substitution_does_still_counts():
    assert classify("git diff $(rm x; git rev-parse HEAD)", "/ws", CONFIG).effect == "destructive"
    # The shape says nothing about which files are named.
    assert classify('rm "$(git rev-parse --show-toplevel)"', "/ws", CONFIG).effect == "destructive"
    assert classify('touch "$(pwd)/x"', "/ws", CONFIG).effect == "unknown"


@pytest.mark.parametrize(
    "command",
    [
        "curl http://localhost:3000",
        "curl -s -m 25 -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:3000/api",
        "curl -sSI localhost:8080/x",
        'curl -s "http://127.0.0.1:3000/$p"',
        'for p in /a /b; do curl -s "http://127.0.0.1:3000$p"; done',
        "curl -sm5 -D - -X GET -H 'Accept: text/html' 'http://[::1]:3000/a?b=c'",
        "ps aux",
        "ps -ef",
        "ps -eo pid,etime,command",
        "ps -p 12,13 -o command=",
        "ps auxww",
        "ps -axo pid=,args=",
        "lsof -nP -iTCP:3000 -sTCP:LISTEN",
        "lsof -ti :3000",
    ],
)
def test_reads_of_this_machine(command):
    result = classify(command, "/ws", CONFIG)
    assert (result.effect, result.flags) == ("read", frozenset())


@pytest.mark.parametrize(
    "command",
    [
        # Another machine, or maybe one.
        "curl https://example.com",
        "curl http://localhost.example.com/",
        "curl http://localhost@example.com/",
        "curl http://localhost:x@example.com/",
        "curl http://127.0.0.1:3000/ https://example.com",
        'curl "http://127.0.0.1:3000$p"',
        "curl http://127.0.0.1:3000/$p",
        'curl "$url"',
        "curl -x http://example.com http://localhost/",
        "curl --resolve localhost:80:192.0.2.1 http://localhost/",
        "curl -L http://localhost:3000/",
        "curl file:///etc/hosts",
        "curl -L -d a=b http://localhost:3000/",
        "curl -d a=b http://127.0.0.1:3000/ https://example.com",
        "http_proxy=http://example.com curl http://localhost:3000/",
        "export ALL_PROXY=http://example.com; curl http://localhost:3000/",
        "CURL_HOME=/tmp curl http://localhost:3000/",
        "curl --unix-socket /var/run/docker.sock http://localhost/",
        # A file that the line does not name, or an option that says where one is.
        'curl -d @"$f" http://localhost:3000/',
        'curl -d "$x" http://localhost:3000/',
        'curl -F "a=$x" http://localhost:3000/',
        "curl -F 'a=<.env' http://localhost:3000/",
        "curl -sTf http://localhost:3000/",
        "curl -K f http://localhost:3000/",
        "curl -H @f http://localhost:3000/",
        'curl -H "$x" http://localhost:3000/',
        "curl -w @f http://localhost:3000/",
        "curl -w '%output{f}x' http://localhost:3000/",
        "curl -o f http://localhost:3000/",
        "curl -O http://localhost:3000/f",
        "echo -K f | xargs curl http://localhost:3000/",
        "curl",
        # The environment of other programs.
        "ps e",
        "ps auxe",
        "ps -E",
        "ps -axE",
        "ps -axwwEo pid",
        "ps $x",
        "ps -o environ",
        "lsof -D b/tmp/x",
        "lsof -r 5",
    ],
)
def test_not_only_a_read_of_this_machine(command):
    assert classify(command, "/ws", CONFIG).effect == "unknown"


@pytest.mark.parametrize(
    "arguments",
    [
        "-X POST",
        "-X DELETE",
        "-d a=b",
        "-sd a=b",
        "-X POST --data-binary @out/x.bin",
        "--json '{\"a\": 1}'",
        '-H "X-Token: $T" -d "{\\"path\\": \\"$P\\"}"',
        "-T f",
        "-F a=@f -F 'b=1;type=text/plain'",
        "-o /tmp/x -d a=b",
    ],
)
def test_sending_to_this_machine_writes(arguments):
    result = classify(f"curl {arguments} http://localhost:3000/", "/ws", CONFIG)
    assert (result.effect, result.flags) == ("write", frozenset())
    assert result.deciding.key == "curl localhost"


def test_a_question_to_this_machine_may_have_data():
    command = "curl -sG --data-urlencode 'q=a b' http://localhost:3000/"
    assert classify(command, "/ws", CONFIG).effect == "read"


def test_sending_a_credential_file_to_this_machine_shows_it():
    for option in ("-d @.env", "-sd@.env", "-T .env", "-F a=@.env", "--json @.env"):
        assert "secret" in classify(f"curl {option} http://localhost/", "/ws", CONFIG).flags


def test_curl_into_a_temporary_file_writes():
    command = "curl -s -o /tmp/out.txt http://localhost:3000/"
    assert classify(command, "/ws", CONFIG).effect == "write"


def test_curl_with_a_credential_shows_it():
    command = 'curl -H "Authorization: $API_KEY" http://localhost:3000/'
    assert "secret" in classify(command, "/ws", CONFIG).flags


@pytest.mark.parametrize(
    "command",
    [
        "terraform apply tf.plan",
        "terraform destroy -auto-approve",
        "terraform -chdir=prod apply",
        "terraform state rm aws_db_instance.main",
        "terraform init -migrate-state",
        "/opt/homebrew/bin/terraform apply",
        "tofu apply",
        "cdk deploy --require-approval never",
        "cdk --app cdk.out deploy",
        "npx cdk destroy --force",
        "npx -y aws-cdk@2 deploy",
        "npx -p aws-cdk cdk deploy",
        "bunx cdk deploy",
        "pnpm exec cdk deploy",
        "pnpm cdk deploy",
        "yarn cdk deploy",
        "npm run cdk -- deploy",
        "./node_modules/.bin/cdk deploy",
        "uv run cdk deploy",
        "sam deploy",
        "pulumi up",
        "cd infra && terraform apply",
    ],
)
def test_applying_infrastructure_is_destructive(command):
    """It is asked for in `auto` too, with a sandbox and without one, and never remembered."""
    assert classify(command, "/ws", CONFIG).effect == Effect.DESTRUCTIVE
    for sandboxed in (True, False):
        gate = default_policy().orchestrator_gate(
            "auto", "/ws", contained=sandboxed, sandboxed=sandboxed
        )
        verdict = gate.check(command)
        assert verdict.decision == "ask" and verdict.keys == ()


@pytest.mark.parametrize(
    ("command", "effect"),
    [
        ("terraform plan", Effect.UNKNOWN),
        ("terraform fmt -check", Effect.UNKNOWN),
        ("npx cdk synth", Effect.UNKNOWN),
        ("npm run build", Effect.WRITE),
        ("npm run deploy", Effect.WRITE),
        ("npx eslint deploy", Effect.WRITE),
    ],
)
def test_other_commands_keep_their_class(command, effect):
    assert classify(command, "/ws", CONFIG).effect == effect
