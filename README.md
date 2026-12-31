# SQL Server failover with fencing

Three Rocky Linux servers keep three copies of one SQL Server database, using an Always On availability group. Pacemaker
decides which copy is the primary. If the primary's server stops responding, Pacemaker checks that it's off before another
server takes over.

The other servers can't tell whether the primary has stopped or is still accepting orders. If one of them took over while
the old primary was still working, there would be two primaries (split-brain), and their copies of the database could
diverge. To prevent that, Pacemaker fences the old primary by cutting its power.

The servers are updated one at a time. If a server fails its checks after an update, `./lab patch` rolls back its kernel and
packages and stops the rollout. After hardening, each server passes 98% of the checks in OpenSCAP's CIS Level 2 profile.

These results are from [this run](https://github.com/NeshHari/sql-server-failover/actions/runs/53003867180) on GitHub-hosted
runners on 31 December 2026. The [Lab workflow](../../actions/workflows/lab.yml) runs the same tests after every change to
the code.

## What I broke

A test client sends several orders a second through the shared address and records which ones SQL Server confirmed. The test
also polls each server to check whether it's the primary, and sends orders directly to any server that reports itself as the
primary. The counts below include orders sent both ways. Once all three copies are in sync again, [a script](tests/judge.py)
reads the orders back through the shared address, looks for each confirmed one and decides whether the test passed.

The test in the last row runs with fencing switched off. It only passes if the script detects two primaries at the same
time.

| What I did | What happened | Confirmed orders lost |
|---|---|---|
| Moved the primary role to another server, as I would before maintenance | Another server took over. No server was fenced | 0 of 717 |
| Killed the SQL Server process | SQL Server started again on the same server, which stayed the primary | 0 of 563 |
| Blocked the replication port on the primary | The server stayed the primary but confirmed no orders until replication resumed | 0 of 548 |
| Cut the primary's power | Pacemaker used the management network to confirm that it was off, then another server took over | 0 of 1,514 |
| Froze the primary with `virsh suspend` | Pacemaker cut its power, then another server took over | 0 of 1,565 |
| Disconnected the primary from the data network | Pacemaker cut its power over the management network, then another server took over | 0 of 1,566 |
| Cut the primary's power and disabled its power control | No other server took over until the test ran `pcs stonith confirm`, as an admin would after checking that the server is off | 0 of 1,801 |
| Updated all three servers | The primary was updated last, after another server took over. No server was fenced | 0 of 10,484 |
| Added an update that stops SQL Server from starting | The first server's packages were rolled back. The other two never got the update | 0 of 8,512 |
| Froze and resumed the primary with fencing switched off | **Two servers were the primary at once** | **28 of 780** |

Killing the SQL Server process doesn't always end the same way. systemd starts SQL Server again, and it usually stays the
primary. I killed it another 30 times in [three](https://github.com/NeshHari/sql-server-failover/actions/runs/52992140788)
[other](https://github.com/NeshHari/sql-server-failover/actions/runs/53003882184)
[runs](https://github.com/NeshHari/sql-server-failover/actions/runs/53004077417). The same server stayed the primary 27
times, and another one took over three times. No confirmed order was lost. One of the 30 tests is marked as failed, because
it stopped watching too soon to see the client recover. It now waits longer.

I ran the test without fencing another 16 times in the same three runs. Eleven of them lost confirmed orders, 385 in total,
and four lost none. In the remaining one, no server could stay the primary, and the database was still down when the test
gave up. Of the 385 lost orders, 257 had been sent to the shared address and 128 directly to the old primary.

SQL Server only confirms an order once a second server has it, but during split-brain the third server can replicate from
either primary. When the cluster returns to a single primary, the other copies resynchronise with it. I think that's how the
orders were lost. The test shows which ones are missing, not how it happened.

## Updating the servers

`./lab patch` updates one server at a time and leaves the primary for last. It only starts on a server if all three copies
are in sync and there is enough disk space. Afterwards the server must be running the newest kernel it has installed, with
no security updates outstanding except SQL Server's. SELinux must still confine SQL Server, and the server's copy must be in
sync again.

If the update or one of the checks after it fails, `./lab patch` rolls back the kernel and packages and stops the rollout.
To test the rollback, I took a batch of real updates, including a new kernel, and added
[one that stops SQL Server from starting](tests/bad-update/lab-sql-settings.spec). It changed 94 packages. After the
rollback, the installed packages and versions matched what was installed before the update. I haven't tested the other ways
an update can fail.

I excluded SQL Server's updates because they can change the database files. Reinstalling the old packages wouldn't undo
that.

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

SQL Server only confirms an order once a second server has it, so an isolated primary can't confirm orders. Pacemaker has a
separate rule. In this cluster it needs two of the three votes (quorum) to promote or fence a server.

systemd runs SQL Server on each server and restarts it after a crash. Pacemaker manages the availability group. It chooses
the primary, moves the shared address to it and handles fencing.

The power controls are on a second network, so Pacemaker can still switch off a server whose data network is down. If it
can't reach the power control either, it waits until someone confirms that the server is off.

## Problems I ran into

- After some takeovers, the third server never followed the new primary, so its copy stayed out of date. The fenced server
  had restarted and rejoined the cluster before the takeover was over. Pacemaker's log shows why that matters. While a
  server joins, the server running Pacemaker's plan skips its own steps ("Controller cannot attempt actions at this time").
  Here it skipped the step that makes its SQL Server follow the new primary. The log is in
  [the run that reproduced it](https://github.com/NeshHari/sql-server-failover/actions/runs/52999483788). A server now waits
  until it has been up for 90 seconds before it joins the cluster. Since then I have cut the primary's power, frozen it and
  disconnected it [ten more times each](https://github.com/NeshHari/sql-server-failover/actions/runs/53003882184), and all
  30 tests passed.
- When the host was busy, SQL Server sometimes crashed on one of the servers during its first start. The setup now starts
  SQL Server on one server at a time. If that first start crashes, the setup deletes the half-made files and tries again. It
  never does that once the server is set up.
- Pacemaker said that Microsoft's resource agent for availability groups wasn't installed, although it was. Pacemaker's
  agents use `which` to find their programs, and the `which` package was missing.
- All three servers were called "localhost". SQL Server takes its name from the hostname at its first start, so none of the
  three could find its own name in the availability group. The setup now sets each hostname first.
- My first check for two primaries missed them, because it only compared answers given at exactly the same moment. Now, if a
  server reports itself as the primary twice in a row, less than 2 seconds apart, the script treats it as the primary for
  the whole interval. The check has [tests of its own](tests/judge.py) too.

## Hardening

Before hardening, each server passed 218 of 421 checks in OpenSCAP's CIS Level 2 profile, or 52%. Afterwards it passed 414
of 423, or 98%. I left ten rules out of the hardening, and [this list](hardening/exceptions.txt) gives the reason for each.
Nine of them fail. The tenth passes anyway. A run is marked as failed if a server fails any rule that isn't on the list.

## Run it

You need an Intel or AMD machine with Linux, KVM and libvirt, 12 GB of free memory and 40 GB of disk. Install
[uv](https://docs.astral.sh/uv/), virt-install, qemu-img, xorriso, rpmbuild and createrepo_c first.

```bash
./lab setup          # tools, keys, certificates and passwords, all outside this directory
./lab up             # three servers, two networks and their power controls
./lab provision      # harden, then install SQL Server and the cluster
./lab verify         # three copies in sync, and fencing ready?
./lab scan           # score against CIS Level 2
./lab break unplug   # one of the ten tests
./lab patch          # update one server at a time
./lab down --yes     # delete the servers and their data
```

`./lab all` does the first five steps and then runs all ten tests. It leaves the servers running afterwards.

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
- A rollback needs the old packages. Rocky Linux
  [keeps them in its repositories](https://docs.rockylinux.org/10/teams/rel_eng/repo/) only until the next minor release.
- I left out the timings, because failover times could count as benchmark results.
  [SQL Server's licence](https://www.microsoft.com/content/dam/microsoft/usetm/documents/sql-server/sql-server-2025-developer,-express,-evaluation/retail/SQL_Server_2025_Developer_Express_and_Evaluation_Edition_English.pdf)
  requires Microsoft's written approval to publish benchmark results (section 5).

## Licence

Copyright © 2026 Nesh Hari, under the [MIT licence](LICENSE). The scripts download SQL Server from Microsoft. By running
them, you accept
[its licence](https://www.microsoft.com/content/dam/microsoft/usetm/documents/sql-server/sql-server-2025-developer,-express,-evaluation/retail/SQL_Server_2025_Developer_Express_and_Evaluation_Edition_English.pdf).
The Developer edition is only for development and testing.
