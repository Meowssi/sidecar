#!/bin/sh
# Choose a project on the page. Pass --project <folder> to select it now.
here="$(cd "$(dirname "$0")" && pwd)"
cd "$here" || exit 1
PYTHONPATH="$here${PYTHONPATH:+:$PYTHONPATH}" python3 -m sidecar "$@"
rc=$?
if [ "$rc" -ne 0 ] && [ -t 0 ]; then
    printf '\nSidecar stopped with an error. Read the lines above. Press Enter to close.'
    read -r _
fi
exit "$rc"
