# fews-precommit

> [!WARNING]
> Although extensively tested this repository was completely created with AI.

A [pre-commit](https://pre-commit.com) hook for Delft-FEWS configuration
repositories. It scans staged XML files and reverts values that were changed
for debugging or testing back to their required defaults, so they never end
up in a commit.

The classic example: while debugging it is convenient to set

```xml
<adjustSystemTimeAutomatically>false</adjustSystemTimeAutomatically>
```

in `SystemConfigFiles/Explorer.xml`, but in the repository this must always be

```xml
<adjustSystemTimeAutomatically>true</adjustSystemTimeAutomatically>
```

This hook reverts it automatically on commit. (FEWS booleans are XSD
`xs:boolean`, so the enforced values are lowercase `true`/`false`.)

## Usage

You only need `git`, `python` and [pre-commit](https://pre-commit.com)
installed — no Rust knowledge required. Add this to the
`.pre-commit-config.yaml` of your FEWS configuration repository:

```yaml
repos:
  - repo: https://github.com/HKV-products-services/fews-precommit
    rev: v0.1.8
    hooks:
      - id: fews-xml-defaults
```

then run:

```sh
pre-commit install
```

pre-commit builds the hook with Cargo on first use. If you do not have a Rust
toolchain installed, let pre-commit download one automatically by pinning a
toolchain version:

```yaml
      - id: fews-xml-defaults
        language_version: "1.83"
```

From now on, every commit that touches a matched XML file is checked. When a
value deviates, the hook reverts it and fails the commit so you can review
and re-stage:

```text
Delft-FEWS XML defaults (fix)............................................Failed
- files were modified by this hook

SystemConfigFiles/Explorer.xml: <adjustSystemTimeAutomatically> is 'false', must be 'true' -- reverted
```

### Available hooks

| Hook id | What it does |
| --- | --- |
| `fews-xml-defaults` | Reverts violating values in place and fails the commit (re-stage to proceed). |
| `fews-xml-defaults-check` | Reports violations without modifying files. |
| `fews-xml-wellformed` | Additionally fails when any staged XML file has syntax errors or is truncated; never modifies files. |
| `fews-xsd-validate` | Validates staged XML files against their XSD schemas (see below). |

## Configuring rules

Put a `.fews-precommit.toml` in the root of your repository (see
[example/.fews-precommit.toml](example/.fews-precommit.toml) for a fully
annotated version):

```toml
# element text must always be this value
[[rules]]
path = "SystemConfigFiles/Explorer.xml"
tag = "adjustSystemTimeAutomatically"
expected = "true"

# only revert known debug values, leave anything else alone
[[rules]]
path = "SystemConfigFiles/Log4jConfig.xml"
tag = "logLevel"
expected = "INFO"
forbidden = ["DEBUG", "TRACE"]

# enforce an attribute instead of the element text
[[rules]]
path = "RegionConfigFiles/*.xml"
tag = "export"
attribute = "debug"
expected = "false"

# disambiguate nested tags with a tag path; compare case-insensitively
[[rules]]
path = "WorkflowFiles/*.xml"
tag = "general/runInLoop"
expected = "false"
ignore_case = true

# a debugging-only element that must never be committed at all
[[rules]]
path = "**/*.xml"
tag = "debugSettings"
remove = true

# an element that must always be present (reported, not auto-fixed)
[[rules]]
path = "SystemConfigFiles/Explorer.xml"
tag = "systemCaption"
expected = "Operational System"
required = true
```

| Key | Meaning |
| --- | --- |
| `path` | Glob matched against the staged file path. Relative patterns also match deeper in the tree, so `SystemConfigFiles/Explorer.xml` matches `Config/SystemConfigFiles/Explorer.xml`. Wildcards like `**/Explorer.xml` work too. |
| `tag` | Name of the XML element to enforce (namespace prefixes are ignored). May be a path like `general/timeOut`, matched against the end of the element nesting, to disambiguate tags that occur in several places. |
| `expected` | The value the element (or attribute) must always have. |
| `forbidden` | Optional. When given, only these values are reverted and any other value is left alone. When omitted, every value other than `expected` is reverted; an empty element or missing attribute is then also filled in. |
| `attribute` | Optional. Enforce this attribute of the element instead of its text content. Note: fixing an attribute normalizes the whitespace inside that one tag. |
| `ignore_case` | Optional, default `false`. Compare values case-insensitively, so `true` and `True` count as equal. |
| `required` | Optional, default `false`. The element must be present in the file. A missing element is reported and fails the hook, but cannot be fixed automatically. |
| `remove` | Optional, default `false`. The element must not be present at all; on fix it is deleted together with its content. Cannot be combined with the other checks. |

Without a `.fews-precommit.toml` the hook falls back to one built-in rule:
`adjustSystemTimeAutomatically` in `SystemConfigFiles/Explorer.xml` must be
`true`.

To keep the rules file somewhere else, pass it explicitly:

```yaml
      - id: fews-xml-defaults
        args: [--config, tools/fews-rules.toml]
```

Only violating values are rewritten — comments, attributes, whitespace, line
endings, BOM and the XML declaration are preserved exactly.

## Validating against the FEWS XSD schemas

Rule checks catch known mistakes; schema validation catches structural ones
(misspelled tags, missing mandatory elements, wrong ordering). This
repository ships a second hook for that, `fews-xsd-validate`, built on
[lxml](https://lxml.de)/libxml2 (validates a full real-world FEWS
configuration in a couple of seconds) with a tolerant pure-Python fallback
for schemas strict libxml2 rejects — pre-commit installs everything
automatically, just like the Rust hook:

```yaml
repos:
  - repo: https://github.com/HKV-products-services/fews-precommit
    rev: v0.1.8
    hooks:
      - id: fews-xml-defaults
      - id: fews-xsd-validate
        args: [--schema-dir, Schemas]
```

How it works:

1. Copy the XSD schemas from your FEWS distribution (or
   `https://fews.wldelft.nl/schemas/`) into a `Schemas/` folder in your
   repository, matching your FEWS version.
2. On commit, the hook reads each staged XML file's `xsi:schemaLocation`,
   looks up the schema **by file name** in the schema directory (so
   `…/version1.0/explorer.xsd` resolves to `Schemas/explorer.xsd`), and
   validates. One hook covers every FEWS file type at once. Relative hints
   (e.g. `../xsd/rtcDataConfig.xsd`, common in RTC-Tools configs) are
   resolved against the XML file's own location.
3. Files that declare no schema are skipped. Files whose schema cannot be
   found are reported but do not fail the hook — tighten with
   `--missing-schema fail`, or allow on-the-fly download of http(s)
   schemaLocation URLs with `--allow-remote` (requires internet on commit;
   does not help for relative hints, whose schema must exist on disk).

Why a Python sidecar instead of validating in the Rust binary: there is no
production-ready pure-Rust XSD validator — see
[docs/xsd-validation.md](docs/xsd-validation.md) for the exploration and
trade-offs.

## Letting Delft-FEWS itself validate the configuration

XSD validation checks each file in isolation; only Delft-FEWS knows whether
the files fit together (location ids referenced by filters, grids,
descriptors, …). The `fews-config-validate` hook runs your locally
installed Delft-FEWS — via its Data Conversion module — against the
repository's configuration in a throwaway region, and fails on every
`ERROR`/`FATAL` line Delft-FEWS logs (Delft-FEWS itself exits 0 even for a
broken configuration, so the log is what counts):

```yaml
      - id: fews-config-validate
        # The Delft-FEWS binaries are machine-specific, so each developer
        # sets the FEWS_EXE environment variable (recommended), e.g.
        #   FEWS_EXE=C:\Data\FEWS\202502\windows\Delft-FEWSc.exe
        # Alternatively pin a path shared by the whole team:
        # args: [--fews-exe, 'C:\Data\FEWS\202502\windows\Delft-FEWSc.exe']
```

Working on several FEWS configurations that need different Delft-FEWS
versions? Give each repository its own environment variable with
`--fews-exe-env-var`, and set that variable once per machine:

```yaml
      - id: fews-config-validate
        # each developer sets e.g.
        #   FEWS_EXE_HHD=C:\Data\FEWS\202502\windows\Delft-FEWSc.exe
        args: [--fews-exe-env-var, FEWS_EXE_HHD]
```

On Windows, set it with `setx FEWS_EXE_HHD "C:\Data\FEWS\202502\windows\Delft-FEWSc.exe"`
and open a new terminal. If the named variable is not set, the hook stops
with a message rather than falling back to `FEWS_EXE`, so it never runs
the wrong Delft-FEWS version. `--fews-exe` takes precedence over both.

Details:

- Requires a local Delft-FEWS installation whose version matches the
  configuration. The region directory (the folder containing `Config`,
  e.g. `FEWS/`) is auto-detected, as is a `*patch*.jar` in that folder;
  override with `--region-dir` and `--patch-jar`. An auto-detected patch
  jar built for another release than the binaries (e.g. a 2025.02 patch
  with 2026.01 binaries) is skipped with a note, because it would break
  the Delft-FEWS start-up.
- A run takes 10–30 seconds (see [Run times](#run-times)), so the hook is
  wired to the **pre-push** stage and manual runs instead of every commit:
  enable with
  `pre-commit install --hook-type pre-push`, or run on demand with
  `pre-commit run fews-config-validate --hook-stage manual`.
- `--test-run <file>` (repeatable) runs a Delft-FEWS **workflow test run**
  instead: a `workflowTestRun` XML (typically in
  `Config/WorkflowTestRuns/`) that executes workflows against the candidate
  configuration — the deepest check available, validating everything those
  workflows touch. See the
  [Deltares wiki](https://publicwiki.deltares.nl/display/FEWSDOC/How+to+configure+a+workflow+test+run.++Running+workflows+from+the+command-line)
  for the file format:

  ```yaml
        - id: fews-config-validate
          args: [--test-run, Config/WorkflowTestRuns/wftr_ImportPvss.xml]
  ```

- `--test-run-all` generates and runs a workflow test run containing
  **every workflow** from `WorkflowDescriptors.xml` — the deepest check
  available from the command line, resolving the module configs, time
  series sets and (time-dependent) related locations of everything it
  runs. It is heavy and workflows needing external systems will fail, so
  scope it (`--include`/`--exclude` regexes on workflow id) and run it in
  CI or nightly rather than on every push:

  ```sh
  fews-config-validate --test-run-all --exclude '^wf_Export' --include '^wf_Import'
  ```

- `--cli <COMMAND>` (repeatable) runs a command of the Delft-FEWS
  [FewsConfigCLI utility](https://publicwiki.deltares.nl/spaces/FEWSDOC/pages/404390665/FewsCLI+utility)
  instead of the plain configuration load. It needs Delft-FEWS 2026.01 or
  newer, or 2025.02 with a recent patch jar (it is in
  `fews-stable-202502-611050821-patch.jar`); older builds get a clear
  message. Each command is a separate Delft-FEWS run of about 7–14
  seconds. `--jobs` runs them in parallel (see [Run times](#run-times)):

  | Command | What fails the hook |
  | --- | --- |
  | `VALIDATE_CONFIG_FILES` | The checks Delft-FEWS runs when opening the Workflow Navigator (F12 > K), on top of the configuration load: it parses the module config files of every workflow. |
  | `LOG_UNUSED_FILES` | Workflow and module config files that no workflow uses. |
  | `LOG_OBSOLETE_MODULES` | Obsolete modules, Explorer plugins and config files that newer Delft-FEWS versions no longer support. |
  | `LOG_DUPLICATE_KEYSTROKES` | Explorer task shortcuts (`<accelerator>`) that Delft-FEWS already uses for something else. |
  | `EXPORT_LOCATIONSETS` | Errors in the CSV export configuration of location sets (missing parameters or locations). With `--export-dir <dir>` it also writes every location set as a CSV file to `<dir>`. Existing files are overwritten, but files of removed location sets are left alone. |
  | `ALL` | All of the above. |

  Every run also fails on any `ERROR`/`FATAL` from loading the
  configuration. Errors that repeat across runs are listed once. Delft-FEWS
  logs the findings of the `LOG_*` commands as warnings or info lines, and
  the hook counts them as failures too. `--cli` can be combined with
  `--test-run`/`--test-run-all`.

  To see those findings without failing on them, add `--allow-warnings`.
  Entries Delft-FEWS logs below `ERROR` are then still listed but marked as
  allowed warnings, and the hook passes with a summary such as
  `passed with 19 warning(s)`. `ERROR`/`FATAL` still fail. The hook is
  `verbose`, so pre-commit shows this report even when the hook passes.
  To hide it, set `verbose: false` in your `.pre-commit-config.yaml`:

  ```yaml
        - id: fews-config-validate
          args: [--cli, ALL, --jobs, 3, --allow-warnings]
  ```

  FewsConfigCLI uses the `Config` folder it gets as `%REGION_HOME%` too,
  not the region folder. Custom transformation functions in
  `%REGION_HOME%/Modules/bin` would then not be found. The hook therefore
  gives FewsConfigCLI a `Config` of its own that links to the repository's
  `Config` and also to the region's `Modules` folder and any
  `--region-copy` folders. These are linked, never copied: FewsConfigCLI
  only parses, so nothing is written there, and a large `Modules` costs
  nothing. `Modules` usually is not under version control, so make sure
  your local region has it.

  ```yaml
        - id: fews-config-validate
          args: [--cli, ALL]
  ```

  Tracked CSV exports make location set changes visible in diffs. If the
  export directory is under version control, pre-commit reports changed
  CSV files as "files were modified by this hook":

  ```yaml
        - id: fews-config-validate
          args: [--cli, VALIDATE_CONFIG_FILES, --export-dir, LocationSets]
  ```

- `--workflow <Id>` (repeatable) additionally runs workflows in
  configuration-load mode, which makes Delft-FEWS load and validate the
  module configs they reference.
- `--global-properties <file>` supplies your own properties file when the
  configuration relies on `$PROPERTY$` expansion (default is a minimal
  built-in one). Workflows that read site properties (connection strings,
  passwords) fail without it.
- `--region-copy <dir>` (repeatable) copies extra region folders (e.g.
  `Modules`) into the throwaway region when workflows run module adapters.
  `--cli` runs do not need it for `Modules`, which is linked for them
  automatically; other folders given here are linked for them too.
- `--system-time <YYYY-MM-DDTHH:MM:SS>` pins the system time of generated
  test runs and `--cli` commands (default: now, UTC).
- `--max-memory <MB>` sets the Java heap (default 1024).
- `--jobs <N>` runs up to N Delft-FEWS runs at the same time, e.g. the
  five commands of `--cli ALL` or several `--test-run` files (`0` runs
  everything at once). Each parallel run gets its own throwaway region,
  because Delft-FEWS writes its log and exports into the region. The
  report is printed in the usual order, whichever run finishes first. Every
  run may take `--max-memory` of Java heap, so N runs need about N times
  as much memory. With `--region-copy`, each region gets its own copy.
  The default is `1`, one run after the other.

### How this maps to the three FEWS validation levels

1. **Errors in the log panel at startup** — covered by the default
   configuration-load mode.
2. **Extra errors when opening the Workflow Navigator (F12 > K)** —
   covered by `--cli VALIDATE_CONFIG_FILES`. It runs the navigator's check
   without the GUI and needs Delft-FEWS 2026.01+ or a recent 2025.02 patch.
   On older builds, `--test-run-all` covers the same ground from the other
   side: what the navigator resolves statically, a test run of every
   workflow resolves by execution.
3. **A workflow runs successfully** — covered by `--test-run` (your own
   `workflowTestRun` files) or `--test-run-all`.

Example failure output, caught on a real configuration:

```text
configuration load: Delft-FEWS reported 6 problem(s):
  ... ERROR - main.LocationUtils.parseLocationFile - Config.Error: Xml file RegionConfigFiles/Locations.xml is not valid
  ... ERROR - main.TimeSeriesFilter.createFromCastor - Config.Error: Location with id DelfluentHoutrust does not exist
  ... ERROR - main.Grids.initGridGeometries - Config.Error: grid/location id HHD-HARMONIE unknown
```

### Run times

Measured on December 10, 2026 on the production BOS configuration of
HHD (160 MB `Config`). The machine was a Windows 11 laptop with 10 cores
and 16 GB RAM, of which little was free. Each figure is the median of 3
runs after a warm-up run, timed for the whole hook.

| Mode | 2025.02 (patch 611050821) | 2026.01 (patch 611050820) |
| --- | --- | --- |
| default (configuration load) | 8.4 s | 10.5 s |
| `--cli VALIDATE_CONFIG_FILES` | 13.9 s | 13.3 s |
| `--cli LOG_UNUSED_FILES` | 8.0 s | 7.3 s |
| `--cli LOG_OBSOLETE_MODULES` | 8.7 s | 8.3 s |
| `--cli LOG_DUPLICATE_KEYSTROKES` | 6.7 s | 7.0 s |
| `--cli EXPORT_LOCATIONSETS` | 7.6 s | 8.6 s |
| `--cli ALL` | 37.7 s | 43.3 s |

`--cli ALL` with `--jobs`, from a separate measurement round in which less
than 1 GB of RAM was free:

| `--jobs` | 2025.02 | 2026.01 |
| --- | --- | --- |
| 1 | 42.7 s | 54.6 s |
| 2 | 32.1 s | 27.1 s |
| 3 | 28.3 s | 26.2 s |
| 5 | 31.8 s | 24.9 s |

What this means:

- **Each run costs about 7 seconds before it checks anything.** That is
  Delft-FEWS starting up and loading the whole configuration. The commands
  themselves are cheap, so a single `--cli` command is about as fast as
  the configuration load, not faster.
- **`VALIDATE_CONFIG_FILES` costs 3–5 s more than the configuration load
  and includes it.** On a build that has FewsConfigCLI, it is the better
  pre-push check: `args: [--cli, VALIDATE_CONFIG_FILES]`.
- **`--cli ALL` takes as long as its five runs together** when they run one
  after the other. `--jobs 2` or `--jobs 3` roughly halves that. On this
  memory-starved machine, `--jobs 5` added little.
- **On 2026.01, the configuration load needs a patch jar of the same
  release.** Without one, Delft-FEWS stops with "class path should start
  with patch.jar". FewsConfigCLI does not have this requirement.

## Running it by hand

The hook is a normal command-line tool:

```sh
fews-precommit SystemConfigFiles/Explorer.xml          # fix files in place
fews-precommit --check SystemConfigFiles/Explorer.xml  # report only
fews-precommit --check --well-formed *.xml             # also catch syntax errors
fews-precommit --config rules.toml file1.xml file2.xml
```

Exit codes: `0` everything compliant, `1` violations found (and fixed unless
`--check`), `2` configuration, syntax or I/O error.

## Troubleshooting

**"linker `link.exe` not found" during `pre-commit run` (Windows).**
pre-commit compiles the hook with your Rust toolchain, and rustup defaults
to the MSVC toolchain, which needs Visual Studio Build Tools. Either install
those, or switch to the self-contained GNU toolchain:

```sh
rustup toolchain install stable-x86_64-pc-windows-gnu
rustup default stable-x86_64-pc-windows-gnu
```

then run pre-commit again (the failed install is retried automatically).

**The first commit takes minutes.** That is the one-time compilation of the
hook; pre-commit caches the result and later runs take milliseconds.

## Design choices

See [CHANGELOG.md](CHANGELOG.md) for what was implemented when. The main
choices and their rationale:

- **Rust binary behind pre-commit's `language: rust`** — users never touch
  Rust: pre-commit compiles the hook on first use (and can even download the
  toolchain via `language_version`). The result is a fast, dependency-free
  native binary on every platform FEWS teams use.
- **Fix by default, fail the commit** — like rustfmt/black, the hook repairs
  the file and exits non-zero so the user consciously re-stages. A check-only
  variant exists for CI or cautious teams.
- **Event-streaming rewrite instead of DOM or regex** — quick-xml events are
  copied through verbatim and only the violating value is replaced. This
  preserves formatting byte-for-byte (comments, CRLF, BOM, attribute order),
  which keeps diffs minimal — important for config repositories under review.
  Regex would be formatting-safe but blind to XML structure (CDATA, comments,
  nesting); a DOM round-trip would reformat the whole file.
- **TOML rules file, not args** — FEWS teams maintain many rules; a
  `.fews-precommit.toml` in the repo root keeps them versioned, reviewable
  and out of `.pre-commit-config.yaml`. Built-in defaults make the hook work
  with zero configuration.
- **Conservative matching** — exact value comparison by default (opt-in
  `ignore_case`), and the `forbidden` list limits reverts to known debug
  values so legitimate custom values survive.
- **No full XSD validation in the binary** — the Rust ecosystem has no mature
  XSD 1.0 validator and binding libxml2 would break the "compiles anywhere
  without prerequisites" property. Schema validation is delegated to a
  Python sidecar hook (see above).

## Development

```sh
cargo test    # run the test suite (unit + end-to-end CLI tests)
cargo build --release
```

CI runs the tests on Linux, Windows and macOS, lints with rustfmt/clippy, and
exercises the hook through `pre-commit try-repo` exactly as end users consume
it.
