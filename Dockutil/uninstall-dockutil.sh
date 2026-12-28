#!/bin/bash

# Fleet's default uninstall script only removes apps, and dockutil is a
# command-line tool.

rm -f /usr/local/bin/dockutil
pkgutil --forget dockutil.cli.tool || true
