#!/usr/bin/env bash
# Run as the build user on Linux. Only build trusted revisions: ya runs as this user.
set -euo pipefail
umask 077

fail() {
    printf 'build-ydbd: %s\n' "$1" >&2
    exit 1
}

[[ $# == 3 && $1 == /* && $3 == /* ]] ||
    fail "Usage: $0 /absolute/ydb-checkout FULL_REVISION /absolute/private-output"
checkout=$1
revision=$2
output=$3
[[ -e $checkout/.git ]] || fail "Expected a local Git checkout"
[[ $revision =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]] || fail "Expected a full lowercase Git commit ID"

mkdir -p -- "$output"
[[ -O $output && ! -L $output && $(stat -c %a -- "$output") == 700 ]] ||
    fail "Use a private output directory owned by the build user with mode 0700"
destination=$output/$revision
[[ ! -e $destination && ! -L $destination ]] || fail "Already exists: $destination"

# Stage on the destination filesystem so the complete bundle appears in one rename.
work=$(mktemp -d "$output/.build-ydbd.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
mkdir "$work/home" "$work/tmp" "$work/bundle"

# Borrow only Git objects. Keep the index, checkout, Git configuration and temporary
# files private, even when invoked from another worktree or a Git hook.
clean=(env -i PATH="$PATH" HOME="$work/home" TMPDIR="$work/tmp" GIT_CONFIG_NOSYSTEM=1
       GIT_ALLOW_PROTOCOL=file GIT_NO_REPLACE_OBJECTS=1)
if [[ $("${clean[@]}" git -C "$checkout" rev-parse --is-shallow-repository) == true ]]; then
    # Git ignores --local for shallow clones. Fetch the exact commit since
    # another Builder slot can move the cache's advertised branch at any time.
    format=$("${clean[@]}" git -C "$checkout" rev-parse --show-object-format)
    "${clean[@]}" git init --quiet --object-format="$format" "$work/source"
    "${clean[@]}" git -C "$work/source" fetch --quiet --no-tags --update-shallow -- "$checkout" "$revision"
else
    "${clean[@]}" git clone --quiet --local --shared --no-checkout -- "$checkout" "$work/source"
fi
(
    cd "$work/source"
    "${clean[@]}" git checkout --quiet --detach "$revision"
    [[ $("${clean[@]}" git rev-parse --verify HEAD) == "$revision" ]] || fail "Expected a commit ID"
    "${clean[@]}" YA_CACHE_DIR="${YA_CACHE_DIR:-$HOME/.ya}" YA_TOKEN_PATH=/dev/null ./ya make -r ydb/apps/ydbd || {
        printf 'ya make failed (exit %s)\n' "$?" >&2
        exit 42  # Machine-readable compilation failure for Builder.
    }
)

# ya can leave a symlink into its cache. Publish an independent executable.
binary=$work/source/ydb/apps/ydbd/ydbd
[[ -f $binary && -s $binary && -x $binary ]] || fail "Build did not produce an executable ydbd"
bundle=$work/bundle
cp -L -- "$binary" "$bundle/ydbd"
checksum=$(sha256sum < "$bundle/ydbd")
printf '%s\n' "${checksum%% *}" > "$bundle/sha256"
printf '%s\n' "$revision" > "$bundle/revision"

# GNU mv can return success when a concurrent build has already published.
mv -nT -- "$bundle" "$destination"
[[ ! -e $bundle ]] || fail "Already exists: $destination"
printf '%s\n' "$destination"
