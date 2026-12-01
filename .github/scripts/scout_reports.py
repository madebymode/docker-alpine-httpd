"""Structured Scout reports shared by the availability and publication gates."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs, unquote
from urllib.request import urlopen


@dataclass(frozen=True)
class Finding:
    cve: str
    package: str
    version: str
    fixed: str
    distro: str = ""
    origin: str = ""

    @property
    def identity(self) -> tuple[str, str]:
        # Versions change during upgrades; package identity must not.
        return self.cve, self.package


@cache
def alpine_secfixes(branch: str, repository: str) -> tuple[set[tuple[str, str, str]], str]:
    url = f"https://secdb.alpinelinux.org/{branch}/{repository}.json"
    try:
        with urlopen(url, timeout=10) as response:
            document = json.load(response)
        if document["distroversion"] != branch or document["reponame"] != repository:
            raise ValueError("unexpected Alpine branch or repository")
        fixes = set()
        for entry in document["packages"]:
            package = entry["pkg"]
            for version, advisories in package["secfixes"].items():
                if not isinstance(advisories, list):
                    raise ValueError("invalid Alpine advisory list")
                if version != "0":
                    fixes.update((package["name"], version, advisory) for advisory in advisories)
        return fixes, ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return set(), f"Could not read {url}: {exc}"


def reconcile_alpine_findings(findings: set[Finding], log: Path) -> set[Finding]:
    remaining = set(findings)
    notes = set()
    for finding in findings:
        branch = re.fullmatch(r"alpine-(\d+\.\d+)(?:\.\d+)?", finding.distro)
        if not branch or not finding.package.startswith("pkg:apk/alpine/") or not finding.origin:
            continue
        # SecDB keys fixes by source package. Require an exact vendor-listed
        # fixed revision so an unverified version never clears a Scout finding.
        key = (finding.origin, finding.version, finding.cve)
        branch_name = f"v{branch[1]}"
        for repository in ("main", "community"):
            fixes, error = alpine_secfixes(branch_name, repository)
            if error:
                notes.add(error)
            if key in fixes:
                remaining.remove(finding)
                notes.add(f"Alpine SecDB {branch_name}/{repository} lists {finding.cve} as fixed in "
                          f"{finding.origin}@{finding.version} ({finding.package}).")
                break
    if notes:
        with log.open("a") as out:
            out.write("\n" + "\n".join(sorted(notes)) + "\n")
    return remaining


def read_findings(path: Path) -> set[Finding]:
    document = json.loads(path.read_text())
    if document.get("version") != "2.1.0" or not document.get("runs"):
        raise ValueError(f"Invalid Scout SARIF report: {path}")
    findings = set()
    for run in document["runs"]:
        rules = run["tool"]["driver"]["rules"]
        for result in run["results"]:
            rule = rules[result["ruleIndex"]]
            if rule["id"] != result["ruleId"]:
                raise ValueError(f"Mismatched SARIF rule: {path}")
            properties = rule["properties"]
            purls = properties["purls"]
            if not purls:
                raise ValueError(f"Missing package identity: {path}")
            for purl in purls:
                coordinate, _, query = purl.partition("?")
                package, separator, version = coordinate.rpartition("@")
                if not separator or not package.startswith("pkg:"):
                    raise ValueError(f"Invalid package URL: {purl}")
                qualifiers = parse_qs(query, keep_blank_values=True)
                distro = qualifiers.get("distro", [])
                package = unquote(package)
                origin = qualifiers.get("upstream", [package.rsplit("/", 1)[-1]])
                findings.add(Finding(rule["id"], package, unquote(version),
                                     properties.get("fixed_version", ""),
                                     distro[0] if len(distro) == 1 else "",
                                     origin[0] if len(origin) == 1 else ""))
    return findings


def scan(reference: str, platform: str, report: Path, *, only_fixed: bool = False) -> set[Finding]:
    command = [
        "docker", "scout", "cves", reference if reference.startswith("oci-dir://") else f"registry://{reference}",
        "--platform", platform, "--only-severity", "high,critical",
        # Attached VEX statements can differ between otherwise identical images.
        # Compare package findings consistently, without author-based suppressions.
        "--vex-author", "^$",
        "--exit-code", "--format", "sarif", "--output", str(report),
    ]
    if only_fixed:
        command.append("--only-fixed")
    # Never consume a report left by an earlier attempt if this scan fails.
    report.unlink(missing_ok=True)
    result = subprocess.run(command, capture_output=True, text=True, timeout=600)
    log = report.with_suffix(".log")
    log.write_text(result.stdout + result.stderr)
    if result.returncode not in (0, 2):
        raise RuntimeError(f"Scout failed for {reference} ({platform}): {result.stderr}")
    findings = read_findings(report)
    if (result.returncode == 2) != bool(findings):
        raise ValueError(f"Scout exit status disagrees with report: {report}")
    return reconcile_alpine_findings(findings, log)
