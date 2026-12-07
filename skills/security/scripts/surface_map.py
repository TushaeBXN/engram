#!/usr/bin/env python3
"""
surface_map.py — Attack surface mapper for Hermes Security skill.

Crawls a source tree and emits a JSON map of:
  - entry_points: HTTP routes, CLI args, env reads, file path args, socket listeners
  - sinks: shell exec, eval/exec, DB queries, file writes, deserialisation, outbound HTTP
  - trust_boundaries: validators, auth decorators, sanitisation helpers
  - languages: detected languages and representative file paths
  - stats: file/SLOC/entry/sink/boundary counts

Usage:
  python3 surface_map.py --root /path/to/repo --out surface.json
  python3 surface_map.py --root . --exclude "node_modules,.venv,dist" --out /tmp/s.json
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Pattern banks  (file extension → list of (category, label, regex))
# ---------------------------------------------------------------------------

PATTERNS: dict[str, list[tuple[str, str, str]]] = {
    "entry": [
        # HTTP route decorators / handler registrations
        ("http_route",    "flask-route",        r"""@\w+\.route\s*\("""),
        ("http_route",    "fastapi-route",       r"""@(?:app|router)\.(get|post|put|patch|delete|head|options)\s*\("""),
        ("http_route",    "django-path",         r"""\bpath\s*\(|re_path\s*\("""),
        ("http_route",    "express-route",       r"""(?:app|router)\.(get|post|put|delete|patch|use)\s*\("""),
        ("http_route",    "gin-route",           r"""(?:r|router|g)\.(GET|POST|PUT|DELETE|PATCH)\s*\("""),
        ("http_route",    "rails-route",         r"""\b(?:get|post|put|patch|delete)\s+['"/]"""),
        # CLI
        ("cli_arg",       "argparse",            r"""\badd_argument\s*\("""),
        ("cli_arg",       "click-argument",      r"""@click\.(argument|option)\s*\("""),
        ("cli_arg",       "cobra-command",       r"""\.StringVar\(|\.IntVar\(|\.BoolVar\("""),
        # Environment variables
        ("env_read",      "os-getenv",           r"""\bos\.(?:getenv|environ(?:\.get)?)\s*\("""),
        ("env_read",      "process-env",         r"""\bprocess\.env\."""),
        ("env_read",      "dotenv-access",       r"""\bconfig\(|load_dotenv\("""),
        # File path arguments (potential traversal sources)
        ("file_arg",      "open-with-var",       r"""\bopen\s*\([^"'][^)]*\)"""),
        ("file_arg",      "send-file",           r"""\bsend_file\s*\(|send_from_directory\s*\("""),
        # Socket / IPC listeners
        ("socket",        "socket-bind",         r"""\bsocket\(\)|\.bind\s*\("""),
        ("socket",        "websocket-handler",   r"""@websocket\.|WebSocket\("""),
    ],
    "sink": [
        # Shell execution
        ("shell_exec",    "os-system",           r"""\bos\.system\s*\("""),
        ("shell_exec",    "subprocess-shell",    r"""\bsubprocess\.\w+\s*\([^)]*shell\s*=\s*True"""),
        ("shell_exec",    "popen",               r"""\bos\.popen\s*\(|\bpopen\s*\("""),
        ("shell_exec",    "exec-call",           r"""\bexecSync\s*\(|\bspawnSync\s*\(|\bchild_process"""),
        ("shell_exec",    "backtick",            r"""`[^`]{3,}`"""),  # shell backticks in Ruby/Go templates
        # eval / exec
        ("eval_exec",     "python-eval",         r"""\beval\s*\("""),
        ("eval_exec",     "python-exec",         r"""\bexec\s*\("""),
        ("eval_exec",     "js-eval",             r"""\beval\s*\("""),
        ("eval_exec",     "js-function-ctor",    r"""\bnew\s+Function\s*\("""),
        # Database queries
        ("db_query",      "execute-fstring",     r"""\.execute\s*\(\s*f['"]|\.execute\s*\(\s*['"]\s*.*%\s"""),
        ("db_query",      "raw-sql",             r"""\.raw\s*\(|cursor\.execute\s*\("""),
        ("db_query",      "query-format",        r"""(?:SELECT|INSERT|UPDATE|DELETE).*\.format\s*\("""),
        # Path operations
        ("path_op",       "path-join-var",       r"""\bos\.path\.join\s*\([^"'][^)]*\)"""),
        ("path_op",       "path-open-var",       r"""\bopen\s*\([^"'][^)]*,\s*['"]"""),
        ("path_op",       "fs-readfile",         r"""\bfs\.\(?readFile|readFileSync\b"""),
        # Deserialisation
        ("deserialise",   "pickle-loads",        r"""\bpickle\.loads?\s*\("""),
        ("deserialise",   "yaml-load",           r"""\byaml\.load\s*\((?!.*Loader\s*=\s*yaml\.SafeLoader)"""),
        ("deserialise",   "marshal-loads",       r"""\bmarshal\.loads?\s*\("""),
        ("deserialise",   "jsonpickle",          r"""\bjsonpickle\.decode\s*\("""),
        # Outbound HTTP (SSRF sources)
        ("outbound_http", "requests-get",        r"""\brequests\.(get|post|put|delete|head)\s*\("""),
        ("outbound_http", "urllib-open",         r"""\burllib\.request\.urlopen\s*\("""),
        ("outbound_http", "fetch-call",          r"""\bfetch\s*\("""),
        ("outbound_http", "axios-call",          r"""\baxios\.(get|post|put|delete)\s*\("""),
        # Template rendering
        ("template",      "render-string",       r"""\brender_template_string\s*\("""),
        ("template",      "jinja-from-string",   r"""\bEnvironment\s*\(\)\.from_string\s*\(|Template\s*\(\s*[^'"]{3}"""),
    ],
    "trust_boundary": [
        ("validator",     "marshmallow",         r"""\bSchema\s*\(\)|fields\.\w+\s*\("""),
        ("validator",     "pydantic",            r"""\bBaseModel\b|Field\s*\("""),
        ("validator",     "wtforms",             r"""\bwtforms\b|validators\.\w+"""),
        ("validator",     "joi-schema",          r"""\bJoi\.\w+\("""),
        ("validator",     "zod-schema",          r"""\bz\.\w+\(|\.parse\s*\("""),
        ("auth_check",    "login-required",      r"""@login_required|@auth\.login_required"""),
        ("auth_check",    "permission-check",    r"""@permission_required|has_permission\s*\("""),
        ("auth_check",    "jwt-verify",          r"""\bjwt\.verify\s*\(|decode_jwt\s*\("""),
        ("auth_check",    "passport-auth",       r"""\bpassport\.authenticate\s*\("""),
        ("sanitiser",     "escape-html",         r"""\bescape\s*\(|\bmarkupsafe\b|bleach\.clean\s*\("""),
        ("sanitiser",     "parameterised-query", r"""execute\s*\(\s*['"][^'"]*\?|execute\s*\(\s*['"][^'"]*\%s"""),
        ("sanitiser",     "subprocess-list",     r"""\bsubprocess\.\w+\s*\(\s*\["""),
        ("sanitiser",     "shlex-quote",         r"""\bshlex\.quote\s*\(|\bshlex\.split\s*\("""),
    ],
}

# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------

EXT_LANG: dict[str, str] = {
    ".py": "python", ".pyw": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".rb": "ruby", ".rake": "ruby",
    ".go": "go",
    ".java": "java", ".kt": "kotlin",
    ".php": "php",
    ".cs": "csharp",
    ".rs": "rust",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".sh": "shell", ".bash": "shell",
    ".yaml": "yaml", ".yml": "yaml",
    ".json": "json",
    ".tf": "terraform", ".hcl": "terraform",
    ".env": "dotenv",
}

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "env",
    "dist", "build", ".next", ".nuxt", ".cache", ".tox", ".eggs",
    ".mypy_cache", ".pytest_cache", "coverage", "vendor", "third_party",
    ".terraform", "site-packages",
}

MAX_FILE_SIZE = 512 * 1024  # 512 KB


# ---------------------------------------------------------------------------
# Core scanner
# ---------------------------------------------------------------------------

def scan_file(
    path: Path,
    root: Path,
    compiled_patterns: dict[str, list[tuple[str, str, re.Pattern[str]]]],
) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {
        "entry": [], "sink": [], "trust_boundary": []
    }
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, PermissionError):
        return result

    lines = text.splitlines()
    rel = str(path.relative_to(root))

    for group, pats in compiled_patterns.items():
        for category, label, pat in pats:
            for m in pat.finditer(text):
                lineno = text[: m.start()].count("\n") + 1
                snippet = lines[lineno - 1].strip()[:200] if lineno <= len(lines) else ""
                result[group].append({
                    "category": category,
                    "label": label,
                    "file": rel,
                    "line": lineno,
                    "snippet": snippet,
                })
    return result


def compile_patterns(
    extra_exclude: set[str],
) -> dict[str, list[tuple[str, str, re.Pattern[str]]]]:
    compiled: dict[str, list[tuple[str, str, re.Pattern[str]]]] = {}
    for group, pats in PATTERNS.items():
        compiled[group] = [
            (cat, lbl, re.compile(rx, re.IGNORECASE | re.MULTILINE))
            for cat, lbl, rx in pats
        ]
    return compiled


def crawl(
    root: Path,
    exclude_dirs: set[str],
    compiled_patterns: dict[str, list[tuple[str, str, re.Pattern[str]]]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, int],
    dict[str, list[str]],
    int,
]:
    entries: list[dict[str, Any]] = []
    sinks: list[dict[str, Any]] = []
    boundaries: list[dict[str, Any]] = []
    lang_counts: dict[str, int] = {}
    lang_files: dict[str, list[str]] = {}
    total_files = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in exclude_dirs and not d.startswith(".")
        ]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            ext = fpath.suffix.lower()
            lang = EXT_LANG.get(ext)
            if lang is None:
                continue
            if fpath.stat().st_size > MAX_FILE_SIZE:
                continue
            total_files += 1
            lang_counts[lang] = lang_counts.get(lang, 0) + 1
            lang_files.setdefault(lang, [])
            rel = str(fpath.relative_to(root))
            if len(lang_files[lang]) < 10:
                lang_files[lang].append(rel)

            found = scan_file(fpath, root, compiled_patterns)
            entries.extend(found["entry"])
            sinks.extend(found["sink"])
            boundaries.extend(found["trust_boundary"])

    return entries, sinks, boundaries, lang_counts, lang_files, total_files


# ---------------------------------------------------------------------------
# Deduplication helpers
# ---------------------------------------------------------------------------

def deduplicate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, ...]] = set()
    out = []
    for item in items:
        key = (item["category"], item["file"], str(item["line"]))
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Map the attack surface of a source tree."
    )
    parser.add_argument("--root", default=".", help="Repo root directory")
    parser.add_argument("--out", default="-", help="Output JSON file (- for stdout)")
    parser.add_argument(
        "--exclude",
        default="",
        help="Comma-separated additional directory names to skip",
    )
    args = parser.parse_args()

    root = Path(args.root).resolve()
    if not root.is_dir():
        sys.exit(f"ERROR: {root} is not a directory")

    extra_exclude = set(x.strip() for x in args.exclude.split(",") if x.strip())
    exclude_dirs = SKIP_DIRS | extra_exclude

    compiled = compile_patterns(extra_exclude)
    entries, sinks, boundaries, lang_counts, lang_files, total_files = crawl(
        root, exclude_dirs, compiled
    )

    entries = deduplicate(entries)
    sinks = deduplicate(sinks)
    boundaries = deduplicate(boundaries)

    result = {
        "root": str(root),
        "entry_points": entries,
        "sinks": sinks,
        "trust_boundaries": boundaries,
        "languages": {
            lang: {"file_count": cnt, "sample_files": lang_files.get(lang, [])}
            for lang, cnt in sorted(lang_counts.items(), key=lambda x: -x[1])
        },
        "stats": {
            "scanned_files": total_files,
            "entry_points": len(entries),
            "sinks": len(sinks),
            "trust_boundaries": len(boundaries),
        },
    }

    out_json = json.dumps(result, indent=2)
    if args.out == "-":
        print(out_json)
    else:
        Path(args.out).write_text(out_json, encoding="utf-8")
        print(f"Surface map written to {args.out}", file=sys.stderr)
        print(
            f"  {result['stats']['scanned_files']} files  |  "
            f"{result['stats']['entry_points']} entry points  |  "
            f"{result['stats']['sinks']} sinks  |  "
            f"{result['stats']['trust_boundaries']} trust boundaries",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
