#!/usr/bin/env python3
"""Locate the SDD Markdown file for an issue inside the target working folder.

Prints the absolute path on success. Discovery order:
  1. specs/<ISSUE>/spec.md, specs/<ISSUE>.md
  2. docs/specs/<ISSUE>.md, docs/specs/<ISSUE>/spec.md
  3. A Markdown file directly under specs/ or docs/specs/ whose content
     explicitly references the issue (issue URL, "issue #N"/"#N", or the Jira
     key). Numbered specs/NNN-*.md candidates that do not reference the issue
     are ignored — a spec number is not an issue number.

Use --sdd on factory-start for an explicit override.
"""

import argparse
import glob
import os
import re
import sys


def find_sdd(repo, issue):
    direct = [
        os.path.join(repo, "specs", issue, "spec.md"),
        os.path.join(repo, "specs", f"{issue}.md"),
        os.path.join(repo, "docs", "specs", f"{issue}.md"),
        os.path.join(repo, "docs", "specs", issue, "spec.md"),
    ]
    for candidate in direct:
        if os.path.isfile(candidate):
            return candidate

    if issue.isdigit():
        n = str(int(issue))
        reference = re.compile(
            rf"issues/{n}\b"
            rf"|\bissue[^\n]{{0,20}}?(?<!\d)#?{n}\b"
            rf"|(?<![\w/])#{n}\b",
            re.IGNORECASE,
        )
        padded = f"{int(issue):03d}"
        numbered = {
            path
            for pattern in (
                os.path.join(repo, "specs", f"{padded}-*.md"),
                os.path.join(repo, "docs", "specs", f"{padded}-*.md"),
            )
            for path in glob.glob(pattern)
        }
    else:
        reference = re.compile(rf"\b{re.escape(issue)}\b", re.IGNORECASE)
        numbered = set()

    ignored_names = {"template.md", "readme.md"}
    candidates = sorted(
        path
        for directory in (os.path.join(repo, "specs"), os.path.join(repo, "docs", "specs"))
        for path in glob.glob(os.path.join(directory, "*.md"))
        if os.path.isfile(path) and os.path.basename(path).lower() not in ignored_names
    )
    referencing = []
    for path in candidates:
        try:
            content = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        if reference.search(content):
            referencing.append(path)
        elif path in numbered:
            print(
                f"Ignoring {path}: its number matches issue {issue} "
                "but it does not reference the issue.",
                file=sys.stderr,
            )
    if len(referencing) == 1:
        return referencing[0]
    if len(referencing) > 1:
        print("Multiple SDD candidates found; pass --sdd explicitly:", file=sys.stderr)
        for match in referencing:
            print(f"  {match}", file=sys.stderr)
        return None
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo")
    parser.add_argument("issue")
    args = parser.parse_args()

    result = find_sdd(os.path.abspath(args.repo), args.issue)
    if result is None:
        return 2
    if not result:
        print(
            f"No SDD found for issue {args.issue} in {args.repo}. "
            "Create it in a conventional path or pass --sdd PATH.",
            file=sys.stderr,
        )
        return 1
    print(os.path.abspath(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
