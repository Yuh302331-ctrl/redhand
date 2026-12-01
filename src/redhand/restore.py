"""Restore logic.

Uniform semantic: *restore(event) puts the file back to how it was just
before that event happened.*

* created  -> the file did not exist: remove it (if still present)
* modified -> write back the pre-change content (event's blob)
* deleted  -> recreate with the pre-deletion content (event's blob)

Every restore is itself recorded as an ordinary change (actor 'redhand'),
which keeps the undo chain intact: undoing the restore-event redoes the
original change.

Writes go through `write_file_nofollow`, which stages content in the same
directory and atomically replaces the destination. Parent paths are checked
against the watched root. Content recovery requires a retained snapshot.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import List, Optional

from . import actors as _actors
from . import config as _config
from . import scanner as _scanner
from .journal import Journal, JournalError
from .util import human_size, safe_hash, sha256_bytes, write_file_nofollow


class RestoreError(RuntimeError):
    pass


@dataclass
class RestoreOutcome:
    event_id: int            # the source event that was restored
    new_event_id: Optional[int]
    path: str
    action: str              # 'removed' | 'restored-content' | 'recreated'
    bytes_written: int
    dry_run: bool


def restorable_events(journal: Journal, limit: int = 50) -> List[dict]:
    return journal.events(restorable_only=True, order="DESC", limit=limit)


def _restore_path(root: str, path: str) -> str:
    """Keep journal paths and existing parent links inside the watched root."""
    if (not path or os.path.isabs(path) or os.path.splitdrive(path)[0]
            or "\x00" in path or any(part in ("", ".", "..") for part in path.split("/"))):
        raise RestoreError(f"restore path must be relative to the watched root: {path!r}")
    root = os.path.realpath(root)
    candidate = os.path.join(root, path.replace("/", os.sep))
    parent = os.path.realpath(os.path.dirname(candidate))
    try:
        contained = os.path.commonpath([root, parent]) == root
    except ValueError:
        contained = False
    if not contained:
        raise RestoreError(f"restore path points outside the watched root: {path!r}")
    return candidate


def _ensure_fresh(
    journal: Journal,
    path: str,
    abs_path: str,
    force: bool,
    hash_limit: Optional[int],
) -> None:
    """Data-loss guard: refuse when the disk state differs from the last
    state the journal recorded (the shadow row).

    A watch process journals changes only once per polling cycle, so a file
    may have been rewritten *after* the last cycle. Restoring then would
    silently destroy that unrecorded content — for a 'created' undo it would
    even delete the file outright. Comparison rules:

    * disk missing + shadow missing -> consistent, proceed;
    * content-backed states are checked by hash even when metadata matches;
    * size-only tracked files use the recorded size as the available signal.
      (An mtime-only difference is not a data hazard: same content,
      different timestamp.)

    Any mismatch raises RestoreError; `force=True` skips the check.
    """
    if force:
        return
    if hash_limit is None:
        hash_limit = _config.DEFAULTS["hash_limit_mb"] * 1024 * 1024
    row = journal.shadow_row(path)
    try:
        st = os.lstat(abs_path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise RestoreError(f"cannot check {path}: {exc}") from None
    disk_desc = f"{st.st_size} bytes" if st is not None else "missing"
    row_desc = f"{row['size']} bytes" if row is not None else "missing"

    if st is None and row is None:
        return  # gone on disk, gone from the shadow: nothing unrecorded
    if st is not None and row is not None:
        expected = row["sha256"]
        if expected is None and row["blob_id"] is not None:
            try:
                content = journal.get_blob(row["blob_id"])
            except JournalError as exc:
                raise RestoreError(str(exc)) from None
            if content is not None:
                expected = sha256_bytes(content)
        if expected is not None:
            if safe_hash(abs_path, hash_limit) == expected:
                return  # same content, timestamp merely touched
        elif row["size"] == st.st_size:
            return  # no recorded content hash for this size-only state
    raise RestoreError(
        f"{path} has unrecorded changes (disk: {disk_desc}; journal shadow: "
        f"{row_desc}) — let watch complete a cycle first, or pass --force "
        "to restore anyway"
    )


def restore_event(
    journal: Journal,
    root: str,
    event_id: int,
    dry_run: bool = False,
    run_id: Optional[int] = None,
    blob_cap_total: int = 0,
    force: bool = False,
    hash_limit: Optional[int] = None,
) -> RestoreOutcome:
    event = journal.event_by_id(int(event_id))
    if event is None:
        raise RestoreError(f"no such event: #{event_id}")
    journal.get_or_create_actor(_actors.ACTOR_SELF)
    path = event["path"]
    abs_path = _restore_path(root, path)
    etype = event["event"]
    _ensure_fresh(journal, path, abs_path, force, hash_limit)

    if etype == _scanner.EVENT_CREATED:
        # restore to before it existed -> remove
        exists = os.path.lexists(abs_path)
        if dry_run:
            return RestoreOutcome(event["id"], None, path, "removed" if exists else "nothing", 0, dry_run=True)
        if exists:
            # the file may have changed since creation; record ITS state
            try:
                cur_size = os.lstat(abs_path).st_size
            except OSError:
                cur_size = None
            row = journal.shadow_row(path)
            pre_blob = row["blob_id"] if row else None
            try:
                os.remove(abs_path)
            except OSError as exc:
                raise RestoreError(f"cannot remove {path}: {exc}") from None
            new_id = journal.record_change(
                ts=_now(), run_id=run_id, path=path,
                event_type=_scanner.EVENT_DELETED,
                actor=_actors.ACTOR_SELF, confidence=_actors.CONF_HIGH,
                old_size=cur_size, new_size=None,
                old_hash=row["sha256"] if row else None, new_hash=None,
                mtime_ns=None, pre_blob_id=pre_blob, new_content=None,
                blob_cap_total=blob_cap_total,
                prev_event=event["id"], restored_flag=True,
            )
            journal.mark_restored(event["id"])
            return RestoreOutcome(event["id"], new_id, path, "removed", 0, dry_run=False)
        return RestoreOutcome(event["id"], None, path, "nothing", 0, dry_run=False)

    # modified / deleted: need the pre-change content
    try:
        content = journal.get_blob(event["blob_id"])
    except JournalError as exc:
        raise RestoreError(str(exc)) from None
    if content is None:
        raise RestoreError(
            f"event #{event['id']} ({etype} {path}) has no restorable content "
            "(file was not text/within limits, or the blob was evicted)"
        )
    action = "restored-content" if etype == _scanner.EVENT_MODIFIED else "recreated"
    if dry_run:
        return RestoreOutcome(event["id"], None, path, action, len(content), dry_run=True)

    existed = os.path.lexists(abs_path)
    row = journal.shadow_row(path)
    pre_blob = row["blob_id"] if row else None
    try:
        os.makedirs(os.path.dirname(abs_path) or ".", exist_ok=True)
        write_file_nofollow(abs_path, content)
    except OSError as exc:
        raise RestoreError(f"cannot write {path}: {exc}") from None
    st = os.lstat(abs_path)
    new_id = journal.record_change(
        ts=_now(), run_id=run_id, path=path,
        event_type=_scanner.EVENT_MODIFIED if existed else _scanner.EVENT_CREATED,
        actor=_actors.ACTOR_SELF, confidence=_actors.CONF_HIGH,
        old_size=row["size"] if existed and row else None,
        new_size=len(content),
        old_hash=row["sha256"] if existed and row else None,
        new_hash=sha256_bytes(content),
        mtime_ns=st.st_mtime_ns,
        pre_blob_id=pre_blob,
        new_content=content,
        blob_cap_total=blob_cap_total,
        prev_event=event["id"],
        restored_flag=True,
    )
    journal.mark_restored(event["id"])
    return RestoreOutcome(event["id"], new_id, path, action, len(content), dry_run=False)


def undo_latest(
    journal: Journal,
    root: str,
    path: str,
    dry_run: bool = False,
    run_id: Optional[int] = None,
    blob_cap_total: int = 0,
    force: bool = False,
    hash_limit: Optional[int] = None,
) -> RestoreOutcome:
    """Undo the most recent recorded change of `path`."""
    rows = journal.events(path=path, order="DESC", limit=1)
    if not rows:
        raise RestoreError(f"no recorded events for {path}")
    return restore_event(journal, root, rows[0]["id"], dry_run=dry_run,
                         run_id=run_id, blob_cap_total=blob_cap_total,
                         force=force, hash_limit=hash_limit)


def describe_outcome(out: RestoreOutcome) -> str:
    head = "[DRY RUN] " if out.dry_run else ""
    detail = {
        "removed": "file removed",
        "recreated": f"recreated ({human_size(out.bytes_written)})",
        "restored-content": f"content restored ({human_size(out.bytes_written)})",
        "nothing": "nothing to do (already in restored state)",
    }[out.action]
    return f"{head}event #{out.event_id} → {out.path}: {detail}"


def _now() -> float:
    return time.time()
