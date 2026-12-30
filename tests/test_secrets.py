"""Credentials in texts: what is recognized, where it is replaced, and what is refused. All
values are made up, and put together here so that no scanner takes this file for a leak."""

import base64
import json
import os
import random
import string
import time
from types import SimpleNamespace

import pytest
from acp.schema import EmbeddedResourceContentBlock, TextContentBlock, TextResourceContents
from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from fakes import FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.headless import _filter, run_orchestrator
from agent_harness.models import ModelSet
from agent_harness.permissions import default_policy, default_tables
from agent_harness.permissions.secrets import PLACEHOLDER, CredentialFilter, known_values
from agent_harness.runtime import HarnessContext, workspace_credentials
from agent_harness.runtime.secrets import CredentialMiddleware
from agent_harness.trace import TraceRecorder
from agent_harness.trace.scrub import scrub_command

RULES = default_tables().credentials
R = random.Random(11)
WORD = string.ascii_letters + string.digits


def made(length, alphabet=WORD):
    return "".join(R.choice(alphabet) for _ in range(length))


def pem(key, form, encoding=s.Encoding.PEM):
    return key.private_bytes(encoding, form, s.NoEncryption()).decode()


ROUTER = "sk-or-" + "v1-" + made(64, "0123456789abcdef")
OPENAI = "sk-" + "proj-" + made(60) + "T3Blbk" + "FJ" + made(60)
ANTHROPIC = "sk-" + "ant-api03-" + made(93) + "AA"
AWS_ID = "AK" + "IA" + made(16, "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
AWS_SECRET = made(40)
SSH = pem(ed25519.Ed25519PrivateKey.generate(), s.PrivateFormat.OpenSSH)
RSA = pem(rsa.generate_private_key(65537, 2048), s.PrivateFormat.TraditionalOpenSSL)
PKCS8 = pem(ec.generate_private_key(ec.SECP256R1()), s.PrivateFormat.PKCS8)


@pytest.fixture
def filter():
    return CredentialFilter(RULES)


def numbered(text):
    return "".join(f"{n:6d}\t{line}\n" for n, line in enumerate(text.splitlines(), 1))


@pytest.mark.parametrize(
    ("text", "value", "kind"),
    [
        (f"OPENROUTER_API_KEY={ROUTER}\n", ROUTER, "openrouter"),
        (f"401 for Bearer {ROUTER} at /v1", ROUTER, "openrouter"),
        (f"a={ROUTER}\nb={ROUTER}\n", ROUTER, "openrouter"),
        (f'key = "{OPENAI}"', OPENAI, "openai"),
        ("sk-" + "svcacct-" + OPENAI[8:], OPENAI[8:], "openai"),
        (f"using {ANTHROPIC}.", ANTHROPIC, "anthropic"),
        (f"aws_access_key_id = {AWS_ID}", AWS_ID, "aws key id"),
        (f"aws_secret_access_key = {AWS_SECRET}\n", AWS_SECRET, "aws secret key"),
        (json.dumps({"SecretAccessKey": AWS_SECRET}), AWS_SECRET, "aws secret key"),
        (json.dumps(json.dumps({"SecretAccessKey": AWS_SECRET})), AWS_SECRET, "aws secret key"),
        ("https://x:gh" + "p_" + "a1B2" * 9 + "@github.com/a", "a1B2" * 9, "github"),
        ("postgres://app:Vq8sLk2mXw@db:5432/x", "Vq8sLk2mXw", "password in a url"),
    ],
)
def test_known_formats_are_replaced(filter, text, value, kind):
    clean = filter.clean(text)
    assert value not in clean and f"[credential: {kind} #" in clean
    assert filter.kinds(text) == (kind,)
    assert filter.clean(clean) == clean


@pytest.mark.parametrize("key", [SSH, RSA, PKCS8], ids=["ssh", "rsa", "pkcs8"])
@pytest.mark.parametrize(
    "shown",
    [
        lambda k: k,
        numbered,
        lambda k: "\n".join(f"{n:>5}  {x}" for n, x in enumerate(k.splitlines(), 1)),
        lambda k: json.dumps({"private_key": k}),
        lambda k: "\n".join(f"conf/key.txt:{n}:{x}" for n, x in enumerate(k.splitlines(), 1)),
        lambda k: "KEY = (\n" + "\n".join(f'    "{x}\\n"' for x in k.splitlines()) + "\n)",
        lambda k: "\n".join(k.splitlines()[:-1]),
        lambda k: "\n".join(k.splitlines()[1:]),
        lambda k: k.replace("\n", "\r\n"),
    ],
    ids=["plain", "numbered", "read_span", "json", "grep", "code", "no end", "no start", "crlf"],
)
def test_no_line_of_a_private_key_is_left(filter, key, shown):
    clean = filter.clean(f"before\n{shown(key)}\nafter\n")
    assert not [x for x in key.splitlines() if "-----" not in x and x in clean]
    assert clean.startswith("before\n") and clean.endswith("after\n")
    assert clean.count("[credential: private key #") == 1


def test_two_keys_in_one_text(filter):
    clean = filter.clean(f"{SSH}\nand\n{RSA}\nend")
    assert clean.count("[credential: private key #") == 2 and "\nand\n" in clean


@pytest.mark.parametrize(
    "text",
    [
        "aws_access_key_id = AKIAIOSFODNN7EXAMPLE",
        "token: gh" + "p_" + "x" * 36,
        "http://username:password@host/",
        "https://${USER}:${TOKEN}@host/",
        'if line == "-----BEGIN PRIVATE KEY-----":\n    return parse(line)\n',  # gitleaks:allow
        '_START = b"-----BEGIN OPENSSH PRIVATE KEY-----"\n_END = b"-----END OPENSSH PRIVATE KEY-----"',
        "1e08ad428b13f264227f9bb4075cc0473eb74e46",
        "sha512-" + base64.b64encode(bytes(range(64))).decode(),
        "sk-or-v1-...",
    ],
)
def test_examples_markers_and_hashes_stay(filter, text):
    assert filter.clean(text) == text


def test_the_same_value_gets_the_same_placeholder(filter):
    one, two = filter.clean(ROUTER), filter.clean(f"x {ROUTER}")
    assert two == f"x {one}" and PLACEHOLDER.fullmatch(one)
    assert ROUTER[-4:] not in one


def test_values_of_this_machine_are_known(tmp_path):
    (tmp_path / ".env").write_text(
        "# local\nexport EXA_API_KEY='1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed' # search\n"
        "DB_PASSWORD=postgres\nKEY_FILE=/etc/some/key.file\nSECRET_NAME=my-long-secret-name\n"
        "DEBUG_LEVEL=Verbose1234567\nTOKEN_URL=https://example.com/token\n"
    )
    (tmp_path / "notes.txt").write_text("API_KEY=Abcdefgh12345678\n")  # gitleaks:allow
    values = known_values(
        {"MY_TOKEN": "Zq81-aaBB-ccDD", "PATH": "/usr/bin:Zq81"},
        [tmp_path / ".env", tmp_path / "notes.txt", tmp_path / "missing/.env"],
        RULES,
    )
    assert values == {"1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed", "Zq81-aaBB-ccDD"}
    filter = CredentialFilter(RULES)
    filter.learn(values)
    assert "Zq81" not in filter.clean("log: Zq81-aaBB-ccDD.")


def test_a_long_text_takes_no_time(filter):
    hostile = [
        "://" * 40_000,
        "-----BEGIN PRIVATE KEY-----\n" * 4_000,
        "a" * 200_000,
        "1\t" * 60_000,
    ]
    started = time.monotonic()
    for text in hostile:
        filter.clean(text)
    assert time.monotonic() - started < 5


def request(name, **args):
    return SimpleNamespace(tool_call={"name": name, "id": "c1", "args": args})


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("write_file", {"file_path": "/a", "content": "K={p}"}),
        ("edit_file", {"file_path": "/a", "old_string": "K={p}", "new_string": ""}),
        ("execute", {"command": "curl -H 'X: {p}' localhost"}),
        ("web_fetch", {"url": "https://example.com/?k={key}"}),
        ("mcp__notes__add", {"notes": [{"text": "{key}"}]}),
        ("mcp__notes__add", {"aws_secret_access_key": AWS_SECRET}),
    ],
)
def test_placeholders_and_credentials_do_not_go_into_calls(filter, name, args):
    filled = json.loads(
        json.dumps(args).replace("{p}", filter.clean(ROUTER)).replace("{key}", ROUTER)
    )
    result = CredentialMiddleware(filter).wrap_tool_call(
        request(name, **filled), lambda r: pytest.fail("it ran")
    )
    assert result.status == "error" and ROUTER not in result.content


def test_a_file_can_be_written_with_a_key_the_model_made_up(filter):
    ran = CredentialMiddleware(filter).wrap_tool_call(
        request("write_file", file_path="/a", content=ROUTER), lambda r: "ran"
    )
    assert ran == "ran"


async def test_a_session_keeps_no_credential_anywhere(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "run.log").write_text(f"401 for {ROUTER}\n{RSA}" + "x\n" * 9000)
    (workspace / ".env").write_text("EXA_API_KEY=1b9d6bcd-bbfd-4b2d-9b5d\n")
    (workspace / "AGENTS.md").write_text(f"Use {OPENAI}.")
    (workspace / "out.txt").write_text("sent 1b9d6bcd-bbfd-4b2d-9b5d")
    hidden = [ROUTER, OPENAI, ANTHROPIC, "1b9d6bcd-bbfd", RSA.splitlines()[5]]
    explorer = ScriptedModel(
        replies=[
            call("read_span", path="run.log", start=1, end=20),
            call(
                "submit_report",
                "c2",
                answer="In the log.",
                locations=[
                    {"path": "run.log", "start_line": 1, "end_line": 9, "role": "other", "why": "x"}
                ],
            ),
        ]
    )
    model = ScriptedModel(
        replies=[
            call("read_file", file_path=str(workspace / "run.log")),
            call("read_file", "c2", file_path=str(workspace / "out.txt")),
            call("explorer", "c3", question="Where is the key?", kind="locate"),
            AIMessage(content="Done."),
        ]
    )
    state = tmp_path / "state"
    state.mkdir()
    recorder = TraceRecorder(state / "sessions")
    async with AsyncSqliteSaver.from_conn_string(str(state / "db")) as saver:
        server = HarnessServer(
            load_bundle(),
            recorder=recorder,
            models={"orchestrator": model, "explorer": explorer},
            checkpointer=saver,
            handoff_dir=state / "handoffs",
            history_dir=state / "history",
        )
        client = FakeClient()
        server.on_connect(client)
        await server.initialize(protocol_version=1)
        session = await server.new_session(cwd=str(workspace))
        attached = TextResourceContents(uri="file:///a", text=f"k={ANTHROPIC}")
        await server.prompt(
            [
                TextContentBlock(type="text", text=f"Why does {ROUTER} fail?"),
                EmbeddedResourceContentBlock(type="resource", resource=attached),
            ],
            session.session_id,
        )
    recorder.close()
    sent = str([*model.seen, *explorer.seen])
    assert "[credential: openrouter #" in sent and "[credential: known value #" in sent
    assert "Use [credential: openai #" in sent
    stored = [p for p in state.rglob("*") if p.is_file()]
    assert any(p.parent.name == "handoffs" for p in stored) and any(p.name == "db" for p in stored)
    for value in hidden:
        assert value not in sent
        assert value not in client.text()
        assert not [p for p in stored if value.encode() in p.read_bytes()], value
    assert "A credential in your message (openrouter, anthropic) was replaced" in client.text()


async def test_a_run_from_the_command_line_keeps_no_credential(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SOME_API_KEY", "Zq81-aaBB-ccDD")
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "log").write_text(f"Zq81-aaBB-ccDD {AWS_ID}")
    model = ScriptedModel(
        replies=[call("read_file", file_path=str(tmp_path / "ws" / "log")), AIMessage("Done.")]
    )
    bundle = load_bundle()
    recorder = TraceRecorder(tmp_path / "sessions")
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"orchestrator": model}),
        cwd=tmp_path / "ws",
        recorder=recorder,
        secrets=_filter(recorder, workspace_credentials(default_policy(), tmp_path / "ws")),
        permissions="strict",
    )
    await run_orchestrator(ctx, f"Why does {ROUTER} fail?")
    recorder.close()
    stored = "".join(p.read_text() for p in (tmp_path / "sessions").rglob("*") if p.is_file())
    for value in (ROUTER, AWS_ID, "Zq81-aaBB-ccDD"):
        assert value not in str(model.seen) and value not in stored
    assert "[credential: aws key id #" in str(model.seen) and "[credential: known value #" in stored
    assert "replaced a credential in the task (openrouter)" in capsys.readouterr().err


def test_what_a_session_from_before_holds_is_not_sent(filter):
    before = [HumanMessage(f"use {ROUTER}"), AIMessage("ok")]
    request = SimpleNamespace(messages=before, system_message=None, override=dict)
    sent = CredentialMiddleware(filter).wrap_model_call(request, lambda r: r)["messages"]
    assert ROUTER not in str(sent) and sent[1] is before[1]


def test_scrub_lists_first_and_changes_on_request(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    session = tmp_path / "sessions" / "s1"
    session.mkdir(parents=True)
    events, live = session / "events.jsonl", session / "acp.jsonl"
    lines = [
        {"seq": 1, "output": numbered(SSH)},
        {"seq": 2, "env": {"SecretAccessKey": AWS_SECRET}},
    ]
    events.write_text("".join(json.dumps(x) + "\n" for x in lines) + '{"cut off')
    live.write_text(json.dumps({"key": ROUTER}))
    old = time.time() - 3600
    os.utime(events, (old, old))
    before = events.read_text()
    assert scrub_command(root=tmp_path) == 0
    assert "Would change 1 files" in capsys.readouterr().out and events.read_text() == before
    scrub_command(root=tmp_path, apply=True)
    out = capsys.readouterr().out
    assert "Changed 1 files" in out and "Skipped 1 files" in out and AWS_SECRET not in out
    text = events.read_text()
    assert AWS_SECRET not in text and SSH.splitlines()[1] not in text
    assert text.endswith('\n{"cut off') and [
        json.loads(x)["seq"] for x in text.splitlines()[:2]
    ] == [1, 2]
    assert ROUTER in live.read_text()
