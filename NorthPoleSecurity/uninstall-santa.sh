#!/bin/bash

# Santa's installer moves the app into /Applications after installing it
# somewhere else, so Fleet's default uninstall script doesn't find it.
#
# Based on Santa's own uninstall script:
# https://github.com/northpolesec/santa/blob/main/Conf/uninstall.sh
# Like that script, this keeps Santa's databases and logs.

# This can take up to 60 seconds.
if [ -x /Applications/Santa.app/Contents/MacOS/Santa ]; then
    /Applications/Santa.app/Contents/MacOS/Santa --unload-system-extension
fi

for service in bundleservice metricservice syncservice; do
    launchctl remove "com.northpolesec.santa.$service" 2> /dev/null
    rm -f "/Library/LaunchDaemons/com.northpolesec.santa.$service.plist"
done
sleep 1

console_user=$(stat -f '%u' /dev/console)
if [ -n "$console_user" ]; then
    launchctl asuser "$console_user" launchctl remove com.northpolesec.santa 2> /dev/null
fi

rm -rf /Applications/Santa.app
rm -f /Library/LaunchAgents/com.northpolesec.santa.plist
rm -f /private/etc/asl/com.northpolesec.santa.asl.conf
rm -f /private/etc/newsyslog.d/com.northpolesec.santa.newsyslog.conf
rm -f /usr/local/bin/santactl
rm -f /usr/local/share/zsh/site-functions/_santactl
killall -HUP syslogd 2> /dev/null

pkgutil --forget com.northpolesec.santa
exit 0
