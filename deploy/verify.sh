#!/bin/bash
# Runs verification suites for one exported commit inside the dedicated distro and records every
# pass under /srv/photohost/verified/<suite>/<key>.json, where the key hashes the suite's inputs.
# Usage: verify.sh <commit> <tree> <tarball> <suite>=<key>...   (driven by Test-PhotoHostTree.ps1)
set -uo pipefail
native=false
native_root=
if [[ -n ${PHOTOHOST_NATIVE_CONFIG:-} ]]; then
    native_root=$(python3 "${PHOTOHOST_NATIVE_TOOL:?}" _root) || exit 1
    python3 "$PHOTOHOST_NATIVE_TOOL" _guard || exit 1
    native=true
else
    test "${WSL_DISTRO_NAME:-}" = photohost || { echo "Run only in the dedicated photohost distro" >&2; exit 1; }
fi
commit=$1 tree=$2 tarball=$3
shift 3

# Keep in sync with the image names in PhotoHostVerify.ps1 (test_deploy_verify checks this).
python_image=photohost-duplicate-eval-test:latest
compiler_image=node:22@sha256:e13726ca604184d7a91fcacab1fc09eefd642dc28e79ac34e85540dd93b78cfb
browser_image=photohost-contribution-browser:latest
root=/srv/photohost/verified
rw_label= ro_label=
if [[ $native == true ]]; then
    root=$native_root/verified
    source "$(dirname "$PHOTOHOST_NATIVE_TOOL")/linux-adapter.sh"
    rw_label=:z ro_label=,z
fi
mkdir -p "$root/.locks"
find "$root" -mindepth 2 -maxdepth 2 -name '*.json' -mtime +30 -delete
run=${PHOTOHOST_WINDOW_JOB_ID:-$$}
[[ $run =~ ^[0-9a-f]{32}$ || $run == "$$" ]] || { echo 'Invalid verification job identity' >&2; exit 1; }
if [[ $native == true ]]; then
    work=$(mktemp -d "${PHOTOHOST_WORK_ROOT:?}/verify-fixture.XXXXXXXX") || exit 1
else
    work=$(mktemp -d /tmp/photohost-verify.XXXXXXXX)
fi
cleanup() {
    if [[ $native == true ]]; then
        local ids id
        ids=$(docker ps -aq --filter "name=photohost-verify-$run-") || return 1
        for id in $ids; do docker rm -f "$id" >/dev/null || return 1; done
    else
        docker ps -q --filter "name=photohost-verify-$run-" | xargs -r docker rm -f >/dev/null 2>&1
    fi
    rm -rf "$work"
}
trap cleanup EXIT
mkdir "$work/src" && tar -xf "$tarball" -C "$work/src" || { echo "Could not extract $tarball" >&2; exit 1; }

# At most PHOTOHOST_VERIFY_SLOTS suites run at once across every session sharing this distro.
acquire_slot() {
    local i
    while :; do
        for i in $(seq 1 "${PHOTOHOST_VERIFY_SLOTS:-4}"); do
            exec 8>"$root/.locks/slot-$i"
            flock -n 8 && return 0
        done
        sleep 1
    done
}

show_failure() {
    echo "[$1] $2 failed:"
    tail -n 40 "$3" | sed 's/^/    /'
}

count_passed() {
    local total=0 file n
    for file in "$@"; do
        n=$(grep -Eo '[0-9]+ passed' "$file" | tail -n1 | grep -Eo '[0-9]+') || true
        total=$((total + ${n:-0}))
    done
    echo "$total"
}

run_python() {
    local n=${PHOTOHOST_PYTHON_SHARDS:-4} i failed=0
    local -a pids=() logs=()
    mkdir -p "$work/native"
    # Compile this committed export, never an externally supplied binary. Missing tools fail closed.
    docker run --rm --pull=never --name "photohost-verify-$run-compiler" --network none --cpus 1 --memory 512m \
        -v "$work/src:/source:ro$ro_label" -v "$work/native:/native$rw_label" -w /native --entrypoint sh "$compiler_image" \
        -c 'sh /source/deploy/verify-tools.sh /native' \
        > "$work/compiler.log" 2>&1 ||
        { show_failure python "native schema checker build" "$work/compiler.log"; return 1; }
    for ((i = 0; i < n; i++)); do
        cp -a "$work/src" "$work/py$i"
        logs[i]=$work/py$i.log
        docker run --rm --name "photohost-verify-$run-py$i" --network none --cpus 2 --memory 3g --cpu-shares 256 \
            -v "$work/py$i:/code$rw_label" -v "$work/native:/native:ro$ro_label" \
            -v "$work/native/git/git:/usr/bin/git:ro$ro_label" \
            -v "$work/native/git/core:/usr/lib/git-core:ro$ro_label" \
            -v "$work/native/git/share:/usr/share/git-core:ro$ro_label" \
            -w /code -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/code/deploy \
            -e PHOTOHOST_SCHEMA_PREFLIGHT_TEST_BINARY=/native/check \
            -e "PHOTOHOST_SHARD=$i/$n" "$python_image" \
            python -m pytest -o addopts= -q -p no:cacheprovider -p pytest_shard > "${logs[i]}" 2>&1 &
        pids[i]=$!
    done
    for ((i = 0; i < n; i++)); do
        wait "${pids[i]}" || { failed=1; show_failure python "shard $((i + 1))/$n" "${logs[i]}"; }
        echo "[python] shard $((i + 1))/$n: $(tail -n1 "${logs[i]}")"
    done
    passed=$(count_passed "${logs[@]}")
    [ "$failed" = 0 ] && [ "$passed" -gt 0 ]
}

run_changelog() {
    local log=$work/changelog.log
    cp -a "$work/src" "$work/changelog"
    docker run --rm --name "photohost-verify-$run-changelog" --network none --cpus 1 --memory 1g \
        -v "$work/changelog:/code$rw_label" -w /code -e PYTHONDONTWRITEBYTECODE=1 "$python_image" \
        python -m pytest -o addopts= -q -p no:cacheprovider api/tests/test_changelog.py > "$log" 2>&1 ||
        { show_failure changelog tests "$log"; return 1; }
    passed=$(count_passed "$log")
    [ "$passed" -gt 0 ]
}

ensure_node_modules() {
    local frontend=$work/src/api/frontend h dir
    h=$(cat "$frontend/package.json" "$frontend/package-lock.json" "$frontend/.npmrc" | sha256sum | cut -c1-16)
    dir=$root/node_modules/$h
    if [ ! -d "$dir/node_modules" ]; then
        exec 6>"$root/.locks/node_modules-$h"
        flock 6
        if [ ! -d "$dir/node_modules" ]; then
            rm -rf "$dir.tmp"
            mkdir -p "$dir.tmp"
            cp "$frontend/package.json" "$frontend/package-lock.json" "$frontend/.npmrc" "$dir.tmp/"
            if [[ $native == true ]]; then
                docker run --rm --network none --name "photohost-verify-$run-npm" -v "$dir.tmp:/w:z" -w /w "$browser_image" \
                    bash -lc 'set -eu; cmp package.json /opt/photohost-frontend/package.json; cmp package-lock.json /opt/photohost-frontend/package-lock.json; cmp .npmrc /opt/photohost-frontend/.npmrc; cp -a /opt/photohost-frontend/node_modules .' >&2 || return 1
            else
                docker run --rm --name "photohost-verify-$run-npm" -v "$dir.tmp:/w" -w /w "$browser_image" \
                    bash -lc 'npm ci --no-audit --no-fund' >&2 || return 1
            fi
            rm -rf "$dir"
            mv "$dir.tmp" "$dir"
        fi
    fi
    echo "$dir/node_modules"
}

run_browser() {
    local n=${PHOTOHOST_BROWSER_SHARDS:-3} i failed=0 nm check_pid
    local -a pids=() logs=() web
    nm=$(ensure_node_modules) || { echo "[browser] npm ci failed"; return 1; }
    web=(--rm --network none --memory 4g --cpu-shares 256 -e PYTHONDONTWRITEBYTECODE=1 -w /work/api/frontend)
    cp -a "$work/src" "$work/web"
    cp -a "$work/src" "$work/check"
    cp -a "$nm" "$work/web/api/frontend/node_modules"
    cp -a "$nm" "$work/check/api/frontend/node_modules"
    docker run "${web[@]}" --name "photohost-verify-$run-check" --cpus 1 \
        -v "$work/check:/work$rw_label" "$browser_image" \
        bash -lc 'node --experimental-vm-modules --test /work/.github/extensions/health-incidents/bridge.test.mjs /work/.github/extensions/suggestion-router/bridge.test.mjs /work/deploy/bridge-admission.test.mjs && npm run check' > "$work/check.log" 2>&1 &
    check_pid=$!
    docker run "${web[@]}" --name "photohost-verify-$run-build" --cpus 2 \
        -v "$work/web:/work$rw_label" "$browser_image" \
        bash -lc 'npm run build' > "$work/build.log" 2>&1 || { show_failure browser build "$work/build.log"; return 1; }
    for ((i = 0; i < n; i++)); do
        cp -a "$work/web" "$work/web$i"
        logs[i]=$work/web$i.log
        docker run "${web[@]}" --name "photohost-verify-$run-web$i" --cpus 2 \
            -v "$work/web$i:/work$rw_label" "$browser_image" \
            bash -lc "npx playwright test --fully-parallel --shard=$((i + 1))/$n --output /tmp/results --reporter=line" > "${logs[i]}" 2>&1 &
        pids[i]=$!
    done
    wait "$check_pid" || { failed=1; show_failure browser "svelte-check" "$work/check.log"; }
    for ((i = 0; i < n; i++)); do
        wait "${pids[i]}" || { failed=1; show_failure browser "shard $((i + 1))/$n" "${logs[i]}"; }
        echo "[browser] shard $((i + 1))/$n: $(tail -n1 "${logs[i]}")"
    done
    passed=$(count_passed "${logs[@]}")
    [ "$failed" = 0 ] && [ "$passed" -gt 0 ]
}

run_suite() {
    local suite=$1 key=$2 record=$root/$1/$2.json started=$SECONDS passed=0
    mkdir -p "$root/$suite"
    exec 7>"$root/.locks/$suite-$key"
    flock 7
    if [ "$record" -nt "$work/src" ]; then
        echo "[$suite] already recorded by a concurrent run"
        return 0
    fi
    acquire_slot
    echo "[$suite] running"
    "run_$suite" || { echo "[$suite] FAILED after $((SECONDS - started))s"; return 1; }
    if [[ $native == true ]]; then native_guard || return 1; fi
    printf '{"suite":"%s","key":"%s","commit":"%s","tree":"%s","passed":%s,"seconds":%s,"finished_at":"%s"}\n' \
        "$suite" "$key" "$commit" "$tree" "$passed" "$((SECONDS - started))" "$(date -u +%FT%TZ)" > "$record.$$.tmp" &&
        mv "$record.$$.tmp" "$record"
    echo "[$suite] passed ($passed tests, $((SECONDS - started))s)"
}

declare -A pids
for spec in "$@"; do
    run_suite "${spec%%=*}" "${spec#*=}" &
    pids[${spec%%=*}]=$!
done
status=0
for suite in "${!pids[@]}"; do
    wait "${pids[$suite]}" || status=1
done
exit $status
