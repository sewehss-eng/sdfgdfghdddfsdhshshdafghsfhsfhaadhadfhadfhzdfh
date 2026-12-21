import os
import runpy
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    if not Path("data/mesh-session.json").exists():
        result = subprocess.run([sys.executable, "-m", "mesh_bot", "connect"], check=False)
        if result.returncode:
            raise SystemExit(result.returncode)
    sys.argv[1:] = ["run"]
    runpy.run_module("mesh_bot", run_name="__main__")
