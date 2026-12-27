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
        tags = sorted(assets.iterdir()) if assets.exists() else []
        print(json.dumps([[{"tag_name": t.name, "id": t.name} for t in tags]]))
    elif match := re.fullmatch(r"releases/([a-z0-9_]+)/assets", url.path):
        print(json.dumps([[
            {"id": i, "name": f.name, "size": f.stat().st_size, "state": "uploaded"}
            for i, f in enumerate(sorted(assets.glob("*/*"))) if f.parent.name == match[1]
        ]]))
    elif match := re.fullmatch(r"releases/assets/(\d+)", url.path):
        assert "--method=DELETE" in args
        name = sorted(assets.glob("*/*"))[int(match[1])].name
        if (root / "undeletable").exists() and name in (root / "undeletable").read_text().split():
            sys.exit("HTTP 502")
        (root / "deleted").open("a").write(name + "\n")
    else:
        sys.exit(f"unexpected path {path}")
elif args[:2] == ["release", "create"]:
    (assets / args[2]).mkdir(parents=True)
elif args[:2] == ["release", "upload"]:
    for file in args[args.index("--clobber") + 1 :]:
        # GitHub's renaming of special characters
        shutil.copy(file, assets / args[2] / re.sub(r"[^A-Za-z0-9._-]", ".", Path(file).name))
elif args[:2] == ["release", "download"]:
    for file in (assets / args[2]).iterdir():
        if fnmatch.fnmatch(file.name, option("--pattern")):
            shutil.copy(file, option("--dir"))
else:
    sys.exit(f"unexpected command {args}")
