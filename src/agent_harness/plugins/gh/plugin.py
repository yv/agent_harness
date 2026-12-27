"""The GitHub CLI.

A command is a `read` only if somebody has looked at it: it gets something from github.com, and
none of its listed arguments names another server, shows the login or starts a program. What is
`unknown` may well be harmless; it is listed so that "always allow" can remember it by its name.
"""

from agent_harness.plugins import (
    Body,
    CodeFlag,
    Field,
    Flag,
    Jq,
    Method,
    RawField,
    Repo,
    Sends,
    Server,
    Text,
    Tool,
    opt,
)

gh = Tool("gh", variables=["GH_*", "GITHUB_*"], tested_with=["2.89"])
gh.logins(files=["~/.config/gh/hosts.yml"], places=["~/.config/gh"])

# A number, a branch or a tag. Not an address, which could name another server.
Ref = Text(r"#?[\w.-]+(/[\w.-]+)*")
Number = Text(r"\d+")


@gh.options
def common(repo: Repo = opt("-R"), help: Flag = opt()): ...


# --- reads ---------------------------------------------------------------------------------


@gh.read(name=["pr view", "issue view", "release view"])
def view(
    which: Ref,
    json: Text = opt(),
    jq: Jq = opt("-q"),
    comments: Flag = opt("-c"),
    web: CodeFlag = opt("-w"),
):
    """Give the number, branch or tag, not an address, and -R OWNER/REPO for another repository."""


@gh.read
def auth_status(active: Flag = opt("-a")):
    """Without --show-token."""


@gh.read
def pr_diff(
    which: Ref,
    name_only: Flag = opt(),
    patch: Flag = opt(),
    color: Text = opt(),
    exclude: Text = opt("-e"),
    web: CodeFlag = opt("-w"),
): ...


@gh.read
def pr_checks(
    which: Ref,
    json: Text = opt(),
    jq: Jq = opt("-q"),
    required: Flag = opt(),
    web: CodeFlag = opt("-w"),
):
    """Without --watch, which waits for the checks to end."""


@gh.read(name=["pr list", "issue list"])
def listing(
    json: Text = opt(),
    jq: Jq = opt("-q"),
    limit: Text = opt("-L"),
    state: Text = opt("-s"),
    author: Text = opt("-A"),
    assignee: Text = opt("-a"),
    label: Text = opt("-l"),
    search: Text = opt("-S"),
    base: Text = opt("-B"),
    head: Text = opt("-H"),
    draft: Flag = opt("-d"),
    milestone: Text = opt("-m"),
    web: CodeFlag = opt("-w"),
): ...


@gh.read
def release_list(json: Text = opt(), jq: Jq = opt("-q"), limit: Text = opt("-L")): ...


@gh.read
def run_list(
    json: Text = opt(),
    jq: Jq = opt("-q"),
    limit: Text = opt("-L"),
    branch: Text = opt("-b"),
    commit: Text = opt("-c"),
    event: Text = opt("-e"),
    status: Text = opt("-s"),
    workflow: Text = opt("-w"),
    user: Text = opt("-u"),
): ...


@gh.read
def run_view(
    run: Number,
    json: Text = opt(),
    jq: Jq = opt("-q"),
    job: Text = opt("-j"),
    log: Flag = opt(),
    log_failed: Flag = opt(),
    verbose: Flag = opt("-v"),
    exit_status: Flag = opt(),
    attempt: Text = opt("-a"),
    web: CodeFlag = opt("-w"),
):
    """Give the number of the run; `gh run list` shows them."""


@gh.read
def repo_view(
    which: Text(r"[\w.-]+(/[\w.-]+)?"),
    json: Text = opt(),
    jq: Jq = opt("-q"),
    branch: Text = opt("-b"),
    web: CodeFlag = opt("-w"),
): ...


@gh.http(graphql="graphql")
def api(
    # A path of the API, not an address.
    endpoint: Text(r"(?!.*://)/?[\w{][\w.~{}/%+:,@=&-]*(\?\S*)?"),
    method: Method = opt("-X"),
    field: Field = opt("-F"),
    raw_field: RawField = opt("-f"),
    input: Body = opt(),
    # Another header could carry another login, or change the method.
    header: Text(r"(?i)(accept|x-github-api-version):[\w ./+;=,-]+") = opt("-H"),
    hostname: Server = opt(),
    jq: Jq = opt("-q"),
    paginate: Flag = opt(),
    slurp: Flag = opt(),
    include: Flag = opt("-i"),
    silent: Flag = opt(),
):
    """Only a GET runs without a question. A field makes the request a POST; put the parameters
    of a GET into the quoted path (`gh api 'repos/a/b/issues?state=open'`)."""


@gh.read(secret=True)
def auth_token(hostname: Server = opt("-h"), user: Text = opt("-u")):
    """The token is never needed: gh commands use the login by themselves."""


# --- not judged yet ------------------------------------------------------------------------

# They are asked for whatever the options are, so one signature with the options of all will do.


@gh.unknown(
    name=[
        "status",
        "pr status",
        "issue status",
        "label list",
        "workflow list",
        "workflow view",
        "cache list",
        "repo list",
        "gist list",
        "gist view",
        "project list",
        "project view",
        "project field-list",
        "project item-list",
        "ruleset check",
        "ruleset list",
        "ruleset view",
        "release verify",
        "release verify-asset",
        "search code",
        "search commits",
        "search issues",
        "search prs",
        "search repos",
        "run watch",
        "run download",
        "release download",
        "pr checkout",
        "issue develop",
        "repo clone",
        "gist clone",
    ]
)
def unjudged(
    *words: Text,
    json: Text = opt(),
    jq: Jq = opt("-q"),
    limit: Text = opt("-L"),
    state: Text = opt(),
    author: Text = opt(),
    assignee: Text = opt(),
    label: Text = opt(),
    language: Text = opt(),
    owner: Text = opt(),
    org: Text = opt("-o"),
    sort: Text = opt(),
    order: Text = opt(),
    all: Flag = opt("-a"),
    pattern: Text = opt("-p"),
    dir: Text = opt("-D"),
    web: CodeFlag = opt("-w"),
): ...


# --- changes -------------------------------------------------------------------------------


@gh.write(name=["pr create", "issue create"])
def create(
    title: Text = opt("-t"),
    body: Text = opt("-b"),
    body_file: Sends = opt("-F"),
    base: Text = opt("-B"),
    head: Text = opt("-H"),
    draft: Flag = opt("-d"),
    fill: Flag = opt("-f"),
    assignee: Text = opt("-a"),
    label: Text = opt("-l"),
    milestone: Text = opt("-m"),
    project: Text = opt("-p"),
    reviewer: Text = opt("-r"),
    web: CodeFlag = opt("-w"),
    editor: CodeFlag = opt("-e"),
): ...


@gh.write(name=["pr comment", "issue comment"])
def comment(
    which: Ref,
    body: Text = opt("-b"),
    body_file: Sends = opt("-F"),
    edit_last: Flag = opt(),
    delete_last: Flag = opt(raises="destructive"),
    web: CodeFlag = opt("-w"),
    editor: CodeFlag = opt("-e"),
): ...


@gh.write(name=["pr edit", "issue edit"])
def edit(
    *which: Ref,
    title: Text = opt("-t"),
    body: Text = opt("-b"),
    body_file: Sends = opt("-F"),
    base: Text = opt("-B"),
    milestone: Text = opt("-m"),
    add_assignee: Text = opt(),
    add_label: Text = opt(),
    add_project: Text = opt(),
    add_reviewer: Text = opt(),
    remove_assignee: Text = opt(),
    remove_label: Text = opt(),
    remove_milestone: Flag = opt(),
    remove_project: Text = opt(),
    remove_reviewer: Text = opt(),
): ...


@gh.write
def pr_merge(
    which: Ref,
    merge: Flag = opt("-m"),
    rebase: Flag = opt("-r"),
    squash: Flag = opt("-s"),
    auto: Flag = opt(),
    disable_auto: Flag = opt(),
    subject: Text = opt("-t"),
    body: Text = opt("-b"),
    body_file: Sends = opt("-F"),
    match_head_commit: Text = opt(),
    # Past the rules of the branch, and with the branch gone afterwards.
    admin: Flag = opt(raises="destructive"),
    delete_branch: Flag = opt("-d", raises="destructive"),
): ...


@gh.write
def pr_close(
    which: Ref,
    comment: Text = opt("-c"),
    delete_branch: Flag = opt("-d", raises="destructive"),
): ...


@gh.write
def pr_review(
    which: Ref,
    approve: Flag = opt("-a"),
    comment: Flag = opt("-c"),
    request_changes: Flag = opt("-r"),
    body: Text = opt("-b"),
    body_file: Sends = opt("-F"),
): ...


@gh.write(
    name=[
        "pr reopen",
        "pr ready",
        "pr lock",
        "pr unlock",
        "pr revert",
        "pr update-branch",
        "issue close",
        "issue reopen",
        "issue lock",
        "issue unlock",
        "issue pin",
        "issue unpin",
        "issue transfer",
    ]
)
def change(
    *words: Text,
    comment: Text = opt("-c"),
    reason: Text = opt("-r"),
    duplicate_of: Text = opt(),
    undo: Flag = opt(),
    rebase: Flag = opt(),
    title: Text = opt("-t"),
    body: Text = opt("-b"),
    draft: Flag = opt("-d"),
): ...


@gh.write
def run_rerun(
    run: Text,
    failed: Flag = opt(),
    debug: Flag = opt("-d"),
    job: Text = opt("-j"),
): ...


@gh.write
def run_cancel(run: Text, force: Flag = opt(raises="destructive")): ...


@gh.write(name=["workflow enable", "workflow disable"])
def workflow(which: Text): ...


@gh.write
def workflow_run(
    workflow: Text,
    ref: Text = opt("-r"),
    # `@` in front of a value sends a file.
    field: Text(r"[\w-]+=(?!@).*") = opt("-F"),
    raw_field: Text(r"[\w-]+=.*") = opt("-f"),
): ...


@gh.write
def label_create(
    name: Text,
    color: Text = opt("-c"),
    description: Text = opt("-d"),
    force: Flag = opt("-f", raises="destructive"),
): ...


@gh.write
def label_edit(
    label: Text,
    name: Text = opt("-n"),
    color: Text = opt("-c"),
    description: Text = opt("-d"),
): ...


@gh.write
def label_clone(source: Text, force: Flag = opt("-f", raises="destructive")): ...


@gh.write
def release_upload(tag: Ref, *files: Sends, clobber: Flag = opt(raises="destructive")): ...


@gh.write(name=["release create", "release edit"])
def release(
    tag: Ref,
    *files: Sends,
    title: Text = opt("-t"),
    notes: Text = opt("-n"),
    notes_file: Sends = opt("-F"),
    generate_notes: Flag = opt(),
    target: Text = opt(),
    draft: Flag = opt("-d"),
    prerelease: Flag = opt("-p"),
    latest: Flag = opt(),
    verify_tag: Flag = opt(),
): ...


@gh.write(name=["repo create", "repo fork", "repo unarchive"])
def new_repo(
    name: Text,
    public: Flag = opt(),
    private: Flag = opt(),
    internal: Flag = opt(),
    description: Text = opt("-d"),
    source: Text = opt("-s"),
    push: Flag = opt(),
    clone: Flag = opt("-c"),
    org: Text = opt(),
): ...


@gh.write
def repo_edit(
    which: Text,
    description: Text = opt("-d"),
    homepage: Text = opt("-h"),
    default_branch: Text = opt(),
    add_topic: Text = opt(),
    remove_topic: Text = opt(),
    # Who may see it.
    visibility: Text = opt(raises="destructive"),
): ...


@gh.write
def gist_create(
    *files: Sends,
    desc: Text = opt("-d"),
    filename: Text = opt("-f"),
    public: Flag = opt("-p"),
    web: CodeFlag = opt("-w"),
): ...


@gh.write
def gist_edit(
    gist: Text,
    filename: Text,
    desc: Text = opt("-d"),
    add: Sends = opt("-a"),
    remove: Text = opt("-r", raises="destructive"),
): ...


@gh.write(
    name=[
        "gist rename",
        "project create",
        "project copy",
        "project edit",
        "project close",
        "project link",
        "project mark-template",
        "project field-create",
        "project item-add",
        "project item-create",
        "project item-edit",
        "project item-archive",
    ]
)
def projects(
    *words: Text,
    owner: Text = opt(),
    title: Text = opt(),
    body: Text = opt(),
    url: Text = opt(),
    id: Text = opt(),
    project_id: Text = opt(),
    field_id: Text = opt(),
    text: Text = opt(),
    format: Text = opt(),
    jq: Jq = opt("-q"),
): ...


@gh.destructive(
    name=[
        "issue delete",
        "run delete",
        "release delete",
        "release delete-asset",
        "label delete",
        "cache delete",
        "gist delete",
        "repo delete",
        "repo archive",
        "repo rename",
        "project delete",
        "project item-delete",
        "project field-delete",
        "project unlink",
    ]
)
def delete(*words: Text, yes: Flag = opt("-y"), all: Flag = opt("-a")): ...
