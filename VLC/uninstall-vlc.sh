#!/bin/bash

# Fleet's default uninstall script looks for receipts named after the bundle IDs
# inside the app. This package's own ID is different, so the default script finds
# no receipt and removes nothing.

rm -rf "/Applications/VLC.app"
pkgutil --forget org.videolan.vlc.pkg || true
