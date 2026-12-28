#!/bin/bash

# Fleet's default uninstall script only removes apps. Use the package receipt to
# remove the gh command and its man pages.

pkgutil --only-files --files com.github.cli | while IFS= read -r file; do
    rm -f "/$file"
done
pkgutil --forget com.github.cli || true
