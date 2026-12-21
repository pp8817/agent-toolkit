# 임시 로컬 원격 저장소에서 공개 범위, 검토 후 변경과 충돌 처리를 검증한다.
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ToolkitTests(unittest.TestCase):
    def run_cmd(self, *args, ok=True):
        result = subprocess.run(args, cwd=self.repo, capture_output=True, text=True,
                                env=self.env, timeout=20)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout.strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "toolkit"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "TOOLKIT_"))}
        self.env.update(HOME=str(self.base), GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        self.repo.mkdir()
        shutil.copytree(ROOT / "scripts", self.repo / "scripts")
        (self.repo/"agents").mkdir()
        (self.repo/"skills").mkdir()
        self.run_cmd("git", "init", "-b", "main")
        self.run_cmd("git", "config", "user.name", "Tester")
        self.run_cmd("git", "config", "user.email", "test@localhost.invalid")
        self.skill = self.repo / "skills" / "demo"
        self.skill.mkdir()
        self.file = self.skill / "SKILL.md"
        self.file.write_text("---\nname: demo\ndescription: Example\n---\n")
        (self.repo/"agents"/"helper.toml").write_text(
            'name="helper"\ndescription="Example"\ndeveloper_instructions="Read"\n')
        self.run_cmd("git", "add", ".")
        self.run_cmd("git", "commit", "-m", "base")
        self.remote = str(self.base/"remote.git")
        self.run_cmd("git", "init", "--bare", "-b", "main", self.remote)
        self.run_cmd("git", "remote", "add", "origin", self.remote)
        self.run_cmd("git", "config", "toolkit.publishTarget", self.remote)
        self.run_cmd("git", "push", "origin", "main")
        self.file.write_text(self.file.read_text() + "revision\n")

    def sync(self, *args, ok=True):
        return self.run_cmd(sys.executable, "scripts/sync.py", "skills/demo", *args, ok=ok)

    def test_scoped_publish(self):
        (self.repo / "other.md").write_text("not for publication")
        tree = self.sync().split()[-1]
        self.sync("--publish", tree)
        self.assertEqual(self.run_cmd("git", "status", "--porcelain"), "?? other.md")
        self.assertEqual(self.run_cmd("git", "rev-parse", "HEAD"), self.run_cmd(
            "git", "--git-dir", self.remote, "rev-parse", "main"))
        self.assertEqual(self.sync(), "No changes.")

    def test_new_skill(self):
        new = self.repo / "skills/new-skill"
        new.mkdir()
        (new / "SKILL.md").write_text(self.file.read_text().replace("demo", "new-skill"))
        cmd = [sys.executable, "scripts/sync.py", "skills/new-skill"]
        self.run_cmd(*cmd, "--publish", self.run_cmd(*cmd).split()[-1])
        self.assertEqual(self.run_cmd("git", "diff", "--name-only"), "skills/demo/SKILL.md")

    def test_changed_after_review(self):
        tree = self.sync().split()[-1]
        self.file.write_text(self.file.read_text() + "later\n")
        self.sync("--publish", tree, ok=False)
        self.assertEqual(self.run_cmd("git", "rev-list", "--count", "HEAD"), "1")

    def test_reject_private_or_linked(self):
        for term in ["/Users/" + "private/test", "ghp_" + "x"*30, "blocked-term"]:
            self.env["TOOLKIT_PRIVATE_TERMS"] = "blocked-term"
            (self.skill / "extra.md").write_text(term)
            self.sync(ok=False)
        (self.skill / "extra.md").unlink()
        (self.skill / "link.md").symlink_to(self.file)
        self.sync(ok=False)

    def test_staged_changes(self):
        self.run_cmd("git", "add", "skills/demo")
        self.sync(ok=False)

    def test_wrong_remote(self):
        tree = self.sync().split()[-1]
        self.run_cmd("git", "config", "toolkit.publishTarget", "different")
        self.sync("--publish", tree, ok=False)

    def test_existing_installation(self):
        dest = self.base / "home"
        existing = dest / "skills/demo"
        existing.mkdir(parents=True)
        for _ in range(2):
            self.run_cmd(sys.executable, "scripts/install.py", "--home", str(dest))
        self.assertFalse(existing.is_symlink())
        self.assertTrue((dest / "agents/helper.toml").is_symlink())

    def test_remote_advanced(self):
        tree = self.sync().split()[-1]
        self.run_cmd("git", "commit", "--allow-empty", "-m", "local change")
        self.sync("--publish", tree, ok=False)

    def test_reject_outside_paths_and_broken_links(self):
        for path in ("../outside", "skills/../agents", "scripts"):
            self.run_cmd(sys.executable, "scripts/sync.py", path, ok=False)
        self.file.write_text(self.file.read_text() + "[broken](missing.md)")
        self.sync(ok=False)
