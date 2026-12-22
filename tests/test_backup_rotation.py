"""Exercise the installed backup entry point against a private, disposable directory."""

import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "deploy/operations/das-auto-parts-backup"


@pytest.fixture
def backups(tmp_path, monkeypatch):
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "releases").mkdir()
    # Redirect only the private test copy. Fail closed if its root no longer matches.
    source = SCRIPT.read_text()
    root = "/var/backups/das-auto-parts"
    literal = f'"{root}"'
    assert source.count(literal) == 1
    source = source.replace(literal, repr(str(folder)))
    assert root not in source
    for name in ("CHANGED", "DUMP_EXIT", "DUMP_CONTENT", "NO_TOC", "STOP_DUMP"):
        monkeypatch.delenv(name, raising=False)
    script = tmp_path / "backup"
    script.write_text(source)
    script.chmod(0o700)
    for name, body in {
        "runuser": """
test "$1 $2 $3 $4 $5 $6" = "-u postgres -- pg_dump -Fc dasauto" || exit 4
if test -n "$STOP_DUMP"; then kill -"$STOP_DUMP" "$PPID"; fi
printf '%s' "${DUMP_CONTENT:-good}"
exit "${DUMP_EXIT:-0}"
""",
        "pg_restore": """
for last do :; done
case "$1" in
  --list)
    if test -n "$NO_TOC"; then exit 0; fi
    if test -n "$CHANGED"; then printf changed > "$CHANGED"; fi
    for table in alembic_version customers orders order_items payments cart_items \
crm_stock_movements crm_cash_entries price_offers price_list_items; do
      printf '1; 0 2 TABLE DATA public %s dasauto\n' "$table"
    done
    ;;
  --exit-on-error)
    test "$2" = "--file=/dev/null" && test "$(cat "$last")" = good
    ;;
  *) exit 5 ;;
esac
""",
    }.items():
        helper = tmp_path / name
        helper.write_text("#!/bin/sh\n" + body)
        helper.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return folder


def run(folder, *args, success=True):
    result = subprocess.run(
        [sys.executable, "-I", folder.parent / "backup", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert (result.returncode == 0) == success, result.stdout + result.stderr


def sample(path, sequence, contents="good"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    os.utime(path, (1700000000 + sequence, 1700000000 + sequence))
    return path


def test_daily_replaces_only_after_verification(backups):
    old = sample(backups / "dasauto-20231114T000000Z.dump", 1)
    last = sample(backups / "dasauto-20231115T000000Z.dump", 2)
    run(backups)
    copies = list(backups.glob("dasauto-*.dump"))
    assert len(copies) == 1 and last not in copies and old not in copies
    assert copies[0].read_text() == "good"
    assert copies[0].stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("env", [{"DUMP_EXIT": "1"}, {"DUMP_CONTENT": "damaged"}, {"NO_TOC": "1"}])
def test_bad_dump_leaves_previous_files_intact(backups, monkeypatch, env):
    last = sample(backups / "dasauto-20231115T000000Z.dump", 1)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    run(backups, success=False)
    assert last.read_text() == "good"
    assert list(backups.glob("*.dump")) == [last]
    assert not list(backups.glob("*.partial"))


def test_prune_both_generations_without_touching_unrelated_files(backups):
    r = backups / "releases"
    oldest = sample(r / "zzz" / "dasauto-before.dump", 1)
    more = sample(r / "foo" / "database.dump", 2)
    old_day = sample(backups / "dasauto-20231114T000000Z.dump", 1)
    keep = [
        sample(r / "bbb" / "database.dump", 3),
        sample(r / "aaa" / "dasauto-before.dump", 4),
        sample(backups / "dasauto-20231115T000000Z.dump", 2),
        sample(r / "zzz" / "business-at-cutover.dump", 5),
        sample(r / "zzz" / "original" / "database.dump", 6),
        sample(r / "zzz" / "rollback.py", 1),
        sample(r / "zzz" / "database.partial", 7),
        sample(backups / "dasauto-manual.dump", 8),
    ]
    run(backups, "--dry-run")
    assert all(p.exists() for p in [*keep, oldest, more, old_day])
    run(backups, "--prune")
    run(backups, "--prune")
    assert all(not p.exists() for p in [oldest, more, old_day])
    assert all(p.read_text() == "good" for p in keep)


def test_failed_verification_stops_all_deletions(backups):
    r = backups / "releases"
    paths = [
        sample(backups / "dasauto-20231114T000000Z.dump", 1),
        sample(backups / "dasauto-20231115T000000Z.dump", 2),
        sample(r / "a" / "database.dump", 1),
        sample(r / "b" / "database.dump", 2, "damaged"),
        sample(r / "c" / "database.dump", 3),
    ]
    run(backups, "--prune", success=False)
    assert all(p.exists() for p in paths)


def test_release_rotates_immediately_and_wont_overwrite(backups):
    r = backups / "releases"
    old = sample(r / "a" / "dasauto-before.dump", 1)
    last = sample(r / "b" / "database.dump", 2)
    (r / "new-123").mkdir()
    run(backups, "--release", "new-123")
    new = r / "new-123" / "database.dump"
    assert new.read_text() == "good" and last.exists() and not old.exists()
    before = new.stat().st_ino
    run(backups, "--release", "new-123", success=False)
    run(backups, "--release", "../other", success=False)
    assert new.stat().st_ino == before


def test_symlinks_and_multiple_links_cannot_displace_a_good_backup(backups):
    r = backups / "releases"
    target = sample(backups.parent / "other" / "database.dump", 9)
    (r / "external").symlink_to(target.parent)
    (backups / "dasauto-20261214T000000Z.dump").symlink_to(target)
    os.link(target, backups / "dasauto-20261215T000000Z.dump")
    real = sample(backups / "dasauto-20231114T000000Z.dump", 1)
    run(backups, "--prune")
    run(backups, "--release", "external", success=False)
    assert real.exists() and target.exists() and target.stat().st_nlink == 2


def test_concurrent_writer_is_rejected(backups):
    fd = os.open(backups, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(backups, success=False)
        assert not list(backups.glob("*.dump"))
    finally:
        os.close(fd)


def test_changed_set_aborts_before_first_deletion(backups, monkeypatch):
    first = sample(backups / "dasauto-20231114T000000Z.dump", 1)
    last = sample(backups / "dasauto-20231115T000000Z.dump", 2)
    monkeypatch.setenv("CHANGED", str(first))
    run(backups, "--prune", success=False)
    assert first.read_text() == "changed" and last.exists()


@pytest.mark.parametrize("stop", ["TERM", "HUP"])
def test_interrupted_dump_cleans_partial_and_keeps_good_copy(backups, monkeypatch, stop):
    last = sample(backups / "dasauto-20231115T000000Z.dump", 1)
    monkeypatch.setenv("STOP_DUMP", stop)
    run(backups, success=False)
    assert not list(backups.glob("*.partial"))
    assert last.read_text() == "good"
