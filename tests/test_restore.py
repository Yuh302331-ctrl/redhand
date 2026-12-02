"""End-to-end-ish restore tests over a real seeded journal."""

from __future__ import annotations

import os
import time

import pytest

from redhand.journal import Journal
from redhand.restore import RestoreError, describe_outcome, restore_event, undo_latest
from helpers import seed_file, write


def test_restore_created_removes_file(root):
    jj = Journal(root)
    try:
        ev = seed_file(jj, root, "notes/a.md", "created content")
        assert os.path.exists(os.path.join(root, "notes/a.md"))
        out = restore_event(jj, root, ev, dry_run=True)
        assert out.dry_run and out.action == "removed"
        out = restore_event(jj, root, ev)
        assert out.action == "removed"
        assert not os.path.exists(os.path.join(root, "notes/a.md"))
        assert jj.shadow_row("notes/a.md") is None
        # restore itself is recorded, linked, flagged
        ev_row = jj.event_by_id(ev)
        assert ev_row["restored"] == 1
    finally:
        jj.close()


def test_restore_modified_puts_old_content_back(root):
    jj = Journal(root)
    try:
        seed_file(jj, root, "f.txt", "version one")
        # modify outside the journal, then record the modification manually
        write(os.path.join(root, "f.txt"), "version two")
        row = jj.shadow_row("f.txt")
        ev2 = jj.record_change(
            ts=time.time(), run_id=None, path="f.txt", event_type="modified",
            actor="claude", confidence="high",
            old_size=len(b"version one"), new_size=len(b"version two"),
            old_hash=None, new_hash=None,
            mtime_ns=1, pre_blob_id=row["blob_id"], new_content=b"version two",
            blob_cap_total=1024 * 1024,
        )
        out = restore_event(jj, root, ev2)
        assert out.action == "restored-content"
        with open(os.path.join(root, "f.txt"), "rb") as f:
            assert f.read() == b"version one"
        # undo chain intact: restoring the restore-event redoes the change
        restore_event(jj, root, out.new_event_id)
        with open(os.path.join(root, "f.txt"), "rb") as f:
            assert f.read() == b"version two"
    finally:
        jj.close()


def test_restore_deleted_recreates_file(root):
    jj = Journal(root)
    try:
        seed_file(jj, root, "g.txt", "precious")
        row = jj.shadow_row("g.txt")
        # like the watcher would: the file is really gone before 'deleted' is recorded
        os.remove(os.path.join(root, "g.txt"))
        ev2 = jj.record_change(
            ts=time.time(), run_id=None, path="g.txt", event_type="deleted",
            actor="codex", confidence="medium",
            old_size=len(b"precious"), new_size=None,
            old_hash=None, new_hash=None,
            mtime_ns=None, pre_blob_id=row["blob_id"], new_content=None,
            blob_cap_total=1024 * 1024,
        )
        out = restore_event(jj, root, ev2)
        assert out.action == "recreated"
        with open(os.path.join(root, "g.txt"), "rb") as f:
            assert f.read() == b"precious"
        assert jj.shadow_row("g.txt") is not None
    finally:
        jj.close()


def test_undo_latest_chain(root):
    jj = Journal(root)
    try:
        seed_file(jj, root, "chain.txt", "one")
        write(os.path.join(root, "chain.txt"), "two")
        row = jj.shadow_row("chain.txt")
        jj.record_change(
            ts=time.time(), run_id=None, path="chain.txt", event_type="modified",
            actor="manual", confidence="low",
            old_size=3, new_size=3, old_hash=None, new_hash=None,
            mtime_ns=2, pre_blob_id=row["blob_id"], new_content=b"two",
            blob_cap_total=1024 * 1024,
        )
        undo_latest(jj, root, "chain.txt")
        with open(os.path.join(root, "chain.txt"), "rb") as f:
            assert f.read() == b"one"
        # undo again -> redo (restoring the restore event)
        undo_latest(jj, root, "chain.txt")
        with open(os.path.join(root, "chain.txt"), "rb") as f:
            assert f.read() == b"two"
        # and again -> back to "one"
        undo_latest(jj, root, "chain.txt")
        with open(os.path.join(root, "chain.txt"), "rb") as f:
            assert f.read() == b"one"
    finally:
        jj.close()


def test_restore_errors(root):
    jj = Journal(root)
    try:
        with pytest.raises(RestoreError):
            restore_event(jj, root, 99999)
        with pytest.raises(RestoreError):
            undo_latest(jj, root, "never-seen.txt")
        # a modified event without restorable content (unshadowed file) -> error
        ev = jj.record_change(
            ts=time.time(), run_id=None, path="bin.dat", event_type="modified",
            actor="manual", confidence="low", old_size=10, new_size=20,
            old_hash=None, new_hash=None, mtime_ns=1,
            pre_blob_id=None, new_content=None, blob_cap_total=1024 * 1024,
        )
        with pytest.raises(RestoreError):
            restore_event(jj, root, ev)
    finally:
        jj.close()


def test_describe_outcome_text():
    from redhand.restore import RestoreOutcome

    o = RestoreOutcome(1, None, "x.txt", "restored-content", 2048, dry_run=True)
    assert "DRY RUN" in describe_outcome(o)
    o = RestoreOutcome(1, 2, "x.txt", "recreated", 10, dry_run=False)
    assert "recreated" in describe_outcome(o) and "DRY" not in describe_outcome(o)


def test_restore_refuses_same_size_edit_with_preserved_timestamp(root):
    path = os.path.join(root, "notes.txt")
    with Journal(root) as journal:
        event = seed_file(journal, root, "notes.txt", "saved")
        stamp = os.stat(path)
        write(path, "newer")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        with pytest.raises(RestoreError, match="unrecorded changes"):
            restore_event(journal, root, event)
        assert open(path, "rb").read() == b"newer"
        assert not journal.event_by_id(event)["restored"]


@pytest.mark.parametrize("relative", ["../outside.txt", "/outside.txt", "sub/../../outside.txt"])
def test_restore_refuses_paths_outside_root(root, relative):
    with Journal(root) as journal:
        event = seed_file(journal, root, "inside.txt", "saved")
        journal.conn.execute("UPDATE events SET path=? WHERE id=?", (relative, event))
        journal.conn.commit()
        with pytest.raises(RestoreError, match="outside|relative"):
            restore_event(journal, root, event, force=True)
        assert open(os.path.join(root, "inside.txt")).read() == "saved"


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX directory symlinks")
def test_restore_refuses_parent_redirected_outside_root(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "notes.txt"
    victim.write_text("keep this", encoding="utf-8")
    with Journal(str(root)) as journal:
        event = seed_file(journal, str(root), "sub/notes.txt", "saved")
        (root / "sub/notes.txt").unlink()
        (root / "sub").rmdir()
        (root / "sub").symlink_to(outside, target_is_directory=True)
        with pytest.raises(RestoreError, match="outside"):
            restore_event(journal, str(root), event, force=True)
        assert victim.read_text(encoding="utf-8") == "keep this"
