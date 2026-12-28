#!/bin/bash

# Fleet's default uninstall script only removes apps, and Icon Grabber is a
# command-line tool.

rm -f /usr/local/bin/icongrabber
rm -f /usr/local/share/man/man1/icongrabber.1
pkgutil --forget com.macadmins.icongrabber || true
