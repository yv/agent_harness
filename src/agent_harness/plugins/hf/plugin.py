"""The Hugging Face CLI, by its name and by the one it had before."""

from agent_harness.plugins import Flag, Login, Saves, Sends, Text, Tool, opt

hf = Tool("hf", variables=["HF_*", "HUGGINGFACE_*", "HUGGING_FACE_*"], tested_with=["2.8"])
old = Tool("huggingface-cli", variables=hf.variables)
hf.logins(files=["~/.cache/huggingface/token", "~/.cache/huggingface/stored_tokens"])

RepoId = Text(r"[\w.-]+(/[\w.-]+)?")


@hf.options
@old.options
def common(token: Login = opt(), help: Flag = opt()): ...


@hf.read(writes_here=True)
@old.read(writes_here=True)
def download(
    repo_id: Text(r"[\w.-]+(/[\w.-]+)*/?"),
    *filenames: Text(r"[\w.-]+(/[\w.-]+)*/?"),
    repo_type: Text = opt("--type"),
    revision: Text = opt(),
    include: Text = opt(),
    exclude: Text = opt(),
    local_dir: Saves = opt(),
    force_download: Flag = opt(),
    dry_run: Flag = opt(),
    max_workers: Text = opt(),
    format: Text = opt(),
    json: Flag = opt(),
    quiet: Flag = opt("-q"),
):
    """--local-dir has to be in the workspace or below /tmp. Put patterns in quotes."""


@hf.read
def auth_whoami(format: Text = opt(), json: Flag = opt()): ...


@hf.read(name=["models info", "datasets info"])
def info(
    repo_id: RepoId,
    revision: Text = opt(),
    expand: Text = opt(),
    format: Text = opt(),
    json: Flag = opt(),
    quiet: Flag = opt("-q"),
): ...


@hf.read(name=["models ls", "models list", "datasets ls", "datasets list"])
def listing(
    repo_id: RepoId,
    search: Text = opt(),
    author: Text = opt(),
    filter: Text = opt(),
    sort: Text = opt(),
    limit: Text = opt(),
    revision: Text = opt(),
    expand: Text = opt(),
    tree: Flag = opt(),
    recursive: Flag = opt("-R"),
    human_readable: Flag = opt("-h"),
    format: Text = opt(),
    json: Flag = opt(),
    quiet: Flag = opt("-q"),
): ...


@hf.read(secret=True)
def auth_token(format: Text = opt(), json: Flag = opt(), quiet: Flag = opt("-q")):
    """The token is never needed: hf commands use the login by themselves."""


# Not judged yet: asked for whatever the options are, and listed for "always allow".
@hf.unknown(
    name=[
        "models card",
        "datasets card",
        "datasets parquet",
        "spaces info",
        "spaces ls",
        "spaces list",
        "spaces logs",
        "spaces search",
        "collections info",
        "collections ls",
        "collections list",
        "cache ls",
        "cache list",
        "cache verify",
        "repos ls",
        "repos list",
    ]
)
def unjudged(
    *words: Text,
    search: Text = opt(),
    author: Text = opt(),
    limit: Text = opt(),
    sort: Text = opt(),
    revision: Text = opt(),
    format: Text = opt(),
    json: Flag = opt(),
    quiet: Flag = opt("-q"),
): ...


@hf.unknown
def sync(
    # It goes either way.
    source: Text,
    destination: Text,
    include: Text = opt(),
    exclude: Text = opt(),
    dry_run: Flag = opt(),
    delete: Flag = opt(raises="destructive"),
    verbose: Flag = opt("-v"),
): ...


@hf.write
@old.write
def upload(
    repo_id: Text,
    local_path: Sends,
    path_in_repo: Text,
    repo_type: Text = opt("--type"),
    revision: Text = opt(),
    private: Flag = opt(),
    include: Text = opt(),
    exclude: Text = opt(),
    commit_message: Text = opt(),
    commit_description: Text = opt(),
    create_pr: Flag = opt(),
    every: Text = opt(),
    quiet: Flag = opt("-q"),
    delete: Text = opt(raises="destructive"),
): ...


@hf.write(
    name=[
        "repos create",
        "repos duplicate",
        "repos move",
        "repos settings",
        "collections create",
        "collections update",
        "collections add-item",
        "collections update-item",
        "spaces restart",
        "spaces pause",
        "spaces settings",
    ]
)
def change(
    *words: Text,
    type: Text = opt("--repo-type"),
    private: Flag = opt(),
    exist_ok: Flag = opt(),
    title: Text = opt(),
    description: Text = opt(),
    note: Text = opt(),
): ...


@hf.destructive(
    name=["repos delete", "repos delete-files", "collections delete", "collections delete-item"]
)
def delete(
    *words: Text,
    type: Text = opt("--repo-type"),
    missing_ok: Flag = opt(),
    yes: Flag = opt("-y"),
): ...
