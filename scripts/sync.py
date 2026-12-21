#!/usr/bin/env python3
# 검토한 공개 스킬과 역할만 별도 Git 인덱스에서 검증하고 일반 푸시로 동기화한다.
import argparse
import os
import re
import subprocess
import tempfile
from pathlib import Path
from validate import check, ROOT


def git(*args, env=None):
    return subprocess.check_output(["git", *args], cwd=ROOT, env=env, text=True).strip()


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def sync(entries, approved=None):
    require(entries and all(re.fullmatch(r"(skills/[a-z0-9][a-z0-9_-]*|agents/[a-z0-9][a-z0-9_-]*\.toml)", s)
                            and (ROOT / s).exists() for s in entries), "Choose existing public skills or roles only.")
    require(git("branch", "--show-current") == "main", "Use the toolkit main branch.")
    require(not git("diff", "--cached", "--name-only"), "Preserve existing staged changes first.")
    base = git("rev-parse", "HEAD")
    with tempfile.TemporaryDirectory() as tmp:
        index = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp)/"index"))
        git("read-tree", base, env=index)
        git("add", "--", *entries, env=index)
        modes = git("ls-files", "--stage", "--", *entries, env=index)
        require(all(line.startswith(("100644 ", "100755 ")) for line in modes.splitlines()),
                "Only regular tracked files may be published.")
        git("diff", "--cached", "--check", env=index)
        tree = git("write-tree", env=index)
        if tree == git("rev-parse", base + "^{tree}"):
            print("No changes.")
            return
        export = Path(tmp)/"export"
        git("checkout-index", "--all", "--prefix=" + str(export) + "/", env=index)
        check(export)
        if not approved:
            print(git("diff", "--no-ext-diff", "--no-textconv", base, tree, "--", *entries))
            print("Reviewed tree ID:", tree)
            return
        require(tree == approved, "Changed since preview. Review again.")
        remote = git("config", "--local", "--get", "toolkit.publishTarget")
        require(remote and git("remote", "get-url", "--push", "--all", "origin") == remote
                and git("remote", "get-url", "origin") == remote, "Check origin.")
        ref = "refs/heads/main"
        require(git("ls-remote", "--exit-code", "origin", ref).split()[0] == base,
                "Remote main differs. Reconcile before publishing.")
        message = "chore: sync " + ", ".join(sorted(set(entries)))
        require(not git("diff", "--cached", "--name-only"), "Index changed. Review again.")
        require(git("rev-parse", "HEAD") == base, "Base changed. Review again.")
        git("commit", "-m", message, env=index)
        commit = git("rev-parse", "HEAD")
        require(git("rev-parse", "HEAD^{tree}") == approved and git("rev-parse", "HEAD^") == base,
                "Commit changed. Check local history before publishing.")
        git("restore", "--staged", "--source=" + commit, "--", *entries)
        git("push", "origin", commit + ":" + ref)
        require(git("ls-remote", "--exit-code", "origin", ref).split()[0] == commit, "Check remote head.")
        print("Published", commit)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("entries", nargs="+", help="Public repo paths such as skills/commit")
    cli.add_argument("--publish", metavar="TREE_ID", help="Publish the exact reviewed snapshot")
    args = cli.parse_args()
    sync(args.entries, args.publish)
