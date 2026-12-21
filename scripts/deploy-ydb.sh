#!/bin/sh
# Queue the pinned update and smoke query through the same reservation as every
# YDB experiment. Never fall back to another slice if the target is busy.
set -eu
if [ "$#" -ne 3 ] || [ -z "$3" ]; then
    echo "Usage: $0 TASK_ID FULL_DELIVERED_REVISION SLICE_NAME" >&2
    exit 2
fi
cd "$(dirname "$0")/.."
exec python3 -m zavod experiment "$1" 'SELECT 1 AS ready;' \
    --revision "$2" --deployment ydb --slice "$3" \
    --pass-condition 'The updated YDB database returns a single row with ready equal to 1.'
