"""Validate a Delft-FEWS configuration by letting Delft-FEWS itself load it.

Three modes, all running through the user's Delft-FEWSc executable against a
throwaway region whose Config points at the repository's configuration:

1. Default: boot the Data Conversion module (part of every Delft-FEWS
   distribution). Delft-FEWS parses the region configuration and reports
   semantic errors XSD validation cannot see: broken references between
   files, unknown location/grid ids, and so on.
2. --test-run <workflowTestRun.xml>: run a Delft-FEWS workflow test run,
   which additionally executes workflows against the candidate
   configuration (see the Deltares wiki: "How to configure a workflow test
   run. Running workflows from the command-line").
3. --cli <COMMAND> (Delft-FEWS 2026.01+, or 2025.02 with a recent patch
   such as fews-stable-202502-611050821-patch.jar): run a FewsConfigCLI
   command (see the Deltares wiki: "FewsCLI utility"), e.g.
   VALIDATE_CONFIG_FILES, the check Delft-FEWS performs when opening the
   Workflow Navigator, or the LOG_* lint commands (unused files, obsolete
   modules, duplicate keystrokes). EXPORT_LOCATIONSETS validates the CSV
   export configuration and, with --export-dir, writes the location sets
   as CSV. --cli runs can be combined with --test-run/--test-run-all.

The Delft-FEWS binaries are machine specific and therefore user defined:
pass --fews-exe or set the FEWS_EXE environment variable to e.g.
C:\\Data\\FEWS\\202502\\windows\\Delft-FEWSc.exe. Repositories that need
different Delft-FEWS versions pick their own variable with
--fews-exe-env-var, e.g. FEWS_EXE_HHD.

Note: Delft-FEWS exits 0 even when the configuration has errors, so this
wrapper parses the run log for ERROR/FATAL lines (and, for the FewsConfigCLI
LOG_* commands, for the findings those commands log).

Part of fews-precommit; installed by pre-commit as the fews-config-validate
hook.
"""

from __future__ import annotations

import argparse
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable

DCM_MAIN = "nl.wldelft.dataconversion.DataConversionModule"
TEST_RUN_MAIN = "nl.wldelft.fews.system.workflowtestrun.WorkflowTestRun"
CLI_MAIN = "nl.wldelft.fews.tools.FewsConfigCLI"
FEWS_NS = "{http://www.wldelft.nl/fews}"

# FewsConfigCLI commands (Delft-FEWS 2026.01+; backported to 2025.02 by the
# patch of build 611050821). It accepts one command per run. Besides
# ERROR/FATAL, the LOG_* commands report their findings at a lower level;
# these patterns pick those log entries out. Verified on 2026.01: unused
# files and duplicate keystrokes are logged as WARN, obsolete modules as
# INFO (between "Start logging"/"End logging" lines).
CLI_FINDINGS: dict[str, re.Pattern[str] | None] = {
    "VALIDATE_CONFIG_FILES": None,
    "LOG_UNUSED_FILES": re.compile(r"\bFewsConfigCLIUtil\.\w+ - Config\.Warn: "),
    "LOG_OBSOLETE_MODULES": re.compile(
        r"\bObsoleteConfigFilesScanner\.\w+ - "
        r"(?!Start logging |End logging |All \w+ plugins are supported)"
    ),
    "LOG_DUPLICATE_KEYSTROKES": re.compile(
        r"\bExplorerTaskDescriptors\.logKeystrokes\w* - "
    ),
    "EXPORT_LOCATIONSETS": None,
}
CLI_EXPORT = "EXPORT_LOCATIONSETS"
# FewsConfigCLI runs get their own home in the throwaway region, laid out
# like a region: <region>/cli/Config (see create_cli_config).
CLI_HOME = "cli"

ERROR_LINE = re.compile(r"\b(ERROR|FATAL)\b")
LOG_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
TIMESTAMP_PREFIX = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s*"
)
# "2026-12-16 13:19:12.146 WARN - main...." -> WARN
LOG_LEVEL = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+([A-Z]+)\b"
)
# fews-stable-202502-611050821-patch.jar -> 202502
PATCH_JAR_VERSION = re.compile(r"(?<!\d)(20\d{2}[01]\d)(?!\d)")

MINIMAL_GLOBAL_PROPERTIES = "localDatastoreFormat=hsqldb\n"

# Minimal valid Data Conversion config: booting the module is what loads and
# validates the region configuration; the import status activity is a no-op.
DATACONVERSION_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<dataConversion xmlns="http://www.wldelft.nl/fews">
    <activities>
{workflows}        <importStatusActivity id="ImportStatus">
            <importStatusPath>%REGION_HOME%/ImportStatus</importStatusPath>
        </importStatusActivity>
    </activities>
</dataConversion>
"""

WORKFLOW_ACTIVITY = """\
        <workflowActivity>
            <workflowId>{workflow}</workflowId>
        </workflowActivity>
"""

# Generated workflow test run for --test-run-all: executing workflows is the
# deepest validation Delft-FEWS offers from the command line; it resolves the
# module configs, time series sets and (time dependent) related locations of
# every workflow it runs.
TEST_RUN_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<workflowTestRun xmlns="http://www.wldelft.nl/fews">
    <general>
        <description>fews-precommit configuration check</description>
        <systemTime date="{date}" time="{time}"/>
    </general>
    <activities>
{activities}    </activities>
</workflowTestRun>
"""


def read_workflow_ids(region_dir: Path) -> list[str] | None:
    descriptors = region_dir / "Config" / "RegionConfigFiles" / "WorkflowDescriptors.xml"
    if not descriptors.is_file():
        return None
    ids = []
    for _event, element in ET.iterparse(descriptors):
        if element.tag == f"{FEWS_NS}workflowDescriptor":
            workflow_id = element.get("id")
            if workflow_id:
                ids.append(workflow_id)
    return ids


def select_workflows(
    ids: list[str], include: list[str], exclude: list[str]
) -> list[str]:
    selected = ids
    if include:
        patterns = [re.compile(p) for p in include]
        selected = [i for i in selected if any(p.search(i) for p in patterns)]
    if exclude:
        patterns = [re.compile(p) for p in exclude]
        selected = [i for i in selected if not any(p.search(i) for p in patterns)]
    return selected


def find_region_dir(region_arg: Path | None) -> Path | None:
    """The region dir is the one containing Config/. Defaults to '.' or the
    single direct subdirectory that has a Config folder (e.g. 'FEWS')."""
    if region_arg is not None:
        return region_arg if (region_arg / "Config").is_dir() else None
    if Path("Config").is_dir():
        return Path(".")
    candidates = [p for p in Path(".").iterdir() if (p / "Config").is_dir()]
    return candidates[0] if len(candidates) == 1 else None


def find_patch_jar(region_dir: Path) -> Path | None:
    jars = sorted(region_dir.glob("*patch*.jar"))
    return jars[-1] if jars else None


def fews_version(fews_exe: Path) -> str | None:
    """The Delft-FEWS version of the binaries as in patch jar names, e.g.
    '202601' for Implementation-Version 2026.01 in Delft_FEWS.jar."""
    jar = fews_exe.resolve().parent.parent / "Delft_FEWS.jar"
    try:
        with zipfile.ZipFile(jar) as archive:
            manifest = archive.read("META-INF/MANIFEST.MF").decode(
                "utf-8", "replace"
            )
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    match = re.search(
        r"^Implementation-Version:\s*(\d{4})\.(\d{2})", manifest, re.MULTILINE
    )
    return match.group(1) + match.group(2) if match else None


def patch_jar_version(patch_jar: Path) -> str | None:
    match = PATCH_JAR_VERSION.search(patch_jar.name)
    return match.group(1) if match else None


def link_or_copy_dir(directory: Path, target: Path) -> bool:
    """Make `target` point at `directory`; returns True when it is a link
    (which must be removed with rmdir, never rmtree)."""
    source = str(directory.resolve())
    try:
        os.symlink(source, target, target_is_directory=True)
        return True
    except OSError:
        pass
    if os.name == "nt":
        # Directory junctions need no special privileges on Windows.
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(target), source],
            capture_output=True,
        )
        if result.returncode == 0:
            return True
    shutil.copytree(source, target)
    return False


def find_test_run(value: str, region_dir: Path) -> Path | None:
    """The workflowTestRun file meant by `value` (relative to the region,
    its Config folder or the working directory), resolved."""
    given = Path(value)
    candidates = (
        [given]
        if given.is_absolute()
        else [region_dir / given, region_dir / "Config" / given, given]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def place_test_run(test_run: Path, region_dir: Path, temp_region: Path) -> Path:
    """Map a workflowTestRun file to its path inside the throwaway region.

    Files under Config are reachable through the Config link; anything else
    (e.g. <region>/WorkflowTestRuns/) is copied into the throwaway region.
    """
    config_root = (region_dir / "Config").resolve()
    try:
        relative = test_run.relative_to(config_root)
    except ValueError:
        target = temp_region / "WorkflowTestRuns" / test_run.name
        target.parent.mkdir(exist_ok=True)
        shutil.copy(test_run, target)
        return target
    return temp_region / "Config" / relative


def build_command(
    fews_exe: Path,
    patch_jar: Path | None,
    region: Path,
    max_memory_mb: int,
    main_class: str,
    extra_args: list[str],
) -> list[str]:
    exe = fews_exe.resolve()
    # <root>/windows/Delft-FEWSc.exe: jars in <root>, native dlls next to exe.
    bin_dir = exe.parent.parent
    separator = "\\" if os.name == "nt" else "/"
    command = [
        str(exe),
        "-Djava.locale.providers=SPI,JRE",
        "-Dsun.err.encoding=UTF-8",
        "-Dsun.stdout.encoding=UTF-8",
        f"-Dregion.home={region}",
        "-DautoRollingBarrel=false",
        f"-Xmx{max_memory_mb}m",
        f"-Djava.library.path={exe.parent}",
    ]
    log4j = region / "log4j2.xml"
    if log4j.is_file():
        command.append(f"-Dlog4j.configurationFile={log4j}")
    index = 1
    if patch_jar is not None:
        command.append(f"-Wclasspath.{index}={patch_jar.resolve()}")
        index += 1
    command.append(f"-Wclasspath.{index}={bin_dir}{separator}*.jar")
    command.append(f"-Wmain.class={main_class}")
    command += extra_args
    return command


def problem_key(message: str) -> str:
    """Identity of a log entry regardless of when it was logged, so the same
    error from several runs (or console and log file) is reported once."""
    return TIMESTAMP_PREFIX.sub("", message)


def is_warning(message: str) -> bool:
    """Whether Delft-FEWS logged this entry below ERROR, like the findings
    of the LOG_* commands (WARN; obsolete modules: INFO). Entries without a
    recognisable level count as errors."""
    match = LOG_LEVEL.match(message)
    return match is not None and match.group(1) not in ("ERROR", "FATAL")


def collect_problems(
    output: str, log_file: Path, findings: re.Pattern[str] | None = None
) -> list[str]:
    """ERROR/FATAL log entries (plus entries matching `findings`) from the
    console output and the region log, deduplicated while keeping their
    order. A log entry may continue on the following lines (until the next
    timestamped line)."""
    lines = output.splitlines()
    if log_file.is_file():
        lines += log_file.read_text(errors="replace").splitlines()
    problems: list[str] = []
    seen: set[str] = set()
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        index += 1
        if not (
            ERROR_LINE.search(stripped)
            or (findings is not None and findings.search(stripped))
        ):
            continue
        entry = [stripped]
        while index < len(lines) and len(entry) < 6:
            continuation = lines[index].strip()
            if LOG_TIMESTAMP.match(continuation) or continuation.startswith("*"):
                break
            if continuation:
                entry.append(continuation)
            index += 1
        message = " ".join(entry)
        key = problem_key(message)
        if key not in seen:
            seen.add(key)
            problems.append(message)
    return problems


@dataclass
class Run:
    """One Delft-FEWS invocation. `arguments` builds the program arguments
    for the throwaway region the run is given (writing any files it needs
    there), so a run can execute in whichever region is free."""

    label: str
    main_class: str
    arguments: Callable[[Path], list[str]]
    cli_command: str | None = None


@dataclass
class Outcome:
    returncode: int | None  # None: the run exceeded --timeout
    output: str
    problems: list[str]
    exported: int | None = None  # CSV files written to --export-dir


def config_load_arguments(dataconversion: str, region: Path) -> list[str]:
    (region / "dataconversion.xml").write_text(dataconversion)
    return [f"regionpath={region}", "configfile=dataconversion.xml"]


def generated_test_run_arguments(xml: str, region: Path) -> list[str]:
    generated = region / "WorkflowTestRuns" / "all-workflows.xml"
    generated.parent.mkdir(exist_ok=True)
    generated.write_text(xml)
    return [f"-Warg.1={region}", f"-Warg.2={generated}"]


def test_run_arguments(test_run: Path, region_dir: Path, region: Path) -> list[str]:
    placed = place_test_run(test_run, region_dir, region)
    return [f"-Warg.1={region}", f"-Warg.2={placed}"]


def cli_arguments(options: list[str], command: str, region: Path) -> list[str]:
    # FewsConfigCLI wants the Config dir itself as regionpath and writes
    # its log (and location set exports) to the parent, the CLI home.
    return [f"regionpath={region / CLI_HOME / 'Config'}", *options, command]


def link_or_copy_into(source: Path, target: Path, links: list[Path]) -> None:
    if link_or_copy_dir(source, target):
        links.append(target)


def hardlink_or_copy(source: str, target: str) -> str:
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)
    return target


def mirror_dir(source: Path, target: Path, links: list[Path]) -> None:
    """Make `target` show the contents of `source` to Delft-FEWS below its
    Config root. Java walks into junctions there but not into directory
    symlinks (FewsConfigCLI then fails with "No such element"), so: a
    junction on Windows, elsewhere a tree of hard links (or copies)."""
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(target), str(source.resolve())],
            capture_output=True,
        )
        if result.returncode == 0:
            links.append(target)
            return
    # Removing hard links later leaves the originals untouched.
    shutil.copytree(source, target, copy_function=hardlink_or_copy)


def create_cli_config(
    region_dir: Path, overlay: Path, region_dirs: list[str], links: list[Path]
) -> None:
    """The Config dir for FewsConfigCLI runs.

    FewsConfigCLI uses its regionpath (the Config dir) as %REGION_HOME%
    too, so e.g. %REGION_HOME%/Modules/bin, where custom transformation
    functions live, would point into Config. This Config links to every
    entry of the repository's Config plus the region folders such
    references need (`region_dirs`, e.g. Modules). Linking, not copying,
    is safe here: FewsConfigCLI only parses, it runs nothing.
    """
    overlay.mkdir()
    for entry in (region_dir / "Config").iterdir():
        if entry.is_dir():
            mirror_dir(entry, overlay / entry.name, links)
        else:
            shutil.copy(entry, overlay / entry.name)
    for name in dict.fromkeys(region_dirs):
        source = region_dir / name
        if source.is_dir() and not (overlay / name).exists():
            mirror_dir(source, overlay / name, links)


def create_region(
    region_dir: Path,
    region: Path,
    global_properties: Path | None,
    region_copy: list[str],
    links: list[Path],
    cli_dirs: list[str] | None = None,
) -> None:
    """Set up a throwaway region whose Config points at the repository's.
    Every link is added to `links` as soon as it exists, so cleanup can
    remove the links themselves before deleting the region. With
    `cli_dirs`, the region also gets a home for FewsConfigCLI runs whose
    Config links these region folders too (see create_cli_config)."""
    region.mkdir(parents=True)
    link_or_copy_into(region_dir / "Config", region / "Config", links)
    (region / "ImportStatus").mkdir()
    if global_properties is not None:
        shutil.copy(global_properties, region / "global.properties")
    else:
        (region / "global.properties").write_text(MINIMAL_GLOBAL_PROPERTIES)
    log4j = region_dir / "log4j2.xml"
    if log4j.is_file():
        shutil.copy(log4j, region / "log4j2.xml")
    for name in region_copy:
        shutil.copytree(region_dir / name, region / name)
    if cli_dirs is not None:
        cli_home = region / CLI_HOME
        cli_home.mkdir()
        create_cli_config(region_dir, cli_home / "Config", cli_dirs, links)
        if log4j.is_file():
            shutil.copy(log4j, cli_home / "log4j2.xml")


def execute(
    run: Run,
    region: Path,
    fews_exe: Path,
    patch_jar: Path | None,
    max_memory: int,
    timeout: int,
    export_dir: Path | None,
) -> Outcome:
    """Run Delft-FEWS once in `region` and collect what it reported. Leaves
    the region ready for the next run (log and exports removed)."""
    # FewsConfigCLI runs use their own home (Config dir, log, exports), and
    # region.home must match it or FewsConfigCLI fails ("No such element").
    home = region / CLI_HOME if run.cli_command else region
    command = build_command(
        fews_exe,
        patch_jar,
        home,
        max_memory,
        run.main_class,
        run.arguments(region),
    )
    log_file = home / "log.txt"
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        log_file.unlink(missing_ok=True)
        return Outcome(None, "", [])
    output = (result.stdout or "") + (result.stderr or "")
    problems = collect_problems(
        output, log_file, CLI_FINDINGS.get(run.cli_command or "")
    )
    # Paths into the throwaway region differ per run (and per region with
    # --jobs): show them as <region> so a problem is recognised everywhere.
    for path in {str(region), str(region.resolve())}:
        problems = [problem.replace(path, "<region>") for problem in problems]
    log_file.unlink(missing_ok=True)
    exported = None
    if run.cli_command == CLI_EXPORT:
        # Exported next to the Config dir, i.e. into the CLI home; the files
        # are ISO-8859-1 and copied byte for byte.
        csv_files = sorted(home.glob("*.csv"))
        if export_dir is not None and result.returncode == 0:
            export_dir.mkdir(parents=True, exist_ok=True)
            for csv_file in csv_files:
                shutil.copyfile(csv_file, export_dir / csv_file.name)
            exported = len(csv_files)
        for csv_file in csv_files:
            csv_file.unlink()
    return Outcome(result.returncode, output, problems, exported)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fews-config-validate",
        description="Validate a Delft-FEWS configuration by letting "
        "Delft-FEWS itself load it (and optionally run workflow test runs).",
    )
    parser.add_argument(
        "--fews-exe",
        type=Path,
        default=None,
        help="path to Delft-FEWSc.exe, e.g. "
        "C:\\Data\\FEWS\\202502\\windows\\Delft-FEWSc.exe. Machine specific; "
        "defaults to the environment variable of --fews-exe-env-var",
    )
    parser.add_argument(
        "--fews-exe-env-var",
        default="FEWS_EXE",
        metavar="NAME",
        help="environment variable holding the path to Delft-FEWSc.exe, "
        "for repositories that need different Delft-FEWS versions on the "
        "same machine, e.g. FEWS_EXE_HHD (default: FEWS_EXE)",
    )
    parser.add_argument(
        "--region-dir",
        type=Path,
        default=None,
        help="directory containing the Config folder (default: auto-detect "
        "'.' or a single subdirectory with a Config folder, e.g. 'FEWS')",
    )
    parser.add_argument(
        "--patch-jar",
        type=Path,
        default=None,
        help="FEWS patch jar to put on the classpath (default: newest "
        "*patch*.jar in the region directory, if any)",
    )
    parser.add_argument(
        "--global-properties",
        type=Path,
        default=None,
        help="global.properties to use for the validation region (default: "
        "a minimal built-in one)",
    )
    parser.add_argument(
        "--test-run",
        action="append",
        default=[],
        metavar="FILE",
        help="run this workflowTestRun XML (e.g. "
        "Config/WorkflowTestRuns/wftr_ImportPvss.xml) instead of only "
        "loading the configuration (repeatable)",
    )
    parser.add_argument(
        "--test-run-all",
        action="store_true",
        help="generate and run a workflow test run containing every "
        "workflow from WorkflowDescriptors.xml - the deepest check "
        "available, but heavy; scope it with --include/--exclude. "
        "Intended for CI/nightly runs rather than every push",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="REGEX",
        help="with --test-run-all: only run workflow ids matching this "
        "regular expression (repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="REGEX",
        help="with --test-run-all: skip workflow ids matching this regular "
        "expression (repeatable)",
    )
    parser.add_argument(
        "--cli",
        action="append",
        default=[],
        type=str.upper,
        choices=[*CLI_FINDINGS, "ALL"],
        metavar="COMMAND",
        help="run a Delft-FEWS FewsConfigCLI command (Delft-FEWS 2026.01+ "
        "or a recent 2025.02 patch) instead of the plain configuration load: "
        "VALIDATE_CONFIG_FILES (the checks of opening the Workflow "
        "Navigator), LOG_UNUSED_FILES, LOG_OBSOLETE_MODULES, "
        "LOG_DUPLICATE_KEYSTROKES, EXPORT_LOCATIONSETS, or ALL for every "
        "command. Fails on ERROR/FATAL and on the findings of the LOG_* "
        "commands (repeatable; each command is a separate Delft-FEWS run)",
    )
    parser.add_argument(
        "--allow-warnings",
        action="store_true",
        help="list entries Delft-FEWS logs below ERROR, such as the "
        "findings of the LOG_* commands (WARN; obsolete modules: INFO), "
        "without failing on them; ERROR/FATAL still fail the hook",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="write the location set CSV files of EXPORT_LOCATIONSETS to "
        "this directory (implies --cli EXPORT_LOCATIONSETS; existing files "
        "are overwritten, files of removed location sets are left alone)",
    )
    parser.add_argument(
        "--system-time",
        metavar="YYYY-MM-DDTHH:MM:SS",
        default=None,
        help="system time for generated test runs and FewsConfigCLI "
        "commands (default: now, UTC)",
    )
    parser.add_argument(
        "--region-copy",
        action="append",
        default=[],
        metavar="DIR",
        help="copy this directory from the region into the throwaway "
        "validation region, e.g. --region-copy Modules when workflows run "
        "module adapters; --cli runs get it (and Modules, always) linked "
        "instead (repeatable)",
    )
    parser.add_argument(
        "--workflow",
        action="append",
        default=[],
        metavar="ID",
        help="in configuration-load mode, additionally run this workflow "
        "via the Data Conversion module (repeatable)",
    )
    parser.add_argument(
        "--max-memory",
        type=int,
        default=1024,
        metavar="MB",
        help="Java heap size for the Delft-FEWS run (default: 1024)",
    )
    parser.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=1,
        metavar="N",
        help="run up to N Delft-FEWS runs at the same time (e.g. the "
        "commands of --cli ALL), each in its own throwaway region; 0 runs "
        "all at once. Every run may take --max-memory of Java heap "
        "(default: 1, one after the other)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=900,
        help="seconds before a Delft-FEWS run is aborted (default: 900)",
    )
    # pre-commit passes the staged file names; they are irrelevant because
    # Delft-FEWS always validates the configuration as a whole.
    parser.add_argument("files", nargs="*", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    fews_exe = args.fews_exe
    source = "--fews-exe"
    if fews_exe is None:
        # No fallback to FEWS_EXE for another variable: that could run the
        # wrong Delft-FEWS version for this configuration.
        variable = args.fews_exe_env_var
        value = os.environ.get(variable, "").strip().strip('"').strip()
        if not value:
            print(
                f"fews-config-validate: no Delft-FEWS executable configured; "
                f"set the {variable} environment variable or pass --fews-exe "
                "(e.g. C:\\Data\\FEWS\\202502\\windows\\Delft-FEWSc.exe)"
            )
            return 2
        fews_exe = Path(value)
        source = f"environment variable {variable}"
    if not fews_exe.is_file():
        print(
            f"fews-config-validate: {fews_exe} (from {source}) does not exist"
        )
        return 2

    region_dir = find_region_dir(args.region_dir)
    if region_dir is None:
        print(
            "fews-config-validate: no Config folder found; run from the "
            "repository root or pass --region-dir"
        )
        return 2
    patch_jar = args.patch_jar
    if patch_jar is None:
        patch_jar = find_patch_jar(region_dir)
        binaries = fews_version(fews_exe)
        built_for = patch_jar_version(patch_jar) if patch_jar else None
        if binaries and built_for and binaries != built_for:
            # A patch jar of another release breaks the start-up outright
            # (NoSuchMethodError), e.g. a region still on 2025.02 checked
            # with 2026.01 binaries for --cli.
            print(
                f"fews-config-validate: not using {patch_jar.name} (built "
                f"for Delft-FEWS {built_for}, the binaries are {binaries}); "
                "pass --patch-jar to use a matching patch"
            )
            patch_jar = None

    if args.jobs < 0:
        print("fews-config-validate: --jobs must be 0 or more")
        return 2
    for name in args.region_copy:
        if not (region_dir / name).is_dir():
            print(f"fews-config-validate: --region-copy {name}: not found")
            return 2

    cli_commands: list[str] = []
    requested = args.cli + ([CLI_EXPORT] if args.export_dir is not None else [])
    for name in requested:
        for command_name in list(CLI_FINDINGS) if name == "ALL" else [name]:
            if command_name not in cli_commands:
                cli_commands.append(command_name)

    runs: list[Run] = []
    if args.test_run_all:
        ids = read_workflow_ids(region_dir)
        if ids is None:
            print(
                "fews-config-validate: "
                "Config/RegionConfigFiles/WorkflowDescriptors.xml not found"
            )
            return 2
        selected = select_workflows(ids, args.include, args.exclude)
        if not selected:
            print(
                "fews-config-validate: no workflows left after "
                "--include/--exclude filtering"
            )
            return 2
        moment = (
            datetime.fromisoformat(args.system_time)
            if args.system_time
            else datetime.now(timezone.utc)
        )
        activities = "".join(WORKFLOW_ACTIVITY.format(workflow=w) for w in selected)
        xml = TEST_RUN_XML.format(
            date=moment.strftime("%Y-%m-%d"),
            time=moment.strftime("%H:%M:%S"),
            activities=activities,
        )
        runs.append(
            Run(
                f"test run of {len(selected)} workflow(s)",
                TEST_RUN_MAIN,
                partial(generated_test_run_arguments, xml),
            )
        )
    elif args.test_run:
        for value in args.test_run:
            test_run = find_test_run(value, region_dir)
            if test_run is None:
                print(
                    f"fews-config-validate: workflow test run file "
                    f"'{value}' not found"
                )
                return 2
            runs.append(
                Run(
                    f"workflow test run {value}",
                    TEST_RUN_MAIN,
                    partial(test_run_arguments, test_run, region_dir),
                )
            )
    if cli_commands:
        options = []
        if args.system_time:
            moment = datetime.fromisoformat(args.system_time)
            if moment.tzinfo is not None:
                moment = moment.astimezone(timezone.utc)
            options.append(f"systemtime={moment:%Y-%m-%d %H:%M:%S}Z")
        for command_name in cli_commands:
            runs.append(
                Run(
                    f"FewsConfigCLI {command_name}",
                    CLI_MAIN,
                    partial(cli_arguments, options, command_name),
                    command_name,
                )
            )
    if not runs:
        workflows = "".join(
            WORKFLOW_ACTIVITY.format(workflow=w) for w in args.workflow
        )
        runs.append(
            Run(
                "configuration load",
                DCM_MAIN,
                partial(
                    config_load_arguments,
                    DATACONVERSION_XML.format(workflows=workflows),
                ),
            )
        )

    # Every run gets a region of its own while it runs: Delft-FEWS writes
    # its log (and exports) into the region, so parallel runs cannot share
    # one. With --jobs 1 a single region is reused, as before.
    jobs = len(runs) if args.jobs == 0 else min(args.jobs, len(runs))
    # Copy --region-copy folders only for the runs that use the region
    # itself; FewsConfigCLI runs get them (and Modules) linked instead.
    plain_runs = any(run.cli_command is None for run in runs)
    cli_dirs = ["Modules", *args.region_copy] if cli_commands else None
    temp_root = Path(tempfile.mkdtemp(prefix="fews-config-validate-"))
    links: list[Path] = []
    try:
        free_regions: queue.Queue = queue.Queue()
        for index in range(jobs):
            region = temp_root / f"region{index + 1}"
            create_region(
                region_dir,
                region,
                args.global_properties,
                args.region_copy if plain_runs else [],
                links,
                cli_dirs,
            )
            free_regions.put(region)

        def run_in_free_region(run: Run) -> Outcome:
            region = free_regions.get()
            try:
                return execute(
                    run,
                    region,
                    fews_exe,
                    patch_jar,
                    args.max_memory,
                    args.timeout,
                    args.export_dir,
                )
            finally:
                free_regions.put(region)

        with ThreadPoolExecutor(max_workers=jobs) as pool:
            # map() keeps the order of `runs`, so the report below is the
            # same whatever order the runs finish in.
            outcomes = list(pool.map(run_in_free_region, runs))
    finally:
        # A Config entry may be a link into the real repository: remove the
        # links themselves first so the cleanup can never touch repo files.
        for link in links:
            try:
                os.rmdir(link)
            except OSError:
                pass
        shutil.rmtree(temp_root, ignore_errors=True)

    failed = False
    timed_out = False
    allowed = 0  # warnings listed but not failing (--allow-warnings)
    reported: set[str] = set()
    for run, outcome in zip(runs, outcomes):
        label = run.label
        if outcome.returncode is None:
            timed_out = True
            print(f"fews-config-validate: {label} exceeded {args.timeout}s")
            continue
        if f"ClassNotFoundException: {CLI_MAIN}" in outcome.output:
            patch = f" with {patch_jar.name}" if patch_jar else ""
            print(
                f"fews-config-validate: --cli needs FewsConfigCLI, which "
                f"{fews_exe}{patch} does not have; it ships with "
                "Delft-FEWS 2026.01 and newer and with recent 2025.02 "
                "patches (e.g. fews-stable-202502-611050821-patch.jar)"
            )
            return 2
        if outcome.problems:
            # With --allow-warnings only entries logged as ERROR/FATAL
            # fail the hook; warnings are still listed.
            if not args.allow_warnings or not all(
                is_warning(p) for p in outcome.problems
            ):
                failed = True
            # Every run loads the whole configuration, so load errors
            # repeat in each one: list them only once.
            new = [p for p in outcome.problems if problem_key(p) not in reported]
            reported.update(problem_key(p) for p in outcome.problems)
            repeated = len(outcome.problems) - len(new)
            header = (
                f"{label}: Delft-FEWS reported {len(new)} problem(s)"
                if new
                else f"{label}: no new problems"
            )
            notes = []
            if repeated:
                notes.append(f"{repeated} already reported above")
            if args.allow_warnings:
                warnings = sum(1 for p in new if is_warning(p))
                allowed += warnings
                if warnings:
                    notes.append(
                        f"{warnings} of them warning(s), allowed by "
                        "--allow-warnings"
                    )
            if notes:
                header += f" ({'; '.join(notes)})"
            print(header + (":" if new else ""))
            for line in new:
                print(f"  {line}")
        elif outcome.returncode != 0:
            failed = True
            print(
                f"{label}: Delft-FEWS exited with {outcome.returncode}; "
                f"last output:"
            )
            for line in outcome.output.splitlines()[-15:]:
                print(f"  {line}")
        if outcome.exported is not None:
            print(
                f"{label}: wrote {outcome.exported} location set CSV "
                f"file(s) to {args.export_dir}"
            )
    if timed_out:
        return 2
    if failed:
        return 1
    if allowed:
        print(
            f"fews-config-validate: passed with {allowed} warning(s) "
            "(--allow-warnings)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
