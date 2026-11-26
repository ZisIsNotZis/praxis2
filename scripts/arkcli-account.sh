#!/bin/bash
# Run the official Ark CLI with a separate on-disk login for each Pi route.
set -euo pipefail

usage() {
    echo "Usage: $0 {volcengine|volcengine2|volcengine3} <arkcli command> [args...]" >&2
    exit 2
}
(( $# >= 2 )) || usage
case "$1" in
    volcengine|volcengine2|volcengine3) account=$1 ;;
    *) usage ;;
esac
shift

state=~/.local/state/praxis2/arkcli
cli=${ARKCLI_BIN:-"$state/arkcli"}
if [[ ! -x "$cli" ]]; then
    cli=$(command -v arkcli) || {
        echo "Set ARKCLI_BIN to the absolute path of the Linux Ark CLI." >&2
        exit 1
    }
fi

umask 077
mkdir -p -- ~/.arkcli "$state/$account"
exec bwrap --bind / / --bind "$state/$account" ~/.arkcli \
    --unsetenv ARK_API_KEY -- "$cli" "$@"
