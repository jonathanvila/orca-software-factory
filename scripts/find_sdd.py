#!/usr/bin/env python3
"""Locate the SDD Markdown file for an issue inside the target working folder.

Prints the absolute path on success. Discovery order:
  1. specs/<ISSUE>/spec.md, specs/<ISSUE>.md
  2. docs/specs/<ISSUE>.md, docs/specs/<ISSUE>/spec.md
  3. For numeric issue IDs: unique match for specs/NNN-*.md or docs/specs/NNN-*.md
     where NNN is the issue number zero-padded to 3 digits.

Use --sdd on factory-start for an explicit override.
"""

import argparse
import glob
import os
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
        padded = f"{int(issue):03d}"
        patterns = [
            os.path.join(repo, "specs", f"{padded}-*.md"),
            os.path.join(repo, "docs", "specs", f"{padded}-*.md"),
        ]
        matches = sorted({path for pattern in patterns for path in glob.glob(pattern) if os.path.isfile(path)})
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            print("Multiple SDD candidates found; pass --sdd explicitly:", file=sys.stderr)
            for match in matches:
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
