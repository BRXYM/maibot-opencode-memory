"""Install into a clean checkout of the supported MaiBot revision."""
from argparse import ArgumentParser
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys


def install(host, python):
    repo = Path(__file__).resolve().parent
    patch = str(repo / "maibot-1.4.9.patch")
    def git(*args):
        return subprocess.check_output(["git", "-C", str(host), *args], text=True).strip()
    if git("rev-parse", "HEAD") != "8bcdd666dc6e490b41cadf0dd31532882bdea623":
        raise SystemExit("Expected MaiBot v1.4.9 (8bcdd666d)")
    dest = host / "plugins" / "maibot-memory-weave"
    if dest.exists():
        raise SystemExit(f"Plugin already exists: {dest}")
    git("apply", "--check", patch)
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        raise SystemExit("Install Node.js with npm first")
    with tempfile.TemporaryDirectory(dir=host, prefix=".memory-install-") as tmp:
        staged = Path(tmp) / "plugin"
        shutil.copytree(repo / "plugin", staged, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=staged / "opencode-planner", check=True)
        uv = shutil.which("uv")
        pip = [uv, "pip", "install", "--python", python] if uv else [python, "-m", "pip", "install"]
        subprocess.run(pip + ["-r", str(staged / "requirements.txt")], check=True)
        git("apply", patch)
        try:
            staged.rename(dest)
        except OSError:
            git("apply", "-R", patch)
            raise
    config = host / "config"
    config.mkdir(exist_ok=True)
    (config / "grounded_qq_memory.enabled").touch()
    print("Installed. Start MaiBot normally.")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("host", type=Path)
    parser.add_argument("--python", default=sys.executable, help="MaiBot runtime Python")
    args = parser.parse_args()
    install(args.host.resolve(), args.python)

