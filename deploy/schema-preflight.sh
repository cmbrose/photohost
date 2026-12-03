#!/bin/bash
# Called under deploy.lock. The normal start stages a native, read-only SQLite checker
# from the newly built image. Boot can then check the real database without starting Docker.
stage_schema_preflight() (
    set -euo pipefail
    local commit=$1 base=$root/run/schema-preflight temporary= cid= created
    [[ $commit =~ ^[0-9a-f]{40,64}$ ]] || die "Invalid schema checker release"
    protected_dir "$root/run" || die "Schema checker run directory is not protected"
    if [[ ! -e $base && ! -L $base ]]; then install -d -m 0755 "$base"; fi
    protected_dir "$base" || die "Schema checker directory is not protected"
    temporary=$(mktemp -d "$base/.new.XXXXXXXX")
    cleanup_schema_stage() {
        if [[ -n $cid ]]; then docker rm "$cid" >/dev/null 2>&1 || true; fi
        rm -rf -- "$temporary"
    }
    trap cleanup_schema_stage EXIT
    # Never start the export container: its only purpose is to read a built artifact.
    if [[ -n ${PHOTOHOST_NATIVE_CONFIG:-} ]]; then
        created=$(docker create --name "photohost-native-$PHOTOHOST_NATIVE_JOB-schema-export" \
            --network none --entrypoint /bin/true photohost:candidate)
    else
        created=$(docker create --network none --entrypoint /bin/true photohost:candidate)
    fi
    [[ $created =~ ^[0-9a-f]{64}$ ]] || die "Could not create schema checker export container"
    cid=$created
    docker cp "$cid:/usr/local/bin/photohost-schema-preflight" "$temporary/check"
    docker rm "$cid" >/dev/null
    cid=
    [[ -f $temporary/check && ! -L $temporary/check ]] || die "Missing native schema checker in built image"
    chown 0:0 "$temporary/check"
    chmod 0555 "$temporary/check"
    timeout 10 "$temporary/check" --self-test || die "Native schema checker is not usable on this distro"
    if [[ ! -e $base/$commit && ! -L $base/$commit ]]; then install -d -m 0755 "$base/$commit"; fi
    protected_dir "$base/$commit" || die "Release schema checker directory is not protected"
    mv -Tf -- "$temporary/check" "$base/$commit/check"
)

check_boot_schema() {
    local commit=$1 base=$root/run/schema-preflight mode path
    [[ $commit =~ ^[0-9a-f]{40,64}$ ]] || return 1
    for path in "$root/run" "$base" "$base/$commit"; do
        protected_dir "$path" || { echo "Missing or unprotected schema checker directory: $path" >&2; return 1; }
    done
    local checker=$base/$commit/check
    [[ -f $checker && ! -L $checker && -x $checker && $(stat -c %u "$checker") == 0 ]] ||
        { echo "Native schema checker is missing or unprotected; normal deployment must stage it first" >&2; return 1; }
    mode=$(stat -c %a "$checker") && (( (8#$mode & 0022) == 0 )) || return 1
    timeout 30 "$checker" "$root/db/photos.sqlite" "$root/releases/$commit/contracts"
}
