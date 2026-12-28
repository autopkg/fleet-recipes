#!/bin/bash

# Fleet's default uninstall script only removes apps, and AutoPkg is a
# command-line tool. This keeps each user's recipes, overrides, cache and
# preferences.

for name in autopkgserver autopkginstalld; do
    daemon="/Library/LaunchDaemons/com.github.autopkg.$name.plist"
    [ -f "$daemon" ] && launchctl bootout system "$daemon" 2> /dev/null
    rm -f "$daemon"
done

rm -f /usr/local/bin/autopkg
rm -rf /Library/AutoPkg
pkgutil --pkgs | grep -i '^com\.github\.autopkg' | while IFS= read -r pkg_id; do
    pkgutil --forget "$pkg_id"
done
exit 0
