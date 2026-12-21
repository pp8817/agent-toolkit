#!/usr/bin/env python3
# 저장소의 공개 스킬과 역할을 기존 파일 위에 덮어쓰지 않고 개별 링크로 설치한다.
import argparse
import os
from pathlib import Path
from validate import check, ROOT


def install(home, selection):
    check()
    sources = {f"{group}/{p.name}": p for group in ("skills", "agents")
               for p in sorted((ROOT / group).iterdir())}
    unknown = set(selection) - sources.keys()
    if unknown:
        raise ValueError(f"Unknown entries: {sorted(unknown)}")
    for name in selection or sources:
        src, dst = sources[name], home / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() and dst.resolve() == src:
            print("Linked", name)
        elif dst.is_symlink() or dst.exists():
            print("Skipped existing", name)
        else:
            dst.symlink_to(src, target_is_directory=src.is_dir())
            print("Installed", name)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("entries", nargs="*", help="skills/NAME or agents/NAME.toml")
    cli.add_argument("--home", type=Path, default=Path(os.environ.get("CODEX_HOME", Path.home()/".codex")))
    args = cli.parse_args()
    install(args.home, args.entries)
