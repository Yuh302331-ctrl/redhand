"""Acceptance checks for the packaged runtime and the portable user flow."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path


def verify_engine(engine: Path) -> None:
    def request(*args, error=False):
        result = subprocess.run([str(engine), *map(str, args)], capture_output=True,
                                encoding="utf-8", timeout=30)
        document = json.loads(result.stdout)
        assert (result.returncode != 0) == error, (result.returncode, document, result.stderr)
        assert ("error" in document) == error, document
        return document

    with tempfile.TemporaryDirectory(prefix="file-change-qa-") as folder:
        sample = request("demo", folder)
        root, state, transcript = (sample[key] for key in ("root", "state", "transcript"))
        assert sample["ready"] and len(sample["events"]) == 1, sample
        action = (root, "--state", state, "--event", sample["events"][0]["id"])
        preview = request("preview", *action)
        assert "200 元" in preview["before"] and "950 元" in preview["current"], preview
        audit = request("audit", root, "--state", state, "--transcript", transcript)
        assert audit["claims"][0]["status"] == "failed" and len(audit["findings"]) == 1, audit
        token = "AKIAIOSFODNN7EXAMPLE"
        sensitive = Path(folder) / "sensitive.jsonl"
        sensitive.write_text(json.dumps({
            "type": "assistant", "sessionId": "redaction", "cwd": root,
            "timestamp": "2026-11-20T10:00:00Z",
            "message": {"role": "assistant", "content": f"I deleted `{token}.txt`."}
        }), encoding="utf-8")
        private_audit = request("audit", root, "--state", state, "--transcript", sensitive)
        assert private_audit["claims"] and token not in json.dumps(private_audit), private_audit
        current_path = Path(root) / preview["path"]
        current_path.write_bytes(b"new changes after preview")
        rejected = request("restore", *action, "--token", preview["token"], error=True)
        assert "预览后" in rejected["error"], rejected
        assert current_path.read_bytes() == b"new changes after preview"
        current_path.write_bytes(preview["current"].encode("utf-8"))
        request("restore", *action, "--token", preview["token"])
        assert current_path.read_bytes() == preview["before"].encode("utf-8")
        new_file = Path(root) / "new.txt"
        new_file.write_bytes(b"new file")
        twin_file = Path(root) / "twin.txt"
        twin_file.write_bytes(b"new file")
        request("watch", root, "--state", state, "--once")
        snapshot = request("changes", root, "--state", state)
        created = next(row for row in snapshot["events"] if row["path"] == "new.txt")
        new_action = (root, "--state", state, "--event", created["id"])
        new_preview = request("preview", *new_action)
        assert new_preview["before"] is None and new_preview["action"] == "remove", new_preview
        twin = next(row for row in snapshot["events"] if row["path"] == "twin.txt")
        request("restore", root, "--state", state, "--event", twin["id"],
                "--token", new_preview["token"], error=True)
        assert twin_file.read_bytes() == b"new file"
        removed = request("restore", *new_action, "--token", new_preview["token"])
        assert not new_file.exists() and removed["action"] == "removed", removed
        redo_action = (root, "--state", state, "--event", removed["new_event_id"])
        redo_preview = request("preview", *redo_action)
        request("restore", *redo_action, "--token", redo_preview["token"])
        assert new_file.read_bytes() == b"new file"
    print("Packaged change, audit, stale-preview protection, restore, undo creation, and redo passed.", flush=True)


def verify_portable(desk_type, result_path: Path) -> None:
    import tkinter as tk
    from tkinter import ttk

    def find_button(parent, title):
        for child in parent.winfo_children():
            if isinstance(child, ttk.Button) and child.cget("text") == title:
                return child
            result = find_button(child, title)
            if result is not None:
                return result
        return None

    def wait_for(window, condition):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            window.update()
            if condition():
                return
            time.sleep(0.03)
        raise AssertionError("The desktop action did not complete")

    def click(app, title):
        button = find_button(app.body, title)
        assert button is not None, title
        button.invoke()

    try:
        with tempfile.TemporaryDirectory(prefix="file-change-ui-") as folder:
            working = Path(folder).resolve()
            window = tk.Tk()
            app = desk_type(window, working / "history")
            try:
                wait_for(window, window.winfo_viewable)
                assert app.icon.width() == 64 and app.icon.height() == 64
                click(app, "试用演示")
                wait_for(window, lambda: app.preview is not None)
                assert "200 元" in app.preview["before"] and "950 元" in app.preview["current"], app.preview
                click(app, "核对 AI")
                click(app, "核对演示")
                wait_for(window, lambda: app.audit is not None)
                assert app.audit["claims"][0]["status"] == "failed" and len(app.audit["findings"]) == 1, app.audit
                click(app, "文件改动")
                assert find_button(app.body, "恢复到改动前…") is not None
                app.restore(confirm=lambda: False)
                assert "950 元" in (app.root / app.preview["path"]).read_text(encoding="utf-8")
                app.restore(confirm=lambda: True)
                wait_for(window, lambda: app.preview and app.message.startswith("已恢复"))
                assert app.preview["before"] == app.preview["current"], app.preview
                project = working / "Own folder"
                project.mkdir()
                file = project / "notes.txt"
                file.write_bytes(b"first version\n")
                app.reset(project, working / "own-history")
                app.start()
                wait_for(window, lambda: app.ready)
                file.write_bytes(b"second version\n")
                wait_for(window, lambda: len(app.events) == 1)
                app.select(app.events[0]["id"])
                wait_for(window, lambda: app.preview is not None)
                assert app.preview["before"] == "first version\n", app.preview
                assert app.preview["current"] == "second version\n", app.preview
                created_file = project / "created.txt"
                created_file.write_bytes(b"new text file\n")
                wait_for(window, lambda: any(row["path"] == "created.txt" for row in app.events))
                created = next(row for row in app.events if row["path"] == "created.txt")
                app.select(created["id"])
                wait_for(window, lambda: app.preview and app.preview.get("action") == "remove")
                assert find_button(app.body, "撤销新增…") is not None
                app.restore(confirm=lambda: False)
                assert created_file.read_bytes() == b"new text file\n"
                app.restore(confirm=lambda: True)
                wait_for(window, lambda: not app.busy and not created_file.exists())
                removed = next(row for row in app.events
                               if row["path"] == "created.txt" and row["isRestore"])
                app.select(removed["id"])
                wait_for(window, lambda: app.preview and app.preview.get("action") == "write")
                app.restore(confirm=lambda: True)
                wait_for(window, lambda: not app.busy and created_file.exists())
                assert created_file.read_bytes() == b"new text file\n"
                click(app, "暂停")
                assert app.watch is None and not (project / ".whodunit").exists()
            finally:
                app.close()
        result_path.write_text("PASS: window, demo, audit, restore, real folder, undo creation, redo, pause.\n", encoding="utf-8")
    except Exception:
        result_path.write_text(traceback.format_exc(), encoding="utf-8")
        raise


if __name__ == "__main__":
    verify_engine(Path(sys.argv[1]).resolve())
