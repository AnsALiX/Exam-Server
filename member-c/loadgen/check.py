"""Zero-loss check: every answer a client saw acknowledged must be in the database.

Owner: Member C

    python -m loadgen.check --db /data/exam.db /results/run1

Design
------
The clients' logs hold every acknowledged request as (session fingerprint, seq, content
hash). The check reads the database read-only and compares three things:

1. Every acknowledged SAVE and SUBMIT is in the table requests, with the same content.
2. Every student with an acknowledged SUBMIT is in submissions, and not as automatic.
3. The current answer to each question is the one of the latest acknowledged SAVE. This
   catches an older answer that overwrote a newer one. It is checked only for students
   with one session, because a second LOGIN legally replaces answers.

The verdict is PASS only if all three hold. The logs are written by the clients and not by
the server, so a server that forgets an answer cannot hide it.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from loadgen.student import fingerprint
from store import _content_hash


def read_acks(folder: Path) -> list[dict]:
    acks = []
    for path in sorted(folder.glob("*.events.jsonl")):
        with open(path, encoding="utf-8") as file:
            acks += [event for line in file if (event := json.loads(line))["e"] == "ack"]
    return acks


def check(database: Path, folder: Path) -> dict:
    acks = read_acks(folder)
    # Read-only, so that the check cannot change what it checks.
    conn = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        tokens = {
            fingerprint(token): (token, student)
            for token, student in conn.execute("SELECT token, student_id FROM sessions")
        }
        stored = {
            (fingerprint(token), seq): bytes(content)
            for token, seq, content in conn.execute("SELECT token, seq, content_hash FROM requests")
        }
        submitted = {
            student: auto
            for student, auto in conn.execute("SELECT student_id, auto FROM submissions")
        }
        answers = {
            (student, question): _content_hash("SAVE", question, answer).hex()
            for student, question, answer in conn.execute(
                "SELECT student_id, question_id, answer FROM answers"
            )
        }
    finally:
        conn.close()

    missing, different, not_submitted, wrong_answer = [], [], [], []
    sessions = defaultdict(set)
    latest: dict[tuple, tuple] = {}
    for ack in acks:
        key = (ack["tok"], ack["seq"])
        sessions[ack["s"]].add(ack["tok"])
        content = stored.get(key)
        if content is None:
            missing.append({"student": ack["s"], "seq": ack["seq"], "kind": ack["kind"]})
        elif content.hex() != ack["h"]:
            different.append({"student": ack["s"], "seq": ack["seq"]})
        if ack["kind"] == "SUBMIT" and submitted.get(ack["s"]) != 0:
            not_submitted.append(ack["s"])
        if ack["kind"] == "SAVE":
            slot = (ack["s"], ack["q"])
            if slot not in latest or ack["seq"] > latest[slot][0]:
                latest[slot] = (ack["seq"], ack["h"])
    for (student, question), (seq, content) in latest.items():
        if len(sessions[student]) == 1 and answers.get((student, question)) != content:
            wrong_answer.append({"student": student, "question": question, "seq": seq})

    unknown_sessions = sorted({ack["tok"] for ack in acks} - set(tokens))
    passed = not (missing or different or not_submitted or wrong_answer)
    return {
        "verdict": "PASS" if passed else "FAIL",
        "acknowledged": len(acks),
        "in_database": len(acks) - len(missing),
        "students": len(sessions),
        "missing": missing,
        "different_content": different,
        "submit_not_recorded": sorted(set(not_submitted)),
        "answer_not_latest": wrong_answer,
        "sessions_not_in_database": unknown_sessions,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare acknowledged answers with the database")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("folder", type=Path, help="the run's folder with *.events.jsonl")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        print(f"no database at {args.db}", file=sys.stderr)
        return 2
    result = check(args.db, args.folder)
    (args.folder / "check.json").write_text(json.dumps(result, indent=2))
    print(
        f"zero-loss check: {result['verdict']}: {result['in_database']} of "
        f"{result['acknowledged']} acknowledged requests of {result['students']} students "
        f"are in the database; {len(result['different_content'])} with other content, "
        f"{len(result['submit_not_recorded'])} submits not recorded, "
        f"{len(result['answer_not_latest'])} answers not the latest"
    )
    return 0 if result["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
