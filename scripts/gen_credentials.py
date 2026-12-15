"""Generate test credentials for the lab (docs/PROTOCOL.md, section 10).

    python scripts/gen_credentials.py [count] [--out data] [--force]

Writes two files, both ignored by git:
- credentials.csv: student_id,password in clear text, for the load generator.
- credentials.db.json: salted SHA-256 hashes, for the server.

These are invented students (S0001, S0002, ...). Never put real ones in.
"""

import argparse
import csv
import json
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from session import hash_credential  # noqa: E402


def generate(count: int, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    students = {}
    with open(folder / "credentials.csv", "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["student_id", "password"])
        for number in range(1, count + 1):
            student_id = f"S{number:04d}"
            # 96 random bits: far too many to guess, which is what makes a fast
            # hash acceptable.
            password = secrets.token_urlsafe(12)
            # A salt for each student, so equal passwords get different hashes.
            salt = secrets.token_bytes(16)
            writer.writerow([student_id, password])
            students[student_id] = {
                "salt": salt.hex(),
                "hash": hash_credential(salt, password).hex(),
            }
    with open(folder / "credentials.db.json", "w", encoding="utf-8") as file:
        json.dump({"algorithm": "sha256(salt + password)", "students": students}, file)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate test credentials.")
    parser.add_argument("count", type=int, nargs="?", default=2000)
    parser.add_argument("--out", type=Path, default=Path("data"))
    parser.add_argument("--force", action="store_true", help="replace existing files")
    args = parser.parse_args()
    if args.count < 1:
        parser.error("count must be at least 1")
    # New passwords would silently break a load generator that has the old file.
    if (args.out / "credentials.db.json").exists() and not args.force:
        parser.error(f"{args.out} already has credentials; use --force to replace them")
    generate(args.count, args.out)
    print(f"wrote {args.count} test credentials to {args.out}")


if __name__ == "__main__":
    main()
