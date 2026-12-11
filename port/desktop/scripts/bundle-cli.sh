#!/bin/sh
set -eu
exec node "$(dirname "$0")/bundle-cli.js" "$@"
