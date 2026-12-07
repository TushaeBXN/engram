#!/usr/bin/env python3
"""
repro_runner.py — Run a reproduction script inside a sandboxed copy of the repo.

Creates a temporary copy of the repo (strips .git, skips secrets and large
binaries), executes the repro script with a timeout, and returns structured
JSON reporting whether the finding was reproduced.

Usage:
  python3 repro_runner.py \
    --repo-root /path/to/repo \
    --finding-id A-001 \
    --repro-script /tmp/repro_A001.py \
    --out /tmp/repro_results.json

Output JSON:
  {
    "finding_id": "A-001",
    "reproduced": true,
    "exit_code": 0,
    "output": "REPRODUCED: path traversal confirmed\n",
    "error": "",
    "sandbox": "/tmp/hsec_sandbox_abc123/",
    "elapsed_seconds": 1.4
  }

The repro script receives the sandbox root as the environment variable
HSEC_SANDBOX_ROOT and also as the first positional argument when the script
inspects sys.argv.

IMPORTANT: Never run this as root. Reproductions execute arbitrary code.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_TIMEOUT = 30  # seconds

# File/directory names that suggest secrets — skip during sandbox copy
SECRET_PATTERNS = {
    ".env", ".env.local", ".env.production", ".env.staging",
    "credentials.json", "service_account.json", "auth.json",
    ".netrc", ".aws", ".ssh", "secrets.yaml", "secrets.json",
    "private_key.pem", "id_rsa", "id_ed25519",
}

# Binary-ish extensions to skip (saves time, not needed for most reproductions)
SKIP_EXTENSIONS = {
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".bin",
    ".jpg", ".jpeg", ".png", ".gif", ".ico", ".svg",
    ".mp3", ".mp4", ".mov", ".avi",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z",
    ".pdf", ".docx", ".xlsx", ".pptx",
    ".db", ".sqlite", ".sqlite3",
}

MAX_COPY_SIZE = 5 * 1024 * 1024  # 5 MB per file


def _should_skip(path: Path) -> bool:
    name = path.name.lower()
    if name in SECRET_PATTERNS:
        return True
    if path.suffix.lower() in SKIP_EXTENSIONS:
        return True
    try:
        if path.stat().st_size > MAX_COPY_SIZE:
            return True
    except OSError:
        return True
    return False


def _should_skip_dir(dirname: str) -> bool:
    if dirname.startswith("."):
        return True
    skip_dirs = {
        ".git", "node_modules", "__pycache__", ".venv", "venv", "env",
        "dist", "build", ".next", ".nuxt", ".cache", ".eggs",
        ".terraform",
    }
    return dirname in skip_dirs


def create_sandbox(repo_root: Path, sandbox_dir: Path) -> int:
    """Copy repo to sandbox, skipping .git, secrets and large binaries. Returns file count."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if not _should_skip_dir(d)]
        rel_dir = Path(dirpath).relative_to(repo_root)
        target_dir = sandbox_dir / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        for fname in filenames:
            src = Path(dirpath) / fname
            if _should_skip(src):
                continue
            dst = target_dir / fname
            try:
                shutil.copy2(src, dst)
                count += 1
            except (OSError, shutil.Error):
                pass
    return count


def run_repro(
    sandbox_dir: Path,
    repro_script: Path,
    finding_id: str,
    timeout: int,
) -> dict:
    env = os.environ.copy()
    env["HSEC_SANDBOX_ROOT"] = str(sandbox_dir)
    env["HSEC_FINDING_ID"] = finding_id
    # Avoid leaking real API keys into the sandbox environment
    for key in list(env.keys()):
        lower = key.lower()
        if any(x in lower for x in ("key", "token", "secret", "password", "passwd", "cred")):
            env.pop(key, None)

    start = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(repro_script), str(sandbox_dir)],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(sandbox_dir),
        )
        elapsed = time.monotonic() - start
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

        # A repro is "reproduced" if it exits 0 AND its stdout contains
        # a REPRODUCED marker, OR if it exits non-zero with an assertion
        # error indicating the vulnerable path was reached.
        reproduced = False
        if proc.returncode == 0 and "REPRODUCED" in stdout.upper():
            reproduced = True
        elif proc.returncode != 0 and "AssertionError" not in stderr:
            # Non-assertion non-zero exit may still indicate unexpected
            # behaviour; leave reproduced=False, the agent interprets.
            pass

        return {
            "finding_id": finding_id,
            "reproduced": reproduced,
            "exit_code": proc.returncode,
            "output": stdout[:4096],
            "error": stderr[:2048],
            "sandbox": str(sandbox_dir),
            "elapsed_seconds": round(elapsed, 2),
        }

    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - start
        return {
            "finding_id": finding_id,
            "reproduced": False,
            "exit_code": -1,
            "output": "",
            "error": f"Timed out after {timeout}s",
            "sandbox": str(sandbox_dir),
            "elapsed_seconds": round(elapsed, 2),
        }
    except Exception as exc:
        elapsed = time.monotonic() - start
        return {
            "finding_id": finding_id,
            "reproduced": False,
            "exit_code": -2,
            "output": "",
            "error": str(exc),
            "sandbox": str(sandbox_dir),
            "elapsed_seconds": round(elapsed, 2),
        }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run a repro script inside a sandboxed copy of the repo."
    )
    parser.add_argument("--repo-root", default=".", help="Source repo root")
    parser.add_argument(
        "--finding-id", required=True, help="Finding ID (e.g. A-001)"
    )
    parser.add_argument(
        "--repro-script", required=True, help="Path to the reproduction Python script"
    )
    parser.add_argument("--out", default="-", help="Output JSON file (- for stdout)")
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Execution timeout in seconds (default {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--keep-sandbox",
        action="store_true",
        help="Do not delete the sandbox after the run (useful for debugging)",
    )
    args = parser.parse_args()

    if os.getuid() == 0:
        print(
            "WARNING: Running repro_runner.py as root is strongly discouraged.",
            file=sys.stderr,
        )

    repo_root = Path(args.repo_root).resolve()
    if not repo_root.is_dir():
        sys.exit(f"ERROR: repo root not found: {repo_root}")

    repro_script = Path(args.repro_script).resolve()
    if not repro_script.exists():
        sys.exit(f"ERROR: repro script not found: {repro_script}")

    # Create sandbox
    sandbox_base = tempfile.mkdtemp(prefix="hsec_sandbox_")
    sandbox_dir = Path(sandbox_base)

    print(f"Creating sandbox at {sandbox_dir} ...", file=sys.stderr)
    file_count = create_sandbox(repo_root, sandbox_dir)
    print(f"  Copied {file_count} files.", file=sys.stderr)

    result = run_repro(sandbox_dir, repro_script, args.finding_id, args.timeout)

    if not args.keep_sandbox:
        try:
            shutil.rmtree(sandbox_base, ignore_errors=True)
            result["sandbox"] = "(cleaned up)"
        except Exception:
            pass
    else:
        print(f"Sandbox kept at: {sandbox_dir}", file=sys.stderr)

    out_json = json.dumps(result, indent=2)
    if args.out == "-":
        print(out_json)
    else:
        Path(args.out).write_text(out_json, encoding="utf-8")
        status = "REPRODUCED" if result["reproduced"] else "NOT reproduced"
        print(
            f"Repro result for {args.finding_id}: {status} "
            f"(exit {result['exit_code']}, {result['elapsed_seconds']}s)",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
