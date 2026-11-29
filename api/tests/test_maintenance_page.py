"""The maintenance page: how the proxy answers while the API is down, and the scripts that keep its files and notice."""
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
PUBLIC = DEPLOY / "maintenance" / "public"
NGINX = (DEPLOY / "nginx.conf").read_text()

needs_bash = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="requires bash")


def location(opening):
    return re.search(re.escape(opening) + r" \{(.*?)\n    \}", NGINX, re.S).group(1)


def headers(text):
    return set(re.findall(r'add_header (\S+) ("[^"]*"|\S+) always;', text))


def routing():
    body = re.search(r'map "\$request_method\|\$uri\|\$http_accept" \$photohost_unavailable_target \{(.*?)\n\}', NGINX, re.S).group(1)
    default = re.search(r"^\s*default (@\w+);", body, re.M).group(1)
    return default, [(re.compile(pattern[1:]), target) for pattern, target in re.findall(r'^\s*"(~[^"]+)" (@\w+);', body, re.M)]


def target_for(method, uri, accept):
    default, rules = routing()
    return next((target for pattern, target in rules if pattern.search(f"{method}|{uri}|{accept}")), default)


BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


@pytest.mark.parametrize("method, uri, accept, expected", [
    ("GET", "/photos/", BROWSER_ACCEPT, "page"),
    ("GET", "/photos/people", BROWSER_ACCEPT, "page"),
    ("HEAD", "/photos/", "text/html", "page"),
    ("GET", "/photos/", "*/*", "json"),
    ("POST", "/photos/", "text/html", "json"),
    # Whatever the client accepts or the URL ends in, these never get HTML.
    ("GET", "/photos/api/people", "text/html", "json"),
    ("GET", "/photos/api/ready", BROWSER_ACCEPT, "json"),
    ("GET", "/photos/assets/missing.js", "*/*", "json"),
    ("GET", "/photos/assets/app.css", "text/html", "json"),
    ("GET", "/photos/media/1/original", "text/html", "json"),
    ("GET", "/photos/media/1/thumb.jpg", "image/avif,image/webp,*/*", "json"),
])
def test_unavailable_page_only_for_page_navigations(method, uri, accept, expected):
    assert target_for(method, uri, accept) == f"@photohost_unavailable_{expected}"


def test_unavailable_answers_are_503_with_the_declared_type_and_the_proxys_security_headers():
    page, body = location("location @photohost_unavailable_page"), location("location @photohost_unavailable_json")
    assert "types { text/html html; }" in page and "rewrite ^ /index.html break;" in page
    # A response's type must not follow the request's extension (a missing .js or .jpg still gets JSON).
    assert "types { }" in body and "default_type application/json;" in body
    assert "return 503 '{\"status\":\"unavailable\"}';" in body
    expected = {("X-PhotoHost-Unavailable", '"1"'), ("Retry-After", '"30"'), ("Cache-Control", '"no-store"')}
    security = headers(location("location /photos/"))
    assert security >= {("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY")}
    for block in (page, body, location("location /photos/_unavailable/")):
        assert headers(block) >= security - {("X-PhotoHost", '"1"')}
    assert headers(page) >= expected and headers(body) >= expected


def test_only_a_missing_api_socket_becomes_unavailable():
    api = location("location /photos/")
    assert re.findall(r"error_page ([^;]+);", api) == ["502 =503 $photohost_unavailable_target"]


def test_worker_scope_covers_the_slashless_bookmark():
    served = location("location /photos/_unavailable/")
    assert 'add_header Service-Worker-Allowed "/photos" always;' in served
    assert NGINX.count("Service-Worker-Allowed") == 1
    assert "location = /photos { return 308 /photos/; }" in NGINX


def test_compose_serves_the_directory_start_sh_refreshes():
    compose = (ROOT / "compose.yml").read_text()
    web = compose[compose.index("\n  web:"):compose.index("\n  tailscale-relay:")]
    assert "      - /srv/photohost/run/ingress/unavailable:/srv/photohost-unavailable:ro\n" in web


def test_static_page_runs_under_the_proxys_content_security_policy():
    html = (PUBLIC / "index.html").read_text()
    # The proxy allows only same-origin files: no inline script or style. The marker below is how the app's own
    # readiness check recognises the app, so the page must never carry it.
    assert 'id="app"' not in html
    assert not re.search(r"<script(?![^>]*\bsrc=)", html) and "<style" not in html
    assert not re.search(r"\sstyle=|\son[a-z]+=", html)


def bash(script, *args, **env):
    clean = {k: v for k, v in os.environ.items() if k not in ("WSL_DISTRO_NAME", "root", "unavailable_dir")}
    return subprocess.run(["bash", "-c", script, "_", *map(str, args)], capture_output=True, text=True, timeout=30,
                          env={**clean, **env})


UNAVAILABLE = DEPLOY / "unavailable.sh"


@pytest.fixture
def served(tmp_path):
    """start.sh's selected root, here a disposable one, and the directory the page is served from."""
    root = tmp_path / "root"
    directory = root / "run" / "ingress" / "unavailable"
    directory.mkdir(parents=True)
    return root, directory


def with_helpers(root, call, *args, **env):
    return bash(f'set -euo pipefail; root=$1; source "$2"; {call}', root, UNAVAILABLE, *args, **env)


@needs_bash
def test_assets_install_under_the_selected_root_and_leave_the_notice(tmp_path, served):
    root, directory = served
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("new")
    (directory / "index.html").write_text("old")
    (directory / "stale.js").write_text("old")
    (directory / "notice.json").write_text("{}")
    elsewhere = tmp_path / "elsewhere"
    # No environment variable may send a rehearsal's install somewhere else, least of all the live directory.
    result = with_helpers(root, 'unavailable_install_assets "$3"', source, unavailable_dir=str(elsewhere))
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in directory.iterdir()) == ["index.html", "notice.json"]
    assert (directory / "index.html").read_text() == "new" and not elsewhere.exists()


@needs_bash
def test_a_fresh_root_gets_the_directory_created(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("new")
    result = with_helpers(tmp_path / "fresh", 'unavailable_install_assets "$3"', source)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "fresh" / "run" / "ingress" / "unavailable" / "index.html").read_text() == "new"


@needs_bash
def test_sourcing_without_a_root_is_refused_rather_than_defaulting_to_the_live_one():
    result = bash('set -eu; source "$1"; echo reached', UNAVAILABLE)
    assert result.returncode != 0 and "reached" not in result.stdout and "root is set" in result.stderr


@needs_bash
def test_running_it_directly_is_refused_outside_the_dedicated_distro():
    result = bash('bash "$1" clear', UNAVAILABLE)
    assert result.returncode == 1 and "photohost distro" in result.stderr


def read_notice(directory):
    return json.loads((directory / "notice.json").read_text())


@needs_bash
def test_notice_is_valid_json_whatever_the_message_contains(served):
    root, directory = served
    message = 'Back at 6 "sharp" \\ promise'
    result = with_helpers(root, 'unavailable_notice_write "$3" 2026-11-28T18:00:00Z owner', message)
    assert result.returncode == 0, result.stderr
    notice = read_notice(directory)
    assert {k: notice[k] for k in ("kind", "message", "until", "set_by")} == {
        "kind": "maintenance", "message": message, "until": "2026-11-28T18:00:00Z", "set_by": "owner"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", notice["since"])
    assert not [path for path in directory.iterdir() if path.name != "notice.json"]


@needs_bash
@pytest.mark.parametrize("message, until, set_by", [
    ("", "", "owner"),
    ("x" * 201, "", "owner"),
    ("two\nlines", "", "owner"),
    ("tab\there", "", "owner"),
    ("ok", "tomorrow", "owner"),
    ("ok", "2026-11-28 18:00:00", "owner"),
    ("ok", "", "someone"),
])
def test_invalid_notices_are_refused_and_write_nothing(served, message, until, set_by):
    root, directory = served
    result = with_helpers(root, 'unavailable_notice_write "$3" "$4" "$5"', message, until, set_by)
    assert result.returncode != 0
    assert list(directory.iterdir()) == []


@needs_bash
def test_the_longest_message_and_a_missing_end_time_are_accepted(served):
    root, directory = served
    assert with_helpers(root, 'unavailable_notice_write "$3"', "x" * 200).returncode == 0
    assert read_notice(directory)["until"] is None


def stamp(delta):
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


@needs_bash
@pytest.mark.parametrize("since, until, survives", [
    (timedelta(minutes=-5), timedelta(hours=2), True),
    (timedelta(hours=-3), timedelta(minutes=-90), False),
    (timedelta(hours=-1), None, True),
    (timedelta(hours=-25), None, False),
])
def test_a_deploy_never_replaces_a_fresh_owner_notice_but_does_replace_a_stale_one(served, since, until, survives):
    root, directory = served
    until_json = "null" if until is None else json.dumps(stamp(until))
    (directory / "notice.json").write_text(
        f'{{"kind":"maintenance","message":"Owner words","since":"{stamp(since)}","until":{until_json},"set_by":"owner"}}\n')
    result = with_helpers(root, "unavailable_notice_default updating")
    assert result.returncode == 0, result.stderr
    notice = read_notice(directory)
    assert (notice["message"] == "Owner words") is survives
    assert notice["set_by"] == ("owner" if survives else "start")


@needs_bash
@pytest.mark.parametrize("kind, text", [("starting", "PhotoHost is starting."), ("failed", "The update did not finish. It is being fixed."),
                                        ("updating", "PhotoHost is being updated.")])
def test_deploy_notices_say_what_is_happening_and_clear_removes_them(served, kind, text):
    root, directory = served
    assert with_helpers(root, 'unavailable_notice_default "$3"', kind).returncode == 0
    assert read_notice(directory)["message"] == text and read_notice(directory)["set_by"] == "start"
    assert with_helpers(root, "unavailable_notice_clear").returncode == 0
    assert not (directory / "notice.json").exists()


def web_listener_lost(tmp_path, *, running, port, http, curl_exit=0):
    """Runs start.sh's own web_listener_lost against stub docker and curl. Returns True when it reports a lost port."""
    start = (DEPLOY / "start.sh").read_text()
    function = re.search(r"^web_listener_lost\(\) \{.*?^\}", start, re.S | re.M).group(0)
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    for name, body in {
        "curl": 'echo "$HTTP"; exit "$CURL_EXIT"',
        "sleep": "exit 0",
        "fake-compose": '[ "$PORT" = fail ] && exit 1; echo "0.0.0.0:$PORT"',
    }.items():
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
        (stubs / name).chmod(0o755)
    result = bash(f'''set -u
source "$1"
id() {{ [[ $RUNNING == yes ]] && echo container; true; }}
compose=(fake-compose)
{function}
if web_listener_lost; then echo lost; else echo answering; fi''', DEPLOY / "handover.sh",
                  PATH=f"{stubs}:{os.environ['PATH']}", RUNNING="yes" if running else "no", PORT=port, HTTP=http,
                  CURL_EXIT=str(curl_exit))
    assert result.returncode == 0, result.stderr
    return result.stdout.strip() == "lost"


@needs_bash
@pytest.mark.parametrize("running, port, http, curl_exit, lost", [
    (True, "80", "000", 7, True),
    (True, "80", "200", 0, False),
    # nginx answering 503 for a drained API is a working listener, however unhealthy the app behind it is.
    (True, "80", "503", 0, False),
    (True, "fail", "200", 0, True),
    (True, "", "200", 0, True),
    # A stopped container is started by `up` with a fresh proxy, so it is not a lost port.
    (False, "80", "000", 7, False),
])
def test_a_running_ingress_whose_published_port_refuses_is_lost_but_a_503_is_not(tmp_path, running, port, http, curl_exit, lost):
    assert web_listener_lost(tmp_path, running=running, port=port, http=http, curl_exit=curl_exit) is lost


STOP = (DEPLOY / "Stop-PhotoHost.ps1").read_text()


def keep_ingress_stop(tmp_path, running):
    """Runs the shell Stop-PhotoHost.ps1 -KeepIngress sends to the distro, against stub docker. Returns docker's calls."""
    text = re.search(r"'(for s in .*? done)'", STOP).group(1)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    calls = tmp_path / "calls"
    (stubs / "docker").write_text('''#!/bin/sh
echo "$*" >> "$CALLS"
if [ "$1" = compose ]; then for last; do :; done; case " $RUNNING " in *" $last "*) echo "id-$last";; esac; fi
exit 0
''')
    (stubs / "docker").chmod(0o755)
    result = bash(text, PATH=f"{stubs}:{os.environ['PATH']}", CALLS=str(calls), RUNNING=" ".join(running))
    assert result.returncode == 0, result.stderr
    return [line for line in calls.read_text().splitlines() if line.startswith("stop")] if calls.exists() else []


@needs_bash
def test_keep_ingress_stops_the_application_and_workers_but_never_the_ingress(tmp_path):
    running = ["web", "tailscale-relay", "tailscale", "api", "api-green", "worker", "sync", "health-watch"]
    stopped = keep_ingress_stop(tmp_path, running)
    assert sorted(stopped) == sorted(f"stop -t -1 id-{name}" for name in ("api", "api-green", "worker", "sync", "health-watch"))


@needs_bash
def test_keep_ingress_skips_services_that_are_not_running(tmp_path):
    assert keep_ingress_stop(tmp_path, ["web", "worker"]) == ["stop -t -1 id-worker"]


def test_plain_stop_still_brings_the_whole_stack_down_and_neither_script_sends_double_quotes_to_wsl():
    assert "'docker compose --profile tailscale down --timeout -1'" in STOP
    set_script = (DEPLOY / "Set-PhotoHostMaintenance.ps1").read_text()
    launch = re.search(r"\$launch = @\((.*?)\n\) -join", set_script, re.S).group(1)
    # Windows PowerShell 5.1 hands double quotes to wsl.exe unescaped, which splits the command.
    sent = re.findall(r"^\$archive = (.*)$|^\s+('[^\n]*')$", STOP, re.M)
    assert sent and not any('"' in text for pair in sent for text in pair)
    assert '"' not in launch
    assert "$d/deploy/unavailable.sh" in launch and "$r/releases/$c" in launch