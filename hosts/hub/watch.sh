# hub-watch (alerts.nix), hourly: alerts when backups fail, or when this box isn't
# running hub's main. Either could otherwise go unnoticed for weeks.
#
# A problem alerts once two checks in a row have seen it, so a passing network error or a
# build in progress doesn't, then once a day until it's gone.

repo=https://github.com/WaqasAliAbbasi/hub.git
state=${STATE_DIRECTORY:?set by the unit}

age() { echo $(($(date +%s) - $(stat -c %Y "$1"))); }

# report <name> <title> <message>: an empty message means all is well.
report() {
  local seen=$state/$1.seen alerted=$state/$1.alerted
  if [ -z "$3" ]; then rm -f "$seen" "$alerted"; return; fi
  echo "$2: $3"
  if [ ! -e "$seen" ]; then touch "$seen"; return; fi
  if [ -e "$alerted" ] && [ "$(age "$alerted")" -lt 84600 ]; then return; fi
  if hub-alert "$2" "$3"; then touch "$alerted"; fi
}

backups() {
  local last=/srv/platform/backup/last-success
  if [ ! -e "$last" ] || [ "$(age "$last")" -gt 10800 ]; then
    echo "No backup has reached storage in over 3 hours. See: journalctl -u backup"
  elif systemctl is-failed --quiet backup.service; then
    echo "Backups run, but report a problem. See: journalctl -u backup"
  elif systemctl is-failed --quiet backup-prune.service; then
    echo "Old backups aren't being cleaned up. See: journalctl -u backup-prune"
  fi
}

# Why the box isn't running the commit $1, from comin's own state. Compared with what is
# running, not with the last deployment: a commit that changes nothing here (docs, say)
# is built but never deployed.
updates() {
  local status
  if ! status=$(comin status --json); then
    echo "comin isn't answering. See: journalctl -u comin"
    return
  fi
  jq -r --arg main "$1" --arg running "$(readlink -f /run/current-system)" '
    (.fetcher.git_repository_status // {}) as $git
    | (.builder.generation // {}) as $built
    | ([$git.remotes[]?.main.error_msg // empty | select(. != "")] | first // "") as $refused
    | if $built.source.git.selected_commit_id == $main and $built.out_path == $running
         and .deployer.deployment.status != "failed" then empty
      elif $refused != "" then "main was refused: \($refused)"
      elif $git.selected_commit_id == $main and $git.selected_commit_signed == false then
        "The newest commit on main isn'\''t signed by you or GitHub."
      elif $built.source.git.selected_commit_id == $main and $built.eval_status == "failed" then
        "The newest commit on main doesn'\''t evaluate."
      elif $built.source.git.selected_commit_id == $main and $built.build_status == "failed" then
        "The newest commit on main doesn'\''t build."
      elif $built.source.git.selected_commit_id == $main and .deployer.deployment.status == "failed" then
        "The newest commit on main failed to deploy."
      else "It isn'\''t running the newest commit on main." end
    | if . == "" then . else . + " See: comin status" end
  ' <<<"$status" || echo "comin's status couldn't be read. See: comin status"
}

report backup "hub: backup problem" "$(backups)"

# GitHub not answering says nothing about the box.
if main=$(git ls-remote --exit-code "$repo" refs/heads/main | cut -f1); then
  report updates "hub: not updating" "$(updates "$main")"
fi
