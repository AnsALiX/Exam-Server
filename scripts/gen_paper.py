"""Generate the two synthetic exam papers (docs/PROTOCOL.md, sections 1 and 16).

    python scripts/gen_paper.py [--out data]

- paper_small.json: 10 questions, about 20 KB. The default paper.
- paper_large.json: 40 questions, about 512 KB. Used by E8.

The text is made from a fixed random seed, so every machine gets identical papers
and results stay comparable.
"""

import argparse
import json
import random
from pathlib import Path

WORDS = (
    "segment window buffer packet route delay loss queue socket server client "
    "handshake timer congestion acknowledge retransmit address port header payload "
    "explain compare describe measure the a of and when how which between"
).split()

PAPERS = {
    "paper_small.json": (10, 20 * 1024),
    "paper_large.json": (40, 512 * 1024),
}


def encoded_size(paper: dict) -> int:
    """Size in bytes as it is sent, see protocol.encode()."""
    return len(
        json.dumps(paper, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def make_paper(questions: int, size: int) -> dict:
    """Build a paper of exactly size bytes when encoded."""
    rng = random.Random(1)
    paper = {
        "title": "Computer Networks Mid-term (synthetic)",
        "questions": [
            {"question_id": f"Q{number}", "text": ""}
            for number in range(1, questions + 1)
        ],
    }
    # What is left after the structure is shared by the question texts.
    share, rest = divmod(size - encoded_size(paper), questions)
    for index, question in enumerate(paper["questions"]):
        length = share + (1 if index < rest else 0)
        text = ""
        while len(text) < length:
            text += rng.choice(WORDS) + " "
        question["text"] = text[:length]  # ASCII, so 1 character is 1 byte
    return paper


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate the synthetic papers.")
    parser.add_argument("--out", type=Path, default=Path("data"))
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for name, (questions, size) in PAPERS.items():
        paper = make_paper(questions, size)
        with open(args.out / name, "w", encoding="utf-8") as file:
            json.dump(paper, file, ensure_ascii=False)
        print(f"wrote {args.out / name}: {questions} questions, {encoded_size(paper)} bytes")


if __name__ == "__main__":
    main()
