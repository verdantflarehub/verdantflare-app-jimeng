"""Deterministic Studio AppDashboard bundler and verified asset reader for jimeng."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re

from . import __version__

APP_ID = "jimeng"
POLICY_REF = "jimeng-management-v1"


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def build(source: Path, output: Path, version: str = __version__) -> dict:
    if not re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version):
        raise ValueError("INVALID_APP_VERSION")
    source, output = Path(source), Path(output)
    if output.exists() and any(output.iterdir()):
        raise ValueError("OUTPUT_NOT_EMPTY")
    files: dict[str, bytes] = {}
    html = (source / "index.html").read_bytes()
    files["index.html"] = html
    for asset_name in ("dashboard.css", "dashboard.mjs"):
        p = source / asset_name
        if p.is_file():
            data = p.read_bytes()
            fp = f"assets/{p.stem}.{hashlib.sha256(data).hexdigest()[:24]}{p.suffix}"
            files[fp] = data
            files["index.html"] = files["index.html"].replace(
                f"./{asset_name}".encode("utf-8"), f"./{fp}".encode("utf-8")
            )
    index = canonical(
        {
            "schemaVersion": 1,
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())},
        }
    )
    declaration = {
        "schemaVersion": 1,
        "appId": APP_ID,
        "appVersion": version,
        "dashboard": {
            "entryRef": "dashboard/index.html",
            "artifactDigest": "sha256:" + hashlib.sha256(index).hexdigest(),
            "adapter": "wujie",
            "sdkMajor": 1,
            "minimumSdkVersion": "1.2.0",
            "requiredCapabilities": ["app.request", "navigation.request"],
            "optionalCapabilities": ["navigation.openApp"],
            "appApiPolicyRef": POLICY_REF,
            "keepAlive": True,
        },
    }
    output.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (output / "asset-index.json").write_bytes(index)
    (output / "dashboard-declaration.json").write_bytes(canonical(declaration))
    DashboardAssets(output, version=version)
    return declaration


class DashboardAssets:
    TYPES = {
        ".html": "text/html; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
    }

    def __init__(self, root: Path, *, version: str = __version__):
        self.root = Path(root).resolve()
        self.declaration = self._read("dashboard-declaration.json", 65536)
        self.index = self._read("asset-index.json", 65536)
        decl = json.loads(self.declaration)
        idx = json.loads(self.index)
        if (
            decl.get("schemaVersion") != 1
            or decl.get("appId") != APP_ID
            or decl.get("appVersion") != version
            or (decl.get("dashboard") or {}).get("artifactDigest") != "sha256:" + hashlib.sha256(self.index).hexdigest()
        ):
            raise ValueError("INVALID_DASHBOARD_ARTIFACT")
        self.files: dict[str, str] = dict(idx["files"])
        for name in self.files:
            self.asset(name)

    @staticmethod
    def safe(name: str) -> bool:
        return (
            isinstance(name, str)
            and len(name) <= 256
            and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]*", name))
            and all(part and not part.startswith(".") for part in name.split("/"))
        )

    def _read(self, name: str, maximum: int = 4 << 20) -> bytes:
        if not self.safe(name):
            raise ValueError("INVALID_DASHBOARD_PATH")
        target = self.root / name
        if (
            any(p.is_symlink() for p in [target, *target.parents] if p != self.root)
            or not target.resolve().is_relative_to(self.root)
            or not target.is_file()
        ):
            raise ValueError("DASHBOARD_ASSET_UNAVAILABLE")
        data = target.read_bytes()
        if len(data) > maximum:
            raise ValueError("DASHBOARD_ASSET_UNAVAILABLE")
        return data

    def asset(self, name: str) -> tuple[bytes, str]:
        if name not in self.files:
            raise KeyError("NOT_FOUND")
        data = self._read(name)
        if hashlib.sha256(data).hexdigest() != self.files[name]:
            raise ValueError("DASHBOARD_ASSET_MISMATCH")
        return data, self.TYPES[Path(name).suffix]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.source, args.output, __version__)
