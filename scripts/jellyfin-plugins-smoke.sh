#!/bin/sh
set -eu

plugins_dir=/config/plugins
list=/plugins/plugins.txt
repositories=/plugins/repositories.txt
log=/tmp/jellyfin.log
base=http://localhost:8096
update_task_id=f9b057c054e9e6daee4a88ffd146a403
pid=""
token=""
images=""
packages=""
failed=0

api() {
  curl -fsS -H 'Content-Type: application/json' \
    -H "Authorization: MediaBrowser Client=\"smoke\", Device=\"ci\", DeviceId=\"smoke\", Version=\"1.0\"${token:+, Token=\"$token\"}" \
    "$@"
}

fail() {
  echo "FAIL: $*" >&2
  failed=1
}

boot() {
  /jellyfin/jellyfin > "$log" 2>&1 &
  pid=$!
  i=0
  until curl -fsS http://localhost:8096/health 2>/dev/null | grep -q Healthy; do
    i=$((i + 1))
    if [ "$i" -gt 90 ] || ! kill -0 "$pid" 2>/dev/null; then
      tail -n 50 "$log" >&2
      echo "FAIL: jellyfin did not become healthy" >&2
      exit 1
    fi
    sleep 2
  done
}

halt() {
  kill "$pid"
  wait "$pid" || true
}

echo "### boot 1"
boot
halt

echo "### installer pass 2"
if ! sh /plugins/install-plugins.sh > /tmp/pass2.log 2>&1; then
  cat /tmp/pass2.log >&2
  fail "second installer pass failed"
fi
cat /tmp/pass2.log
if grep -qE '^(installed|removing)' /tmp/pass2.log; then
  fail "second installer pass changed plugins; jellyfin renamed, removed or added plugin directories"
fi

echo "### boot 2"
boot

declared=" configurations "
while read -r name repo tag _ _; do
  case "$name" in '' | '#'*) continue ;; esac
  set -- "$plugins_dir/${name}"_*/meta.json
  if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then
    fail "$name ($repo@$tag): expected one directory with meta.json, found: $*"
    continue
  fi
  dir=${1%/meta.json}
  declared="$declared${dir##*/} "
  status=$(sed -n 's/.*"status": *"\([^"]*\)".*/\1/p' "$1")
  abi=$(sed -n 's/.*"targetAbi": *"\([^"]*\)".*/\1/p' "$1")
  guid=$(sed -n 's/.*"guid": *"\([^"]*\)".*/\1/p' "$1")
  ver=$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$1")
  packages="$packages $name:$guid"
  echo "$name $repo@$tag status=$status targetAbi=${abi:-unknown}"
  [ "$status" = "Active" ] || fail "$name status is $status"
  if grep -q '"autoUpdate": *true' "$1"; then
    fail "$name autoUpdate is true"
  fi
  if [ -f "/icons/$name.png" ]; then
    if grep -q '"imagePath": *"icon.png"' "$1" && cmp -s "/icons/$name.png" "$dir/icon.png"; then
      images="$images $name:$guid:$ver"
    else
      fail "$name icon is not installed"
    fi
  fi
done < "$list"
for icon in /icons/*.png; do
  case "$declared" in *" $(basename "$icon" .png)_"*) ;; *) fail "icon $icon has no plugin in $list" ;; esac
done

for dir in "$plugins_dir"/*/; do
  entry=$(basename "$dir")
  case "$declared" in *" $entry "*) ;; *) fail "undeclared plugin directory $entry" ;; esac
done

api "$base/Startup/User" > /dev/null || true
api -X POST -d '{"Name":"smoke","Password":"smoke"}' "$base/Startup/User" > /dev/null || true
api -X POST "$base/Startup/Complete" > /dev/null || true
token=$(api -X POST -d '{"Username":"smoke","Pw":"smoke"}' "$base/Users/AuthenticateByName" \
  | sed -n 's/.*"AccessToken":"\([^"]*\)".*/\1/p' || true)
if [ -z "$token" ]; then
  fail "could not sign in to query the API"
else
  repos=$(api "$base/Repositories" || echo "request failed")
  declared_urls=$(grep -vE '^(#|$)' "$repositories" | cut -d' ' -f1)
  served_urls=$(echo "$repos" | grep -o '"Url":"[^"]*"' | sed 's/"Url":"\(.*\)"/\1/')
  echo "api repositories:"
  echo "$served_urls" | sed 's/^/  /'
  [ "$served_urls" = "$declared_urls" ] || fail "server repositories differ from $repositories"
  for package in $packages; do
    name=${package%%:*}
    api -o /dev/null "$base/Packages/$name?assemblyGuid=${package#*:}" \
      || fail "$name (${package#*:}) is not in any declared repository; its page shows no developer or repository"
  done
  echo "api packages found:$(echo "$packages" | sed 's/:[^ ]*//g')"
  task=$(api "$base/ScheduledTasks/$update_task_id" || echo "request failed")
  echo "api plugin update task: $(echo "$task" | grep -o '"Key":"[^"]*"\|"Triggers":\[[^]]*\]' | tr '\n' ' ')"
  echo "$task" | grep -q '"Key":"PluginUpdates"' \
    || fail "task $update_task_id is not PluginUpdates; Jellyfin renamed the task class, update update_task in install-plugins.sh"
  echo "$task" | grep -q '"Triggers":\[\]' || fail "plugin update task still has triggers"
  for image in $images; do
    name=${image%%:*}
    path=$(echo "${image#*:}" | tr ':' '/')
    api -o /dev/null "$base/Plugins/$path/Image" || fail "server does not serve the $name icon"
  done
  echo "api plugin icons served:$(echo "$images" | sed 's/:[^ ]*//g')"
fi

halt

echo "### installer pass 3"
cp /config/config/system.xml /tmp/system.xml
sh /plugins/install-plugins.sh > /tmp/pass3.log 2>&1 || fail "third installer pass failed"
cat /tmp/pass3.log
if [ -s /tmp/pass3.log ]; then
  diff /tmp/system.xml /config/config/system.xml >&2 || true
  fail "third installer pass changed something Jellyfin wrote back; the installer and Jellyfin disagree on format"
fi

if grep -iE 'plugin' "$log" | grep -iE 'error|exception|fail|not ?supported|malfunction' >&2; then
  echo "(plugin-related log lines above are informational)" >&2
fi

exit "$failed"
