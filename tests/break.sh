# shellcheck shell=bash
# Sourced by ./lab. Breaks one thing, watches what happens, and lets tests/judge.py decide.

other() { # any server but this one
  local node
  for node in $NODES; do if [[ $node != "$1" ]]; then echo "$node"; return; fi; done
}
is_primary() { [[ $(primary "$2") == "$1" ]]; }
took_over() { local now; now=$(primary "$2"); [[ -n $now && $now != "$1" ]]; }
note() { "$VENV/bin/python" -c 'import json, sys, time; print(json.dumps({"from": time.time(), "to": time.time(), "who": "lab", "what": sys.argv[1]}))' "$1" >>"$LOG"; }
in_sync() { # Pacemaker runs all three copies, and they have the same data
  [[ $(on sql1 sudo crm_resource --resource orders-clone --locate | grep -c 'is running on') == 3 ]] &&
    MANAGEMENT_NET=$MANAGEMENT_NET SHARED_IP=$SHARED_IP "$VENV/bin/python" "$ROOT/tests/watch.py" --state "$STATE" --check
}
boot() { on "$1" cat /proc/sys/kernel/random/boot_id; } # changes with every start
network_card() { virsh domiflist "$1" | awk '$3 == "sql-data" { print $5 }'; }

# If a test stops halfway, put back whatever it may have changed, fencing above all.
put_back() { # put_back OLD_PRIMARY HELPER
  virsh resume "$1" 2>/dev/null || virsh start "$1" 2>/dev/null || true
  virsh domif-setlink "$1" "$(network_card "$1")" up || true
  "$VENV/bin/vbmc" start "$1" 2>/dev/null || true
  on "$2" sudo pcs property set fencing-enabled=true || true
  on "$1" sudo nft delete table inet copying 2>/dev/null || true
}

# Only the server that Pacemaker chose to do the planning writes down what it decided, so this asks all three.
cluster_log() { # cluster_log SINCE
  local node
  for node in $NODES; do
    on "$node" sudo journalctl --no-pager --output=short-iso --since="$1" --unit=pacemaker --unit=corosync || true
  done | sort >"$LOG.cluster"
}

run_break() { # run_break NAME: check, start watching, break, repair, wait until whole again, judge
  local name=$1 old helper watcher power stuck=
  wait_until 600 "three copies in sync" in_sync # never start on a lab that has not recovered
  wait_until 600 "the last alerts to end" no_alerts
  old=$(primary sql1)
  [[ -n $old ]] || die "the cluster has no primary"
  helper=$(other "$old")
  LOG=$STATE/results/$name-$(date +%Y%m%dT%H%M%S).jsonl

  # libvirt says when a server really lost its power, whoever did it.
  virsh event --all --loop --timestamp >"$LOG.power" 2>/dev/null & power=$!
  MANAGEMENT_NET=$MANAGEMENT_NET SHARED_IP=$SHARED_IP "$VENV/bin/python" "$ROOT/tests/watch.py" --state "$STATE" >>"$LOG" & watcher=$!
  # shellcheck disable=SC2064 # fill in the values now, because they're gone when it runs
  trap "kill $watcher $power 2>/dev/null; put_back $old $helper >/dev/null" EXIT
  sleep 10

  say "$name: $old is the primary"
  "break_${name//-/_}" "$old" "$helper"

  (wait_until 900 "three copies in sync again" in_sync) || {
    cluster_log -25min
    grep -E 'pacemaker-(controld|schedulerd)' "$LOG.cluster" | head -n 400
    cmd_logs
    # Without fencing the copies can differ so much that no server can become the primary. That's a result too.
    [[ $name == unsafe ]] || exit 1
    note stuck; stuck=1
  }
  [[ -n $stuck ]] || (wait_until 600 "the alerts to end" no_alerts) || { cmd_alerts; exit 1; }
  sleep 30 # Microsoft's agent takes the other copies offline for a moment after it picks a primary, and the client can't write then
  kill "$watcher" "$power" || die "a watcher stopped early"
  wait "$watcher" "$power" 2>/dev/null || true
  trap - EXIT
  "$VENV/bin/python" "$ROOT/tests/watch.py" --state "$STATE" --orders >"$LOG.orders" || [[ -n $stuck ]]
  on "$helper" sudo crm_mon --one-shot --output-as=xml --include=fencing --fence-history=3 >"$LOG.fencing"
  cluster_log -20min
  "$VENV/bin/python" "$ROOT/tests/judge.py" "$name" "$old" "$LOG"
}

# A planned move, as before patching. Nothing is fenced.
break_move() {
  note break
  on "$1" sudo pcs resource move orders-clone "$2" --promoted --wait=120 >/dev/null
  wait_until 300 "another primary" took_over "$1" "$2"
}

# Only the SQL Server program dies. The server is healthy.
break_crash() {
  note break
  on "$1" sudo pkill -KILL -x sqlservr
  sleep 60
}

# The power goes. The cluster fences the server anyway, because it can't tell from outside that the server is off.
break_kill() {
  note break
  virsh destroy "$1" >/dev/null
  wait_until 300 "another primary" took_over "$1" "$2"
}

# The server hangs, still believing it is the primary.
break_freeze() {
  note break
  virsh suspend "$1" >/dev/null
  wait_until 300 "another primary" took_over "$1" "$2"
}

# The data network's cable is pulled. The server is healthy, but the other servers can't see it.
break_unplug() {
  local card
  card=$(network_card "$1")
  note break
  virsh domif-setlink "$1" "$card" down >/dev/null
  wait_until 300 "another primary" took_over "$1" "$2"
  virsh domif-setlink "$1" "$card" up >/dev/null
}

# The power goes, and the power control is gone too. The cluster can't be sure that the old primary
# is off, so it must wait for a person who has looked.
break_no_fence() {
  "$VENV/bin/vbmc" stop "$1"
  note break
  virsh destroy "$1" >/dev/null
  sleep 120
  [[ $(virsh domstate "$1") == "shut off" ]] || die "$1 is not off, so the test can't confirm that it is"
  if took_over "$1" "$2"; then note early; fi
  note confirmed
  on "$2" sudo pcs stonith confirm "$1" --yes >/dev/null
  wait_until 300 "another primary" took_over "$1" "$2"
  "$VENV/bin/vbmc" start "$1"
  virsh start "$1" >/dev/null
}

# Only replication between the databases is blocked. The primary is healthy, keeps the shared address and
# still has the cluster's votes, so nothing but the rule that a write needs two servers protects the data.
break_copying() {
  on "$1" sudo nft -f - <<'RULES'
table inet copying {
  chain in { type filter hook input priority -10; tcp dport 5022 drop; tcp sport 5022 drop; }
  chain out { type filter hook output priority -10; tcp dport 5022 drop; tcp sport 5022 drop; }
}
RULES
  note break
  sleep 60
  note healed
  on "$1" sudo nft delete table inet copying
}

# The same hang as "freeze" with fencing switched off, to show what fencing prevents.
break_unsafe() {
  on "$2" sudo pcs property set fencing-enabled=false
  note break
  virsh suspend "$1" >/dev/null
  wait_until 300 "another primary" took_over "$1" "$2"
  sleep 5
  note resumed
  virsh resume "$1" >/dev/null
  sleep 30
  on "$2" sudo pcs property set fencing-enabled=true
}

# Every update, one server at a time, while the client keeps writing.
break_update() {
  local node
  local -A before
  for node in $NODES; do before[$node]=$(boot "$node"); done
  note break
  cmd_patch
  for node in $NODES; do [[ $(boot "$node") != "${before[$node]}" ]] || die "$node never restarted"; done
}

# An update that stops SQL Server from starting. The first server to get it must notice, go back to the old
# version, and the others must never get it.
break_bad_update() {
  local node version first
  local -A before
  local -A setting=([1]=Nice=0 [2]=ExecStartPre=/usr/bin/false)
  need rpmbuild; need createrepo_c
  remove_settings # from a run that was stopped halfway
  rm -rf "${STATE:?}/bad-update"
  for version in 1 2; do
    rpmbuild --quiet -bb --define "_topdir $STATE/bad-update/build" --define "_rpmdir $STATE/bad-update/$version" \
      --define "lab_version $version" --define "lab_setting ${setting[$version]}" "$ROOT/tests/bad-update/lab-sql-settings.spec"
  done
  settings_repo 1
  for node in $NODES; do on "$node" sudo dnf --quiet --assumeyes install lab-sql-settings >/dev/null; done
  settings_repo 2
  for node in $NODES; do before[$node]=$(boot "$node"); done
  note break
  if (cmd_patch); then die "the bad update was installed everywhere"; fi
  first=${NODES/$1/}; first=${first# }; first=${first%% *}
  for node in $NODES; do
    [[ $(on "$node" rpm -q --queryformat '%{VERSION}' lab-sql-settings) == 1 ]] || die "$node still has the bad update"
    [[ $node == "$first" || $(boot "$node") == "${before[$node]}" ]] || die "$node was touched after $first failed"
  done
  [[ $(boot "$first") != "${before[$first]}" ]] || die "$first never got the bad update"
  note stopped
  remove_settings
}
remove_settings() {
  local node
  for node in $NODES; do on "$node" "sudo dnf --quiet --assumeyes remove lab-sql-settings; sudo rm -rf /opt/lab-settings /etc/yum.repos.d/lab-settings.repo" >/dev/null; done
}
settings_repo() { # settings_repo VERSION: offer this version, and the ones before it, to every server
  local node
  mkdir -p "$STATE/bad-update/repo"
  cp "$STATE/bad-update/$1"/noarch/*.rpm "$STATE/bad-update/repo/"
  createrepo_c --quiet "$STATE/bad-update/repo"
  for node in $NODES; do
    tar -C "$STATE/bad-update/repo" -c . | on "$node" "sudo rm -rf /opt/lab-settings && sudo mkdir /opt/lab-settings && sudo tar --warning=no-timestamp -C /opt/lab-settings --no-same-owner -x &&
      printf '[lab-settings]\nname=lab-settings\nbaseurl=file:///opt/lab-settings\ngpgcheck=0\nmetadata_expire=1\n' | sudo tee /etc/yum.repos.d/lab-settings.repo >/dev/null"
  done
}
