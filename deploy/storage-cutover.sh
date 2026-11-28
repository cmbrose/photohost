#!/bin/bash
# Coordinated moves of the originals store between the distro disk and a Windows volume.
# Run as root in the photohost distro, from an immutable release, by Move-PhotoHostOriginals.ps1:
#
#   COMMAND <resolved Windows folder> <volume GUID> <migration id seen by Windows or '-'> [verify mode]
#
# Every copy writes a manifest of the files it wrote. cutover refuses to run unless a full checksum
# pass and every later manifest were verified, so each file is hashed after its last write.
# Nothing here deletes originals: the distro copy is kept as originals.c-premigration.
set -euo pipefail
root=/srv/photohost
die() { echo "$*" >&2; exit 1; }
[[ ${WSL_DISTRO_NAME:-} == photohost ]] || die "Run only in the dedicated photohost distro"
(( EUID == 0 )) || die "Run as root"
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$here/storage.sh"
stage=/mnt/photohost-originals-new
work=$root/run/storage-migration
image=photohost:local
keep=$root/originals.c-premigration
mount_options=uid=1000,gid=1000,umask=022,fmask=133

check_winpath() {
    [[ $1 =~ ^[A-Za-z]:\\[A-Za-z0-9_][A-Za-z0-9._-]*(\\[A-Za-z0-9_][A-Za-z0-9._-]*)*$ ]] || die "Invalid Windows folder path: $1"
}

# Stream the migration tool in a locked-down one-off container: run_tool <volume>... -- <tool arguments>
run_tool() {
    local -a volumes=()
    if [[ $1 == --closed-db ]]; then
        shift
        volumes+=(--tmpfs /db-view:rw,noexec,nosuid,nodev,size=2m,uid=1000,gid=1000,mode=0700
                  --mount "type=bind,src=$root/db/photos.sqlite,dst=/db-view/photos.sqlite,readonly")
    fi
    while [[ $1 != -- ]]; do volumes+=(-v "$1"); shift; done
    shift
    docker image inspect "$image" >/dev/null 2>&1 || die "Image $image is missing; build the release first"
    docker run --rm --name photohost-storage-migration --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
        --user 1000:1000 --memory 512m --cpus 2 -e PYTHONDONTWRITEBYTECODE=1 --entrypoint photohost-entrypoint \
        -v "$here/storage_migrate.py:/storage_migrate.py:ro" "${volumes[@]}" "$image" python -u /storage_migrate.py "$@"
}

prepare_work() {
    if [[ -e $work || -L $work ]]; then
        [[ ! -L $work && -d $work && $(stat -c %u "$work") == 0 ]] && (( (8#$(stat -c %a "$work") & 0022) == 0 )) ||
            die "Unsafe migration evidence directory; preserve it separately before beginning a new migration"
    fi
    install -d -m 2750 -o 0 -g 1000 "$work"
}

# Same lock as sync/start/stop, so a deploy cannot start halfway through a switch.
take_lock() {
    exec 9>>"$root/deploy.lock"
    flock -w 900 9 || die "Another PhotoHost deploy is still running"
}

ensure_stage() {
    local have
    check_winpath "$1"
    have=$(mounted_windows_path "$stage")
    if [[ -z $have ]]; then
        ! is_mount_point "$stage" || die "Unexpected filesystem at the staging mount"
        install -d "$stage"
        mount -t drvfs "$1" "$stage" -o "$mount_options" || die "Could not mount $1. Is the drive connected?"
        have=$(mounted_windows_path "$stage")
    fi
    [[ ${have,,} == "${1,,}" ]] || die "$stage is mounted from '$have', not '$1'"
}

check_identity() {
    local dir=$1 token=$1/.photohost-migration-id id=-
    if [[ -e $token || -L $token ]]; then
        [[ -f $token && ! -L $token ]] || die "Invalid migration identity"
        id=$(cat "$token")
        [[ $id =~ ^[0-9a-f]{32}$ ]] || die "Invalid migration identity"
    fi
    [[ $id == "$windows_id" ]] || die "Windows and the distro see different migration identities; resolve the volume again"
    if [[ $id == - ]]; then
        [[ $command == catch-up || ( $command == verify && $mode == full ) ]] &&
            [[ ! -e $root/storage.conf && ! -e $dir/$ORIGINALS_MARKER && ! -L $dir/$ORIGINALS_MARKER ]] ||
            die "Destination has no migration identity; verify full before marking or switching"
        id=$(tr -d '-' < /proc/sys/kernel/random/uuid)
        (set -C; printf '%s\n' "$id" > "$token") || die "Could not initialize migration identity"
        windows_id=$id
    fi
    migration_id=$id
    marker=-
    if [[ -e $dir/$ORIGINALS_MARKER || -L $dir/$ORIGINALS_MARKER ]]; then
        marker=$(marker_store_id "$dir/$ORIGINALS_MARKER")
        [[ $marker == "$id" ]] || die "The store marker does not match the migration identity"
    fi
}

# Include the directory itself, not just its mutable drive letter or a copied token.
stage_proof() {
    check_identity "$stage"
    local folder=${winpath:3} node boot
    node=$(stat -Lc '%d:%i' "$stage")
    boot=$(cat /proc/sys/kernel/random/boot_id)
    scope="$guid ${folder,,} $migration_id $boot $node"
    proof="$scope $marker"
}

retained_record() {
    local node digest
    node=$(stat -c '%i' "$1") || return 1
    digest=$(sha256sum "$work/retained.names") || return 1
    printf '%s\n' "$guid ${winpath:3} $migration_id $node ${digest%% *}"
}

check_retained() {
    [[ -d $keep && ! -L $keep && ! $keep -ef $root/originals &&
       $(stat -c %d "$keep") == "$(stat -c %d "$root")" ]] || die "Retained originals must be a distinct plain distro directory"
    awk -v p="$keep" '$2 == p || index($2,p "/") == 1 {bad=1} END {exit bad}' "$mounts_file" ||
        die "Unexpected mount in the retained directory"
    local actual saved
    actual=$(retained_record "$keep")
    saved=$(cat "$work/retained-store")
    [[ $saved == "$actual" ]] ||
        die "Retained directory does not match the cutover record"
}

check_live() {
    local pinned folder store have config
    config=$(storage_config) || die "Invalid storage.conf"
    read -r pinned folder store <<< "$config"
    have=$(mounted_windows_path "$root/originals")
    [[ $guid == "$pinned" && ${have,,} == "${winpath,,}" && ${winpath:3} == "$folder" ]] ||
        die "Live originals are not mounted from the pinned volume and folder"
    check_identity "$root/originals"
    [[ $marker == "$store" ]] || die "Live originals are not the pinned store"
}

# No container may be able to write the originals or database (stopped ones are harmless).
quiesced() {
    local id ids mounts source rw processes process
    if ! docker info >/dev/null 2>&1; then
        [[ ${1:-} == --allow-stopped ]] ||
            die "dockerd is not running. Start the services with Start-PhotoHost.ps1, stop them with Stop-PhotoHost.ps1, then retry"
        # Only pre-config recovery can run without Docker. A failed API call alone proves nothing:
        # containerd/shims can keep writers alive after dockerd exits.
        processes=$(ps -e -o comm=) || die "Could not inspect runtime processes; writer check failed"
        [[ -n $processes ]] || die "Empty runtime process inspection; writer check failed"
        while read -r process; do
            case "$process" in
                dockerd|containerd|containerd-shim*|runc*|docker-proxy)
                    die "Docker is unreachable but runtime processes remain; keep PhotoHost stopped and inspect the runtime. Writer safety is unknown" ;;
            esac
        done <<< "$processes"
        [[ ! -e /var/run/docker.sock && ! -L /var/run/docker.sock ]] ||
            die "Docker is unreachable but its socket remains; keep PhotoHost stopped and inspect the runtime; writer check failed"
        return 0
    fi
    ids=$(docker ps -q) || die "Could not list running containers; writer check failed"
    for id in $ids; do
        mounts=$(docker inspect -f '{{range .Mounts}}{{.Source}}|{{.RW}}{{println}}{{end}}' "$id") ||
            die "Could not inspect running container; writer check failed"
        [[ -n $mounts ]] || continue
        while IFS='|' read -r source rw; do
            [[ $rw == true || $rw == false ]] || die "Invalid mount inspection; writer check failed"
            [[ $rw == true ]] || continue
            case $source in
                "$root/originals" | "$root/originals/"* | "$keep" | "$keep/"* | "$stage" | "$stage/"* | "$root" | /srv | /)
                    die "Container ${id:0:12} can still write the originals; run Stop-PhotoHost.ps1 first" ;;
                "$root/db" | "$root/db/"*)
                    die "Container ${id:0:12} can still write the database; run Stop-PhotoHost.ps1 first" ;;
            esac
        done <<< "$mounts"
    done
}

closed_db_stamp() {
    local db=$root/db/photos.sqlite suffix
    [[ -f $db && ! -L $db ]] || die "Expected a regular database file"
    for suffix in -wal -shm -journal; do
        if [[ -e $db$suffix || -L $db$suffix ]]; then echo sidecars; return; fi
    done
    stat -c '%d:%i:%s:%y:%z' "$db"
}

verify_stopped() {
    local before after
    quiesced
    before=$(closed_db_stamp) || die "Could not inspect the stopped database"
    if [[ $before == sidecars ]]; then
        # Never hide a journal. Let SQLite use the complete read-only directory or refuse.
        run_tool "$root/db:/db:ro" "$@" --db /db/photos.sqlite ||
            die "Stopped database verification failed with its original sidecars; do not remove them"
    else
        # A clean last close removes WAL/SHM. Even mode=ro needs space to create empty ones.
        # Bind only the checked file read-only, with an ephemeral private directory for sidecars.
        run_tool --closed-db "$@" --db /db-view/photos.sqlite ||
            die "Stopped database verification failed using private sidecars"
        after=$(closed_db_stamp) || die "Could not recheck the stopped database"
        [[ $before == "$after" ]] || die "The stopped database or its sidecars changed during verification"
    fi
}

require_covered() {
    [[ -f $work/full-verified && $(cat "$work/full-verified") == "$proof" ]] ||
        die "Run 'verify full' for this volume, folder and migration; there is no matching checksum pass"
    ! compgen -G "$work/catch-up-*.manifest" >/dev/null || die "Files from a catch-up need 'verify pending'"
}

cmd_catch_up() {
    local manifest previous=
    manifest=$(mktemp "$work/catch-up-XXXXXXXX.manifest")
    chown 1000:1000 "$manifest"
    # A kill between rename and manifest append must invalidate the entire baseline.
    if [[ -f $work/full-verified ]]; then previous=$(cat "$work/full-verified"); fi
    rm -f "$work/full-verified"
    run_tool "$root/originals:/src:ro" "$stage:/dst" "$work:/work" -- \
        copy --src /src --dst /dst --max-mbps 50 --workers 2 --max-load 4 --manifest "/work/${manifest##*/}"
    if [[ $previous == "$proof" ]]; then printf '%s\n' "$proof" > "$work/full-verified"; fi
}

cmd_verify() {
    local manifest before=$proof
    local -a outstanding=("$work"/catch-up-*.manifest)
    local -a args=(verify --dst /dst --src /src --db /db/photos.sqlite)
    case $mode in
        full) rm -f "$work/full-verified" ;;
        counts) args+=(--no-hash) ;;
        pending)
            [[ -f $work/full-verified && $(cat "$work/full-verified") == "$proof" ]] ||
                die "Run 'verify full' for this store first"
            rm -f "$work/full-verified"
            : > "$work/pending.names"
            chmod 0640 "$work/pending.names"
            for manifest in "${outstanding[@]}"; do cat "$manifest" >> "$work/pending.names"; done
            args+=(--names /work/pending.names) ;;
        *) die "Unknown verify mode: $mode" ;;
    esac
    run_tool "$stage:/dst:ro" "$root/originals:/src:ro" "$root/db:/db:ro" "$work:/work:ro" -- "${args[@]}" ||
        die "Verification FAILED; nothing is marked as verified"
    if [[ $mode != counts ]]; then
        stage_proof
        [[ $before == "$proof" ]] || die "Destination changed during verification"
        for manifest in "${outstanding[@]}"; do mv "$manifest" "$manifest.verified"; done
        printf '%s\n' "$proof" > "$work/full-verified"
    fi
}

cmd_mark() {
    require_covered
    local before=$scope
    run_tool "$stage:/dst" -- mark --dst /dst --store-id "$migration_id"
    stage_proof
    [[ $marker == "$migration_id" && $scope == "$before" ]] ||
        die "Store identity changed while marking"
    printf '%s\n' "$proof" > "$work/full-verified"
}

verify_live() {
    check_retained
    local -a args=(verify --dst /dst --src /src --db /db/photos.sqlite)
    case $mode in
        full|retained) args+=(--retained /work/retained.names) ;;
        counts) args+=(--no-hash) ;;
        *) die "Post-cutover verification accepts full (cleanup audit) or counts (diagnostic only)" ;;
    esac
    run_tool "$root/originals:/dst:ro" "$keep:/src:ro" "$root/db:/db:ro" "$work:/work:ro" -- "${args[@]}"
    check_live
    check_retained
    if [[ $mode != counts ]]; then echo "Retained-copy audit passed. Nothing was deleted."; fi
}

write_conf() {
    local tmp=$root/storage.conf.new
    printf '# Written by deploy/storage-cutover.sh; see README "Originals on a separate drive"\noriginals_volume_guid=%s\noriginals_path=%s\noriginals_store_id=%s\n' \
        "$1" "$2" "$3" > "$tmp"
    chown root:root "$tmp"
    chmod 0644 "$tmp"
    mv -T "$tmp" "$root/storage.conf"
}

# Put the distro-disk copy back as the live directory (the new store is left untouched).
undo_switch() {
    echo "Restoring the originals on the distro disk" >&2
    if is_mount_point "$root/originals"; then umount "$root/originals"; fi
    chattr -i "$root/originals" 2>/dev/null || true
    [[ ! -d $root/originals ]] || rmdir "$root/originals" || die "$root/originals is not empty; inspect it before retrying"
    mv -T "$keep" "$root/originals"
    rm -f "$root/storage.conf"
}

switched=0
finished=0
trap '(( switched && ! finished )) && undo_switch || true' EXIT

cmd_cutover() {
    [[ -d $root/originals && ! -L $root/originals ]] && ! is_mount_point "$root/originals" ||
        die "$root/originals is not a plain directory on the distro disk"
    [[ ! -e $keep ]] || die "$keep already exists; resolve the earlier move first"
    quiesced
    require_covered
    [[ $marker == "$migration_id" ]] || die "No verified marker; run 'mark' first"
    rm -f "$work/full-verified"
    : > "$work/final.manifest"
    chown 1000:1000 "$work/final.manifest"
    install -m 0600 -o 1000 -g 1000 /dev/null "$work/retained.names"
    echo "1/4 final copy of the originals added since the last pass"
    run_tool "$root/originals:/src:ro" "$stage:/dst" "$work:/work" -- \
        copy --src /src --dst /dst --max-mbps 0 --workers 4 --manifest /work/final.manifest
    echo "2/4 SHA-256 of every file written by the final copy, plus counts and sizes against the source and the database"
    verify_stopped "$stage:/dst:ro" "$root/originals:/src:ro" "$work:/work" -- \
        verify --dst /dst --src /src --names /work/final.manifest --capture /work/retained.names
    local before=$proof
    stage_proof
    [[ $before == "$proof" ]] || die "Destination changed during final copy"
    chown 0:1000 "$work/retained.names"
    chmod 0440 "$work/retained.names"
    retained_record "$root/originals" > "$work/retained-store"
    echo "3/4 switching $root/originals to $winpath"
    umount "$stage"
    mv -T "$root/originals" "$keep"
    switched=1
    install -d -m 0755 -o 1000 -g 1000 "$root/originals"
    write_conf "$guid" "${winpath:3}" "$migration_id"
    ensure_originals_storage "$winpath"
    echo "4/4 the mounted store must equal the preserved distro copy"
    verify_stopped "$root/originals:/dst:ro" "$keep:/src:ro" -- \
        verify --dst /dst --src /src --no-hash
    finished=1
    echo "Switched. The distro copy is kept at $keep. Now run Start-PhotoHost.ps1 -Maintenance"
}

cmd_rollback() {
    check_retained
    quiesced
    : > "$work/rollback.manifest"
    chown 1000:1000 "$work/rollback.manifest"
    echo "1/3 copying originals that exist only on the new store back to the distro disk"
    run_tool "$root/originals:/src:ro" "$keep:/dst" "$work:/work" -- \
        copy --src /src --dst /dst --max-mbps 0 --workers 4 --manifest /work/rollback.manifest
    echo "2/3 SHA-256 of every file written back, then every store file and every database original must exist on the distro disk"
    verify_stopped "$keep:/dst:ro" "$root/originals:/src:ro" "$work:/work:ro" -- \
        verify --dst /dst --src /src --names /work/rollback.manifest
    echo "3/3 switching back to the distro disk"
    undo_switch
    ensure_originals_storage ""
    echo "Rolled back. The new store was left untouched. Now run Start-PhotoHost.ps1 -Maintenance"
}

# A hard kill between renaming the distro copy and writing storage.conf: nothing has run since
# (start refuses this state), so the retained directory is still the complete library.
cmd_undo_interrupted() {
    [[ -d $keep && ! -L $keep ]] || die "$keep is not a plain directory; inspect it before retrying"
    [[ ! -L $root/originals ]] && ! is_mount_point "$root/originals" ||
        die "$root/originals is mounted but storage.conf is missing; inspect it before retrying"
    [[ ! -e $root/originals || ( -d $root/originals && -z $(ls -A "$root/originals") ) ]] ||
        die "$root/originals is not empty; inspect it before retrying"
    quiesced --allow-stopped
    echo "Undoing a cutover that stopped before storage.conf was written"
    undo_switch
    rm -f "$root/storage.conf.new"
    ensure_originals_storage ""
    echo "Restored the distro copy. Now run Start-PhotoHost.ps1 -Maintenance. Repeat 'verify full' before the next cutover"
}

command=${1:-}
winpath=${2:?Windows folder path}
guid=${3:?volume GUID}
windows_id=${4:?Windows migration identity}
mode=${5:-full}
check_winpath "$winpath"
[[ $guid =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || die "Pass the resolved lower-case volume GUID"
shopt -s nullglob
take_lock
config=$(storage_config) || die "Invalid storage.conf"
if [[ -n $config ]]; then
    [[ $command == rollback || $command == verify ]] || die "Originals already moved"
    prepare_work
    check_live
    if [[ $command == rollback ]]; then cmd_rollback; else verify_live; fi
    exit 0
fi
if [[ $command == rollback ]]; then
    [[ -e $keep || -L $keep ]] || die "storage.conf is absent: originals are not on the external volume"
    cmd_undo_interrupted
    exit 0
fi
[[ $mode != retained ]] || die "Retained-copy audit requires a pinned live store after cutover"
[[ ! -e $keep && ! -L $keep ]] || die "$keep exists without storage.conf: an earlier cutover was interrupted; run rollback first"
[[ -d $root/originals && ! -L $root/originals ]] && ! is_mount_point "$root/originals" ||
    die "Cannot start a pre-copy: storage.conf is absent but the expected distro layout is not intact"
ensure_stage "$winpath"
prepare_work
stage_proof
if [[ -f $work/full-verified && $(cat "$work/full-verified") != "$proof" ]]; then rm "$work/full-verified"; fi
case $command in
    catch-up) cmd_catch_up ;;
    verify) cmd_verify ;;
    mark) cmd_mark ;;
    cutover) cmd_cutover ;;
    *) die "Usage: storage-cutover.sh catch-up|verify|mark|cutover|rollback ..." ;;
esac
