"""Counts what the scans found. Usage: score.py FOLDER EXCEPTIONS

Fails if a server fails a rule that isn't in the list of exceptions.
"""

import pathlib
import sys
import xml.etree.ElementTree as ElementTree

SPACE = "{http://checklists.nist.gov/xccdf/1.2}"


def read(scan):
    """Returns the names of the rules that passed and of those that failed."""
    results = {rule.get("idref").split("content_rule_")[1]: rule.find(SPACE + "result").text
               for rule in ElementTree.parse(scan).iter(SPACE + "rule-result")}
    return ([name for name, result in results.items() if result in ("pass", "fixed")],
            sorted(name for name, result in results.items() if result in ("fail", "error", "unknown")))


def main():
    folder, exceptions = map(pathlib.Path, sys.argv[1:])
    explained = {line.split()[0] for line in exceptions.read_text().splitlines() if line.strip() and line[0] != "#"}
    surprises = []
    print("| Server | Passed before | Passed now | Failed now |\n|---|---|---|---|")
    for server in sorted(path.name.split(".")[0] for path in folder.glob("*.scan.xml")):
        (old, old_failed), (passed, failed) = (read(folder / f"{server}.{when}.xml") for when in ("before", "scan"))
        before, now = len(old + old_failed), len(passed + failed) # not every check applies both times
        print(f"| {server} | {len(old)} of {before} ({len(old) / before:.1%}) | {len(passed)} of {now} ({len(passed) / now:.1%}) | {len(failed)} |")
        surprises += [f"{server} failed a rule that isn't in the list of exceptions: {name}" for name in failed if name not in explained]
    print("\n".join(surprises))
    sys.exit(bool(surprises))


main()
