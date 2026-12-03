#!/bin/bash
set -euo pipefail
umask 022
root=/srv/photohost
native=false
if [[ -n ${PHOTOHOST_NATIVE_CONFIG:-} ]]; then
    root=$(python3 "${PHOTOHOST_NATIVE_TOOL:?}" _root)
    native=true
else
    test "${WSL_DISTRO_NAME:-}" = photohost
fi
test -d "${PHOTOHOST_SOURCE:?}"
test -f "${PHOTOHOST_ARCHIVE:?}"
commit=${PHOTOHOST_COMMIT:?}
[[ $commit =~ ^[0-9a-f]{40,64}$ ]]
if [[ ${1:-} == initialize ]]; then
    install -d "$root"
else
    [[ ${1:-} == sync && -d $root/app ]]
fi
[[ ! -L $root && $(stat -c %u "$root") == 0 ]] && (( (8#$(stat -c %a "$root") & 0022) == 0 )) ||
    { echo "PhotoHost root must be protected" >&2; exit 1; }
exec 9>>"$root/deploy.lock"
flock -w 900 9 || { echo "Another PhotoHost deploy is still running" >&2; exit 1; }
if [[ $native == true ]]; then python3 "$PHOTOHOST_NATIVE_TOOL" _guard; fi
current=$(head -n1 "$root/deployed-commit" 2>/dev/null || true)
if [[ ${PHOTOHOST_FORCE:-0} != 1 && $current != "${PHOTOHOST_EXPECTED_DEPLOYED:-}" ]]; then
    echo "Deployed commit changed to '$current' during sync; merge it and retry" >&2
    exit 1
fi
install -d "$root/releases"
if [[ ! -d $root/releases/$commit ]]; then
    stage=$(mktemp -d "$root/releases/.stage.XXXXXX")
    tar -xf "$PHOTOHOST_ARCHIVE" --no-same-owner --no-same-permissions -C "$stage"
    chmod 0755 "$stage"
    ln -s "$root/.env" "$stage/.env"
    mv -T "$stage" "$root/releases/$commit"
fi
if [[ $1 == initialize && ! -e $root/app ]]; then
    if [[ $native == true ]]; then
        [[ -f $root/.env && ! -L $root/.env ]] || { echo "Restore the canonical .env before native staging" >&2; exit 1; }
    else
        (umask 077; set -C; : > "$root/.env")
    fi
    ln -s "$root/releases/$commit" "$root/app"
fi
printf '%s\n%s\nbranch=%s\ndirty=%s\nforced=%s\nsource=%s\n' "$commit" "$current" \
    "$PHOTOHOST_BRANCH" "$PHOTOHOST_DIRTY" "$PHOTOHOST_FORCE" "$PHOTOHOST_SOURCE" > "$root/pending.tmp"
mv -T "$root/pending.tmp" "$root/pending"
echo "Staged $commit. The serving tree and deployed marker have not changed."
