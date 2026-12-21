# 공개 스킬과 역할의 형식, 로컬 링크, 기본적인 민감 정보 패턴을 검사한다.
from pathlib import Path
import re
import tomllib
import os

ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
RISK = re.compile(
    r"/(?:Users|home)/[^/\s]+/|[A-Za-z]:\\Users\\|/private/(?:var|tmp)/|"
    r"(?:github_pat_|gh[pousr]_|sk-(?:proj-)?|xox[baprs]-)[\w-]{16,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|https?://[^/\s]+:[^/\s]+@|"
    r"(?:password|api[_-]?key|access[_-]?token|client[_-]?secret)\s*[:=]\s*['\"]?[\w+/.~-]{8,}|"
    r"(?:notion\.(?:so|com)|figma\.com/(?:file|design)|docs\.google\.com/|drive\.google\.com/)",
    re.I,
)


def check(root=ROOT):
    blocked = os.getenv("TOOLKIT_PRIVATE_TERMS", "").casefold().split("|")
    rules = Path.home()/".config"/"agent-toolkit"/"private-terms"
    if rules.is_file():
        blocked += [t.strip().casefold() for t in rules.read_text().splitlines()]
    for group in ("skills", "agents"):
        base = root / group
        if base.is_symlink() or not base.is_dir():
            raise ValueError(f"Invalid directory: {group}")
        for path in base.rglob("*"):
            rel = path.relative_to(base)
            if path.is_symlink() or path.name.startswith(".") or path.name in {"__pycache__", "node_modules"}:
                raise ValueError(f"Hidden path or symlink: {rel}")
            if path.is_dir():
                if group == "agents" or (len(rel.parts) == 1 and not NAME.fullmatch(path.name)):
                    raise ValueError(f"Invalid directory: {rel}")
                if len(rel.parts) == 1 and not (path / "SKILL.md").is_file():
                    raise ValueError(f"Missing SKILL.md: {rel}")
                continue
            if not path.is_file() or path.stat().st_size > 300_000:
                raise ValueError(f"Unexpected file: {rel}")
            if group == "agents":
                if path.suffix != ".toml" or not NAME.fullmatch(path.stem):
                    raise ValueError(f"Invalid role: {rel}")
            elif len(rel.parts) < 2 or path.suffix not in {".md", ".yaml", ".yml", ".py", ".sh", ".toml", ".json", ".mmd", ".html"}:
                raise ValueError(f"Unsupported skill file: {rel}")
            text = path.read_text(encoding="utf-8")
            if "\x00" in text or RISK.search(text) or any(t and t in text.casefold() for t in blocked):
                raise ValueError(f"Check private content: {rel}")
            if group == "agents":
                role = tomllib.loads(text)
                if role.get("name") != path.stem or not all(isinstance(role.get(k), str) and role[k].strip()
                        for k in ("description", "developer_instructions")):
                    raise ValueError(f"Invalid role metadata: {rel}")
            if rel.parts[1:] == ("SKILL.md",):
                parts = text.split("\n---\n", 1)
                if (not text.startswith("---\n") or len(parts) != 2 or
                    not re.search(r"^name: " + re.escape(rel.parts[0]) + r"\s*$", parts[0], re.M)
                    or not re.search(r"^description: \S", parts[0], re.M)):
                    raise ValueError(f"Invalid skill metadata: {rel}")
            if path.suffix == ".md":
                for href in re.findall(r"\]\(([^)\s]+)\)", text):
                    target = href.split("#", 1)[0]
                    if target and not target.startswith(("https://", "http://")):
                        link = (path.parent / target).resolve()
                        if not link.is_relative_to(base) or not link.is_file():
                            raise ValueError(f"Broken link: {rel} -> {target}")


if __name__ == "__main__":
    check()
    print("Validated skills and roles.")
