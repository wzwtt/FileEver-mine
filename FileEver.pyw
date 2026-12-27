"""Double-click launcher. Use the project's Python environment on every platform."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)


def launch():
    windows = os.name == "nt"
    env = ROOT / ".venv"
    interpreter = env / ("Scripts/pythonw.exe" if windows else "bin/python")
    if Path(sys.prefix).resolve() != env.resolve() and interpreter.exists():
        subprocess.Popen([str(interpreter), str(Path(__file__).resolve())], cwd=ROOT)
        return
    from tkinter import messagebox
    try:
        from fileever.gui import main
    except ImportError:
        if not messagebox.askyesno("FileEver", "首次使用需要创建项目专用 Python 环境并安装 requirements.txt 中的依赖。现在安装吗？"):
            return
        import venv
        if not interpreter.exists():
            venv.create(env, with_pip=True)
        subprocess.run([str(interpreter), "-m", "pip", "install", "-r", "requirements.txt"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.Popen([str(interpreter), "-m", "fileever.gui"], cwd=ROOT)
        return
    main()


if __name__ == "__main__":
    try:
        launch()
    except Exception as exc:
        from tkinter import messagebox
        messagebox.showerror("FileEver 启动失败", f"请检查 Python 3.11+、Tk 和项目依赖。\n{exc}")
