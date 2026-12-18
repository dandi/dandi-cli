# DANDI Client Development

> **Note**: For comprehensive developer documentation including testing guides and contribution workflows, see `docs/source/development/` (built Sphinx docs) or the [online documentation](https://dandi.readthedocs.io/).

## Development environment

### Using hatch

This project's hatch environments use [uv](https://github.com/astral-sh/uv)
as the installer, which allows for significant improvements in environment
setup speed. Each environment corresponds to a project
extra (e.g., `test`, `extras`, `tools`). To enter a shell in an environment:

```
hatch shell <env-name>
```

For example, to enter the `test` environment:

```
hatch shell test
```

To remove environments so they can be recreated from scratch:

```
hatch env remove <env-name>  # remove a specific environment
```

or to remove all environments at once:

```
hatch env prune
```

Refer to [hatch's documentation](https://hatch.pypa.io/latest/cli/reference/)
for full CLI usage.

### Using a virtualenv

Assuming that you have `python3` (and virtualenv) installed, the fastest
way to establish yourself a development environment (or a sample deployment),
is via virtualenv:

    git clone https://github.com/dandi/dandi-cli \
        && cd dandi-cli \
        &&  virtualenv --system-site-packages --python=python3 venvs/dev3 \
        && source venvs/dev3/bin/activate \
        && pip install -e ".[test]"

### Install and activate precommit

Install pre-commit dependency with `pip install pre-commit`

In the source directory
```
pre-commit install
```

### Running tests locally

With hatch:
```
hatch run test:run
```

To run a specific test:
```
hatch run test:run dandi/tests/test_file.py::test_function -v
```

Alternatively, with `tox` (install via `pip install tox`):
```
tox -e py3
```

To run a specific test with tox:
```
tox -e py3 -- dandi/tests/test_file.py::test_function -v
```

In order to check proper linting and typing of your changes
you can also run `tox` with `lint` and `typing`:
```
tox -e lint,typing
```

`tox -e lint` also checks for duplicated code (with
[jscpd](https://github.com/kucherenko/jscpd), configured in `.jscpd.json`).
To run only that check and see its statistics:
```
tox -e duplication
```
It fails if duplicated lines exceed the threshold in `.jscpd.json`, or on a
clone missing from `.jscpd-baseline.json`, the clones accepted so far.  Editing
code that is already duplicated changes its clone, so it is flagged too.
Docstrings are not counted (`ignorePattern` in `.jscpd.json`): an overriding
method may well repeat its base class's docstring.
Either remove the duplication, or, if it is intended, accept it and commit the
updated baseline:
```
pre-commit run --hook-stage manual jscpd-update-baseline --all-files
```
(pre-commit reports this hook as failed when it changes the baseline.)  As the
baseline lists only fingerprints, say in the pull request which clones it
accepts: the check printed them as `[NEW]`.  Do the same after bumping jscpd's
version, which may fingerprint clones differently.  To resolve a merge conflict
in `.jscpd-baseline.json`, take master's version
(`git checkout master -- .jscpd-baseline.json`) and run the hook again.

To build documentation:
```
tox -e docs
```

### dandi-archive instance

The [dandi-archive](https://github.com/dandi/dandi-archive) repository provides a
docker-compose recipe for establishing a local instance of a fresh dandi-archive.
See
[DEVELOPMENT.md:Docker](https://github.com/dandi/dandi-archive/blob/master/DEVELOPMENT.md#develop-with-docker-recommended-quickstart)
for the instructions.  In a new instance, you would need to generate a new API
key to be used by the `dandi` client for upload etc.

Relevant `dandi` client commands (such as `upload`) are aware of such an
instance as `dandi-api-local-docker-tests`.  See the note below on the
`DANDI_DEVEL` environment variable, which is needed in order to expose the
development command line options.

Tests that need a running archive instance use the `local_dandi_api`
docker-compose fixture.  Set `DANDI_TESTS_PULL_DOCKER_COMPOSE=""` to skip
`docker compose pull` and speed up repeated runs.

## Codebase Architecture

### Directory layout

```
dandi/
  cli/              # Click-based CLI commands
    command.py      # Entry point — Click group with DYMGroup (did-you-mean)
    base.py         # Shared CLI utilities, decorators, custom param types
    cmd_*.py        # One file per command (download, upload, organize, …)
    formatter.py    # Output formatters (JSON, YAML, JSONL, PYOUT)
  files/            # File-type abstractions
    bases.py        # DandiFile hierarchy (LocalAsset, NWBAsset, …)
    bids.py         # BIDS-specific file types (NWBBIDSAsset, …)
    zarr.py         # Zarr archive handling (ZarrAsset, LocalZarrEntry)
  data/             # Data files bundled with dandi-cli
    vocab/          # Registries of ontology terms (ncbitaxon.json: species)
  metadata/         # Metadata extraction
    core.py         # Entry points for metadata extraction
    nwb.py          # NWB-specific extraction via PyNWB
    terms.py        # Ontology terms looked up online (OLS), and failures
    util.py         # get_metadata(), field extraction, caching
  validate/         # Validation engine
    _types.py       # ValidationResult, Severity, Scope, Standard enums
    _core.py        # validate() generator, validate_bids()
    _io.py          # JSON Lines I/O for validation results
  support/          # Shared utilities
    digests.py      # Checksum/digest computation (DANDI eTag, Zarr)
    pyout.py        # Progress display with pyout (LogSafeTabular)
    iterators.py    # IteratorWithAggregation for progress tracking
    threaded_walk.py # Parallel directory traversal
  tests/            # Test suite
    fixtures.py     # Core test fixtures (NWB files, local API, dandisets)
    skip.py         # Conditional skip helpers
    data/           # Test data files
  consts.py         # Constants: metadata fields, known instances, layout fields
  dandiapi.py       # API client (RESTFullAPIClient, DandiAPIClient)
  dandiarchive.py   # URL parsing (ParsedDandiURL, parse_dandi_url())
  dandiset.py       # Local dandiset representation (dandiset.yaml)
  download.py       # Download engine with resume/retry support
  upload.py         # Upload engine with validation
  organize.py       # File organization by NWB metadata
  delete.py         # Asset/dandiset deletion
  move.py           # Asset move/rename (local + remote)
  exceptions.py     # Custom exceptions (all end with "Error")
  misctypes.py      # Shared types: Digest, BasePath
  pynwb_utils.py    # PyNWB helpers for reading/creating NWB files
  utils.py          # General utilities
```

### Key design patterns

- **CLI delegation** — CLI commands (`cmd_*.py`) are thin wrappers that
  delegate to core modules (e.g. `cmd_upload.py` → `upload.upload()`).
- **File-type hierarchy** — `DandiFile` abstract base with factory function
  `dandi_file()` and discovery via `find_dandi_files()`.
- **Enum-based configuration** — Operations use enums for modes
  (`DownloadExisting`, `FileOperationMode`, `UploadValidation`, …).
- **Generator-based processing** — Validation, download, and file finding
  all yield results lazily.
- **Context managers** — API clients (`DandiAPIClient`) and URL navigation.
- **Retry logic** — HTTP operations use `tenacity` for exponential backoff.
- **Lazy imports** — Heavy modules (`pynwb`, `h5py`) are imported at point
  of use, not at module level.

### Key classes

- `DandiAPIClient` (`dandiapi.py`) — high-level API client; authentication
  (keyring), pagination, asset management
- `RESTFullAPIClient` (`dandiapi.py`) — base HTTP client with session
  management and retry logic
- `ParsedDandiURL` (`dandiarchive.py`) — abstract base for URL parsing;
  subclasses `DandisetURL`, `SingleAssetURL`, `AssetItemURL`, `AssetDirURL`
- `DandiFile` (`files/bases.py`) — abstract base for all file types;
  subclasses `NWBAsset`, `ZarrAsset`, `GenericAsset`, `VideoAsset`
- `ValidationResult` (`validate/_types.py`) — Pydantic model: origin,
  severity, scope, message, paths
- `Dandiset` (`dandiset.py`) — local dandiset representation wrapping
  `dandiset.yaml`
- `DandiInstance` (`consts.py`) — frozen dataclass for known archive instances

### Species and other ontology terms

Species are recognized without network access from the registry bundled in
`dandi/data/vocab/ncbitaxon.json` (loaded as `species_map` in
`metadata/util.py`).  An NCBITaxon IRI not in it is looked up in the
[Ontology Lookup Service](https://www.ebi.ac.uk/ols4) by
`metadata.terms.lookup_term()`:

- A lookup never raises.  If it fails, the species gets its IRI for a name
  and the failure is recorded for the rest of the process: `NOT_FOUND` (no
  such term, or an obsolete one) for good, `UNVERIFIED` (OLS unreachable, or
  answering with a server error or something unexpected) for
  `UNVERIFIED_RETRY_AFTER` seconds.
- Metadata with such terms (`find_unresolved_terms()`) must not reach the
  archive.  `LocalAsset.iter_upload()` refuses it, raising
  `UnresolvedTermsError` (via `check_terms_resolved()`), and so does `dandi
  upload`; `service-scripts reextract-metadata` skips such assets and fails at
  the end.  `dandi validate --schema` reports the terms as
  `DANDI.TERM_NOT_FOUND` (error) or `DANDI.TERM_UNVERIFIED` (warning); plain
  `dandi validate` does not extract NWB metadata, so it does not.
- Concurrent lookups of one term wait for a single query to OLS.
- Each IRI has one name, however it is given.  A registry entry's `name_from`
  says where its name comes from: `curated` (the species listed before the
  registry existed), `ontology` (made by `ncbitaxon_name()`, as for an IRI
  looked up), or `archive` (as the archive already stores it, so that the
  species does not get a second name there).  Add a species with the name the
  archive has for it, if any, and otherwise with `ncbitaxon_name()`'s.
- Free text (`"mouse"`, `"Mus musculus"`) is matched against the registry
  only, never looked up.
- `test_species_map_against_ontology` (marked `obolibrary`) checks that no
  registry term has become obsolete and that `ontology` names are current.

## Code style conventions

Most of these are enforced automatically by `pre-commit` hooks (see below).

- **Formatter**: Black (line length 100)
- **Import sorting**: isort (`profile="black"`, `force_sort_within_sections`,
  `reverse_relative`)
- **Linting**: flake8 (`max-line-length=100`, ignore `E203`/`W503`)
- **Spell checking**: codespell
- **Type checking**: mypy with pydantic plugin
- **Type annotations**: Required for new code
- **Naming**: `CamelCase` for classes, `snake_case` for functions/variables
- **Exceptions**: Names must end with `Error` (e.g. `UploadError`,
  `NotFoundError`)
- **Docstrings**: NumPy style for public APIs
- **Imports**: stdlib → third-party → local (alphabetical within groups)
- **Import placement**: Always top-level; never inside functions or methods,
  unless there is a concrete reason: a circular dependency, or heavy
  transitive imports (`pynwb`/`h5py`/`nwbinspector`) that would slow down
  module load for unrelated code paths.  Mark the latter with
  `# Avoid heavy import by importing within function:`
- **Walrus operator**: Use `:=` where it simplifies code (e.g. `if (x := expr()):`
  instead of a separate assign-then-check)
- **CLI**: Click library with `DYMGroup` (did-you-mean suggestions)
- **Excluded from formatting**: `_version.py`, `due.py`, `versioneer.py`

### Dataclass and attrs field documentation

Document dataclass/attrs fields using `#:` comments above the field, not
docstrings below.  This is the format Sphinx autodoc recognizes for attribute
documentation:

```python
@dataclass
class Movement:
    """A movement/renaming of an asset"""

    #: The asset's original path
    src: AssetPath
    #: The asset's destination path
    dest: AssetPath
    #: Whether to skip this operation because an asset already exists at the
    #: destination
    skip: bool = False
```

See [dandi.move.Movement on RTD](https://dandi.readthedocs.io/en/latest/modref/generated/dandi.move.html#dandi.move.Movement)
for a rendered example.

### Pre-commit hooks

The following hooks run on commit (`.pre-commit-config.yaml`):

1. trailing-whitespace, end-of-file-fixer, check-yaml, check-added-large-files
2. black (code formatting)
3. isort (import sorting)
4. codespell (spell checking)
5. flake8 (linting)
6. reuse (license and copyright information, see `REUSE.toml`)
7. jscpd (code duplication, as in `tox -e duplication`).  jscpd comes only as
   wheels, which on Linux need glibc 2.34 or newer; on older systems, commit
   with `SKIP=jscpd`.

Because black and isort auto-fix files, a commit that triggers fixes will
fail the first time.  Simply re-run `git commit` — the second attempt should
succeed.  Investigate further only if it still fails.

## Compatibility with dandi-archive instances

dandi-cli talks to several independently deployed and upgraded dandi-archive
instances (see `known_instances` in `dandi/consts.py`): DANDI and EMBER, each
with a production and a sandbox instance, LINC, and any other instance given
by URL.  Sandbox instances often run a new feature before it is released, and
other instances may lag behind, or run forks of, dandi-archive.

**Support for a new dandi-archive feature must be backward compatible** with
prior versions of dandi-archive, in particular those currently deployed by the
DANDI, EMBER and LINC instances.  A new dandi-cli release must keep working
against all of them, and use the new feature only where the server provides
it.  This way dandi-cli can be released before the feature is released or
deployed by dandi-archive, and tested against sandbox instances that already
have it.  We do not need synchronized releases of dandi-cli and dandi-archive,
or synchronized deployments across all instances: those are fragile and need
orchestration.  Do not ask instances that lack the feature to reject the new
client via `cli-minimal-version` or `cli-bad-versions` in `/api/info/`.

LINC runs a fork of dandi-archive 0.3.115 (`lincbrain/linc-archive`) with
schema version 0.6.9, far behind the others, and is still in use.  To see
what the instances deploy:

    for h in api.dandiarchive.org api.sandbox.dandiarchive.org \
             api-dandi.emberarchive.org api-dandi.sandbox.emberarchive.org \
             api.lincbrain.org staging-api.lincbrain.org; do
        echo "$h: $(curl -s https://$h/api/info/ \
            | jq -c '{version, schema_version, allowed_schema_versions}')"
    done

Decide, per server, whether the feature is available, either:

1. **By server version**, if the dandi-archive release that added the feature
   is known: compare it with `DandiAPIClient.server_info["version"]` (the
   `version` field of `/api/info/`).  Forks may report versions that cannot be
   compared with dandi-archive's (e.g. EMBER reports
   `0.0.post1.dev7927+g9e4606812` and LINC `0.0.post6586+g39387b8`), so a
   version check works only for instances deploying dandi-archive releases,
   i.e. only DANDI's.
2. **By sensing** the feature, which is the most likely case while it is
   available only on a sandbox instance or in a fork.  Probe the server once,
   or detect support from the response to the first use, remember the result
   (on the `DandiAPIClient`), and otherwise use the prior implementation.
   Choose a signal that cannot be mistaken for another error.  For example, a
   404 from a new endpoint under a Dandiset version path could also mean that
   the version does not exist.

Never decide by the instance name or URL.  In addition:

- In a comment at the conditional, refer to the dandi-archive issue/PR it
  accommodates and say when the fallback can be removed (e.g. "once LINC signs
  the header for embargoed Zarrs, as dandi-archive >= 0.12.14 does"), so that
  it can be found, reviewed, and removed later.
- Log use of the fallback at DEBUG or INFO level, not as a warning or error;
  users cannot do anything about it.
- Test both code paths.  Integration tests run against the latest
  `dandiarchive/dandiarchive-api` Docker image (dandi-archive `master`), so
  test the prior behavior with mocked responses (`responses`), and skip
  integration tests needing the feature if the server does not support it.
- Remove the fallback once no known instance needs it: all support the
  feature, or those that do not cannot reach the code (e.g. a server whose
  schema version is older than the client's never needs
  `allowed_schema_versions`).

Examples in the code (links are to the 0.81.0 release):

- `_get_instance()` in
  [`dandi/utils.py`](https://github.com/dandi/dandi-cli/blob/0.81.0/dandi/utils.py#L596-L601)
  falls back from `/server-info` to `/api/info/`.
- `check_schema_version()` in
  [`dandi/dandiapi.py`](https://github.com/dandi/dandi-cli/blob/0.81.0/dandi/dandiapi.py#L694-L777)
  uses `allowed_schema_versions` if the server provides it, and
  `_maybe_downgrade_metadata()` in
  [`dandi/dandiapi.py`](https://github.com/dandi/dandi-cli/blob/0.81.0/dandi/dandiapi.py#L802-L839)
  downgrades metadata for servers with an older schema.
- Zarr upload in
  [`dandi/files/zarr.py`](https://github.com/dandi/dandi-cli/blob/0.81.0/dandi/files/zarr.py#L1011-L1032)
  sends `x-amz-tagging` only if the presigned URL signs it.
- `mkzarr()` in
  [`dandi/files/zarr.py`](https://github.com/dandi/dandi-cli/blob/0.81.0/dandi/files/zarr.py#L603-L612)
  reuses an existing Zarr on either the old or the new server error message.
- Bulk asset deletion
  ([dandi-cli#1960](https://github.com/dandi/dandi-cli/pull/1960), using the
  endpoint from [dandi-archive#2920](https://github.com/dandi/dandi-archive/pull/2920),
  released in dandi-archive 1.2.1) senses the endpoint from the response to
  the first bulk deletion request.  A 404 is only taken to mean that the
  endpoint is missing once a request for the Dandiset version succeeds; the
  result is remembered on the `DandiAPIClient`, and the assets are then
  deleted one at a time with the single-asset endpoint, logging the fallback
  at INFO level.  See `RemoteDandiset._bulk_delete_assets()` in
  `dandi/dandiapi.py`.

## Test infrastructure

### pytest markers

- `@pytest.mark.integration` — tests requiring a running archive instance
- `@pytest.mark.obolibrary` — tests querying an online ontology service
  (OLS); other tests look ontology terms up with the `fake_ols` fixture
- `@pytest.mark.flaky` — known-flaky tests
- `@pytest.mark.ai_generated` — **mandatory** on any test written with AI
  assistance

New markers must be registered in `pytest_configure()` in
`dandi/pytest_plugin.py`.

### Key fixtures (`dandi/tests/fixtures.py`)

- `simple1_nwb_metadata()` / `simple1_nwb()` — session-scoped sample NWB file
- `local_dandi_api` — Docker-based local DANDI Archive instance
- `new_dandiset()` — creates a fresh dandiset on the test instance
- `publish_dandiset()` — publishes a dandiset version
- `capture_all_logs` — autouse; sets DEBUG level for `dandi` logger
- `fake_ols` — looks ontology terms up in a `FakeOLS` instead of online

### Test organization

- Tests mirror the module structure: `test_download.py`, `test_upload.py`, etc.
- Integration tests use the `local_dandi_api` fixture
- `--dandi-api` flag: run only integration tests
- `--scheduled` flag: enable configuration for scheduled daily runs
- VCR (vcrpy) records/replays HTTP interactions; disable with
  `DANDI_TESTS_NO_VCR`

### pytest configuration (`tox.ini [pytest]`)

- Default timeout: 300 s per test
- `--tb=short --durations=10`
- `filterwarnings = error` with specific ignores for known third-party warnings.
  Users get warnings as warnings, though, and so do test runs without our
  `tox.ini`, e.g. `pytest --pyargs dandi` in dandi-schema's test-dandi-cli
  workflow.  Code should therefore not behave differently when a warning is an
  error, as it does when it catches an exception that a warning raises only
  then; zarr-python 3, for one, warns where one might expect an exception.
  The `default-warnings` job of `run-tests.yml` runs the tests with
  `-W default`, which takes precedence over `filterwarnings`, so that no
  warning is an error; a test can also validate both ways, as
  `validation_ids()` in `dandi/tests/test_files.py` does.

## CI/CD

- `run-tests.yml` — full test matrix: Python 3.11–3.14 × Ubuntu,
  macOS (M1 + Intel), Windows, plus jobs in special modes (e.g.
  `default-warnings`, `nfs`, `lowest-deps`)
- `lint.yml` — codespell only, to annotate typos in the pull request diff
- [pre-commit.ci](https://pre-commit.ci) — all pre-commit hooks (black,
  isort, codespell, flake8, reuse, jscpd) on pull requests and pushes: the same
  hooks `tox -e lint` runs locally.  It also opens a quarterly pull request
  updating the hooks, which needs a label (e.g. `internal`) before merging.
- `typing.yml` — mypy
- `docs.yml` — Sphinx build
- `release.yml` — automated release via `auto` (see below)

### Development setups

The `dandi-api` runs of `run-tests.yml` test against the
`dandiarchive/dandiarchive-api` image from Docker Hub, i.e. dandi-archive's
`master`.  A feature still in development on both sides -- a dandi-archive
pull request, or a stack of them, and the dandi-cli pull request(s) with the
client side -- cannot be tested that way before the dandi-archive side is
merged.  For that, `run-tests.yml` has *development setups*: extra entries
under `include:` of its test matrix, each with

- `dev_setup` -- a name for the setup, which shows up in the name of the job;
- `dandi_archive` -- what to merge into dandi-archive's `master` before
  building the image from it (`dev/django-public.Dockerfile`), instead of
  pulling the one from Docker Hub;
- `dandi_cli` -- what to merge into the dandi-cli being tested (the pull
  request's merge commit, or `master`).

Both are space-separated lists of pull request numbers and/or branch names of
the respective repository, merged in the order given by
`.github/scripts/merge-refs.sh`; either may be left out (`dandi_archive:
master` tests against dandi-archive's `master` built on the spot).  For
example:

```yaml
- os: ubuntu-latest
  python: '3.11'
  mode: dandi-api
  dev_setup: zarr-upload-urls
  dandi_archive: '3018'
  dandi_cli: '1997'
- os: ubuntu-latest
  python: '3.11'
  mode: dandi-api
  dev_setup: zarr-publishing
  dandi_archive: '3018 3006'
  dandi_cli: '1997 1988'
```

Here dandi-archive#3006 is stacked upon dandi-archive#3018, and so are their
client sides, dandi-cli#1988 upon dandi-cli#1997.  There is a setup per level
of the stacks, i.e. per state the two repositories will be in as the pull
requests get merged, bottom first.  That is also how a pull request gets
tested without the ones stacked upon it: give it a setup that does not list
them.

Such a run happens whenever the tests run (pull requests, pushes to `master`,
nightly), so that each of the listed dandi-cli pull requests gets tested in
combination with the others (merging a pull request into itself changes
nothing), and so does any unrelated change.  Things to know:

- Pull requests that do not merge cleanly with one another fail the run with
  an error naming the conflicting files.  Resolve that in the pull requests,
  e.g. by stacking one upon the other, like the ones above, or list a (draft)
  pull request that merges them -- first, followed by the pull requests it
  combines.  Rebase the upper one, or merge them into the combining one again,
  when they move on in a way that conflicts with it.
- A pull request merged into the default branch meanwhile gets a warning, and
  what is based on it (stacked upon it, or combining it) still merges, even if
  it was squashed.  One closed without merging is an error, and so is a list
  with nothing but merged pull requests: update the setup (`dandi_archive:
  master` until Docker Hub has the image of that dandi-archive, some 10
  minutes after the merge), and remove it once all its pull requests are
  merged, as the regular runs cover it from then on.  A pull request can make
  that change to the setup itself, for it to take effect as it is merged.
- A setup that breaks -- its pull requests move on -- fails that job for every
  pull request and for `master`, whatever they change.
- A setup's job runs code of the listed pull requests, so list only ones you
  would run CI for.  Its coverage is uploaded to Codecov unless merging its
  `dandi_cli` refs changed the commit tested, as the coverage would then not
  match the lines of the commit.  Merging changes it everywhere but in the
  runs of a pull request which contains all of them (the topmost of a stack,
  or one combining them).
- To reproduce a setup locally, run `merge-refs.sh` in clones of both
  repositories (it needs `gh`), build the image with
  `docker build -t dandiarchive/dandiarchive-api -f dev/django-public.Dockerfile .`
  in dandi-archive's, and run the tests with
  `DANDI_TESTS_PULL_DOCKER_COMPOSE=0`.

## Environment variables

- `DANDI_DEVEL` -- enables otherwise hidden command line options, such as
  explicit specification of the dandi-api instance.  All those options would
  otherwise be hidden from the user-visible (`--help`) interface, unless this
  env variable is set to a non-empty value

- `{CAPITALIZED_INSTANCE_NAME_WITH_UNDERSCORE}_API_KEY` --
  Provides the API key to access a known DANDI instance.
  Respective keys for multiple instances can be provided. The name of the environment
  variable providing the key for a specific known DANDI instance corresponds to the name
  of the instance. For example, the environment variable `DANDI_API_KEY` provides the key
  for the known instance named `dandi` and the environment variable
  `EMBER_DANDI_SANDBOX_API_KEY` provides the key for the known instance named `ember-dandi-sandbox`.
  I.e., the environment variable name is the capitalized version of the instance's name
  with "-" replaced by "_" suffixed by "_API_KEY". Providing API keys through environment
  variables avoids using keyrings, thus making it possible to "temporarily" use another
  account etc for the "API" version of the server.

- `DANDI_LOG_LEVEL` -- set log level. By default `INFO`, should be an int (`10` - `DEBUG`).

- `DANDI_CACHE` -- clear persistent cache handling. Known values
  are `clear` - would clear the cache, `ignore` - would ignore it. Note that for
  metadata cache we use only released portion of `dandi.__version__` as a token.
  If handling of metadata has changed while developing, set this env var to
  `clear` to have cache `clear()`ed before use.

- `DANDI_INSTANCEHOST` -- defaults to `localhost`. Point to host/IP which hosts
  a local instance of dandiarchive.

- `DANDI_TESTS_PERSIST_DOCKER_COMPOSE` -- When set, the tests will reuse the
  same Docker containers across test runs instead of creating & destroying a
  new set on each run.  Set this environment variable to `0` to cause the
  containers to be destroyed at the end of the next run.

- `DANDI_TESTS_PULL_DOCKER_COMPOSE` -- When set to an empty string or `0`, the
  tests will not pull the latest needed Docker images at the start of a run if
  older versions of the images are already present.

- `DANDI_TESTS_API_URL` -- When set, the integration tests will run against this
  externally-managed dandi-archive API URL instead of starting a local Docker
  Compose stack.  Requires `DANDI_TESTS_DJANGO_API_KEY` to also be set.

- `DANDI_TESTS_DJANGO_API_KEY` -- Admin DRF token for the externally-managed
  server pointed to by `DANDI_TESTS_API_URL`; required when the latter is set.

- `DANDI_TESTS_NO_VCR` — When set, the use of vcrpy to playback captured HTTP
  requests during testing will be disabled

- `DANDI_TESTS_INSTANCE_NAME` -- Sets the instance name for the dandi-archive instance used for
  testing. Defaults to `"DANDI"`. Useful for testing dandi-cli against a dandi-archive instance with
  a particular vendor information.

- `DANDI_TESTS_INSTANCE_IDENTIFIER` -- Sets the instance identifier (RRID) for the dandi-archive
  instance used for testing. Defaults to `"RRID:ABC_123456"`. Useful for testing dandi-cli against
  a dandi-archive instance with a particular vendor information.

- `DANDI_TESTS_DOI_PREFIX` -- Sets the DOI API prefix for the dandi-archive instance used for
  testing. Defaults to `"10.80507"`. Useful for testing dandi-cli against a dandi-archive instance
  with a particular vendor information.

- `DANDI_DEVEL_INSTRUMENT_REQUESTS_SUPERLEN` -- When set, the `upload()`
  function will patch `requests` to log the results of calls to
  `requests.utils.super_len()`

- `DANDI_DOWNLOAD_AGGRESSIVE_RETRY` -- When set, would make `download()` retry
  very aggressively - it would keep trying if at least some bytes are downloaded
  on each attempt.  Typically is not needed and could be a sign of network issues.

## Sourcegraph

The [Sourcegraph](https://sourcegraph.com) browser extension can be used to
view code coverage information as follows:

1. Install the [Sourcegraph browser
   extension](https://docs.sourcegraph.com/integration/browser_extension) in
   your browser (Chrome or Firefox only)

2. [Sign up](https://sourcegraph.com/sign-up) for a Sourcegraph account if you
   don't already have one.  You must be signed in to Sourcegraph for the
   remaining steps.

3. Enable the [Codecov Sourcegraph
   extension](https://sourcegraph.com/extensions/sourcegraph/codecov)

4. On GitHub, when viewing a dandi-cli source file (either on a branch or in a
   pull request diff), there will be a "Coverage: X%" button at the top of the
   source listing.  Pressing this button will toggle highlighting of the source
   lines based on whether they are covered by tests or not.


## Git-bug: Local Issue Tracking

This project uses [git-bug](https://github.com/git-bug/git-bug) for distributed,
offline-first issue tracking.  Issues from GitHub are synced and stored as native
git objects under `refs/bugs/*`, so you can browse and search them without internet
access or GitHub API calls.

### Installation

Install git-bug from [releases](https://github.com/git-bug/git-bug/releases)
or via a package manager:

    # macOS/Linux (Homebrew)
    brew install git-bug

    # Nix
    nix profile install nixpkgs#git-bug

    # Binary download (Linux amd64)
    curl -L -o git-bug \
        https://github.com/git-bug/git-bug/releases/latest/download/git-bug_linux_amd64
    chmod +x git-bug && mv git-bug ~/.local/bin/

### Fetching Issues

After cloning, fetch the bug refs to get local issues:

    git bug pull

### Quick Reference

    # List open issues
    git bug ls status:open

    # Show a specific issue (by ID prefix)
    git bug show <id-prefix>

    # Search issues by title keyword
    git bug ls status:open "title:upload"

    # Filter by label
    git bug ls "label:bug"

    # Filter by author
    git bug ls "author:username"

    # Newest first
    git bug ls status:open sort:creation-desc

### Syncing with GitHub

    # Pull latest issues from GitHub
    git bug bridge pull

    # Push local bug refs to remote (for team access)
    git bug push origin

### Known Limitations

- **Images/media**: Bridge importers preserve image URLs as markdown text but
  do not download image blobs.  Images hosted on
  `user-images.githubusercontent.com` are accessible only while GitHub hosts
  them.
- **Two-way sync**: While git-bug supports pushing changes back to GitHub,
  the primary workflow is pull-from-GitHub for offline access.


## Releasing with GitHub Actions, auto, and pull requests

New releases of dandi-cli are created via a GitHub Actions workflow built
around [`auto`](https://github.com/intuit/auto).  Whenever a pull request is
merged that has the "`release`" label, `auto` updates the changelog based on
the pull requests since the last release, commits the results, tags the new
commit with the next version number, and creates a GitHub release for the tag.
This in turn triggers a job for building an sdist & wheel for the project and
uploading them to PyPI.

### Labelling pull requests

The section that `auto` adds to the changelog on a new release consists of the
titles of all pull requests merged into master since the previous release,
organized by label.  `auto` recognizes the following PR labels:

- `major` — for changes corresponding to an increase in the major version
  component
- `minor` — for changes corresponding to an increase in the minor version
  component
- `patch` — for changes corresponding to an increase in the patch/micro version
  component; this is the default label for unlabelled PRs
- `internal` — for changes only affecting the internal API
- `documentation` — for changes only affecting the documentation
- `tests` — for changes to tests
- `dependencies` — for updates to dependency versions
- `performance` — for performance improvements

## Developer Documentation

For additional developer resources, see the Sphinx documentation in `docs/source/development/`:

- **Testing Guide** (`docs/source/development/testing.rst`) - Comprehensive testing practices, patterns, and Docker setup
- **Contributing Guide** (`docs/source/development/contributing.rst`) - Quick reference for contribution workflow

To build the documentation locally:
```bash
cd docs
make html
open build/html/index.html  # or xdg-open on Linux
```

Or view online at [dandi.readthedocs.io](https://dandi.readthedocs.io/)
