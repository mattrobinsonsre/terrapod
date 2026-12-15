"""Install the content a configure needs: collections, and roles (#1931).

`ansible-core` ships neither, so a playbook beyond the builtins depends on
content fetched at run time. **Collections and roles are two distinct
mechanisms**, and each is optimised for the case it is usually used for while
both remain available either way:

|             | in-house                                   | external                     |
|-------------|--------------------------------------------|------------------------------|
| collections | published to Terrapod's own registry       | pull-through Galaxy proxy    |
| roles       | git clone, with the run's git credentials  | the Galaxy roles API         |

* **Collections go through Terrapod** — its own published ones answered from the
  registry, upstream ones proxied — so a runner in a restricted network needs no
  route to galaxy.ansible.com. That is the optimised path and the common case.
* **Roles are usually in-house and come from git**, which is already solved: an
  operator declares the credential once as a `git_http_auth` / `git_ssh_auth`
  workspace variable and `runner/phases/git_auth.py` materialises it into git's
  own config, with `insteadOf` rewrites, *before* anything fetches.

  **And it reaches the clone, which took #2320 to make true.** For one release
  this paragraph claimed it and was wrong: `git_auth` wrote its config, its keys
  and its known_hosts under the ORCHESTRATOR's `$HOME`, and the EE -- the
  container that actually runs `ansible-galaxy` -- mounts a different `/home` on
  a separate volume and carried no `GIT_*` of any kind. A PUBLIC git-sourced
  role installed, which is the case anyone tests first, so the claim held
  exactly where it could not fail.

  The material now goes on the SHARED volume instead, at `TP_EE_GIT_DIR`, with
  the EE's `GIT_CONFIG_GLOBAL` pointing into it. One copy serves both because
  the volume is mounted at the same absolute path in each container, which is
  what makes the absolute paths inside the generated config resolve on both
  sides. `scripts/git-source-gate.sh` drives a real clone against a real server
  through the real phase, because the previous version of this sentence is
  exactly what a shape assertion cannot catch.

  Host-key verification is NOT relaxed to achieve it: the generated ssh config
  still sets `StrictHostKeyChecking yes` against the credential's own
  `known_hosts`, and the gate's last row proves a clone against a mismatched
  host key is still refused.
* **A Galaxy-HOSTED role is the one corner not served.** `ansible-galaxy role
  install ns.name` uses the v1 roles API, which Terrapod does not implement
  (`docs/galaxy-cli-surface.md`), so such a role reaches upstream directly where
  there is a route out and fails where there is not. Use a git source, or vendor
  the role into a collection, until that surface exists.

**Two subcommands, not one.** `ansible-galaxy install -r` reads both sections,
but it does **not** accept `--no-cache`, which the air-gap gate records as
load-bearing (#1637): the client writes a placeholder cache entry before each
request and fills it in only on success, so a retry after a transient failure
finds the placeholder and dies with "Missing expected 'results' in
ansible-galaxy cache" instead of asking Terrapod again. So the collection half
runs as `collection install --no-cache` and the role half as `role install`.
Measured: each subcommand ignores the other's section, and against a file
carrying only the other's it prints "Skipping install, no requirements found"
and exits 0 — so both can run unconditionally.

**Configured by environment, never by a generated `ansible.cfg`.** `ansible.cfg`
is single-file with no merging, so writing one discards the operator's own
(#2035). Measured against ansible-core 2.21.5: `ANSIBLE_GALAXY_SERVER_LIST` plus
`ANSIBLE_GALAXY_SERVER_<NAME>_URL` / `_TOKEN` configure a server entirely by env,
and env beats `ansible.cfg` while leaving the rest of theirs standing.

**The galaxy server settings are removed before ours are set, and nothing else
is.** An inherited `ANSIBLE_GALAXY_SERVER_LIST` would redirect where a run's
collections come from, which is a supply-chain decision and not the ambient
environment's to make, so those keys are replaced rather than merged. The
inventory resolver strips the whole `ANSIBLE_*` prefix, and that is right
*there* -- it runs in the API pod, where no operator-supplied environment
exists. Doing the same here would be wrong: on a runner, `ANSIBLE_*` is where a
workspace's own environment variables arrive, so blanket-stripping would
silently discard settings the operator deliberately set.

**The install child holds the run's token; `ansible-playbook` must not.** The
credential is scoped to the galaxy server and exists so the registry can be
read. A collection is third-party code, and once it is on disk the playbook that
runs it has no business also holding the token that writes this run's state --
the same boundary `exec_subprocess` draws by scrubbing `TP_AUTH_TOKEN` from an
engine's environment. So this environment belongs to the install step alone and
must not be reused for the run that follows it.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import structlog

from terrapod.api.prefixes import NATIVE_PREFIX
from terrapod.http_retry import DEFAULT_RETRIES, retry_delay_seconds
from terrapod.runner import ee_client

# `structlog` directly rather than `terrapod.logging_config`: the runner image
# ships only the modules Dockerfile.runner names and that one is not among them.
# Matches every sibling phase.
logger = structlog.get_logger("runner.phase.ansible_collections")

#: The DEPRECATED alias, deliberately, and the same one `pulumi_deps` uses.
#: `/api/v1` is canonical, but this is a runner calling back to an API it may lag
#: or lead by up to N-2 minors: the alias is served by every version in that
#: window, where the canonical path is the newer name. A runner picks the prefix
#: that cannot be missing.
_API_PREFIX = NATIVE_PREFIX

#: The name of the `galaxy_server` entry the run is pointed at. Only used to
#: build the per-server env var names, which ansible uppercases.
SERVER_NAME = "terrapod"

#: Fallbacks for the two install targets, used only when the Job did not say.
#: The real values come from the environment -- see `collections_dir`.
_DEFAULT_COLLECTIONS_DIR = "/tp/collections"
_DEFAULT_ROLES_DIR = "/tp/roles"

#: The execution environment's own HOME, which is NOT this process's. From
#: `TP_EE_HOME`, set by the Job beside the other `TP_EE_*` paths, so it stays a
#: property of the Job's volume layout rather than something a phase decides.
#:
#: Two things live here and both have to be where the EE will look: pip's
#: `.netrc`, and ansible's `~/.ansible` (which is why no `ANSIBLE_HOME` is set
#: at all -- see `galaxy_env`).
_DEFAULT_EE_HOME = "/tp/home"

#: The name a collection declares its Python dependencies in. ansible-builder
#: reads the same file, so this is the ecosystem's convention rather than ours.
PYTHON_REQUIREMENTS = "requirements.txt"


def collections_dir() -> Path:
    """Where collections are installed to, and where ansible is told to look.

    Both, because `-p` outside the configured collections path installs
    successfully and then warns that nothing will pick them up.

    **It must be on the volume BOTH containers see.** Ansible runs in the
    execution-environment container and this installs from the orchestrator, so
    the runner's own `emptyDir` is invisible to the thing that reads the result:
    collections would install, report success, and no playbook would find one.
    `job_template` mounts a single shared volume into both and names it in
    `TP_EE_COLLECTIONS_DIR`.

    A function rather than a constant because the value arrives in the Job's
    environment, which a module-level read would freeze at import.
    """
    return Path(os.environ.get("TP_EE_COLLECTIONS_DIR") or _DEFAULT_COLLECTIONS_DIR)


def roles_dir() -> Path:
    """Where roles land, on that same shared volume.

    Separate from collections because ansible keeps the two search paths
    separate, and a role installed into the collections tree is not found.
    """
    return Path(os.environ.get("TP_EE_ROLES_DIR") or _DEFAULT_ROLES_DIR)


#: The paths a requirements file is looked for at, in order, relative to the
#: workspace's `config_directory`. Ansible's own convention: `ansible-galaxy`
#: documents `requirements.yml`, and the directory form is what a repository
#: laid out with `collections/` uses.
REQUIREMENTS_PATHS = ("collections/requirements.yml", "requirements.yml")


class CollectionInstallError(RuntimeError):
    """The run's roles or collections could not be installed.

    Carries the child's exit code so the orchestrator returns it unchanged, as
    `DependencyError` does for a Pulumi program's dependencies.
    """

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def galaxy_server_url(api_url: str) -> str:
    """Terrapod's Galaxy v3 surface, with no credential in it.

    The trailing slash matters: `ansible-galaxy` requests this URL as given for
    version discovery, and only falls back to appending `/api/` when that call
    fails. Terrapod serves discovery at this path, so the first call is the one
    that answers — but note that when something IS wrong, the client reports the
    fallback URL rather than this one, which makes its error name a path Terrapod
    never served.
    """
    return f"{api_url.rstrip('/')}{_API_PREFIX}/package-cache/galaxy/"


def ee_home() -> Path:
    """The execution environment's HOME, from the Job."""
    return Path(os.environ.get("TP_EE_HOME") or _DEFAULT_EE_HOME)


def python_requirements_files(config_dir: Path) -> list[Path]:
    """Every `requirements.txt` the install should satisfy, installed-first.

    Two sources, and the order is the precedence pip applies -- later wins a
    conflicting pin, the same relationship `--force` expresses for collections:

    * **each installed collection's own**, under
      `<collections>/ansible_collections/<ns>/<name>/requirements.txt`.
      `ansible-galaxy` installs a collection's CONTENT and not its Python
      dependencies -- `amazon.aws` ships one naming `boto3` and `botocore` -- so
      without this a collection installs cleanly and then fails at the first task
      or inventory-plugin load with an import error naming the SDK.
    * **the operator's own**, beside the `requirements.yml` they already declare,
      for a dependency no collection names: a `uri` task needing a client, or a
      filter plugin of their own. No new column, and the file sits where the
      Galaxy requirements already do.

    Sorted within the collection pass so a fleet installs in a stable order --
    an order that varies per run would make a conflict intermittent.
    """
    collections, declared = requirement_groups(config_dir)
    return [*collections, *([declared] if declared is not None else [])]


def requirement_groups(config_dir: Path) -> tuple[list[Path], Path | None]:
    """`(the collections' requirements files, the operator's own or None)`.

    The split exists because the two groups are installed differently, and
    #2476 is what the undifferentiated version cost. One producer rather than a
    second glob beside the first: the two would be a pair that must agree about
    which files exist, which is the shape that goes out of step.
    """
    collections = sorted(
        (collections_dir() / "ansible_collections").glob(f"*/*/{PYTHON_REQUIREMENTS}")
    )
    declared = config_dir / PYTHON_REQUIREMENTS
    return collections, (declared if declared.is_file() else None)


def pip_env(api_url: str) -> dict[str, str]:
    """pip settings for the EXECUTION ENVIRONMENT's pip.

    Built on `pulumi_deps.pip_env` rather than beside it, because that function
    carries the trap worth having exactly one copy of: **pip silently IGNORES a
    plain-HTTP index unless the host is named in `PIP_TRUSTED_HOST`** -- it does
    not fail, and the install then dies with "No matching distribution found"
    for a package the proxy was serving perfectly well. The runner reaches the
    API on the in-cluster URL, which is http by default.

    One value differs, and it is the same mistake this issue was about: that
    function's `PIP_CACHE_DIR` is `/tmp/pip-cache`, correct for the orchestrator
    whose `/tmp` is a writable emptyDir, and the EE's READ-ONLY ROOT. So the
    cache goes on the shared volume, where the wheels -- the biggest thing pip
    writes -- are also visible to whoever is debugging the run.
    """
    from terrapod.runner.phases import pulumi_deps

    env = dict(pulumi_deps.pip_env(api_url))
    env["PIP_CACHE_DIR"] = str(ee_home() / ".cache" / "pip")
    # `--user` needs no `PYTHONPATH`: the user site is on `sys.path` by default
    # and HOME is on the writable shared volume. Measured in the published image
    # with a read-only root -- site.ENABLE_USER_SITE is True and the install
    # lands in `<HOME>/.local/lib/pythonX.Y/site-packages`.
    env["PIP_USER"] = "1"
    # NOTE: pip's colour is NOT set here. `FORCE_COLOR` is forced on every
    # execution-environment child by `ee_client._FORCED_CHILD_ENV` (#2510),
    # which is the one door the orchestrator runs them all through. Setting it
    # again here would be a second producer of one value, and the first draft
    # of this change did exactly that -- which colours pip and leaves anything
    # the agent runs through a different env builder monochrome.
    return env


def requirements_files(config_dir: Path) -> list[Path]:
    """The requirements file this run installs from, if the configuration has one.

    **The single producer of "what the configuration declares", deliberately**,
    so a caller asks this rather than reaching for a path of its own. The
    configuration is one of two sources: the other is the workspace's own
    `ansible_collections`, which `install` applies over the top of this one.

    Deriving the set from the playbooks themselves — scanning for FQCN module
    names rather than reading a declared file — was considered and dropped: a
    declaration an operator can see and govern beats one inferred from code,
    and the workspace list is where that declaration lives.
    """
    return [p for rel in REQUIREMENTS_PATHS if (p := config_dir / rel).is_file()]


def galaxy_env(api_url: str, token: str, *, base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment `ansible-galaxy` installs under.

    A named function rather than a literal at the call site so the tests that
    drive real `ansible-galaxy` run under exactly this, rather than rebuilding
    their own and verifying a configuration production does not use.
    """
    source = dict(os.environ if base is None else base)

    # AN ALLOW-LIST, not a filtered copy of this process's environment, and the
    # difference is two measured failures rather than tidiness (#2305).
    #
    # `ee_client.run`'s env is ADDED to the execution environment's own -- the
    # agent runs `scrubbed(os.Environ(), req.Env, ...)` -- so anything returned
    # here OVERRIDES what the Job set for that container. This function runs in
    # the ORCHESTRATOR, whose filesystem is not the EE's, so forwarding its
    # environment wholesale forwarded paths that do not exist over there.
    # Measured against the published EE image with a read-only root:
    #
    #     HOME=/home/runner   (the orchestrator's, forwarded)  rc=1, ENOENT
    #     HOME=/tp/home       (the EE's own, from the Job)      rc=0
    #
    # A deny-list of the path-shaped names found so far would fix those two and
    # leave the next one to be found the same way, because the set of variables
    # naming a path is unbounded -- which is the argument the module docstring
    # already makes for replacing the galaxy server keys rather than merging
    # them. So: name what the EE needs to learn from here, and let its own
    # environment supply `HOME`, `TMPDIR` and the ansible temp paths, which the
    # Job already sets correctly for it. `configure._forced_env` takes the same
    # position from the other direction, stripping every inherited `ANSIBLE_*`.
    upper = SERVER_NAME.upper()

    # Ours FIRST, theirs kept after it: a repository that vendors collections
    # sets this itself, and discarding it would stop ansible finding them. The
    # install target has to be on the path too, or `-p` installs successfully
    # into somewhere nothing reads.
    search_path = str(collections_dir())
    if existing := source.get("ANSIBLE_COLLECTIONS_PATH", "").strip():
        search_path = f"{search_path}:{existing}"

    # Same rule for roles: a repository that vendors roles under its own
    # `roles/` directory sets this, and ours has to be on the path as well.
    roles_path = str(roles_dir())
    if existing_roles := source.get("ANSIBLE_ROLES_PATH", "").strip():
        roles_path = f"{roles_path}:{existing_roles}"

    # The two search paths are the allow-list's only members: both are read off
    # `source` above so a repository vendoring its own collections or roles keeps
    # working, which is why they are forwarded explicitly rather than dropped
    # with the rest (user's call, #2305).
    #
    # **There is deliberately no `ANSIBLE_HOME`.** It used to default to
    # `/tmp/ansible-home`, which is the ORCHESTRATOR's writable `tmp` emptyDir
    # and the EE's READ-ONLY ROOT -- so `ansible-galaxy` exited 1 with
    # `Unable to create local directories b'/tmp/ansible-home/galaxy_cache':
    # [Errno 30] Read-only file system`, and no collection could be installed at
    # all. `ANSIBLE_LOCAL_TEMP` does not rescue it: the Job already points that
    # at the shared volume and galaxy still fails, because what it needs is
    # `ANSIBLE_HOME/galaxy_cache`. Setting nothing is what works -- measured
    # rc=0 with the cache landing at `/tp/home/.ansible/galaxy_cache` -- because
    # ansible derives it from `~`, and the EE's own `HOME` is on the shared
    # volume. One fewer path to keep in step with the Job's volume layout.
    return {
        "ANSIBLE_GALAXY_SERVER_LIST": SERVER_NAME,
        f"ANSIBLE_GALAXY_SERVER_{upper}_URL": galaxy_server_url(api_url),
        f"ANSIBLE_GALAXY_SERVER_{upper}_TOKEN": token,
        "ANSIBLE_COLLECTIONS_PATH": search_path,
        "ANSIBLE_ROLES_PATH": roles_path,
    }


#: SGR, written out rather than pulled from a palette module: two colours used
#: in one function do not earn an indirection, and the escape is what a reader
#: checking this against a log needs to see.
_GREEN = b"\x1b[32m"
_BOLD_RED = b"\x1b[1;31m"
_RESET = b"\x1b[0m"

#: What `ansible-galaxy` says when a collection or a role lands. One phrase for
#: both, because it prints the same one for each (`<name> was installed
#: successfully`), so matching the whole line keeps the version and the path.
_GALAXY_INSTALLED = b"was installed successfully"

#: How it opens a fatal error. Anchored at the start, because the lines BELOW it
#: are its detail and colouring those too would defeat the point of marking it.
_GALAXY_ERROR = b"ERROR!"

#: The start of any CSI sequence. A substring rather than a pattern, because the
#: only question asked of it is "is this line already coloured" -- matching the
#: whole sequence would be a second, weaker copy of the stripper the viewer owns.
_ANSI_OPENER = b"\x1b["


def highlight_galaxy_line(line: bytes) -> bytes:
    """Mark the two `ansible-galaxy` lines worth finding in a scroll (#2510).

    **It colours what the tool will not.** `ansible-galaxy` honours
    `ANSIBLE_FORCE_COLOR` for its warnings and errors, and Terrapod does not set
    it here -- `galaxy_env` is a deliberately bounded set and this phase's
    output is not a playbook's -- so on the configure log #2510 counted, all
    nine of its lines arrived plain. Those lines are the whole record of what a run
    installed and of why it could not: the success line names the collection and
    its version, and `ERROR!` is the first line of a failure that ends the
    configure before any host is touched.

    **A line that already carries ANSI is left exactly as it is.** Wrapping one
    puts our reset in the middle of it, so the remainder of the line loses its
    colour -- and an EE whose ansible-galaxy does colour its errors is the case
    where this would be most visible. Cheaper to decline than to reason about
    nesting.

    Takes and returns one line's bytes with no terminator; `ee_client.run` does
    the splitting and re-adds it.
    """
    if _ANSI_OPENER in line:
        return line
    if line.startswith(_GALAXY_ERROR):
        return _BOLD_RED + line + _RESET
    if _GALAXY_INSTALLED in line:
        return _GREEN + line + _RESET
    return line


#: How much of `ansible-galaxy`'s output to keep for classifying a failure. Its
#: diagnostic is the last line or two, so this is generous for the job and
#: bounded however much a long install printed before it.
_GALAXY_TAIL_BYTES = 8 * 1024

#: `ansible-galaxy` wraps every TRANSPORT failure in this, whatever the cause.
#: Matched on the wrapper rather than on errno strings, which would then have to
#: be kept complete against every way a socket can fail.
_GALAXY_TRANSPORT_MARKER = b"urlopen error"

#: The status galaxy reports when it DID reach us and got an answer.
_GALAXY_HTTP_CODE = re.compile(rb"HTTP Code: (\d{3})")

#: Retried: the server is there and is asking us to come back.
_GALAXY_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def _is_transient_galaxy_failure(tail: bytes) -> bool:
    """Whether this `ansible-galaxy` failure is worth retrying (#2689).

    POSITIVE EVIDENCE ONLY, deliberately. An unrecognised failure is FINAL,
    because the alternative -- retry unless it looks definitive -- makes every
    certain failure wait out the whole backoff before reporting it, and a
    deny-list of definitive shapes would have to stay complete against a tool
    that is free to add messages.

    The four cases were measured inside the execution environment against a
    server under our control, because `ansible-galaxy` exits 1 for all of them
    and the exit code cannot tell them apart:

    * connection refused, reset, timed out or unresolvable -> `<urlopen error
      [Errno 111] Connection refused>` inside galaxy's own "Unknown error when
      attempting to call Galaxy" wrapper. RETRIED.
    * `HTTP Code: 503` (and 429/500/502/504) on the api-versions probe.
      RETRIED -- the proxy answered and the answer was "not now".
    * `HTTP Code: 404` there. NOT retried: the path is not being served, and
      another attempt asks the same unserved path again.
    * `Failed to resolve the requested dependencies map` -> the collection or
      the pinned version does not exist. NOT retried, and this is the case that
      makes a bare retry-on-rc wrong: it would turn a certain answer into a
      slow one.
    """
    if _GALAXY_TRANSPORT_MARKER in tail:
        return True
    return any(
        int(m.group(1)) in _GALAXY_RETRYABLE_STATUS for m in _GALAXY_HTTP_CODE.finditer(tail)
    )


def _run_install(
    argv_tail: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_file: str | None,
    what: str,
) -> None:
    """One `ansible-galaxy` invocation, run in the execution environment.

    `argv_tail` carries the subcommand, so a caller chooses `role install` or
    `collection install` -- the two have different flags and must not be built
    from one template.

    **It runs in the EE rather than here, and that is a correctness requirement
    rather than tidiness.** `requires_ansible` is not enforced at install time --
    measured, a collection declaring `>=2.20.0` installs on 2.16.19 at exit 0
    with no warning -- so installing with one ansible-core and running with
    another produces a set that fails mid-play, after a configure has already
    begun changing hosts. The agent's allowlist carries `ansible-galaxy` for
    exactly this reason.

    The binary is a NAME, never a path: the agent resolves it with `LookPath`
    inside the EE, where the orchestrator's filesystem does not reach.

    No `child_grace` any more. The agent owns ansible's descriptors and parents
    the process, so the grace is its own fixed contract (one SIGINT, then SIGKILL
    after 25s) and a value passed from here would describe nothing.

    **Retried on a transient failure, bounded, sharing `http_retry`'s curve**
    (#2689). This was the one runner->API operation with no retry at all, so a
    single refused connection destroyed a whole configure -- while the policy
    bundle fetch one second earlier survived the identical refusal. The retry
    cannot be an `http_retry` call because the request is made by
    `ansible-galaxy` inside the EE, not by us, so it wraps the invocation and
    classifies from the child's own output; see `_is_transient_galaxy_failure`.

    Re-running is safe: an install writes collections into a directory and is
    idempotent, so a partially-completed attempt is overwritten rather than
    compounded.
    """
    attempts = DEFAULT_RETRIES + 1
    for attempt in range(attempts):
        result = ee_client.run(
            "ansible-galaxy",
            argv_tail,
            cwd=str(cwd),
            env=env,
            log_file=log_file,
            highlight=highlight_galaxy_line,
            tail_bytes=_GALAXY_TAIL_BYTES,
        )
        if result.error:
            # The agent could not run the entry point at all, which is a failure of
            # the execution environment rather than of the requirements.
            raise CollectionInstallError(
                f"the execution environment could not run ansible-galaxy to install "
                f"{what}: {result.error}",
                exit_code=result.rc,
            )
        if result.rc == 0:
            return
        # The last attempt raises whatever the reason: there is nothing left to
        # try, so classifying it again would only change the message.
        if attempt == attempts - 1 or not _is_transient_galaxy_failure(result.tail):
            tried = f" after {attempt + 1} attempts" if attempt else ""
            raise CollectionInstallError(
                f"installing {what} failed{tried}; the log above is ansible-galaxy's own output",
                exit_code=result.rc,
            )
        delay = retry_delay_seconds(attempt)
        logger.info(
            "installing the configuration's requirements failed transiently — will retry",
            what=what,
            attempt=attempt + 1,
            attempts=attempts,
            delay_seconds=delay,
            rc=result.rc,
        )
        time.sleep(delay)


def _pip_is_available(env: dict[str, str], cwd: Path, log_file: str | None) -> bool:
    """Whether this execution environment has a usable pip.

    PROBED rather than inferred, and that is deliberate (user's call, #2305):
    pip is **not** part of the custom-EE contract, so an operator-supplied image
    may legitimately not have one, and requiring it at the startup probe would
    fail an image that conforms today. A probe also answers the question that
    matters -- "can pip run here" -- rather than the one a string match on the
    agent's refusal would answer, which is "did this particular message appear".
    """
    result = ee_client.run("pip", ["--version"], cwd=str(cwd), env=env, log_file=log_file)
    return not result.error and result.rc == 0


def _pip_check(env: dict[str, str], cwd: Path, log_file: str | None) -> bool:
    """Whether pip considers the installed set self-consistent.

    `pip check` is the only thing that reports a broken environment as a
    FAILURE. `pip install` prints "pip's dependency resolver does not currently
    take into account all the packages that are installed" and exits **0**, so
    the runner carried on with a configure whose controller imports were already
    broken -- the whole of #2476's second half.

    A missing pip answers True rather than False: that case is already handled,
    with its own warning and its own reason (the custom-EE contract), and
    reporting it twice as an inconsistency would send an operator after the
    wrong thing.
    """
    result = ee_client.run("pip", ["check"], cwd=str(cwd), env=env, log_file=log_file)
    if result.error:
        return True
    return result.rc == 0


def install_python_requirements(
    cfg,  # RunnerConfig
    config_dir: Path,
    *,
    log_file: str | None = None,
) -> None:
    """Install the Python dependencies the installed collections declare (#2305).

    `ansible-galaxy` installs a collection's content and not its Python
    requirements, so without this `amazon.aws` installs cleanly and then fails at
    the first task -- or, for a dynamic inventory, at plugin load -- with an
    import error naming boto3. The interpreter that must import them is the EE's,
    which is why the install runs there rather than in the orchestrator.

    **Through Terrapod's PyPI pull-through cache**, which is what makes this work
    in a sealed deployment at all, with the credential in a `.netrc` in the EE's
    own HOME rather than in the index URL -- pip prints its index, and the run's
    log is streamed to the API and the UI.

    **A missing pip is skipped, a failed install is fatal.** The first is the
    user's call and the reason is the custom-EE contract. The second is because a
    missing SDK fails the run anyway, later and less legibly: a partial configure
    against real hosts is the outcome worth refusing a runner slot over.

    A no-op when nothing declares a `requirements.txt`, which is the common case.
    """
    from terrapod.runner.phases import pulumi_deps

    files = python_requirements_files(config_dir)
    if not files:
        logger.info(
            "no collection declares Python requirements; nothing to install",
            config_directory=str(config_dir),
            looked_for=PYTHON_REQUIREMENTS,
        )
        return

    env = pip_env(cfg.api_url)
    pulumi_deps.write_netrc(cfg.api_url, cfg.auth_token, home=ee_home())

    if not _pip_is_available(env, config_dir, log_file):
        logger.warning(
            "this execution environment has no usable pip, so the Python "
            "requirements these collections declare were NOT installed; a task or "
            "inventory plugin needing one will fail with an import error. Add pip "
            "to the image, or install the dependencies into it directly",
            requirements=[str(f) for f in files],
        )
        return

    # Was the environment already inconsistent before we touched it? An
    # operator-supplied image is theirs, and failing a configure that has worked
    # for them over a conflict they shipped would be us breaking their setup to
    # report it. Measured once, and only on a run that has requirements to
    # install, so a configure declaring none pays nothing for this.
    was_consistent = _pip_check(env, config_dir, log_file)

    collections, declared = requirement_groups(config_dir)

    # ONE invocation for every collection's requirements, which is the fix.
    # pip's resolver only considers the packages in the current invocation, so
    # installing them one file at a time let a later collection upgrade a shared
    # dependency past a constraint an earlier one needed -- observed, one
    # collection's file pulling `python-dateutil` 4.0.0 over the 2.9 that
    # `botocore` (<3.0.0) had just been installed with. Resolved together, pip
    # either finds a set that satisfies all of them or says which pins cannot be
    # satisfied at once, instead of printing a conflict and exiting 0.
    if collections:
        argv = ["install", "--no-input", "--disable-pip-version-check"]
        for path in collections:
            argv += ["-r", str(path)]
        logger.info(
            "installing the collections' Python requirements together",
            requirements=[str(p) for p in collections],
        )
        _run_pip(argv, collections, env=env, cwd=config_dir, log_file=log_file)

    # The operator's own file stays a SEPARATE, later invocation, and that is
    # deliberate rather than an omission from the merge above. It is documented
    # as the override -- "later wins a conflicting pin" -- and it is the only
    # lever they have for pinning around a collection's bad constraint. Merged
    # into the resolution it would stop being an override and become one more
    # equal requirement, so a pin that deliberately contradicts a collection
    # would fail to resolve rather than win. `pip check` below still has the
    # last word, so an override that breaks something is caught; one that fixes
    # something works.
    if declared is not None:
        logger.info(
            "installing the configuration's own Python requirements", requirements=str(declared)
        )
        _run_pip(
            ["install", "--no-input", "--disable-pip-version-check", "-r", str(declared)],
            [declared],
            env=env,
            cwd=config_dir,
            log_file=log_file,
        )

    if _pip_check(env, config_dir, log_file):
        return
    if not was_consistent:
        logger.warning(
            "the execution environment's installed packages are inconsistent, and "
            "were already inconsistent before this run installed anything -- so "
            "this is not something the configure did. pip check's own output is in "
            "the run log. A task importing one of these on the controller can fail "
            "a long way from the cause",
            requirements=[str(p) for p in files],
        )
        return
    raise CollectionInstallError(
        "the Python requirements installed, but pip check reports the result is "
        "inconsistent: a package needed by one of them has been replaced by a "
        "version another cannot use. pip check's own output is in the run log. "
        "Pin the conflicting package in the configuration's own requirements.txt, "
        "which is applied last and wins",
        exit_code=1,
    )


def _run_pip(
    argv: list[str],
    sources: list[Path],
    *,
    env: dict[str, str],
    cwd: Path,
    log_file: str | None,
) -> None:
    """One pip invocation, with both failure shapes kept distinct.

    `result.error` is the EE not being able to RUN pip; a non-zero `rc` is pip
    running and refusing. They want different messages, and one caller rather
    than three is what keeps the two from drifting apart.
    """
    named = ", ".join(str(p) for p in sources)
    result = ee_client.run("pip", argv, cwd=str(cwd), env=env, log_file=log_file)
    if result.error:
        raise CollectionInstallError(
            f"the execution environment could not run pip to install {named}: {result.error}",
            exit_code=result.rc,
        )
    if result.rc != 0:
        raise CollectionInstallError(
            f"installing the Python requirements in {named} failed; pip's own output "
            f"is in the run log. A collection declaring a dependency Terrapod cannot "
            f"install is a configure that would fail at its first task instead",
            exit_code=result.rc,
        )


def requirement_arguments(declared: list[str]) -> list[str]:
    """The workspace's declared collections as `ansible-galaxy` arguments.

    Already in `name[:version]` form when they arrive: the API flattens the
    stored `{"name", "version"}` entries, so the runner carries no opinion about
    the shape and needs no YAML parser to read them.
    """
    return [d for d in declared if d]


def install(
    cfg,  # RunnerConfig
    config_dir: Path,
    *,
    log_file: str | None = None,
) -> None:
    """Install the configuration's roles and collections, then the workspace's.

    Three invocations, and the order of the last two is the precedence: whatever
    the configuration declares is installed first, then the workspace's own
    collections with `--force`, so a workspace entry replaces the repository's
    build of the same collection and every other one stands. That is "the
    platform is the later word", the relationship a workspace variable has to a
    default committed in the configuration.

    **Order and `--force` are what express the override, measured rather than
    assumed** (ansible-core 2.21.5). A second install *without* `--force`
    reports "already installed" and does not upgrade, so the first source
    silently wins; *with* `--force` it overwrites that collection and leaves the
    rest alone. The alternative -- merging both sources into one document so
    ansible resolves them jointly -- cannot express an override at all: handed
    two constraints for one collection the resolver refuses rather than
    preferring either, and it would need a YAML parser the runner image
    deliberately does not carry. The cost of overriding is that the two sets are
    not dependency-resolved together, and a workspace pin that breaks a
    repository collection's own requirement is the operator's declared intent.

    A no-op when nothing is declared anywhere -- the common case for a playbook
    using only `ansible.builtin`, and not an error.
    """
    files = requirements_files(config_dir)
    declared = requirement_arguments(getattr(cfg, "ansible_collections", []) or [])

    if not files and not declared:
        logger.info(
            "no roles or collections declared",
            config_directory=str(config_dir),
            looked_for=list(REQUIREMENTS_PATHS),
        )
        # Not a bare return: an operator may declare a `requirements.txt` and no
        # Galaxy requirements at all -- a `uri` task needing a client, a filter
        # plugin of their own -- and returning here would install nothing while
        # the file sat there looking honoured. There are no collection-declared
        # requirements to find in this branch, by construction, so the only file
        # this can pick up is theirs.
        install_python_requirements(cfg, config_dir, log_file=log_file)
        return

    if len(files) > 1:
        raise CollectionInstallError(
            "this configuration declares requirements in more than one place — "
            + ", ".join(str(f.relative_to(config_dir)) for f in files)
            + ". Terrapod installs from one requirements file, because handing ansible "
            "several lets the order they are read in decide a dependency version "
            "silently. Keep one of them."
        )

    env = galaxy_env(cfg.api_url, cfg.auth_token)
    collections = collections_dir()
    roles = roles_dir()
    # Created from here, on the shared volume, so the agent does not have to.
    collections.mkdir(parents=True, exist_ok=True)
    roles.mkdir(parents=True, exist_ok=True)

    if files:
        path = files[0]
        # Roles first, and unconditionally: a file with no `roles:` section
        # prints "Skipping install, no requirements found" and exits 0, so this
        # costs one process rather than a YAML parser the runner does not have.
        # A git-sourced role clones with the workspace's own credential, which
        # #2320 made true -- `git_auth` materialises onto the shared volume and
        # the EE reads it through `GIT_CONFIG_GLOBAL`. This comment claimed it
        # before it was true (#2318 corrected it to say so), and the reason the
        # wrong version survived is that a PUBLIC repo installs either way.
        #
        # Measured against the published EE image, and the forms differ only in
        # whether ansible treats the src as git at all:
        #   * `git+https://` and `git+ssh://` are git references and clone
        #   * `git@host:org/role.git` WITH `scm: git` is ALSO a git reference --
        #     the SCP form needs the `scm:` and nothing else
        #   * `git@host:org/role.git` WITHOUT `scm:` is guessed as a Galaxy name
        #     and looked up on galaxy.ansible.com. That is ansible's documented
        #     contract for a src with no scheme, not a gap of ours -- so an
        #     operator meeting a confusing Galaxy error adds `scm: git`
        logger.info("installing the configuration's roles", requirements=str(path))
        _run_install(
            ["role", "install", "-r", str(path), "-p", str(roles)],
            cwd=config_dir,
            env=env,
            log_file=log_file,
            what=f"the roles declared in {path}",
        )
        logger.info("installing the configuration's collections", requirements=str(path))
        _run_install(
            ["collection", "install", "-r", str(path), "-p", str(collections), "--no-cache"],
            cwd=config_dir,
            env=env,
            log_file=log_file,
            what=f"the collections declared in {path}",
        )

    if declared:
        # Said out loud: an operator reading the log must be able to see that a
        # version they did not commit came from the workspace, and which ones.
        logger.info(
            "installing the workspace's declared collections over the configuration's",
            collections=declared,
        )
        _run_install(
            [
                "collection",
                "install",
                *declared,
                "-p",
                str(collections),
                "--force",
                "--no-cache",
            ],
            cwd=config_dir,
            env=env,
            log_file=log_file,
            what="the collections declared on the workspace",
        )

    # LAST, because it reads the installed tree: a collection's own
    # `requirements.txt` only exists once the collection is on disk, so this
    # cannot be folded into either pass above (#2305).
    install_python_requirements(cfg, config_dir, log_file=log_file)
