"""Decides whether the cluster behaved, from what was logged while something broke.

Usage: judge.py NAME OLD_PRIMARY LOG, or judge.py --self-test

Prints what happened, in order. It leaves out how long anything took, because SQL Server's licence
wants Microsoft's approval before anyone publishes benchmark results. The times stay in the log.
"""

import collections
import datetime
import json
import pathlib
import re
import sys
import xml.etree.ElementTree as ElementTree

FENCED = {"kill", "freeze", "unplug"}  # the old primary must lose its power before another takes over
STAYS = {"crash", "copying"}  # the old primary may keep its role
PLANNED = {"move", "update"}  # nothing is broken, so nothing may be fenced
# The alerts that must arrive in each test, and the ones that also may, because it depends on how long a step takes.
ALERTS = {
    "move": ("", "NoWrites"),
    "crash": ("SqlServerRestarted", "NoWrites"),
    "copying": ("NoWrites", ""),
    "kill": ("ServerRestarted", "NoWrites ServerDown"),
    "freeze": ("ServerRestarted", "NoWrites ServerDown"),
    "unplug": ("ServerRestarted", "NoWrites ServerDown"),
    "no-fence": ("FencingFailed NoWrites ServerDown ServerRestarted", "CopyOutOfSync"),
    "unsafe": ("FencingOff TwoPrimaries", "NoWrites FencingFailed ServerDown CopyOutOfSync SqlServerDown"),
    "bad-update": ("", ""),
    "update": ("", "NoWrites"),
}


def power_events(text):
    """Lines such as: 2026-12-31 06:00:00.123+0000: event 'lifecycle' for domain 'sql1': Stopped Destroyed"""
    pattern = r"^(\S+ \S+?)([+-]\d{4}): event 'lifecycle' for domain '?(\w+)'?: (.+)$"
    for day, zone, server, what in re.findall(pattern, text, re.MULTILINE):
        yield datetime.datetime.strptime(day + zone, "%Y-%m-%d %H:%M:%S.%f%z").timestamp(), server, what


def fence_events(text):
    """When the cluster itself says that it finished fencing a server. The servers' clocks run on UTC."""
    for event in ElementTree.fromstring(text).iter("fence_event"):
        if event.get("status") == "success":
            day = event.get("completed").replace(" +", "+").replace("Z", "+00:00")
            yield datetime.datetime.fromisoformat(day).timestamp(), event.get("target")


def reasons(text):
    """What Pacemaker's own log says about why it fenced a server, as (time, text). The planner's own log may be lost
    if the planner is the server that gets fenced, but every server also logs the count of failed stops and demotes."""
    pattern = (r"^(\S+) \S+ pacemaker-(?:schedulerd|attrd)\[\d+\]: +(?:warning|notice): "
               r"(.*(?:will be fenced|recorded for (?:stop|demote) of|fail-count-\S+#(?:stop|demote)_0\[).*)$")
    said = set()
    for day, what in re.findall(pattern, text, re.MULTILINE):
        what = re.sub(r" at \w{3} .*", "", what).strip()
        if what not in said:
            said.add(what)
            yield datetime.datetime.fromisoformat(day).timestamp(), f"Pacemaker: {what}"


def overlaps(events):
    """When two servers were the primary at the same time, as (time, one, other). Each server is asked several
    times a second. Between two answers of "primary" less than 2 seconds apart it counts as the primary, so doubt
    counts against the cluster."""
    spans, last = [], {}
    for event in events:
        if event["what"] == "role":
            span = last.get(event["who"])
            if event["role"] != "PRIMARY":
                last[event["who"]] = None
            elif span and event["from"] - span["to"] < 2:
                span["to"] = event["to"]
            else:
                last[event["who"]] = {"who": event["who"], "from": event["from"], "to": event["to"]}
                spans.append(last[event["who"]])
    return sorted(
        (max(one["from"], two["from"]), one["who"], two["who"]) for n, one in enumerate(spans) for two in spans[n + 1:]
        if one["who"] != two["who"] and one["from"] < two["to"] and two["from"] < one["to"]
    )


def judge(name, old, events, power, fenced, kept):
    """Returns the story as (time, text) pairs, and a list of (passed, claim)."""
    marks = {event["what"]: event["from"] for event in events if event["who"] == "lab"}
    broke = marks["break"]
    story, claims = [(broke, f"{name}: {old} was the primary")], []

    def first(test):
        return next((event for event in events if event["from"] > broke and test(event)), None)

    def after(times):
        return next((at for at in sorted(times) if at > broke), None)

    new = first(lambda e: e["what"] == "role" and e["role"] == "PRIMARY" and e["who"] != old)
    took_over = new["from"] if new else None
    if new:
        story.append((took_over, f"{new['who']} became the primary"))
    off = after(at for at, server, what in power if server == old and what.startswith("Stopped"))
    on = after(at for at, server, what in power if server == old and what.startswith("Started"))
    fence = after(at for at, server in fenced if server == old)
    untouched = not after(at for at, _, what in power if what.startswith("Stopped")) and not after(at for at, _ in fenced)
    if off and name in FENCED - {"kill"}:
        story.append((off, f"the cluster cut the power of {old}"))
    if on:
        story.append((on, f"{old} was switched on again"))

    # The client. It must have worked before, and must work again after its last failure.
    saved = [e for e in events if e["who"] == "client" and e["what"] == "saved"]
    failed = [e for e in events if e["who"] == "client" and e["what"] == "failed" and e["to"] > broke]
    back = [e for e in saved if e["from"] > (failed[-1]["to"] if failed else broke)]
    could = True
    for event in events:
        if event["who"] == "client" and event["to"] > broke and could != (event["what"] == "saved"):
            could = not could
            story.append((event["to"], "the client's writes worked again" if could else "the client's writes stopped"))
    says = {
        "confirmed": f"the test confirmed that {old} is off, as a person would", "resumed": f"{old} woke up",
        "healed": "replication was allowed again", "stopped": "the update was undone, and no other server had got it",
        "early": "another server took over before anyone confirmed",
        "stuck": "no server could become the primary again, so the database stayed down",
    }
    story += [(at, says[what]) for what, at in marks.items() if what != "break"]

    confirmed = {event["order"] for event in events if event["what"] == "saved"}
    lost = confirmed - kept
    working = any(e["to"] < broke for e in saved)
    claims.append((working, "the client was writing before anything broke"))
    count = f"{len(lost)} of {len(confirmed)} confirmed orders were lost"
    if lost:
        ways = collections.Counter(order.split("-")[0] for order in lost)
        count += f" ({', '.join(f'{n} sent ' + ('to the shared address' if to == 'client' else f'straight to {to}') for to, n in sorted(ways.items()))})"
    if name == "unsafe" and "stuck" not in marks:
        final = [e["who"] for e in events if e["what"] == "role" and e["role"] == "PRIMARY"][-1]
        story.append((max(event["to"] for event in events), f"in the end only {final} was the primary, and {count}"))
    elif name != "unsafe":
        claims.append((bool(confirmed) and not lost, count))
    if "stuck" not in marks:
        claims.append((len(back) >= 20, "the client could write again, and kept writing"))
    # If a watcher had died, its silence would look like a server with no problems.
    end = max(event["to"] for event in events)
    alive = {e["who"] for e in events if e["what"] == "role" and e["role"] != "NO ANSWER" and e["to"] > end - 5}
    claims.append((len(alive) == 3, "all three servers were being watched until the end"))

    must, may = (set(names.split()) for names in ALERTS[name])
    if name == "crash" and off:  # the cluster fenced the server, so SQL Server didn't come back by itself
        must, may = {"ServerRestarted"}, may | {"ServerDown", "SqlServerRestarted"}
    sent, active = [], set()
    for event in events:
        if event["who"] == "alerts" and event["from"] > broke:
            alert = event["alert"] + (f" ({event['server']})" if event["server"] else "")
            if event["what"] == "firing" and alert not in active:
                active.add(alert)
                sent.append(event["alert"])
                story.append((event["from"], f"alert: {alert}"))
            elif event["what"] == "resolved":
                active.discard(alert)
    missing, wrong = sorted(must - set(sent)), sorted(set(sent) - must - may)
    claims.append((not missing, "every alert arrived that had to" + (f", except {', '.join(missing)}" if missing else "")))
    claims.append((not wrong, "no alert arrived that shouldn't have" + (f", except {', '.join(wrong)}" if wrong else "")))
    if "stuck" not in marks:
        claims.append((not active, "every alert ended" + (f", except {', '.join(sorted(active))}" if active else "")))

    both = overlaps([e for e in events if e["from"] > broke])
    # Writes that the old primary confirmed when another server already had its role.
    late = [e for e in events if e["what"] == "saved" and e["who"] == old and took_over and e["to"] > took_over]
    if name == "unsafe":
        if both:
            story.append((both[0][0], f"{both[0][1]} and {both[0][2]} both said that they were the primary"))
        claims.append((bool(both), "without fencing, two servers called themselves the primary at once"))
        claims.append((not off, f"nobody cut the power of {old}"))
    else:
        claims.append((not both, "two servers never called themselves the primary at once"))
    if name == "unsafe":
        claims.append((bool(new), "another server took over"))
    elif name == "bad-update":
        claims.append((not new, f"{old} stayed the primary throughout"))
        claims.append(("stopped" in marks, "the first server to get it was put back, and the others never got it"))
        claims.append((untouched, "nothing was fenced"))
    elif name not in STAYS:
        claims.append((bool(new), "another server took over"))
        claims.append((not late, "the old primary confirmed no write after the takeover"))

    if name in FENCED:
        claims.append((bool(fence), f"the cluster's own record says that it fenced {old}"))
        claims.append((bool(fence and took_over and fence < took_over), "the cluster finished fencing before the other server took over"))
    if name in FENCED - {"kill"}:
        # The takeover came after the new primary last said that it wasn't one, so compare with that.
        before = [e["from"] for e in events if new and e["what"] == "role" and e["who"] == new["who"] and e["to"] <= took_over and e["role"] not in ("PRIMARY", "NO ANSWER")]
        claims.append((bool(off and before and off < before[-1]), "the power was cut before the other server took over"))
    if name in PLANNED:
        claims.append((untouched, "nothing was fenced"))
    if name == "no-fence":
        claims.append((not fence or fence > marks["confirmed"], "fencing failed, as it should without a power control"))
        claims.append((bool("early" not in marks and took_over and took_over > marks["confirmed"]), "nobody took over until the test confirmed that the server was off"))
    if name == "copying":
        alone = [e for e in events if e["what"] == "saved" and e["from"] > broke and e["to"] < marks["healed"]]
        tried = [e for e in failed if e["to"] < marks["healed"]]
        claims.append((bool(tried) and not alone, "the primary confirmed nothing while no other server could get a copy"))
    return sorted(story), claims


def report(story, claims):
    for number, (_, text) in enumerate(story, 1):
        print(f"  {number}. {text}")
    for passed, claim in claims:
        print(f"  {'PASS' if passed else 'FAIL'}: {claim}")
    return all(passed for passed, _ in claims)


def self_test():
    """Checks that the judge catches each kind of failure."""

    def at(when, who, what, **more):
        return {"from": when, "to": when + 0.1, "who": who, "what": what, **more}

    def role(when, who, what):
        return at(when, who, "role", role=what)

    good = [
        at(1, "client", "saved", order="a"), at(2, "lab", "break"), at(3, "client", "failed", order="b"),
        role(8, "sql2", "SECONDARY"), role(9, "sql2", "PRIMARY"),
        *(at(10 + n / 10, "client", "saved", order=f"c{n}") for n in range(30)),
        role(12, "sql1", "SECONDARY"), role(12, "sql2", "PRIMARY"), role(12, "sql3", "SECONDARY"),
    ]
    everything = {"a", *(f"c{n}" for n in range(30))}
    history = "<x><fence_event target='sql1' status='success' completed='1970-01-01 00:00:07.5Z'/><fence_event target='sql1' status='failed'/></x>"
    assert list(fence_events(history)) == [(7.5, "sql1")]
    power = list(power_events(
        "1970-01-01 00:00:05.000+0000: event 'lifecycle' for domain 'sql1': Stopped Destroyed\n"
        "1970-01-01 00:00:06.000+0000: event 'lifecycle' for domain 'sql1': Started Booted\n"))
    assert [event[0] for event in power] == [5, 6], power

    def verdict(name="freeze", events=good, cut=power, fenced=((7, "sql1"),), kept=everything, alerts=None, ended=True):
        for alert in ALERTS[name][0].split() if alerts is None else alerts:
            events = [*events, at(10.5, "alerts", "firing", alert=alert, server="sql1")]
            events += [at(11.5, "alerts", "resolved", alert=alert, server="sql1")] if ended else []
        return all(passed for passed, _ in judge(name, "sql1", sorted(events, key=lambda e: e["from"]), cut, fenced, set(kept))[1])

    def without(test):
        return [event for event in good if not test(event)]

    assert verdict()
    assert not verdict(kept=everything - {"a"}), "missed a lost order"
    assert verdict(alerts=["ServerRestarted", "NoWrites"])
    assert not verdict(alerts=[]), "missed that no alert arrived"
    assert not verdict(alerts=["ServerRestarted", "TwoPrimaries"]), "missed a false alert"
    assert not verdict(ended=False), "missed an alert that never ended"
    assert not verdict(events=[*good, role(9.05, "sql1", "PRIMARY")]), "missed two primaries"
    assert not verdict(events=[*good, role(11, "sql2", "PRIMARY"), role(11, "sql3", "PRIMARY")]), "missed two new primaries"
    assert not verdict(events=[*good, role(12.3, "sql1", "PRIMARY"), role(12.6, "sql2", "PRIMARY")]), "missed two primaries that were asked in turn"
    assert not verdict(events=[*good, at(9.5, "sql1", "saved", order="a")]), "missed a write on the old primary"
    assert not verdict(fenced=[]), "missed that nothing was fenced"
    assert not verdict(fenced=[(9.5, "sql1")]), "missed that fencing came too late"
    assert not verdict(cut=[(8.5, "sql1", "Stopped Destroyed")]), "missed that the power may have gone too late"
    assert not verdict(events=without(lambda e: e["what"] == "saved" and e["from"] > 2), kept=("a",)), "missed that the client never recovered"
    assert not verdict(events=[*good, at(13, "client", "failed", order="z")]), "missed that the client failed again"
    assert not verdict(events=without(lambda e: e["who"] == "sql3")), "missed that nobody watched a server"
    assert not verdict(events=[at(2, "lab", "break")], cut=[], fenced=[], kept=(), name="crash"), "passed a test that saw nothing"
    assert not verdict(name="unsafe", cut=[], fenced=[]), "missed that the unsafe test showed nothing"
    both = [*good, *(role(11 + n / 10, "sql1", "PRIMARY") for n in range(9)), role(11, "sql2", "PRIMARY"),
            at(11.5, "sql1", "saved", order="sql1-7-1"), at(11.6, "client", "saved", order="client-7-1")]
    story, _ = judge("unsafe", "sql1", sorted(both, key=lambda e: e["from"]), [], [], everything)
    assert story[-1][1] == ("in the end only sql2 was the primary, and 2 of 33 confirmed orders were lost "
                            "(1 sent to the shared address, 1 sent straight to sql1)"), story[-1]
    stuck = [*(event for event in both if event["what"] != "saved" or event["from"] < 2), at(13, "lab", "stuck")]
    assert verdict(name="unsafe", cut=[], fenced=[], events=stuck, kept=()), "failed a split-brain that nothing recovered from"
    assert not verdict(events=stuck, kept=()), "missed that a fenced cluster never recovered"
    assert not verdict(name="no-fence", fenced=[], events=[*good, at(8.5, "lab", "early"), at(8.6, "lab", "confirmed")]), "missed an early takeover"
    assert not verdict(name="update"), "missed that a planned move fenced a server"
    assert not verdict(name="bad-update", cut=[], fenced=[]), "missed that a bad update moved the primary"
    assert not verdict(name="copying", events=[*good, at(12.5, "lab", "healed")]), "missed a write that only one server had"
    log = (
        "1970-01-01T00:00:05+00:00 sql2 pacemaker-schedulerd[9]: warning: Cluster node sql1 will be fenced: orders:0 failed there\n"
        "1970-01-01T00:00:06+00:00 sql2 pacemaker-schedulerd[9]: warning: Cluster node sql1 will be fenced: orders:0 failed there\n"
        "1970-01-01T00:00:06+00:00 sql2 pacemaker-schedulerd[9]: notice: Something else\n"
        "1970-01-01T00:00:07+00:00 sql3 pacemaker-attrd[9]: notice: Setting fail-count-orders#stop_0[sql1]: (unset) -> INFINITY\n")
    assert list(reasons(log)) == [
        (5, "Pacemaker: Cluster node sql1 will be fenced: orders:0 failed there"),
        (7, "Pacemaker: Setting fail-count-orders#stop_0[sql1]: (unset) -> INFINITY")]
    print("the judge catches every kind of failure it should")


def main():
    if sys.argv[1] == "--self-test":
        self_test()
        return
    name, old, log = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3])
    events = sorted((json.loads(line) for line in log.read_text().splitlines()), key=lambda event: event["from"])
    power = list(power_events(pathlib.Path(f"{log}.power").read_text()))
    fenced = list(fence_events(pathlib.Path(f"{log}.fencing").read_text()))
    kept = set(pathlib.Path(f"{log}.orders").read_text().split())
    story, claims = judge(name, old, events, power, fenced, kept)
    why = [(at, what) for at, what in reasons(pathlib.Path(f"{log}.cluster").read_text()) if at > story[0][0]]
    sys.exit(not report(sorted(story + why), claims))


main()
