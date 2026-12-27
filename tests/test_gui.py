"""Exercise the actual Tk widgets, without contacting GitHub or a file host."""
import gc
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import tkinter as tk
except ImportError:
    tk = None


@unittest.skipIf(tk is None, "Tk is not installed")
class DesktopWindowTests(unittest.TestCase):
    def test_choose_confirm_upload_and_refresh(self):
        from fileever import gui
        from fileever.models import FileRecord, Copy, OK
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        # Tk objects must be collected on their creator thread, before the
        # multipart transfer tests start allocating objects on worker threads.
        self.addCleanup(gc.collect)
        self.addCleanup(root.destroy)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = folder / "示例 文件.txt"
        source.write_text("demo", encoding="utf-8")
        record = FileRecord("f_test", source.name, 4, copies=[Copy("buzzheavier", "seed", status=OK)])
        self.enterContext(patch.object(gui.desktop, "SETTINGS", folder / "settings.json"))
        self.enterContext(patch.object(gui.filedialog, "askopenfilenames", return_value=[str(source)]))
        self.enterContext(patch.object(gui.messagebox, "askokcancel", return_value=True))
        errors = self.enterContext(patch.object(gui.messagebox, "showerror"))

        def fake_upload(repo, paths, emit):
            emit("file", paths[0])
            emit("upload", 1, 1)
            emit("verify", 0, 0)
            emit("result", paths[0], "已推送", record)

        def drain():
            until = time.monotonic() + 5
            while app.busy and time.monotonic() < until:
                root.update()
                time.sleep(.01)
            self.assertFalse(app.busy)

        app = gui.App(root)
        app.repo.set("owner/files")
        app.choose()
        app.choose()
        self.assertEqual(len(app.rows), 1)
        with patch.object(gui.desktop, "upload", side_effect=fake_upload) as send:
            app.start.invoke()
            drain()
            self.assertEqual(app.tables[0].set(app.rows[source], "state"), "已推送")
            app.start.invoke()
            send.assert_called_once()
        with patch.object(gui.desktop, "history", return_value=[record]):
            app.refresh()
            drain()
        self.assertEqual(len(app.tables[1].get_children()), 1)
        app.tables[0].selection_set(app.rows[source])
        app.remove()
        self.assertFalse(app.rows)
        errors.assert_not_called()
