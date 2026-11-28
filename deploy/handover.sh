# Sourced under deploy.lock by start.sh (also exercised against isolated sockets).
point_to() {
    ln -sfnT "$1" "$2.next" && mv -Tf "$2.next" "$2"
}

# Deliberately validate content and release identity, not just status codes.
# curl's total deadline includes connect, redirects and the complete response.
check_http() {
    local url=$1 release=$2 html asset assets headers body
    shift 2
    local -a get=(curl -fsSL --noproxy '*' --max-time 3 -H 'Host: localhost' "$@")
    html=$("${get[@]}" "$url/photos") || return 1
    [[ $html == *'<div id="app">'* ]] || return 1
    assets=$(grep -Eo '/photos/assets/[A-Za-z0-9._-]+' <<< "$html" | sort -u) || return 1
    [[ $assets == *.js* ]] || return 1
    while IFS= read -r asset; do
        "${get[@]}" "$url$asset" -o /dev/null || return 1
    done <<< "$assets"
    body=$("${get[@]}" "$url/photos/api/health") && [[ $body == '{"status":"ok"}' ]] || return 1
    headers=$("${get[@]}" -i "$url/photos/api/ready") || return 1
    [[ ${headers##*$'\n'} == '{"status":"ok"}' ]] &&
        grep -Fxiq "x-photohost-release: $release" <<< "${headers//$'\r'/}"
}

activate() {
    local route=$1 next=$2 old=$3
    point_to "$next" "$route/active" || return 1
    if ! check_public; then
        if [[ -n $old ]]; then
            point_to "$old" "$route/active" || { echo "CRITICAL: could not restore old route" >&2; return 1; }
        fi
        echo "Public cutover did not prove the candidate release; activation failed" >&2
        return 1
    fi
}
