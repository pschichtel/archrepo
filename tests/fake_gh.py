#!/usr/bin/env python3
"""Imitates the parts of the gh command which are used, backed by the directory $FAKE_GH."""

import fnmatch
import json
import os
import re
import shutil
import sys
import urllib.parse
from pathlib import Path

root = Path(os.environ["FAKE_GH"])
artifacts, assets = root / "artifacts", root / "assets"
args = sys.argv[1:]
with (root / "calls.log").open("a") as f:
    print(" ".join(args), file=f)


def option(name):
    return args[args.index(name) + 1]


if args[0] == "api":
    path = next(a for a in args[1:] if a.startswith("repos/")).removeprefix("repos/me/repo/")
    url = urllib.parse.urlparse(path)
    query = urllib.parse.parse_qs(url.query)
    if url.path == "actions/artifacts":
        found = [json.loads(p.read_text()) for p in artifacts.glob("*.json")]
        print(json.dumps({"artifacts": [a for a in found if a["name"] == query["name"][0]]}))
    elif match := re.fullmatch(r"actions/artifacts/(\d+)/zip", url.path):
        sys.stdout.buffer.write((artifacts / f"{match[1]}.zip").read_bytes())
    elif match := re.fullmatch(r"actions/artifacts/(\d+)", url.path):
        assert "--method=DELETE" in args
        (artifacts / f"{match[1]}.json").unlink()
    elif url.path == "releases":
        print(json.dumps([[{"tag_name": "x86_64", "id": 1}] if assets.exists() else []]))
    elif url.path == "releases/1/assets":
        files = sorted(assets.iterdir())
        print(json.dumps([[
            {"id": i, "name": f.name, "size": f.stat().st_size, "state": "uploaded"} for i, f in enumerate(files)
        ]]))
    elif match := re.fullmatch(r"releases/assets/(\d+)", url.path):
        assert "--method=DELETE" in args
        (root / "deleted").open("a").write(sorted(assets.iterdir())[int(match[1])].name + "\n")
    else:
        sys.exit(f"unexpected path {path}")
elif args[:2] == ["release", "create"]:
    assets.mkdir()
elif args[:2] == ["release", "upload"]:
    for file in args[args.index("--clobber") + 1 :]:
        # GitHub's renaming of special characters
        shutil.copy(file, assets / re.sub(r"[^A-Za-z0-9._-]", ".", Path(file).name))
elif args[:2] == ["release", "download"]:
    for file in assets.iterdir():
        if fnmatch.fnmatch(file.name, option("--pattern")):
            shutil.copy(file, option("--dir"))
else:
    sys.exit(f"unexpected command {args}")
