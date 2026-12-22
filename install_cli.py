"""Build-time official dreamina-canvas CLI install. Fixed binary digest; no runtime updater."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import urllib.request

CLI_VERSION = "1.6.0"
URL = "https://jimeng.jianying.com/canvas-cli/install/1_6_0_625649026/dreamina-canvas_linux_amd64"
SHA256 = "f2e73c9737523dabf209c84b3c6ba86ea7774daba49101551865f471d0110a83"
MAX_BYTES = 128 * 1024 * 1024


def install(target: Path) -> None:
    with urllib.request.urlopen(URL, timeout=180) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise RuntimeError("CLI size exceeded")
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise RuntimeError("CLI binary integrity failed")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(0o755)


if __name__ == "__main__":
    install(Path(sys.argv[1]))
