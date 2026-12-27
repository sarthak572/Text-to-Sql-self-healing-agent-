"""Download the Chinook PostgreSQL script into eval/chinook/initdb/.

    uv run python eval/chinook/download_chinook.py

The version is pinned (v1.4.5) and the file is checked against a known SHA-256
before it is saved, so a changed or corrupted download is rejected.
"""

import hashlib
import urllib.request
from pathlib import Path

URL = (
    "https://raw.githubusercontent.com/lerocha/chinook-database/v1.4.5/"
    "ChinookDatabase/DataSources/Chinook_PostgreSql.sql"
)
EXPECTED_SHA256 = "e3fde5c1a5b51a2a91429a702c9ca6e69ba56e6c7f5e112724d70c3d03db695e"

# "01-" runs it before 02-readonly-role.sh, which needs the tables to exist.
TARGET = Path(__file__).resolve().parent / "initdb" / "01-chinook.sql"


def main():
    if TARGET.exists():
        print(f"already downloaded: {TARGET}")
        return

    with urllib.request.urlopen(URL, timeout=60) as response:
        data = response.read()

    sha = hashlib.sha256(data).hexdigest()
    assert sha == EXPECTED_SHA256, f"checksum mismatch: {sha}"

    TARGET.write_bytes(data)
    print(f"saved {len(data):,} bytes to {TARGET}")


if __name__ == "__main__":
    main()
