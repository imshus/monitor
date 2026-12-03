"""Local test run only. Loads local-test.env, then .env (non-empty values in .env win), then starts app.py.
Usage: .venv\\Scripts\\python.exe run_local.py    Never use this on the server."""
import os, runpy


def load(path, override):
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8-sig"):
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            key, value = (part.strip() for part in line.split("=", 1))
            if value and (override or key not in os.environ):
                os.environ[key] = value


os.chdir(os.path.dirname(os.path.abspath(__file__)))
load("local-test.env", override=False)
load(".env", override=True)
runpy.run_path("app.py", run_name="__main__")
