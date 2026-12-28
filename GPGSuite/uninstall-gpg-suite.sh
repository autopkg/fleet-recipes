#!/bin/bash

# GPG Suite's installer moves its files into place after installing them
# somewhere else, so Fleet's default uninstall script doesn't find them.
#
# Based on the uninstall script in GPG Suite's own uninstaller. Unlike that
# script, this keeps each user's settings. Neither one removes keys (~/.gnupg).

console_user=$(stat -f '%u' /dev/console)
for plist in /Library/LaunchAgents/org.gpgtools.*.plist; do
    [ -f "$plist" ] || continue
    launchctl bootout "gui/$console_user" "$plist" 2> /dev/null
    rm -f "$plist"
done
for plist in /Library/LaunchDaemons/org.gpgtools.*.plist; do
    [ -f "$plist" ] || continue
    launchctl bootout system "$plist" 2> /dev/null
    rm -f "$plist"
done
killall "GPG Keychain" GPGServices gpg-agent dirmngr 2> /dev/null

rm -rf "/Applications/GPG Keychain.app"
rm -rf "/Library/Application Support/GPGTools"
rm -rf /Library/Frameworks/Libmacgpg.framework
rm -rf /Library/Mail/Bundles/GPGMail.mailbundle
rm -rf /Library/Mail/Bundles/GPGMailLoader*.mailbundle
rm -rf /Library/PreferencePanes/GPGPreferences.prefPane
rm -rf /Library/Services/GPGServices.service
rm -rf /usr/local/MacGPG2
rm -f /private/etc/manpaths.d/MacGPG2 /private/etc/paths.d/MacGPG2

# Only remove links that point to this copy of GnuPG, not Homebrew's.
for name in gpg gpg2 gpg-agent; do
    if [[ "$(readlink "/usr/local/bin/$name")" == *MacGPG2* ]]; then
        rm -f "/usr/local/bin/$name"
    fi
done

pkgutil --pkgs | grep '^org\.gpgtools\.' | while IFS= read -r pkg_id; do
    pkgutil --forget "$pkg_id"
done
exit 0
