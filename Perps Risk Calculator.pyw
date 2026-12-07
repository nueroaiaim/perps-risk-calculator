"""
Double-click to start Perps Risk Calculator. No console window: the app opens in its own window and closes itself
shortly after you close that window. The first run installs what it needs (aiohttp, keyring) with pip.
"""
import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.chdir(HERE)
sys.path.insert(0, str(HERE))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def missing():
    try:
        import aiohttp  # noqa: F401
        import keyring  # noqa: F401
        return False
    except ImportError:
        return True


def python_exe():
    exe = Path(sys.executable)
    console = exe.with_name("python.exe")
    return str(console if console.exists() else exe)


def install_with_splash():
    """First run only: a small window while pip installs the two packages."""
    import tkinter as tk
    result = {}

    def work():
        r = subprocess.run([python_exe(), "-m", "pip", "install", "--user", "--disable-pip-version-check", "-q",
                            "-r", str(HERE / "requirements.txt")], capture_output=True, text=True, creationflags=NO_WINDOW)
        result["rc"], result["err"] = r.returncode, (r.stderr or r.stdout)[-1500:]
        root.after(0, root.destroy)

    root = tk.Tk()
    root.title("Perps Risk Calculator")
    root.configure(bg="#0c0e11")
    root.resizable(False, False)
    try:
        root.iconbitmap(str(HERE / "assets" / "icon.ico"))
    except Exception:
        pass
    mark = tk.Frame(root, bg="#0c0e11")
    mark.pack(pady=(30, 14))
    for ch, col in (("r", "#fafafa"), ("/", "#36cf8f"), ("r", "#fafafa")):
        tk.Label(mark, text=ch, fg=col, bg="#0c0e11", font=("Consolas", 22, "bold"), padx=0, bd=0).pack(side="left")
    tk.Label(root, text="Setting up for the first run…", fg="#fafafa", bg="#0c0e11",
             font=("Segoe UI", 11)).pack(padx=48, pady=(0, 6))
    tk.Label(root, text="This only happens once.", fg="#949ca6", bg="#0c0e11",
             font=("Segoe UI", 9)).pack(padx=40, pady=(0, 28))
    root.update_idletasks()
    w, h = root.winfo_width(), root.winfo_height()
    root.geometry(f"+{(root.winfo_screenwidth() - w) // 2}+{(root.winfo_screenheight() - h) // 2}")
    threading.Thread(target=work, daemon=True).start()
    root.mainloop()
    if result.get("rc") != 0 or missing():
        raise RuntimeError("Couldn't install the packages it needs.\n\n" + result.get("err", ""))


def fail(msg):
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror("Perps Risk Calculator", msg)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        if missing():
            install_with_splash()
        import app
        app.main(["--app-window", "--exit-when-closed"])
    except SystemExit:
        pass
    except BaseException as e:
        try:
            import keystore
            (keystore.data_dir() / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        if "address already in use" in str(e).lower() or getattr(e, "winerror", None) == 10048:
            fail("Something else is using port 8787. Close it and try again.")
        else:
            fail(f"Perps Risk Calculator couldn't start.\n\n{e}")
