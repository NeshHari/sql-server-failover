# SQL Server failover with fencing

Three Rocky Linux servers keep three copies of one SQL Server database, using an Always On availability group. Pacemaker
decides which copy is the primary. If the primary's server stops answering, Pacemaker cuts its power before another server
takes over.

The other servers can't tell whether a silent server is dead or still accepting orders. If a new primary took over while the
old one was still working, the two copies could drift apart, which is known as split-brain. Cutting the old server's power
first (fencing) prevents that.

The servers are updated one at a time. If one fails its checks after an update, it's rolled back, and the rest aren't
touched. After hardening, each server passes 98% of the checks in OpenSCAP's CIS Level 2 profile.

These results are from a run on GitHub-hosted runners on 31 December 2026. The same tests run in the
[Lab workflow](../../actions/workflows/lab.yml), and you can read its logs.

## What I broke

A test client sends several orders a second and records which ones SQL Server confirmed. Meanwhile the test keeps asking
every server whether it is the primary. At the end, [a script](tests/judge.py) looks for each confirmed order in the
database and decides whether the test passed.

The test in the last row is different. It runs with fencing switched off, and it only passes if two servers really are the
primary at the same time.

| What I did | What happened | Confirmed orders lost |
|---|---|---|
| Moved the primary role to another server, as before maintenance | Another server took over. Nothing was fenced | 0 of 409 |
| Killed the SQL Server process | SQL Server started again on the same server, which stayed the primary | 0 of 264 |
| Blocked the replication port | The primary kept its role but confirmed nothing until replication worked again | 0 of 395 |
| Cut the primary's power | Pacemaker made sure over the management network that it was off, then another server took over | 0 of 743 |
| Froze the primary's server | Pacemaker cut its power, then another server took over | 0 of 600 |
| Disconnected the primary from the data network | Pacemaker cut its power over the management network, then another server took over | 0 of 563 |
| Cut the primary's power and disabled its power control | No other server took over until the test ran `pcs stonith confirm`, which is how a person says that the server is off | 0 of 807 |
| Updated all three servers | The primary went last, after another server took over. Nothing was fenced | 0 of 16,679 |
| Added an update that stops SQL Server from starting | The first server was rolled back. The other two never got the update | 0 of 8,093 |
| Froze and resumed the primary with fencing switched off | **Two servers were the primary at once** | **10 of 318** |

Killing the process doesn't always end like that. In the run before, Pacemaker fenced the server instead, and another one
took over. I haven't worked out what decides between the two.

The test without fencing lost 10 of 318 confirmed orders in this run and none in the run before. Every order needs a second
server before it's confirmed, but with two primaries the third server can replicate from either of them. Once there is a
single primary again, the other copies follow its version, and orders that only the other side had are gone.

## Updating the servers

`./lab patch` updates one server at a time and leaves the primary for last. It only starts on a server if all three copies
are in sync and there is enough disk space. Afterwards the server must run its newest kernel and have no security updates
outstanding. SELinux must still confine SQL Server, and the server's copy must be in sync again.

If any of these checks fails, `./lab patch` rolls back the kernel and the packages and stops there. To test that, I added
[an update that stops SQL Server from starting](tests/bad-update/lab-sql-settings.spec) to a batch of real updates that
included a new kernel. 94 packages changed. After the rollback, the server had the same packages in the same versions as
before.

I left out updates to SQL Server itself. They can change the database files, so going back to the old packages isn't enough
to undo them.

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
                 one power control per server (IPMI)
```

The primary confirms an order only once a second server has it, so a server on its own can't confirm anything. Pacemaker
needs two of the three servers to agree (the votes in the picture) before it changes anything. A server that can't reach
either of the others stops being the primary, provided it's still able to act.

The power controls are on a second network, so Pacemaker can still switch off a server whose data network is down. If the
power control doesn't answer either, it waits until a person confirms that the server is off.

## Problems I ran into

- SQL Server sometimes crashed during its very first start when the computer was busy, on one server and not the others. The
  setup now does one server at a time and starts from scratch after a crash.
- Pacemaker said that Microsoft's resource agent for availability groups wasn't installed, although it was. Pacemaker's
  agents use `which` to find their programs, and the `which` package was missing.
- All three servers were called "localhost". SQL Server takes its name from the server at its first start, so none of them
  could find itself in the availability group. The setup now names each server first.
- My first check for two primaries missed them, because it only compared answers given at exactly the same moment. Now a
  server counts as the primary for the whole time between two such answers, if they're less than 2 seconds apart. The check
  has [tests of its own](tests/judge.py) too.

## Hardening

Before hardening, each server passed 218 of the 423 checks in OpenSCAP's CIS Level 2 profile, or 52%. Afterwards it passed
414, or 98%. The other nine are rules I left alone, and [this list](hardening/exceptions.txt) gives the reason for each. A
run fails if a server fails any other rule.

## Run it

You need an Intel or AMD computer with Linux, KVM, libvirt, [uv](https://docs.astral.sh/uv/), 12 GB of free memory and 40 GB
of disk.

```bash
./lab setup          # tools, keys, certificates and passwords, all outside this folder
./lab up             # three servers, two networks and their power controls
./lab provision      # harden, then install SQL Server and the cluster
./lab verify         # three copies in sync, and fencing ready?
./lab scan           # score against CIS Level 2
./lab break unplug   # one of the ten tests
./lab patch          # update one server at a time
./lab down --yes

./lab all            # everything up to and including the ten tests
```

If you don't have a computer like that, fork the repository and start the Lab workflow under Actions.

## What this doesn't show

- The servers are virtual and share one physical machine. [VirtualBMC](https://opendev.org/openstack/virtualbmc) stands in
  for their management cards. It speaks the same protocol (IPMI), but I couldn't test how real cards fail.
- I used Rocky Linux, which is built to match RHEL. Microsoft
  [supports](https://learn.microsoft.com/en-us/sql/linux/install-upgrade/setup?view=sql-server-ver17) SQL Server 2025 on
  RHEL and Ubuntu, not on Rocky Linux.
- The CIS score is about the operating system. I didn't check SQL Server's own settings against a guide.
- There are no scheduled backups. Replication doesn't replace them, because a mistaken delete reaches all three copies.
- Each run tests every failure once. I didn't test slow disks, packet loss or a whole site going down.
- A rollback needs the old packages. Rocky Linux
  [keeps them in its repositories](https://docs.rockylinux.org/10/teams/rel_eng/repo/) only until the next minor release.
- I don't say how long anything took.
  [SQL Server's licence](https://www.microsoft.com/content/dam/microsoft/usetm/documents/sql-server/sql-server-2025-developer,-express,-evaluation/retail/SQL_Server_2025_Developer_Express_and_Evaluation_Edition_English.pdf)
  wants Microsoft's written approval before anyone publishes benchmark results (section 5), and failover times could count
  as that.

## Licence

Copyright © 2026 Nesh Hari, under the [MIT licence](LICENSE). The scripts download SQL Server from Microsoft, and running
them accepts
[its licence](https://www.microsoft.com/content/dam/microsoft/usetm/documents/sql-server/sql-server-2025-developer,-express,-evaluation/retail/SQL_Server_2025_Developer_Express_and_Evaluation_Edition_English.pdf).
The Developer edition is only for development and testing.
