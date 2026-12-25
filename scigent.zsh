#!/bin/zsh
# Run scigent from this source checkout (macOS default shell): DB server -> core -> native window.
# Same behaviour, options and environment variables as scigent.sh, which holds the single copy of
# the logic (POSIX sh, present on every macOS). See scigent.sh for usage.
exec /bin/sh "${0:A:h}/scigent.sh" "$@"
