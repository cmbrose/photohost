"""Publish a serving tree, never its private history. Called only after native host admission."""

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from linux_host import Refused, require

BUILTIN = (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"gh[pousr]_[A-Za-z0-9]{30,}",
    r"github_pat_[A-Za-z0-9_]{40,}", r"AKIA[0-9A-Z]{16}", r"xox[baprs]-[A-Za-z0-9-]{10,}",
    r"[A-Za-z]:\\+Users\\+[A-Za-z]", r"/mnt/[a-z]/Users/", r"tail[0-9a-f]{4,}\.ts\.net",
)


def publish_tree(run, repo, source, approval, denylist, work, *, dry_run=False, local_fixture=False,
                 environment=None):
    required = {"schema", "remote_url", "branch", "author_name", "author_email", "visibility", "scope", "owner_approval"}
    require(isinstance(approval, dict) and required <= set(approval) <= required | {"revision"}
            and isinstance(approval["owner_approval"], str) and approval["owner_approval"].strip(),
            "Malformed publication approval; destination, visibility, identity and scope must be explicit.")
    repo, work = Path(repo), Path(work)
    remote, branch = approval["remote_url"], approval["branch"]
    name, email = approval["author_name"], approval["author_email"]
    require(all(isinstance(value, str) and value and not re.search(r"[\r\n\x00]", value)
                for value in (remote, branch, name, email)), "Invalid literal publication identity or destination.")
    require(approval.get("schema") == "photohost-publication/1"
            and approval.get("scope") in {"once", "recurring"} and approval.get("owner_approval"),
            "Explicit owner approval for destination, visibility, identity and scope is required.")
    require(approval["scope"] != "once" or approval.get("revision") == source,
            "One-release approval does not cover this serving revision.")
    target = f"refs/heads/{branch}"
    env = {key: value for key, value in (environment or os.environ).items() if not key.startswith("GIT_")}

    def git(*args, check=True, input=None, identity=None):
        return run(["git", "-c", f"safe.directory={repo}", "-C", repo, *args], check=check,
                   env={**env, **(identity or {})}, input=input)

    git("check-ref-format", target)
    parsed = urlparse(remote)
    local = Path(remote).is_absolute() and Path(remote).is_dir() and Path(remote).resolve().is_relative_to(work)
    https = re.fullmatch(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git", remote) is not None
    require(https or local_fixture and local, "Use the approved literal HTTPS repository endpoint.")
    require(not local_fixture or local, "A local fixture can never contact a network remote.")
    require(approval.get("visibility") == ("local-fixture" if local else "public"),
            "Unexpected approved repository visibility.")
    publication_remote = "photohost-publication-" + uuid.uuid4().hex
    options = ["-c", f"remote.{publication_remote}.url={remote}",
               "-c", f"remote.{publication_remote}.pushurl={remote}"]
    resolved = git(*options, "ls-remote", "--get-url", "--", publication_remote).stdout.strip()
    require(resolved == remote, "Git rewrites the approved endpoint; no remote contact was attempted.")
    denylist = Path(denylist)
    require(denylist.is_file() and not denylist.is_symlink(), "Restore the private publication denylist first.")
    patterns = [line.strip() for line in denylist.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
    require(patterns, "An empty private denylist cannot authorize publication.")
    patterns.extend(BUILTIN)
    expressions = [re.compile(pattern, re.I) for pattern in patterns]
    tree = git("rev-parse", f"{source}^{{tree}}").stdout.strip()
    require(git("rev-parse", "--show-object-format").stdout.strip() == "sha1", "Only SHA-1 publication is qualified.")
    with tempfile.TemporaryDirectory(prefix="publication-", dir=work) as temporary:
        pattern_file = Path(temporary) / "patterns"
        pattern_file.write_text("\n".join(patterns) + "\n", encoding="utf-8", newline="\n")
        hits = git("grep", "-I", "-i", "-E", "-l", "-f", pattern_file, source, "--", check=False)
        require(hits.returncode in (0, 1), "Publication pattern scan failed.")
        findings = [f"private pattern: {line.removeprefix(source + ':')}" for line in hits.stdout.splitlines()]
        paths = git("ls-tree", "-rz", "--name-only", source).stdout.rstrip("\0").split("\0")
        for path in paths:
            require(path and not re.search(r"[\x00-\x1f\x7f]", path), "Control characters in a published filename.")
            if any(expression.search(path) for expression in expressions):
                findings.append(f"private pattern in filename: {path}")
        for offset in range(0, len(paths), 100):
            ignored = git("check-ignore", "--no-index", "--", *paths[offset:offset + 100], check=False)
            require(ignored.returncode in (0, 1), "Publication ignore scan failed.")
            findings.extend(f"ignored path: {path}" for path in ignored.stdout.splitlines())
        for line in git("-c", "core.quotepath=off", "ls-tree", "-r", "-l", source).stdout.splitlines():
            meta, path = line.split("\t", 1)
            require(meta.split()[1] != "commit", "Submodules require separate publication review.")
            size = meta.split()[3]
            if size != "-" and int(size) > 5 * 1024 * 1024:
                findings.append(f"larger than 5 MB: {path}")
        for line in git("-c", "core.quotepath=off", "diff", "--numstat",
                        "4b825dc642cb6eb9a060e54bf8d69288fbee4904", tree).stdout.splitlines():
            added, _, path = line.split("\t", 2)
            if added == "-" and not re.search(r"\.(png|ico|woff2?)$", path, re.I):
                findings.append(f"unexpected binary: {path}")
        require(not findings, "Publication refused; file names only:\n" + "\n".join(findings))
        if not local:
            owner_repo = parsed.path.removeprefix("/").removesuffix(".git")
            visibility = run(["gh", "api", "--hostname", parsed.hostname, f"repos/{owner_repo}"],
                             env=env)
            metadata = json.loads(visibility.stdout)
            require(metadata.get("full_name", "").lower() == owner_repo.lower()
                    and metadata.get("visibility") == "public" and metadata.get("private") is False
                    and metadata.get("clone_url") == remote, "Repository destination/visibility changed.")
        remote_lines = git(*options, "ls-remote", "--refs", "--", publication_remote, target).stdout.splitlines()
        require(len(remote_lines) <= 1, "Ambiguous public branch.")
        parent = None
        if remote_lines:
            parent, remote_ref = remote_lines[0].split()
            require(remote_ref == target and re.fullmatch(r"[a-f0-9]{40}", parent), "Malformed public ref.")
            git(*options, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--refmap=",
                "--", publication_remote, target)
            require(git("rev-parse", "FETCH_HEAD").stdout.strip() == parent, "Public branch moved during fetch; reread.")
            published_tree = git("rev-parse", f"{parent}^{{tree}}").stdout.strip()
            if published_tree == tree:
                return {"status": "unchanged", "public_commit": parent, "tree": tree}
            ancestral_trees = git("log", "--format=%T", source).stdout.splitlines()
            require(published_tree in ancestral_trees,
                    "The public branch contains a tree absent from private main ancestry; do not overwrite it.")
        message = "Update to the current release" if parent else "Initial commit"
        require(not any(expression.search(message) for expression in expressions), "The generic message matches the denylist.")
        timestamp = f"{int(time.time())} +0000"
        identity = {f"GIT_{kind}_{field}": value for kind in ("AUTHOR", "COMMITTER")
                    for field, value in (("NAME", name), ("EMAIL", email), ("DATE", timestamp))}
        new = git("commit-tree", "--no-gpg-sign", tree, *(("-p", parent) if parent else ()),
                  input=message + "\n", identity=identity).stdout.strip()
        header = git("cat-file", "-p", new).stdout.split("\n\n", 1)[0].splitlines()
        expected = f"{name} <{email}> {timestamp}"
        require([line for line in header if line.startswith("author ")] == [f"author {expected}"]
                and [line for line in header if line.startswith("committer ")] == [f"committer {expected}"]
                and [line for line in header if line.startswith("parent ")] == ([f"parent {parent}"] if parent else [])
                and not any(line.startswith("gpgsig") for line in header),
                "The proposed public commit carries unexpected identity, signature or history.")
        if not dry_run:
            git(*options, "push", "--quiet", "--no-mirror", "--no-follow-tags", "--recurse-submodules=no",
                "--", publication_remote, f"{new}:{target}")
            confirmed = git(*options, "ls-remote", "--refs", "--", publication_remote, target).stdout.strip()
            require(confirmed == f"{new}\t{target}", "Publication receipt is uncertain; inspect the public ref, do not resend.")
        return {"status": "dry-run" if dry_run else "published", "public_commit": new, "tree": tree}
