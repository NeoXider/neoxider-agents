"""Workspace folder ``<dir>/.neoxider_agents/`` layout (contract C4)."""
from pathlib import Path

ROOT_NAME = ".neoxider_agents"


def root_dir(directory):
    return Path(directory) / ROOT_NAME


def ensure(directory):
    """Create ``<dir>/.neoxider_agents/`` with a ``*`` .gitignore (written once)."""
    root = root_dir(directory)
    root.mkdir(parents=True, exist_ok=True)
    try:
        with (root / ".gitignore").open("x", encoding="utf-8") as handle:
            handle.write("*\n")
    except FileExistsError:
        pass
    return root


def progress_path(directory, task):
    return root_dir(directory) / "progress" / ("%s.md" % task)


def scratch_dir(directory, task):
    return root_dir(directory) / "scratch" / str(task)


def handoff_dir(directory):
    return root_dir(directory) / "handoff"


def waves_dir(directory):
    return root_dir(directory) / "waves"


def briefs_dir(directory):
    return root_dir(directory) / "briefs"


def ledger_dir(directory, task):
    return root_dir(directory) / "ledger" / str(task)


def tidy(directory, dry_run=False):
    """Move legacy ``PROGRESS.<task>.md`` files from the dir root into progress/.

    Returns ``[(source, destination), ...]`` moved (or that would move when
    ``dry_run``); a dry run creates nothing. Existing destinations are never
    overwritten -- such files are left in place and omitted from the result.
    """
    base = Path(directory)
    pairs = []
    for source in sorted(base.glob("PROGRESS.*.md")):
        if not source.is_file():
            continue
        task = source.name[len("PROGRESS."):-len(".md")]
        if not task:
            continue
        target = progress_path(base, task)
        if target.exists():
            continue
        pairs.append((source, target))
    if dry_run or not pairs:
        return pairs
    ensure(base)
    for source, target in pairs:
        target.parent.mkdir(parents=True, exist_ok=True)
        source.replace(target)
    return pairs
