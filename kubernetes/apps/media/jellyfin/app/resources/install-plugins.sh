#!/bin/sh
set -eu

plugins_dir=/config/plugins
list=/plugins/plugins.txt
repositories=/plugins/repositories.txt
icons=/icons
system_xml=/config/config/system.xml
update_task=/config/config/ScheduledTasks/f9b057c0-54e9-e6da-ee4a-88ffd146a403.js
work=$(mktemp -d)
keep=" configurations "

mkdir -p "$plugins_dir"

while read -r name repo tag asset sha256; do
  case "$name" in '' | '#'*) continue ;; esac
  version=${tag##*/}
  version=${version#v}
  asset=$(echo "$asset" | sed "s/%v/$version/g")

  dir=""
  for marker in "$plugins_dir/${name}"_*/.sha256; do
    if [ -f "$marker" ] && [ "$(cat "$marker")" = "$sha256" ]; then
      dir=${marker%/.sha256}
      break
    fi
  done

  if [ -z "$dir" ]; then
    zip="$work/$name.zip"
    wget -q -O "$zip" "https://github.com/$repo/releases/download/$tag/$asset"
    if ! echo "$sha256  $zip" | sha256sum -c -s; then
      echo "sha256 mismatch: $name $repo@$tag $asset" >&2
      exit 1
    fi
    unzip -q "$zip" -d "$work/$name"
    meta_version=$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$work/$name/meta.json" 2>/dev/null | head -n 1)
    dir="$plugins_dir/${name}_${meta_version:-$version}"
    rm -rf "$dir"
    mv "$work/$name" "$dir"
    echo "$sha256" > "$dir/.sha256"
    echo "installed $name $repo@$tag"
  fi

  if [ -f "$dir/meta.json" ]; then
    if grep -q '"autoUpdate"' "$dir/meta.json"; then
      sed -i 's/"autoUpdate": *true/"autoUpdate": false/' "$dir/meta.json"
    else
      sed -i '1s/^{/{ "autoUpdate": false,/' "$dir/meta.json"
    fi
    if [ -f "$icons/$name.png" ]; then
      cmp -s "$icons/$name.png" "$dir/icon.png" || cp "$icons/$name.png" "$dir/icon.png"
      if ! grep -q '"imagePath": *"icon.png"' "$dir/meta.json"; then
        if grep -q '"imagePath"' "$dir/meta.json"; then
          sed -i -E 's/"imagePath": *(null|"[^"]*")/"imagePath": "icon.png"/' "$dir/meta.json"
        else
          sed -i '1s/^{/{ "imagePath": "icon.png",/' "$dir/meta.json"
        fi
        echo "set icon for $name"
      fi
    fi
  fi
  keep="$keep${dir##*/} "
done < "$list"

for dir in "$plugins_dir"/*/; do
  base=$(basename "$dir")
  case "$keep" in *" $base "*) continue ;; esac
  echo "removing undeclared plugin $base"
  rm -rf "$dir"
done

if [ -f "$system_xml" ] && grep -q '<PluginRepositories' "$system_xml"; then
  {
    echo "  <PluginRepositories>"
    while read -r url repo_name; do
      case "$url" in '' | '#'*) continue ;; esac
      echo "    <RepositoryInfo>"
      echo "      <Name>$repo_name</Name>"
      echo "      <Url>$url</Url>"
      echo "      <Enabled>true</Enabled>"
      echo "    </RepositoryInfo>"
    done < "$repositories"
    echo "  </PluginRepositories>"
  } | sed 's/&/\&amp;/g' > "$work/repositories.xml"
  awk -v block="$work/repositories.xml" '
    /<PluginRepositories/ { while ((getline line < block) > 0) print line; skip = !/\/>|<\/PluginRepositories>/; next }
    skip && /<\/PluginRepositories>/ { skip = 0; next }
    !skip
  ' "$system_xml" > "$system_xml.tmp"
  if [ "$(cat "$system_xml.tmp")" = "$(cat "$system_xml")" ]; then
    rm "$system_xml.tmp"
  else
    mv "$system_xml.tmp" "$system_xml"
    echo "set plugin repositories in system.xml"
  fi
fi

if [ "$(cat "$update_task" 2>/dev/null)" != "[]" ]; then
  mkdir -p "${update_task%/*}"
  echo "[]" > "$update_task"
  echo "removed triggers from the plugin update task"
fi

rm -rf "$work"
