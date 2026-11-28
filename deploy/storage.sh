#!/bin/bash
# Optional external originals volume: a Windows folder mounted over $root/originals before any
# container exists, so container paths and compose volumes stay the same.
# Sourced by start.sh, which supplies die() and $root. Policy lives in $root/storage.conf
# (root-owned, never sourced, every value validated):
#     originals_volume_guid=<guid>       Windows volume GUID; Start-PhotoHost.ps1 maps it to a drive letter
#     originals_path=PhotoHost\originals folder on that volume
#     originals_store_id=<32 hex>        "id" inside the marker file that deploy/storage_migrate.py wrote
#     originals_volume_label=Data        optional, informational only; labels are never trusted
# No storage.conf means the originals stay on the distro disk (nothing is mounted).
#
# Identity: the drive letter and label can change, so Start-PhotoHost.ps1 resolves the pinned GUID
# at every start and passes the resulting Windows path. This script then proves the mounted folder
# is the same store by comparing the marker's id with the pinned one. Any mismatch stops the start
# before dockerd (and so before Docker can restart existing containers). The empty mount point is
# made immutable, and sync/worker refuse to run without the marker, so a missing drive can never
# become an empty library on the distro disk.

# Keep in sync with contracts.store.ORIGINALS_MARKER and deploy/storage_migrate.py.
ORIGINALS_MARKER=.photohost-originals
: "${mounts_file:=/proc/mounts}"

# Prints "<guid> <path> <store id>" for a valid storage.conf, nothing when the file is absent.
storage_config() {
    local file=$root/storage.conf line key value guid= path= id= seg
    [[ -e $file || -L $file ]] || return 0
    [[ ! -L $file && -f $file && $(stat -c %u "$file") == 0 ]] &&
        (( (8#$(stat -c %a "$file") & 0022) == 0 )) || { echo "Unsafe storage.conf" >&2; return 1; }
    while IFS= read -r line || [[ -n $line ]]; do
        [[ $line =~ ^[[:space:]]*(#.*)?$ ]] && continue
        [[ $line == *=* ]] || { echo "Invalid storage.conf line" >&2; return 1; }
        key=${line%%=*}; value=${line#*=}
        case "$key" in
            originals_volume_guid)
                [[ -z $guid && $value =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
                    { echo "Invalid originals_volume_guid" >&2; return 1; }
                guid=$value ;;
            originals_path)
                [[ -z $path && $value =~ ^[A-Za-z0-9._-]+(\\[A-Za-z0-9._-]+)*$ ]] ||
                    { echo "Invalid originals_path" >&2; return 1; }
                while IFS= read -r seg; do
                    [[ $seg != . && $seg != .. ]] || { echo "Invalid originals_path" >&2; return 1; }
                done <<< "${value//\\/$'\n'}"
                path=$value ;;
            originals_store_id)
                [[ -z $id && $value =~ ^[0-9a-f]{32}$ ]] || { echo "Invalid originals_store_id" >&2; return 1; }
                id=$value ;;
            originals_volume_label)
                [[ $value =~ ^[A-Za-z0-9._\ -]{0,32}$ ]] || { echo "Invalid originals_volume_label" >&2; return 1; } ;;
            *) echo "Unknown storage.conf key" >&2; return 1 ;;
        esac
    done < "$file"
    [[ -n $guid && -n $path && -n $id ]] ||
        { echo "storage.conf needs originals_volume_guid, originals_path and originals_store_id" >&2; return 1; }
    printf '%s %s %s\n' "$guid" "$path" "$id"
}

# The Windows path a drvfs mount at $1 was made from, empty when nothing is mounted there.
mounted_windows_path() {
    awk -v mp="$1" '$2 == mp && $3 == "9p" && match($4, /path=[^;,]*/) { print substr($4, RSTART + 5, RLENGTH - 5); exit }' "$mounts_file"
}

is_mount_point() { awk -v mp="$1" '$2 == mp { found = 1 } END { exit !found }' "$mounts_file"; }

# The "id" in a marker file, empty when absent or not a regular file.
marker_store_id() {
    [[ -f $1 && ! -L $1 ]] || return 0
    sed -n 's/^.*"id": *"\([0-9a-f]\{32\}\)".*$/\1/p' "$1" | head -n 1
}

ensure_originals_storage() {
    local want=${1:-} config guid path id have rest found dir=$root/originals
    config=$(storage_config) || die "Invalid $root/storage.conf; nothing was started"
    if [[ -z $config ]]; then
        # A cutover killed between renaming the distro copy and writing storage.conf leaves an empty
        # originals directory; marking it would start the app on an empty library.
        [[ ! -e $root/originals.c-premigration && ! -L $root/originals.c-premigration ]] ||
            die "$root/originals.c-premigration exists without $root/storage.conf: a move of the originals was interrupted. Undo it with Move-PhotoHostOriginals.ps1 -Action Rollback before starting"
        [[ -z $want ]] || die "No $root/storage.conf, but an originals volume path was supplied"
        ! is_mount_point "$dir" || die "$dir is mounted but $root/storage.conf is missing; restore it or unmount deliberately"
        # Never turn a vanished originals directory into a fresh, marked and empty library.
        [[ -d $dir || ! -e $root/db/photos.sqlite ]] ||
            die "$dir is missing but the database exists; refusing to create an empty originals store"
        install -d -o 1000 -g 1000 "$dir"
        # Legacy layout on the distro disk: initialize the marker once so services can tell a real
        # store from an empty directory.
        if [[ ! -e $dir/$ORIGINALS_MARKER ]]; then
            printf '{"store": "photohost-originals", "layout": "distro", "created_at": "%s"}\n' "$(date -u +%FT%TZ)" > "$dir/$ORIGINALS_MARKER"
            chown 1000:1000 "$dir/$ORIGINALS_MARKER"
        fi
        return 0
    fi
    read -r guid path id <<< "$config"
    if [[ -n $want ]]; then
        [[ $want =~ ^[A-Za-z]:\\ ]] && rest=${want:3} && [[ ${rest,,} == "${path,,}" ]] ||
            die "Originals volume path '$want' does not match storage.conf"
    fi
    have=$(mounted_windows_path "$dir")
    if [[ -z $have ]]; then
        [[ -n $want ]] || die "$dir is not mounted; run Start-PhotoHost.ps1 so it can find the storage volume"
        is_mount_point "$dir" && die "$dir is mounted, but not from a Windows folder; refusing to continue"
        [[ -d $dir && ! -L $dir ]] || die "$dir is missing"
        [[ -z $(ls -A "$dir") ]] || die "$dir holds files but is not mounted from $want; refusing to hide them. Move them away first"
        # Immutable while empty: if the mount ever goes missing again, nothing can be written under it.
        chattr +i "$dir" 2>/dev/null || echo "Warning: could not make the empty $dir mount point immutable" >&2
        mount -t drvfs "$want" "$dir" -o uid=1000,gid=1000,umask=022,fmask=133 ||
            die "Could not mount $want. Is the originals drive connected?"
        have=$(mounted_windows_path "$dir")
    fi
    [[ -z $want || ${have,,} == "${want,,}" ]] ||
        die "$dir is mounted from '$have' but the pinned volume now resolves to '$want'. Stop PhotoHost, run 'umount $dir', and start again"
    rest=${have:3}
    [[ $have =~ ^[A-Za-z]:\\ && ${rest,,} == "${path,,}" ]] ||
        die "$dir is mounted from '$have', not the folder pinned in storage.conf"
    found=$(marker_store_id "$dir/$ORIGINALS_MARKER")
    [[ -n $found ]] || die "$dir has no valid $ORIGINALS_MARKER: the volume is not the initialized originals store. Refusing to start"
    [[ $found == "$id" ]] ||
        die "The originals store at $have is not the pinned one (store id differs). Wrong or replaced volume; refusing to start"
    echo "Originals storage: $have mounted at $dir (store $id)"
}
