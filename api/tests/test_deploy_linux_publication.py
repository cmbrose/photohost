import importlib
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="native Linux publication helper")


@pytest.fixture
def publication(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "deploy"))
    native = importlib.import_module("linux_host")
    module = importlib.import_module("linux_publish")
    assert shutil.which("git"), "The offline verifier needs Git for publication fixtures"
    monkeypatch.setenv("HOME", str(tmp_path))
    repo, work = tmp_path / "private", tmp_path / "work"
    repo.mkdir()
    work.mkdir()
    remote = work / "public.git"
    native.command(["git", "init", "--quiet", "--initial-branch=main", repo])
    native.command(["git", "init", "--quiet", "--bare", "--initial-branch=main", remote])

    def git(*args, directory=repo, check=True):
        return native.command(["git", "-c", "user.name=Private fixture author",
                               "-c", "user.email=private@example.invalid", "-C", directory, *args], check=check)

    def commit(text, message="PRIVATE HISTORY MUST NOT ESCAPE"):
        (repo / "app.txt").write_text(text, encoding="utf-8")
        git("add", ".")
        git("commit", "--quiet", "-m", message)
        return git("rev-parse", "HEAD").stdout.strip()

    initial = commit("older release\n")
    source = commit("serving release\n")
    git("tag", "private-tag")
    denylist = work / "denylist"
    denylist.write_text("sensitive-fixture-hostname\n", encoding="utf-8")
    approval = {"schema": "photohost-publication/1", "remote_url": str(remote), "branch": "main",
                "author_name": "Public Project", "author_email": "public@example.invalid",
                "visibility": "local-fixture", "scope": "recurring", "owner_approval": "fixture-only"}
    return SimpleNamespace(native=native, module=module, repo=repo, work=work, remote=remote, git=git,
                           commit=commit, source=source, initial=initial, approval=approval, denylist=denylist)


def publish(fixture, **kwargs):
    return fixture.module.publish_tree(fixture.native.command, fixture.repo, fixture.source,
                                       fixture.approval, fixture.denylist, fixture.work,
                                       local_fixture=True, **kwargs)


def test_native_publication_copies_only_serving_trees_without_private_history_or_tags(publication):
    p = publication
    result = publish(p)
    assert result["status"] == "published"
    assert p.git("rev-parse", "main^{tree}", directory=p.remote).stdout.strip() == result["tree"]
    assert p.git("rev-list", "--count", "main", directory=p.remote).stdout.strip() == "1"
    header = p.git("cat-file", "-p", "main", directory=p.remote).stdout
    assert "Public Project <public@example.invalid>" in header
    assert "PRIVATE HISTORY" not in header and "\nparent " not in header
    assert p.git("cat-file", "-e", p.source, directory=p.remote, check=False).returncode != 0
    assert p.git("cat-file", "-e", p.initial, directory=p.remote, check=False).returncode != 0
    assert not p.git("tag", directory=p.remote).stdout.strip()
    assert publish(p)["status"] == "unchanged"
    previous = result["public_commit"]
    p.source = p.commit("next serving release\n")
    result = publish(p)
    assert p.git("rev-parse", "main^", directory=p.remote).stdout.strip() == previous
    assert p.git("rev-list", "--count", "main", directory=p.remote).stdout.strip() == "2"
    assert p.git("rev-parse", "main^{tree}", directory=p.remote).stdout.strip() == result["tree"]


@pytest.mark.parametrize("kind", ["content", "filename", "ignored", "binary", "control-name"])
def test_native_publication_refuses_private_paths_and_content_before_sending(publication, kind):
    p = publication
    if kind == "content":
        (p.repo / "private.txt").write_text("sensitive-fixture-hostname")
    elif kind == "filename":
        (p.repo / "sensitive-fixture-hostname.txt").write_text("otherwise ordinary")
    elif kind == "ignored":
        (p.repo / ".gitignore").write_text("private.txt\n")
        (p.repo / "private.txt").write_text("should not be public")
        p.git("add", "-f", "private.txt")
    elif kind == "binary":
        (p.repo / "private.bin").write_bytes(b"\0private data")
    else:
        (p.repo / "line\nbreak.txt").write_text("not a supported filename")
    p.source = p.commit("serving revision with a refused file\n")
    with pytest.raises(p.native.Refused, match="Publication refused|Control characters"):
        publish(p)
    assert not p.git("show-ref", directory=p.remote, check=False).stdout.strip()


def test_native_publication_dry_run_and_scope_never_push(publication):
    p = publication
    assert publish(p, dry_run=True)["status"] == "dry-run"
    assert not p.git("show-ref", directory=p.remote, check=False).stdout.strip()
    p.approval.update(scope="once", revision=p.initial)
    with pytest.raises(p.native.Refused, match="One-release"):
        publish(p)
    p.approval.update(scope="recurring", visibility="private")
    with pytest.raises(p.native.Refused, match="visibility"):
        publish(p)


def test_native_publication_refuses_endpoint_rewrite_without_remote_contact(publication):
    p = publication
    wrong = p.work / "wrong.git"
    p.git("config", f"url.{wrong}.insteadOf", str(p.remote))
    calls = []
    def run(args, **kwargs):
        calls.append([str(value) for value in args])
        return p.native.command(args, **kwargs)
    with pytest.raises(p.native.Refused, match="rewrites"):
        p.module.publish_tree(run, p.repo, p.source, p.approval, p.denylist, p.work, local_fixture=True)
    assert not any("push" in args or "fetch" in args or "ls-remote" in args and "--get-url" not in args for args in calls)


def test_native_publication_refuses_remote_divergence_and_reports_uncertain_receipt(publication):
    p = publication
    publish(p)
    foreign = p.work / "foreign"
    p.native.command(["git", "clone", "--quiet", p.remote, foreign])
    (foreign / "app.txt").write_text("a foreign public change\n")
    p.git("add", ".", directory=foreign)
    p.git("commit", "--quiet", "-m", "Foreign change", directory=foreign)
    p.git("push", "--quiet", "origin", "main", directory=foreign)
    foreign_head = p.git("rev-parse", "main", directory=p.remote).stdout.strip()
    p.source = p.commit("private serving update\n")
    with pytest.raises(p.native.Refused, match="absent from private main ancestry"):
        publish(p)
    assert p.git("rev-parse", "main", directory=p.remote).stdout.strip() == foreign_head


def test_native_publication_does_not_claim_success_after_an_uncertain_push_receipt(publication):
    p = publication
    pushed = False
    def run(args, **kwargs):
        nonlocal pushed
        result = p.native.command(args, **kwargs)
        if "push" in args:
            pushed = True
        elif pushed and "ls-remote" in args:
            result.stdout = "unknown receipt\n"
        return result
    with pytest.raises(p.native.Refused, match="uncertain"):
        p.module.publish_tree(run, p.repo, p.source, p.approval, p.denylist, p.work, local_fixture=True)
    assert pushed
    assert p.git("rev-parse", "main^{tree}", directory=p.remote).stdout.strip() == \
        p.git("rev-parse", "HEAD^{tree}").stdout.strip()
