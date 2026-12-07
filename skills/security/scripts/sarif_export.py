#!/usr/bin/env python3
"""
sarif_export.py — Convert Hermes Security findings JSON to SARIF 2.1.0.

Compatible with GitHub Code Scanning, VS Code SARIF Viewer, Semgrep,
and any OASIS SARIF 2.1.0 consumer.

Usage:
  python3 sarif_export.py --findings findings.json --repo-root . --out results.sarif
  python3 sarif_export.py --findings findings.json --out -   # stdout

Input JSON schema (array of finding objects):
  {
    "id":               "A-001",
    "track":            "injection",
    "rule":             "command-injection",
    "severity":         "critical|high|medium|low|info",
    "file":             "src/runner.py",          # repo-relative path
    "line_start":       42,
    "line_end":         44,                        # optional, defaults to line_start
    "snippet":          "os.system(f'ls {d}')",   # optional
    "message":          "User-controlled value flows to os.system...",
    "attacker_controlled": true,
    "exploit_path":     "POST /run → user_dir → os.system()",
    "confidence":       "high|medium|low",
    "verdict":          "confirmed|plausible|ruled_out",
    "ruled_out_reason": null,
    "affected_locations": []                       # optional extra locations
  }
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

TOOL_NAME = "Hermes Security"
TOOL_URI = "https://github.com/TushaeBXN/anthos-agent"
SCHEMA_URI = (
    "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/"
    "Schemata/sarif-schema-2.1.0.json"
)

# Map our severity to SARIF levels
SEVERITY_TO_LEVEL: dict[str, str] = {
    "critical": "error",
    "high": "error",
    "medium": "warning",
    "low": "note",
    "info": "none",
}

# Map track → rule description
TRACK_DESCRIPTIONS: dict[str, str] = {
    "injection":      "Injection vulnerabilities (command, SQL, path traversal, template)",
    "authn-authz":    "Authentication and authorisation flaws",
    "sensitive-data": "Sensitive data exposure and weak cryptography",
    "unsafe-ops":     "Unsafe operations, deserialisation, and SSRF",
    "web-api":        "Web and API surface vulnerabilities",
}

# Common rule metadata by rule id prefix
RULE_HELP_URIS: dict[str, str] = {
    "command-injection":    "https://owasp.org/www-community/attacks/Command_Injection",
    "sql-injection":        "https://owasp.org/www-community/attacks/SQL_Injection",
    "path-traversal":       "https://owasp.org/www-community/attacks/Path_Traversal",
    "template-injection":   "https://owasp.org/www-community/attacks/Server_Side_Template_Injection",
    "broken-auth":          "https://owasp.org/www-project-top-ten/2017/A2_2017-Broken_Authentication",
    "idor":                 "https://owasp.org/www-project-web-security-testing-guide/latest/4-Web_Application_Security_Testing/05-Authorization_Testing/04-Testing_for_Insecure_Direct_Object_References",
    "hardcoded-secret":     "https://owasp.org/www-project-top-ten/2017/A3_2017-Sensitive_Data_Exposure",
    "hardcoded-api-key":    "https://owasp.org/www-project-top-ten/2017/A3_2017-Sensitive_Data_Exposure",
    "insecure-crypto":      "https://owasp.org/www-project-top-ten/2017/A3_2017-Sensitive_Data_Exposure",
    "unsafe-deserialise":   "https://owasp.org/www-project-top-ten/2017/A8_2017-Insecure_Deserialization",
    "ssrf":                 "https://owasp.org/www-community/attacks/Server_Side_Request_Forgery",
    "xxe":                  "https://owasp.org/www-community/vulnerabilities/XML_External_Entity_(XXE)_Processing",
    "xss":                  "https://owasp.org/www-community/attacks/xss/",
    "csrf":                 "https://owasp.org/www-community/attacks/csrf",
    "open-redirect":        "https://owasp.org/www-community/attacks/Unvalidated_Redirects_and_Forwards_Cheat_Sheet",
    "missing-auth-check":   "https://owasp.org/www-project-top-ten/2017/A5_2017-Broken_Access_Control",
}


def _file_uri(repo_root: Path, rel_path: str) -> str:
    """Convert a repo-relative path to a URI string."""
    abs_path = (repo_root / rel_path).resolve()
    # Use a relative URI so the SARIF is portable across machines
    return rel_path.replace("\\", "/")


def _make_rule(rule_id: str, track: str) -> dict:
    help_uri = None
    for prefix, uri in RULE_HELP_URIS.items():
        if rule_id.startswith(prefix):
            help_uri = uri
            break

    rule: dict = {
        "id": rule_id,
        "name": rule_id.replace("-", " ").title().replace(" ", ""),
        "shortDescription": {"text": f"{rule_id} ({track})"},
        "fullDescription": {
            "text": TRACK_DESCRIPTIONS.get(track, f"Security finding in track: {track}")
        },
        "properties": {"tags": [track, "security"]},
    }
    if help_uri:
        rule["helpUri"] = help_uri
    return rule


def _make_location(repo_root: Path, finding: dict, loc_override: dict | None = None) -> dict:
    src = loc_override or finding
    file_path = src.get("file", finding.get("file", "unknown"))
    line_start = int(src.get("line_start", finding.get("line_start", 1)))
    line_end = int(src.get("line_end", finding.get("line_end", line_start)))

    location: dict = {
        "physicalLocation": {
            "artifactLocation": {
                "uri": _file_uri(repo_root, file_path),
                "uriBaseId": "%SRCROOT%",
            },
            "region": {
                "startLine": line_start,
                "endLine": line_end,
            },
        }
    }

    snippet = src.get("snippet") or finding.get("snippet")
    if snippet:
        location["physicalLocation"]["region"]["snippet"] = {"text": snippet}

    return location


def build_sarif(
    findings: list[dict],
    repo_root: Path,
    tool_version: str,
) -> dict:
    # Collect unique rules
    rules_seen: dict[str, dict] = {}
    for f in findings:
        rule_id = f.get("rule", "unknown-rule")
        track = f.get("track", "unknown")
        if rule_id not in rules_seen:
            rules_seen[rule_id] = _make_rule(rule_id, track)

    results = []
    for f in findings:
        verdict = f.get("verdict", "candidate")
        # Only include confirmed/plausible in main results;
        # ruled-out land as suppressed findings
        suppressed = verdict == "ruled_out"

        rule_id = f.get("rule", "unknown-rule")
        level = SEVERITY_TO_LEVEL.get(f.get("severity", "medium"), "warning")

        message_parts = [f.get("message", "Security finding detected.")]
        if f.get("exploit_path"):
            message_parts.append(f"Attack path: {f['exploit_path']}")
        if f.get("ruled_out_reason"):
            message_parts.append(f"Ruled out: {f['ruled_out_reason']}")
        message_text = " ".join(message_parts)

        locations = [_make_location(repo_root, f)]

        # Additional affected locations
        for extra in f.get("affected_locations", []):
            locations.append(_make_location(repo_root, f, extra))

        result: dict = {
            "ruleId": rule_id,
            "level": level,
            "message": {"text": message_text},
            "locations": locations,
            "properties": {
                "id": f.get("id", ""),
                "track": f.get("track", ""),
                "confidence": f.get("confidence", ""),
                "verdict": verdict,
                "attacker_controlled": f.get("attacker_controlled", False),
            },
        }

        if suppressed:
            result["suppressions"] = [
                {
                    "kind": "inSource",
                    "justification": f.get("ruled_out_reason", "Ruled out by analysis"),
                }
            ]

        results.append(result)

    sarif: dict = {
        "version": "2.1.0",
        "$schema": SCHEMA_URI,
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": TOOL_NAME,
                        "version": tool_version,
                        "informationUri": TOOL_URI,
                        "rules": list(rules_seen.values()),
                    }
                },
                "originalUriBaseIds": {
                    "%SRCROOT%": {"uri": repo_root.as_uri() + "/"}
                },
                "results": results,
                "invocations": [
                    {
                        "executionSuccessful": True,
                        "endTimeUtc": datetime.now(timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    }
                ],
            }
        ],
    }
    return sarif


def print_summary(findings: list[dict], out_path: str) -> None:
    confirmed = [f for f in findings if f.get("verdict") == "confirmed"]
    plausible = [f for f in findings if f.get("verdict") == "plausible"]
    ruled_out = [f for f in findings if f.get("verdict") == "ruled_out"]

    sev_counts: dict[str, int] = {}
    for f in confirmed + plausible:
        sev = f.get("severity", "unknown")
        sev_counts[sev] = sev_counts.get(sev, 0) + 1

    print(f"\nSARIF written to: {out_path}", file=sys.stderr)
    print(
        f"  {len(confirmed)} confirmed  |  {len(plausible)} plausible  |  {len(ruled_out)} ruled out",
        file=sys.stderr,
    )
    for sev in ("critical", "high", "medium", "low", "info"):
        n = sev_counts.get(sev, 0)
        if n:
            print(f"  [{sev.upper():8}] {n}", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Hermes Security findings JSON to SARIF 2.1.0."
    )
    parser.add_argument(
        "--findings", required=True, help="Path to findings JSON array file"
    )
    parser.add_argument(
        "--repo-root", default=".", help="Repo root for URI resolution"
    )
    parser.add_argument(
        "--tool-version", default="1.0.0", help="Tool version string"
    )
    parser.add_argument(
        "--out", default="results.sarif", help="Output SARIF file (- for stdout)"
    )
    args = parser.parse_args()

    findings_path = Path(args.findings)
    if not findings_path.exists():
        sys.exit(f"ERROR: findings file not found: {findings_path}")

    findings = json.loads(findings_path.read_text(encoding="utf-8"))
    if not isinstance(findings, list):
        sys.exit("ERROR: findings JSON must be a top-level array")

    repo_root = Path(args.repo_root).resolve()

    sarif = build_sarif(findings, repo_root, args.tool_version)
    sarif_json = json.dumps(sarif, indent=2)

    if args.out == "-":
        print(sarif_json)
    else:
        Path(args.out).write_text(sarif_json, encoding="utf-8")
        print_summary(findings, args.out)


if __name__ == "__main__":
    main()
