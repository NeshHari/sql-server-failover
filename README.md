# SQL Server failover with fencing

Three Rocky Linux servers keep three copies of one SQL Server database, using an Always On availability group. Pacemaker
decides which copy is the primary. With fencing enabled, another server can take over from an unresponsive primary only
after Pacemaker has confirmation that the old server is off.

The other servers can't tell whether the primary has stopped or is still accepting orders. If one of them took over while
the old primary was still working, there would be two primaries (split-brain), and their copies of the database could
diverge. To prevent that, Pacemaker fences the old primary by cutting its power.

The servers are updated one at a time. If a server fails its checks after an update, `./lab patch` rolls back its kernel and
packages and stops the rollout. After hardening, each server passes 98% of the checks in OpenSCAP's CIS Level 2 profile.
Prometheus monitors the servers, and the tests check that the expected alerts arrive.

The results in the table come from
[a run on GitHub](https://github.com/NeshHari/sql-server-failover/actions/runs/53032941905) on 31 December 2026. The
[Lab workflow](../../actions/workflows/lab.yml) runs the same tests after every change to the code. The
[website](https://neshhari.github.io/sql-server-failover/) shows the order of events in each test.

## What I broke

A test client sends several orders a second through a shared address and records which ones SQL Server confirms. Pacemaker
moves that address to the primary. The test also polls each server and sends orders directly to any server that reports
itself as the primary. The counts below include orders sent both ways. Once all three copies are back in sync,
[a script](tests/judge.py) reads the orders through the shared address. It compares them with the list of confirmed orders
from both routes and decides whether the test passed.

The test in the last row runs with fencing switched off. It only passes if the script detects two primaries at the same
time.

| What I did | What happened | Confirmed orders lost |
|---|---|---|
| Moved the primary role to another server, as I would before maintenance | Another server took over. No server was fenced | 0 of 743 |
| Killed the SQL Server process | SQL Server started again on the same server, which stayed the primary | 0 of 678 |
| Blocked the replication port on the primary | The server stayed the primary but confirmed no orders until replication resumed | 0 of 511 |
| Cut the primary's power | Pacemaker used the management network to confirm that it was off, then another server took over | 0 of 1,579 |
| Froze the primary with `virsh suspend` | Pacemaker cut its power, then another server took over | 0 of 1,407 |
| Disconnected the primary from the data network | Pacemaker cut its power over the management network, then another server took over | 0 of 1,393 |
| Switched off the primary with remote power control disabled | No other server took over until the test ran `pcs stonith confirm`. An admin would first check that the server is off | 0 of 1,835 |
| Updated all three servers | The primary was updated last, after another server took over. No server was fenced | 0 of 8,909 |
| Added an update that stops SQL Server from starting | The first server's packages were rolled back. The other two never got the update | 0 of 7,858 |
| Froze and resumed the primary with fencing switched off | **Two servers were the primary at once** | **16 of 647** |

### More tests: killing SQL Server

Killing the SQL Server process sometimes causes a failover. systemd restarts SQL Server immediately, and Pacemaker then
chooses the primary again. Each server runs one instance of the Pacemaker resource, and Pacemaker numbers them from
`orders:0` to `orders:2`. If Microsoft's resource agent gives all three servers the same promotion score, Pacemaker promotes
the instance with
[the lowest number](https://github.com/ClusterLabs/pacemaker/blob/Pacemaker-3.0.3/lib/pacemaker/pcmk_sched_instances.c#L510).
Which server gets which number varies between clusters.

I killed the process another 36 times in four test runs:
[first](https://github.com/NeshHari/sql-server-failover/actions/runs/52992140788),
[second](https://github.com/NeshHari/sql-server-failover/actions/runs/53003882184),
[third](https://github.com/NeshHari/sql-server-failover/actions/runs/53004077417),
[fourth](https://github.com/NeshHari/sql-server-failover/actions/runs/53033124006). The original primary kept its role in 32
of the tests. All four failovers occurred the first time I killed the process on a newly built cluster. In the fourth run,
Pacemaker's log shows that the promotion scores were equal and that Pacemaker selected `orders:0` after each of the six
process failures. From the second attempt onwards, `orders:0` was already the primary and kept its role.

None of the 36 tests lost a confirmed order. One test was marked as failed because it ended before the client could write
again. The script still completed the order comparison. The test now waits longer.

### More tests: no fencing

I ran the test without fencing another 16 times in the first three of those runs. Eleven of the 16 tests lost a total of 385
confirmed orders. Of those, 257 had been sent to the shared address and 128 directly to the old primary. Four tests lost
none. In the remaining test, no server could keep the primary role. The database was still down when the test timed out, so
I don't know how many orders were lost.

SQL Server confirms an order only after a second server has it. During split-brain, the third server can replicate from
either primary. This allows each primary to confirm orders that the other hasn't received. When the cluster returns to a
single primary, the other copies resynchronise with it. I think that's how the orders were lost. The test shows which ones
are missing, not how it happened.

## Updating the servers

`./lab patch` updates one server at a time and leaves the primary for last. It only starts on a server if all three copies
are in sync and there is enough disk space. After the update, the server must be running its latest installed kernel, with
no security updates outstanding except SQL Server's. SELinux must still confine SQL Server, and the server's copy must be in
sync again.

If the update or a post-update check fails, `./lab patch` rolls back the kernel and packages and stops the rollout. To test
the rollback, I took a batch of real updates, including a new kernel, and added
[one that stops SQL Server from starting](tests/bad-update/lab-sql-settings.spec). The batch changed 94 packages. After the
rollback, the installed packages and versions were the same as before the update. I haven't tested the other ways an update
can fail.

I excluded SQL Server's updates because they can change the database files. Reinstalling the old packages wouldn't undo
that.

## Alerts

Prometheus runs on the host and monitors the servers, the cluster and the three copies of the database. Each of the
[eleven alert rules](monitoring/alerts.yml) includes instructions for the operator. Alertmanager can send notifications to a
chat channel or a pager. In this lab it sends them to the tests. A test fails if an expected alert is missing, an unexpected
alert arrives or an alert remains active after the cluster recovers. Some alerts only fire during longer failovers, so the
tests don't require them.

| Alert | What Prometheus checks | Tests that must trigger it |
|---|---|---|
| No orders can be saved | SQL Server reports that no primary has a second copy in sync | Blocking replication or switching off the primary with remote power control disabled |
| Two primaries | Two servers reported themselves as the primary in the same poll | Freezing the primary without fencing |
| Fencing is off | Pacemaker's fencing setting | Freezing the primary without fencing |
| Fencing failed | After a minute, Pacemaker still can't confirm that a server is off | Switching off the primary with remote power control disabled |
| Server down | The server hasn't responded for a minute | Switching off the primary with remote power control disabled |
| Server restarted | The server has been up for less than a minute | All tests that cut a server's power |
| SQL Server restarted | SQL Server started less than a minute ago on a server that has been up for more than five minutes | Killing the SQL Server process |
| SQL Server down | The server is responding, but SQL Server hasn't responded for a minute | None |
| Pacemaker down | The server is responding, but Pacemaker hasn't responded for five minutes | None |
| Copy out of sync | SQL Server has reported a copy as out of sync for five minutes | None |
| Disk filling up | A disk has been more than 85% full for five minutes | None |

I check the last four rules with [test data](monitoring/alerts_test.yml) instead. After a process failure or ordinary
fencing, SQL Server and the server normally respond again before the "SQL Server down" and "Server down" alerts would fire.

During an update, `./lab patch` silences notifications about the server being updated. Notifications about the whole
database still go out.

## How it's built

```text
                 orders from a test client
                            |
                     192.168.150.100          the shared address, which Pacemaker moves to the primary
                            |
        +-------------------+-------------------+
        |                   |                   |
   sql1 (primary)         sql2                sql3        SQL Server, Pacemaker, SELinux enforcing
        |                   |                   |
        +-- data network: replication, votes ---+
        |                   |                   |
        +---- management network: SSH, power ---+
                            |
              one power control (BMC) per server, over IPMI
```

SQL Server confirms an order only after a second server has it, so an isolated primary can't confirm orders. Pacemaker needs
two of the three votes (quorum) to promote or fence a server.

systemd runs SQL Server on each server and restarts it after a crash. Pacemaker manages the availability group. It chooses
the primary, moves the shared address to it and handles fencing.

The power controls are on a second network, so Pacemaker can still switch off a server whose data network is down. If it
can't reach the power control either, it waits until someone confirms that the server is off.

## Problems I ran into

- After some failovers, the third server never started replicating from the new primary, so its copy fell behind. After a
  promotion, Pacemaker notifies the resource agents, and Microsoft's agent uses that notification to start replication from
  the new primary. The third server was also Pacemaker's designated controller (DC). The fenced server was rejoining the
  cluster when Pacemaker promoted the new primary, and the DC skipped the notification to its local resource agent. Its log
  says "Not requesting local execution of notify operation for orders on sql2 in state S_INTEGRATION: Controller cannot
  attempt actions at this time". You can read it in
  [the run that reproduced the fault](https://github.com/NeshHari/sql-server-failover/actions/runs/52999483788). To allow
  time for failover to finish, each server now waits for 90 seconds of uptime before joining the cluster. I then repeated
  the power cut, freeze and disconnection tests
  [ten more times each](https://github.com/NeshHari/sql-server-failover/actions/runs/53003882184), and all 30 passed.
- The alert for two primaries didn't fire the first time I tested it. Without fencing, two servers can act as the primary
  simultaneously for just a few seconds. Prometheus previously polled SQL Server every five seconds. It now polls every two
  seconds.
- I first collected the cluster's state with Performance Co-Pilot, which is part of Rocky Linux. In my tests with Pacemaker
  3.0.3, Performance Co-Pilot 7.1.5 always reported fencing as disabled. It expected the fencing setting to appear first in
  Pacemaker's output. I worked around that, but then its web service hung on one server and kept a CPU core busy. The lab
  now uses [ha_cluster_exporter](https://github.com/ClusterLabs/ha_cluster_exporter).
- When the host was busy, SQL Server sometimes crashed on one of the servers during its first start. The setup now starts
  SQL Server on one server at a time. If SQL Server crashes during that first start, the setup empties its data directory
  and tries again. It never does this on a server that's already set up.
- Pacemaker said that Microsoft's resource agent for availability groups wasn't installed, although it was. Pacemaker's
  agents use `which` to find their programs, and the `which` package was missing.
- SQL Server uses the machine's hostname when it first starts. All three servers were still called "localhost" at that
  point, so none of them could identify itself in the availability group. The setup now sets each hostname first.
- The tests have their own check for two primaries, separate from Prometheus. The first version missed them, because it only
  compared answers given at exactly the same moment. Now, if a server reports itself as the primary in two consecutive
  answers less than 2 seconds apart, the script treats it as the primary for the whole interval. The check has
  [tests of its own](tests/judge.py) too.

## Hardening

Before hardening, each server passed 218 of 421 checks in OpenSCAP's CIS Level 2 profile, or 52%. Afterwards it passed 414
of 423, or 98%. The total went up by two because the rules about Postfix and systemd-journal-upload only apply once those
are installed.

I've documented [why I excluded ten rules from hardening](hardening/exceptions.txt). Nine of those checks fail and one
passes. A run fails if a server fails any rule that isn't on that list.

## Run it

You need an Intel or AMD machine with Linux, KVM and libvirt, 12 GB of free memory and 20 GB of disk. Install
[uv](https://docs.astral.sh/uv/), virt-install, qemu-img, xorriso, rpmbuild and createrepo_c first.

```bash
./lab setup          # tools, keys, certificates and passwords, all outside this directory
./lab up             # three servers, two networks and their power controls
./lab provision      # harden, then install SQL Server and the cluster
./lab verify         # three copies in sync, and fencing ready?
./lab scan           # score against CIS Level 2
./lab monitor        # start Prometheus and Alertmanager on the host
./lab break unplug   # one of the ten tests
./lab patch          # update one server at a time
./lab down --yes     # delete the servers and their data
```

`./lab all` does the first six steps and then runs all ten tests. It leaves the servers running afterwards.

If you don't have a machine like that, fork the repository and start the Lab workflow under Actions.

## What this doesn't show

- The servers are virtual and share one physical machine. [VirtualBMC](https://opendev.org/openstack/virtualbmc) stands in
  for their management cards. It speaks the same protocol (IPMI), but I couldn't test how real cards fail.
- I used Rocky Linux, which is built to match RHEL. Microsoft
  [supports](https://learn.microsoft.com/en-us/sql/linux/install-upgrade/setup?view=sql-server-ver17) SQL Server 2025 on
  RHEL and Ubuntu, not on Rocky Linux.
- The CIS score is about the operating system. I didn't check SQL Server's own settings against a hardening guide.
- There are no scheduled backups. If someone deletes data by mistake, the deletion is replicated to all three copies.
- I didn't test slow disks, packet loss or a whole site going down.
- Nothing monitors Prometheus itself. It runs on the same host as the three servers.
- SELinux doesn't confine the two Prometheus exporters on each server. One of them, ha_cluster_exporter, runs as root so
  that it can query Pacemaker and corosync. Its systemd unit sets `ProtectSystem=strict`.
- A rollback needs the old packages. Rocky Linux
  [keeps them in its repositories](https://docs.rockylinux.org/10/teams/rel_eng/repo/) only until the next minor release.
- I left out the timings because failover times could count as benchmark results. Section 5 of
  [SQL Server's licence](https://www.microsoft.com/content/dam/microsoft/usetm/documents/sql-server/sql-server-2025-developer,-express,-evaluation/retail/SQL_Server_2025_Developer_Express_and_Evaluation_Edition_English.pdf)
  requires Microsoft's written approval to publish benchmark results.

## Licence

Copyright © 2026 Nesh Hari, under the [MIT licence](LICENSE). The scripts download SQL Server from Microsoft. By running
them, you accept
[its licence](https://www.microsoft.com/content/dam/microsoft/usetm/documents/sql-server/sql-server-2025-developer,-express,-evaluation/retail/SQL_Server_2025_Developer_Express_and_Evaluation_Edition_English.pdf).
The Developer edition is only for development and testing.
