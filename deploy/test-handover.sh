#!/bin/bash
# Disposable integration lab; no production Compose invocation, volumes, GPU,
# OneDrive credentials or outbound sync. Inputs are exact Git archives. Usage
# in README. The pinned base application image supplies installed dependencies
# and built frontend; tested Python and deployment code comes from the archives.
set -euo pipefail
[[ ${WSL_DISTRO_NAME:-} == photohost && $# == 2 && -f $1 && -f $2 ]]
docker info >/dev/null
base_archive=$(realpath "$1"); new_archive=$(realpath "$2")
lab=$(mktemp -d /tmp/photohost-handover.XXXXXXXX)
suffix=${lab##*.}
prefix=handover-${suffix,,}
port=$((22000+RANDOM%18000))
baseline=$lab/before
candidate=$lab/after
mkdir -p "$baseline" "$candidate"
tar -xf "$base_archive" -C "$baseline"
tar -xf "$new_archive" -C "$candidate"
probe=$candidate/deploy/probe-handover.sh
cleanup() {
    local project cid tag
    for project in "$prefix-before" "$prefix-after"; do
        while read -r cid; do [[ -z $cid ]] || docker rm -f "$cid" >/dev/null; done < <(
            docker ps -aq --filter "label=com.docker.compose.project=$project")
        docker network ls -q --filter "label=com.docker.compose.project=$project" | xargs -r docker network rm >/dev/null
        for tag in "$project:local" "$project:candidate" "$project-sync:local" "$project-sync:candidate" "$project-worker:local" "$project-worker:candidate"; do
            if docker image inspect "$tag" >/dev/null 2>&1; then docker image rm "$tag" >/dev/null; fi
        done
    done
    docker image rm "$prefix-runtime:fixture" >/dev/null
    [[ $lab == /tmp/photohost-handover.* && -d $lab ]] && rm -r -- "$lab"
}
docker tag photohost:local "$prefix-runtime:fixture"
trap cleanup EXIT

prepare() {
    local variant=$1 generation=$2 target=${3:-$1} src root project dest sha
    root=$lab/state-$target
    src=$lab/$variant
    project=$prefix-$target
    sha=$(printf '%040d' "$generation")
    if [[ $variant == after ]]; then dest=$root/releases/$sha; else dest=$root/app; fi
    mkdir -p "$dest" "$root"/{run,logs,db,originals,derived,secrets,models,backups}
    chown 1000:1000 "$root"/{db,originals,derived,secrets,models,backups}
    cp -a "$src/." "$dest/"
    cd "$dest"
    # Keep production service security, socket mounts, quotas and proxy configuration.
    # Only the host side of each absolute volume binding is rewritten.
    sed -i -e "s/^name: photohost$/name: $project/" -e "s/image: photohost/image: $project/g" \
        -e "s|^\( *- \)/srv/photohost/|\1$root/|" \
        -e 's/command: \[python, -m, worker, --device, cuda\]/command: [sleep, infinity]/' \
        -e 's/command: \[python, deploy\/health_watch.py\]/command: [sleep, infinity]/' \
        -e 's/network_mode: host/network_mode: none/' -e 's/networks: \[backend, egress\]/networks: [backend]/' \
        -e '/^    deploy:$/,/^ *capabilities: \[gpu\]/d' compose.yml
    sed -i -e "s|project=photohost|project=$project|" -e "s|/srv/photohost/logs|$root/logs|" deploy/archive-logs.sh
    sed -i -e '/^if ! docker info /,/^fi$/c\docker info >/dev/null' deploy/start.sh
    if [[ $variant == before ]]; then
        sed -i -e "s|/srv/photohost|$root|g" -e "s|http://127.0.0.1/photos|http://127.0.0.1:$port/photos|g" deploy/start.sh
        # All baseline services share two image tags. Build each once to avoid
        # parallel exporters racing to create the lab's initially absent tags.
        sed -i 's/^"${compose\[@\]}" build$/"${compose[@]}" build migrate worker/' deploy/start.sh
        echo "$sha" > "$root/deployed-commit"
    else
        sed -i "s/project=photohost /project=$project /" deploy/canonical-env.sh
        sed -i -e "s|^root=/srv/photohost|root=$root|" -e "s/photohost-sync:/$project-sync:/g" \
            -e "s/photohost-worker:/$project-worker:/g" -e "s/photohost:candidate/$project:candidate/g" \
            -e "s/photohost:local/$project:local/g" deploy/start.sh
        local previous
        previous=$(head -n1 "$root/deployed-commit" 2>/dev/null || true)
        printf '%s\n%s\nbranch=main\ndirty=0\nforced=0\nsource=fixture\n' "$sha" "$previous" > "$root/pending"
        ln -s "$root/.env" "$dest/.env"
        [[ -e $root/app ]] || ln -s "$dest" "$root/app"
        # Test-only middleware can pause ONE synthetic write *after* the old
        # API accepted it. The real endpoint and transaction remain unchanged.
        cat >> api/app.py <<'PY'

@app.middleware("http")
async def fixture_hold_write(request, call_next):
    if request.headers.get("x-fixture-drain") == "1":
        slot = os.environ["PHOTOHOST_SLOT"]
        Path("/srv/photohost/backups/accepted").write_text(slot)
        async with asyncio.timeout(90):
            while os.readlink("/run/photohost-routing/active") == slot:
                await asyncio.sleep(.05)
        await asyncio.sleep(.5)
        response = await call_next(request)
        response.headers["X-Fixture-Served-By"] = slot
        return response
    return await call_next(request)
PY
        # No actual node, auth key, external DNS or OneDrive. Exercise the
        # genuine relay nginx/network namespace and enrollment control flow.
        sed -i "s|    image: tailscale/tailscale:.*|    image: $project:local\n    init: true\n    entrypoint: [sleep, infinity]|" compose.yml
        sed -i "s|/srv/photohost|$root|g" deploy/enable-tailscale.sh
    fi
    cat > fixture-tailscale <<'SH'
#!/bin/sh
case "$1" in
    status) echo '{"BackendState":"Running","Self":{"Tags":["tag:photohost"],"DNSName":"fixture.lab.ts.net"},"CertDomains":["fixture.lab.ts.net"]}' ;;
    serve) echo '{"Web":{"fixture.lab.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8081"}}}},"TCP":{"443":{"HTTPS":true}}}' ;;
    *) exit 2 ;;
esac
SH
    chmod +x fixture-tailscale
    cat > Dockerfile <<EOF
$(grep '^FROM python:.* AS runtime$' "$candidate/Dockerfile")
FROM $prefix-runtime:fixture AS sync-service
COPY sync/*.py sync/
COPY contracts/ contracts/
FROM sync-service AS base
COPY api/*.py api/
COPY fixture-tailscale /usr/local/bin/tailscale
RUN cd api/frontend/dist && f=\$(ls assets/index-*.js | head -1) && mv "\$f" "assets/fixture-$generation.js" && sed -i "s|\$f|assets/fixture-$generation.js|g" index.html
FROM base AS ml
EOF
    local envfile=$root/.env
    [[ $variant == after ]] || envfile=$dest/.env
    printf 'PHOTOHOST_BIND=127.0.0.1\nPHOTOHOST_PORT=%s\n' "$port" > "$envfile"
    chmod 0600 "$envfile"
    # Fail closed if a new mount/image escapes the fixture rewrite.
    docker compose config --format json | docker run --rm -i --network none "$prefix-runtime:fixture" python -c '
import json,sys
c=json.load(sys.stdin); root,project=sys.argv[1:]
assert c["name"]==project
for s in c["services"].values():
    assert s["image"].startswith((project+":", project+"-", "nginxinc/"))
    assert all(v["type"]=="bind" and v["source"].startswith(root+"/") for v in s.get("volumes",[]))
' "$root" "$project"
}
run() {
    local variant=$1 generation=$2 sha url log stop pid previous_asset
    sha=$(printf '%040d' "$generation")
    [[ $variant == before ]] && port=$before_port || port=$after_port
    url=http://127.0.0.1:$port
    prepare "$variant" "$generation"
    log=$lab/$variant-$generation.log
    stop=$log.stop
    if (( generation > 1 )); then
        previous_asset=$(curl -fsSL "$url/photos" | grep -Eo '/photos/assets/fixture-[0-9]+\.js')
        PHOTOHOST_PROBE_STOP_FILE=$stop bash "$probe" "$url" 180 100 500 > "$log.probe" & pid=$!
        sleep 1
    fi
    if ! timeout 150 bash deploy/start.sh "$sha" normal > "$log" 2>&1; then tail -60 "$log" >&2; exit 1; fi
    if (( generation > 1 )); then
        sleep 1
        touch "$stop"; wait "$pid"
        echo "$variant generation=$generation"; cat "$log.probe"
        if [[ $variant == after ]]; then
            curl -fsS "$url$previous_asset" >/dev/null
            grep -q '^path=/photos requests=.* failed=0 slow_ge_500ms=0' "$log.probe"
            grep -q '^path=/photos/api/health requests=.* failed=0 slow_ge_500ms=0' "$log.probe"
            [[ $(head -n1 "$lab/state-after/deployed-commit") == "$sha" ]]
        fi
    fi
}
before_port=$port; after_port=$((port+1))
run before 1
run after 1
run before 2
run after 2
run after 3
run before 3

# These are failure/drain checks, deliberately outside the matched timed workload.
url=http://127.0.0.1:$after_port
port=$after_port
root=$lab/state-after
old=$(readlink "$root/run/routing/active")
previous=$(head -n1 "$root/deployed-commit")
sha=$(printf '%040d' 4)
prepare after 4
sed -i 's/SECONDS+120/SECONDS+5/' deploy/start.sh
sed -i 's/response.headers\["X-PhotoHost-Release"\] = release/response.headers["X-PhotoHost-Release"] = "wrong"/' api/app.py
expect_failure() {
    if timeout 90 bash deploy/start.sh "$sha" normal > "$lab/fail.log" 2>&1 ||
        ! grep -Fq "$1" "$lab/fail.log"; then tail -30 "$lab/fail.log" >&2; exit 1; fi
    [[ $(readlink "$root/run/routing/active") == "$old" && $(head -n1 "$root/deployed-commit") == "$previous" ]]
    curl -fsSi "$url/photos/api/ready" | grep -Fiq "x-photohost-release: $previous"
}
expect_failure "Candidate failed readiness"
sed -i 's/response.headers\["X-PhotoHost-Release"\] = "wrong"/response.headers["X-PhotoHost-Release"] = release/' api/app.py
sed -i 's/check_http "$local_url" "$commit"/check_http "$local_url" stale/' deploy/start.sh
expect_failure "Cutover failed"
sed -i 's/check_http "$local_url" stale/check_http "$local_url" "$commit"/' deploy/start.sh
curl -fsS --max-time 100 -D "$lab/write.headers" -H 'Content-Type: application/json' -H 'X-Fixture-Drain: 1' \
    -d '{"name":"drain fixture"}' "$url/photos/api/albums" > "$lab/write.body" & writer=$!
for _ in {1..100}; do [[ -f $root/backups/accepted ]] && break; sleep .1; done
[[ $(cat "$root/backups/accepted") == "$old" ]]
timeout 90 bash deploy/start.sh "$sha" normal > "$lab/drain.log" 2>&1 || { tail -30 "$lab/drain.log"; exit 1; }
wait "$writer"
grep -Fiq "X-Fixture-Served-By: $old" "$lab/write.headers"
[[ $(curl -fsS "$url/photos/api/albums" | grep -o '"name":"drain fixture"' | wc -l) == 1 ]]
echo "Candidate rejection and failed public cutover preserved prior release; accepted old-slot POST committed exactly once."
cd "$root/app"
timeout 150 bash deploy/enable-tailscale.sh --resume > "$lab/resume.log" 2>&1 || { tail -50 "$lab/resume.log"; exit 1; }
grep -Fq 'PhotoHost Tailscale URL: https://fixture.lab.ts.net/photos/' "$lab/resume.log"
echo "Successful no-pending-release --resume with real relay and simulated offline Tailscale status."

port=$before_port
prepare after 4 before
root=$lab/state-before
chmod 0777 "$root/app"
mv "$root/.env" "$root/fixture-canonical"
if bash deploy/start.sh "$sha" normal > "$lab/attest.log" 2>&1 ||
    ! grep -Fq 'Cannot attest legacy settings' "$lab/attest.log"; then tail -20 "$lab/attest.log"; exit 1; fi
[[ ! -e $root/.env && ! -L $root/.env ]]
mv "$root/fixture-canonical" "$root/.env"
printf '\n# legacy-only\n' >> "$root/app/.env"
if bash deploy/start.sh "$sha" normal > "$lab/adopt.log" 2>&1 ||
    ! grep -Fq 'Schedule maintenance' "$lab/adopt.log"; then tail -30 "$lab/adopt.log"; exit 1; fi
curl -fsS "http://127.0.0.1:$port/photos/api/health" | grep -Fxq '{"status":"ok"}'
timeout 120 bash deploy/start.sh "$sha" maintenance >> "$lab/adopt.log" 2>&1 || { tail -30 "$lab/adopt.log"; exit 1; }
[[ -L $lab/state-before/app && -f $lab/state-before/pre-slot-app/.env &&
   $(head -n1 "$lab/state-before/deployed-commit") == "$sha" ]]
if grep -q 'legacy-only' "$root/.env"; then exit 1; fi
echo "Legacy custom settings refused without import; trusted canonical preserved through maintenance adoption."
