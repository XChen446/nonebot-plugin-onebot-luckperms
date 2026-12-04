"""Build and smoke-test a wheel in a fresh venv, outside source import paths.

Dependency installation may use the package index. The smoke itself is offline
and denies network/process startup. No user runtime credentials are forwarded.
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import venv


def run(command, *, cwd, env=None):
    subprocess.run([str(part) for part in command], cwd=cwd, env=env, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, help="test an existing wheel instead of building")
    parser.add_argument("--pydantic", help="optional assertion in lock mode; defaults to Pydantic 2 only in unlocked development mode")
    parser.add_argument("--lock", type=Path, help="CI hash-locked requirements; install before wheel without re-resolution")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    lock = args.lock.resolve() if args.lock else None
    if lock is not None and not lock.is_file():
        parser.error("--lock must name an existing requirements file")
    cache_root = Path("D:/.cache/oblp-tests") if os.name == "nt" else Path.home() / ".cache" / "oblp-tests"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="oblp-installed-", dir=cache_root) as directory:
        temporary = Path(directory)
        wheel = args.wheel.resolve() if args.wheel else None
        if wheel is None:
            artifacts = temporary / "dist"
            # Build from a clean snapshot: setuptools must not reuse stale
            # build/lib or race other agents' builds in the shared checkout.
            source = temporary / "source"
            ignored = shutil.ignore_patterns(
                ".git", ".venv", "venv", "build", "dist", "target", "*.egg-info",
                "__pycache__", ".pytest_cache", ".idea", ".env", ".env.*",
            )
            def ignore_source(directory, names):
                # Public sample configuration belongs in the source snapshot;
                # actual .env files remain excluded to avoid copying credentials.
                return set(ignored(directory, names)) - {".env.example"}
            shutil.copytree(root, source, ignore=ignore_source)
            build_command = [sys.executable, "-I", "-m", "build", "--wheel", "--outdir", artifacts]
            if lock is not None:
                build_command.append("--no-isolation")
            run(build_command, cwd=source)
            wheels = list(artifacts.glob("*.whl"))
            assert len(wheels) == 1, "build must produce exactly one wheel"
            wheel = wheels[0]
        assert wheel.is_file() and wheel.suffix == ".whl", "wheel must exist"
        environment = temporary / "venv"
        venv.EnvBuilder(with_pip=True).create(environment)
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if lock is not None:
            run([python, "-m", "pip", "install", "--require-hashes", "--only-binary=:all:", "-r", lock], cwd=temporary)
            run([python, "-m", "pip", "install", "--no-deps", wheel], cwd=temporary)
            run([python, "-m", "pip", "check"], cwd=temporary)
            if args.pydantic is not None:
                run([python, "-c", "import pydantic; from packaging.requirements import Requirement; "
                     "import sys; assert pydantic.__version__ in Requirement(sys.argv[1]).specifier", args.pydantic], cwd=temporary)
        else:
            run([python, "-m", "pip", "install", wheel, args.pydantic or "pydantic>=2,<3"], cwd=temporary)
        checks = temporary / "checks"
        checks.mkdir()
        script = checks / "package_smoke.py"
        shutil.copyfile(root / "tests" / "package_smoke.py", script)
        empty_cwd = temporary / "empty"
        empty_cwd.mkdir()
        # Explicit allowlist: no .env, PYTHONPATH, OBLP_*, tokens or user secrets.
        child_env = {key: value for key, value in os.environ.items() if key.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL",
        }}
        child_env.update({"HOME": str(temporary), "USERPROFILE": str(temporary),
                          "XDG_DATA_HOME": str(temporary / "data"),
                          "XDG_CACHE_HOME": str(temporary / "cache"),
                          "XDG_CONFIG_HOME": str(temporary / "config")})
        run([python, "-I", script], cwd=empty_cwd, env=child_env)


if __name__ == "__main__":
    main()
