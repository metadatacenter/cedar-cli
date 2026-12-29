# cedarcli

[![CI](https://github.com/metadatacenter/cedar-cli/actions/workflows/ci.yml/badge.svg?branch=develop)](https://github.com/metadatacenter/cedar-cli/actions/workflows/ci.yml)

Start with the published documentation:

- [cedarcli Manual](https://metadatacenter.readthedocs.io/en/latest/developer-guide/cedarcli/)
  explains repositories, Maven, builds, publication, and the native, hybrid, and Docker modes.
- [Developer Install](https://metadatacenter.readthedocs.io/en/latest/install-developer/overview/)
  installs cedarcli as part of a source development environment.
- [Docker Install](https://metadatacenter.readthedocs.io/en/latest/install-docker/overview/)
  installs cedarcli as part of a container deployment.
- [CEDAR CLI Cheat Sheet](https://metadatacenter.readthedocs.io/en/latest/install-docker/cedarcli-cheat-sheet/)
  is the compact command reference.

This README is for contributors to the CLI itself. The published manual is the user guide.

## What This Repository Implements

cedarcli is a Python command-line coordinator for a multi-repository CEDAR installation. It invokes
Git, Maven, npm, Docker Compose, and the native process controllers while preserving CEDAR's
dependency order and deployment-mode boundaries. It is not a daemon and does not replace those
underlying tools.

Backend test builds also guard their process boundary. `cedarcli test status` inventories orphaned
embedded MongoDB processes, and `cedarcli test cleanup` terminates only `mongod` executables under
`.embedmongo`; ordinary CLI and release Maven test tasks enforce the same check before and after
they run.

The main implementation areas are:

- `cedar.py` registers the top-level command groups.
- `org/metadatacenter/*.py` defines the Typer command surfaces.
- `org/metadatacenter/release_support/` owns release planning, state, package comparison,
  workspaces, version stamping, validation, Git integration, publication, preflight, and
  presentation in separate modules. `release_train.py` registers the commands and re-exports the
  component names that other modules and the tests import from it. Components never import that
  command facade.
- `org/metadatacenter/docker_support/` separates engine calls, deployment state, images,
  setup, lifecycle, health checks, and status reporting. `train_support/` separates source
  surveys, GitHub workflow access, preflight, dispatch, and reporting. `DockerWorker` and
  `BuildTrainWorker` delegate to these components.
- `org/metadatacenter/config/` and `org/metadatacenter/model/` describe repositories, images,
  targets, and plans.
- `org/metadatacenter/planner/`, `org/metadatacenter/executor/`, and
  `org/metadatacenter/worker/` translate commands into work and run it.
- `org/metadatacenter/util/` contains shared environment, mode, build-train, Docker, and process
  safeguards.
- `tests/` exercises command paths without starting a real CEDAR deployment.
- `cli.sh` is the shell wrapper the `cedarcli` alias sources, and the only one. It activates the
  repository virtual environment in a subshell, passes the caller's working directory to the CLI
  as `CEDAR_CLI_CALLER_DIR`, and returns the Python process's exit status without exiting the
  caller's shell. `build this` and `publish this` act on the repository that contains `--wd`,
  which defaults to that directory. Setup failures stop before Python runs; only successful
  commands may consume a pending Git navigation record.

Release `start`, `resume`, and `abandon` hold an exclusive process lock in the release state
directory for the whole operation, including preflight and retries. A competing modifying command
refuses immediately; `release status --watch` remains available. The OS releases ownership when
the command exits, including after a crash. The persistent `release.lock` file must not be deleted
while a release command is running.

Estate-wide Git commands visit every selected repository and return a nonzero exit status if
any repository fails. Their result records retain each repository's process exit code, including
failures that produce no stderr. A failed status scan does not update `git next` navigation.

Shared streamed subprocess execution lives in `util/ProcessRunner.py`: `run_process` takes
literal arguments, and `run_shell` takes one explicit script. Both return output lines with a
`returncode`. Worker script lists run in order and stop at the first failed script; shell state
is local to each script. Output preserves indentation and replaces invalid UTF-8 bytes. An
interrupted reader kills its owned process group, reaps the child, and closes the pipe.

Each root CLI invocation binds an `InvocationContext` containing its environment, settings,
repository/server catalogs, and task registries. Profile resolution updates that environment;
subprocesses receive it explicitly. `create_app()` registers commands without host inspection,
and importing `cedar` does not bootstrap a profile. `GlobalContext` and `Util.cedar_home` remain
compatibility accessors rather than owners of mutable process state. Library callers can use
`with use_context(InvocationContext(environment=...)):` or supply a context as the root
application's `obj`. Calls made outside a bound context retain ambient
library behavior. Change settings on `context.settings`, rather than assigning class attributes.

## Contributor Setup

Python 3.10 is the minimum supported version (including Ubuntu 22.04 deployment hosts).
CI tests Python 3.10 and 3.12. Git checkout supports Git 2.34.1; deployment does not
require replacing the system Python or adding a newer Git package repository.

Frontend builds check the selected Node interpreter before installing dependencies or compiling.
The build directory's `.nvmrc` supplies the exact version when present; otherwise the shared
release-toolchain pin applies (currently 24.24.0). A mixed Java/frontend plan checks all enabled
frontends before starting any task. Java-only plans and dry runs do not require Node. The CLI
reports the required version, detected version and executable path on a mismatch. When no installed
Node is the release-toolchain pin, the CLI provisions it: it downloads the archive nodejs.org
publishes for this host, checks it against the SHA-256 `release_support/toolchain.json` pins, and
keeps it under `$CEDAR_HOME/.cedar/toolchains`, where later commands reuse it. It changes only the
PATH of the command it runs, never the host's default interpreter.

### The Toolchain Manifest

`org/metadatacenter/release_support/toolchain.json` declares every version CEDAR builds and runs
on: the JDK major, Node and its archive checksums, the Python that runs the CLI's helper scripts,
Maven and its archive checksum, the npm tools the native stack runs from PATH (gulp, pinned with its
dependencies in `release_support/npm-tools/package-lock.json`), the Chrome for Testing build that
browser unit tests such as the Template Editor's Karma suite launch through `CHROME_BIN`, and the
locked infrastructure servers (MongoDB, MySQL, Redis, OpenSearch, Neo4j and Keycloak).

`cedarcli build` and `cedarcli native` put the declared JDK, Node, Python, Maven and npm tools first
on PATH for the commands they run, and set `CHROME_BIN` to the declared Chrome, provisioning any the host lacks under
`$CEDAR_HOME/.cedar/toolchains`: Maven from Apache's archive checked against its SHA-512, the npm
tools with `npm ci` from the lockfile, Chrome for Testing from Google's archive checked against the
SHA-256 recorded when its version was chosen (Google publishes none), and Python as links to an installed interpreter of the
declared minor version or one `uv` installs. They pass that Python to `cedar-services.sh` as
`CEDAR_PYTHON`. A release resolves only the JDK and Node, as before. `cedarcli native start infra`
(and `all` and `backends`) refuses to start when an installed server's version differs from the
manifest, and `cedarcli env status` summarises the servers in one line. A declared version matches
a found one by its leading parts, so `8.4` accepts `8.4.13` and `7.2.7` accepts only `7.2.7`.

```bash
cedarcli check toolchain        # host binaries and installed tools
cedarcli check infrastructure   # offline source checks across all train repositories
```

`check toolchain` also holds what the CLI does not run itself to the manifest. Every
`package-lock.json` under `CEDAR_HOME` must resolve the declared Playwright, every script that names
its Docker image must name the declared tag, and the local image under that tag must be the pinned
digest; the workstation commands pull that digest and point the tag at it when it is not, so a
republished tag never reaches the visual tests. Docker Desktop must be at least the declared
version. The six server pins in `cedar-docker-build/bin/cedar-images-base.sh` must match the
manifest exactly. MySQL has an exact image patch within its native 8.4 series. Keycloak uses
the native version and a matching distribution SHA-256. Update both pins together.

`cedarcli check infrastructure` checks local source files across the development train.
Release preflight applies the same rules to the lock and files at the captured commits.
Both paths are offline. Neither requires a running stack or contacts a deployment or registry.
The checks cover the build arguments, Dockerfiles, Compose services, native formula selectors,
Java CI and local CI, embedded test dependencies and large-store images. The OpenSearch
workflows and large-store image also require `dockerImages.opensearchDigest`.
Client libraries have their own compatibility rules.

A difference in `testDifferences` applies only to the named test environment and server.
Each exception records its native baseline, reason and exact package or engine pins. Review
the exception whenever that baseline changes. Update the source and manifest together and
run `cedarcli check infrastructure` before capturing a new train.

The CLI's own packages must match `requirements.lock`. The file `requirements.txt` states what the CLI needs, and
the lock, with a hash for every distribution, is what `cli.sh`, the setup below and CI install.

`cedarcli dev copy-keycloak-listener` refuses to install a listener built for another Keycloak major
release than the one installed, since a provider built for one does not load in another. The
listener is built for cedar-parent's `keycloak.version`; until a Keycloak is upgraded, it keeps the
listener it has.

`cedarcli dev keycloak-realm` applies the development seed's sign-in settings to the workstation's
running realm. Keycloak imports the seed only when it creates the realm, so a realm that already
exists gets a seed change only this way. The command sets the code and token lifetimes, adds
`cedar-e2e`, the client the test scripts sign in through with a password, and limits
`cedar-angular-app` to the authorization-code flow with PKCE. It also refuses password sign-in on
`cedar-frontend-bridging` and `cedar-frontend-monitoring`. `--check` reports the differences and
changes nothing. The command refuses any profile but `develop`, and any Keycloak not on this
machine.

A version moves only by changing `toolchain.json` in a reviewed commit: edit the version (and its
checksum, from the publisher's own checksum file), run `cedarcli check toolchain` to provision and
verify it, then `cedarcli build java`, `cedarcli build frontends` and `cedarcli test e2e` before
committing. For the npm tools, change `npm-tools/package.json` and regenerate its lockfile with
`npm install --package-lock-only` in that directory; the manifest's `npmTools` must name the same
versions, which a test enforces. A server version changes on the host first (install and pin the
new version), then in the manifest. Playwright moves in every repository's lockfile and run script
together with the manifest's version, tag and digest (`docker image inspect <tag> --format
'{{json .RepoDigests}}'` after pulling the new tag). The CLI's packages move by editing
`requirements.txt` and regenerating the lock with the command at the top of `requirements.lock`.

The installation guides establish `CEDAR_HOME`, clone the companion repositories, and create the
normal alias. For work on cedarcli itself, create its isolated Python environment and install the
runtime and test dependencies:

```bash
cd "$CEDAR_HOME/cedar-cli"
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
python -m pip install pytest
```

Run the test suite from this repository:

```bash
python -m pytest tests -v
```

The tests expect `cedar-development` and `cedar-docker-build` beside `cedar-cli`, matching the
normal `$CEDAR_HOME` layout. They mock external process and network work or use inspection-only
controller paths; the CI suite does not start CEDAR.

## Changing Commands

Keep command parsing in the command module and put orchestration in a planner or worker. Reuse the
repository catalog and shared target models instead of restating repository, service, frontend, or
image inventories. Mode checks belong at the command boundary so a new operation cannot silently
cross from native ownership into Docker ownership, or the reverse.

When a user-facing command changes, update its tests, the
[cedarcli Manual](https://github.com/metadatacenter/cedar-mkdocs/tree/main/docs/developer-guide/cedarcli),
and the
[cheat-sheet generator](https://github.com/metadatacenter/cedar-mkdocs/blob/main/tools/generate_cedarcli_cheatsheet.py).
Regenerate `assets/docs/cedar-cli.pdf` and `assets/docs/cedar-cli.png` rather than editing those
artifacts directly.

## Auditing artifact versions

Run `cedarcli check artifact-versioning` with the intended profile selected. The default is read-only.
It needs Neo4j HTTP access and a Mongo shell (`mongosh` recommended) with permission to list
collections and read the application database. Keep the JSON report private because findings
include artifact identifiers.

| Neo4j Artifact resourceType | MongoDB collection |
| --- | --- |
| template | templates |
| element | template-elements |
| field | template-fields |
| value-constraint | value-constraints |

The audit compares top-level `pav:version`, `bibo:status` and `pav:previousVersion` by exact
identifier across both inventories. It excludes instances and embedded children. Standalone
value constraints have their own lifecycle. Numeric spellings such as `1`, `01.0` and `1.0.0`
compare equally. The graph still requires a valid, positive three-part version. Status must be
`bibo:draft` or `bibo:published`. A first version needs no predecessor. A missing or null link
and a legacy document value without an IRI scheme (such as `1.0.0`) agree with no graph link.
Populated links compare exactly.

- `artifacts` and `scope.auditedArtifacts` count graph nodes. `scope.mongoDocuments` counts
  documents read. `scope.compared` counts unique pairs in the right collection, and
  `scope.matched` counts pairs agreeing on all three fields. `scope.byType` breaks these down.
- `findings` identifies missing, duplicate or misplaced counterparts and field differences,
  alongside graph history and latest-flag errors. Predecessor targets are classified by whether
  the graph inventory contains the identifier. A match on all fields can still have graph errors.
- `complete: false` means the audit could not establish coverage. Check the reported stage,
  profile, store permissions, missing collections or invalid identifiers before retrying.
  Unknown totals are null. A complete scan can still fail. Any remaining finding, pending
  projection, pending deletion or parked deletion also returns a nonzero exit code.
- The stores are read separately. Repeat a finding after concurrent writes and projections
  settle before investigating it against backups and the version history.

`cedarcli check artifact-versioning --apply` takes the lifecycle lock and repairs only derived
Neo4j latest flags on templates, elements and fields, queuing reindexing in the same transaction.
Standalone value constraints are report-only. The command skips histories implicated by either
store in a disagreement or ambiguous link. An incomplete audit commits no repairs.
It never writes MongoDB or changes the three lifecycle fields. Newly queued projections can
keep the exit code nonzero. Run the read-only command again after the queue drains.

## Remote deployments

`cedarcli deploy staging --plan` and `cedarcli deploy production --plan` show the remote
procedure offline. See the [deployment runbook](https://github.com/metadatacenter/cedar-development/blob/develop/ops/DEPLOYMENT-RUNBOOK.md#automated-deployment)
for personal SSH key setup, checks and recovery. Run deployments in a terminal. The CLI
uses your SUNet login and one interactive `sudo -iu cedar` session, then follows a detached
tmux job. Production also checks the latest successful staging release and requires typed
confirmation. No server-side installer is needed.

## Native Restart Targets

Use `cedarcli native restart microservice repo` or `restart frontend openview` for one application,
and `restart microservices` or `restart frontends` for a group. `restart frontend split-frontends`
selects Workspace and Designer. `restart all` restarts all managed applications and leaves
infrastructure running; bare `restart` retains that behavior. The old flat syntax, such as
`restart repo ui-openview`, remains supported. Hybrid mode permits only frontend targets.

Native start, stop and restart share the local-stack lock with frontend deployment, whole-stack
smoke and UI capture. A conflicting command reports the holder's PID and waits before changing
services. Infrastructure commands participate too, and aggregate start/stop holds the lock across
both infrastructure and applications. Reactor calls can reacquire their own lock; status, health,
watch and logs remain available while another process owns it.

### Design-token adoption

`cedarcli check design-tokens` reports shared-style debt and token dependency pins
across the CEDAR frontends and the session page that `cedar-cee-mcp` serves. Use
`--strict` to fail on new style findings, missing or stale baselines and invalid pins,
`--json` for automation, `--repo <path>` to select one repository by its path under
`CEDAR_HOME`, such as `cedar-workspace` or `mcp/cedar-cee-mcp`, and `--prune-baseline`
after fixing existing findings. The implementation and CI contract live in
`cedar-design-tokens/tools/check_adoption.py`; that repository's README explains
exceptions, scope and rollout.

### Build concurrency

Frontend builds have local snapshot semantics: `cedarcli build frontends` builds current
working-tree components and supplies their packages to every consumer automatically, including
uncommitted edits. A build request needs no follow-up approval, clean-tree ceremony, publication,
commit or manual pin update. Narrow local frontend builds (`this`, `split-frontends` and
`server-frontends` without `--server-payload`) automatically include their transitive local
package producers. A missing or failed producer stops the build; registry pins and stale local
artifacts cannot substitute for it. There is no locked-dependency switch for development builds.
Explicit server payloads, immutable trains and releases keep their separate version rules. Use
`cedarcli publish components` only when updating checked-in registry dependencies for standalone
installs; its commit/CI requirements do not apply to local snapshot builds.

`cedarcli build --jobs 2 --workers 2 frontends` schedules independent isolated repositories
from their package and integration-test dependencies. Hosts with 16+ cores default to three repository jobs and twelve workers per repository;
smaller hosts use two jobs and half the detected CPUs,
at least one and capped at eight. Use
`--jobs 1 --workers 1` for serial diagnosis. Full frontend deployment and smoke gates remain
mandatory for `cedarcli build frontends`. `cedarcli build java` uses Maven's dependency-aware module scheduling, with one
reactor thread per detected CPU, at least one and capped at sixteen. It preserves the
parent → libraries → project → clients order and serial tests within individual JVMs.
Only one Maven reactor runs at a time, so its thread count follows the host, while frontend
concurrency uses the shared host worker pool. An explicit `--jobs N` sets both to N. Options belong before the build target. Command timings and task results
are saved to `$CEDAR_HOME/.cedar/build-reports/`, including failures.

`cedarcli test frontends` runs the same frontend build/check graph and conditional consumer
demos, without activating or restarting runtimes or running whole-stack smoke. Use it for the
edit/test loop; `cedarcli build frontends` remains the complete acceptance command. Both reuse
unchanged passing results before copying or installing. CEE, CED, the model, Workspace,
Monitoring, Bridging and OpenView also cache declared build outputs and verification tasks:
a test-only edit can keep the production build and unrelated checks. Retry-dependent passes
are not reusable. `--no-reuse` disables repository and task reuse. The frontend runbook
documents input boundaries, retained outputs and cache recovery. Full command
phase timings are recorded under `.cedar/build-reports/frontend-runs/`.

`cedarcli test cee-demos` always lints, tests and builds the Angular, React and Ember
consumer demos in isolated copies. It tests their checked-out CEE pins by default;
`--cee-package /absolute/path/to/staged-package-or.tgz` checks a candidate instead.
Everyday frontend builds exclude these demos from the main graph and run a conditional
gate against the just-built CEE only when embedding API/packaging, consumer pins or
demo inputs change (or no passing evidence exists). Explicit checks and CEE release
checks always run. Trains keep all three demos in their verification inventory.

`cedarcli test e2e --rest-workers 4` runs up to four independent REST smoke suites
concurrently, beside the browser, split and full artifact-search smoke tiers, which run in turn.
The REST tier's output goes to a log file beside its report. The same option
bounds independent search reads; defaults are two REST suites and four search reads.
`--rest-workers 1` runs both pools serially. Global-state suites and permission transitions stay exclusive,
all check-inventory and cleanup gates remain required, and the REST report includes
per-suite and phase timings.

`cedarcli test search` prints an offline plan for the artifact search matrix. `--check`
runs its offline harness tests with networking blocked; `--validate` checks its artifact corpus
with the existing local Java validator/reader. Only `--live --tier rest|journey|all` contacts the
running stack, creates temporary fixtures and checks actual results. It never builds or redeploys.
The complete matrix is required by `cedarcli test e2e`; REST and browser checks share one corpus.
`--workers 1..4` bounds reads in a standalone search run. Failed or missing cells, browser errors
and incomplete cleanup fail the gate. See
`cedar-development/ops/BACKEND-RUNBOOK.md`, under the default test environment, for its coverage,
scope, cleanup ledger and declared gaps.

The split tier runs two kinds of lane at the same time. The core lane first runs the Workspace
smoke's inline chain, and the general lanes run the rest, including the journeys and scripts that
sign a user in or log out. Every sign-in takes one machine-wide lock, so no two happen at once. The
lanes take their work from one queue, longest first, so the core lane takes a share of the general
work once its own is done. `--split-lanes N`, from two to six, sets the number of general lanes,
and the default is five. `--split-lanes 1` runs the tier sequentially, one script after another.

Every journey and script in the split tier has a deadline: three times its newest measured
duration plus 30 seconds, at least 60 seconds and at most a cap. One that overruns is killed with
its browsers, what it created is removed, and the other lanes run what remains.
`--split-timeout-cap SECONDS`, from 60 to 7,200, sets the cap, which defaults to 1,200 seconds and
is also the deadline of anything no earlier run has measured. Only one split tier runs on a
machine at a time, and a second is refused at once with the first one's PID, start time and
command. The gate record names every lane with the units it ran and their times, its busy and idle
time, any timeout and what its sweep removed, and every step a lane failed in.
