#!/usr/bin/env bash
# Applies the security guide's own fixes for CIS Level 2, except for the rules in exceptions.txt.
set -euo pipefail
guide=/usr/share/xml/scap/ssg/content/ssg-rl10-ds.xml
# How the server scores before any of the fixes, to compare with ./lab scan afterwards.
oscap xccdf eval --profile cis --results /root/before.xml "$guide" >/root/before.log 2>&1 || [[ $? == 2 ]]
skip=()
while read -r rule _; do skip+=(--unselect "$rule"); done < <(grep -vE '^(#|$)' /root/exceptions.txt)
autotailor --new-profile-id lab --output /root/tailoring.xml "${skip[@]}" "$guide" cis
# 2 only means that some rules still fail, which the scan at the end counts.
oscap xccdf eval --remediate --tailoring-file /root/tailoring.xml --profile lab \
  --results /root/hardening.xml "$guide" >/root/hardening.log 2>&1 || [[ $? == 2 ]]
# Two things to tidy up after the guide's fixes. The guide wants only one logging service, and this profile is written
# for journald, so rsyslog goes. The fixes also install a log receiver that nothing here should use.
systemctl disable --now rsyslog.service
systemctl mask --now systemd-journal-remote.socket
# A bad fix could lock everyone out or stop the server from starting, so check the mounts and the SSH settings first.
findmnt --verify >/dev/null
sshd -t
touch /root/hardened
