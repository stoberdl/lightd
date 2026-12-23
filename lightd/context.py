"""Shared working memory for the agents that drive this apartment.

There are two Claudes - one on the host, one on the main PC - and until now
nothing connected them. Whatever one worked out, the other rediscovered:
which bulbs are in the bathroom, that DreamView cannot be set through the API,
that the day cycle used to run hourly and why it no longer does.

lightd is the one thing both machines can already reach, so it is the obvious
place to put that memory. Three kinds of thing live here:

None of it is authoritative about the *system* - `/manifest`, `/today` and
`/handoff` are generated from live state and always win. This is for the
knowledge that is not derivable from the running system: decisions, findings,
and the reasons behind them.
"""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "config" / "context.json"

MAX_NOTES = 300         # oldest are dropped; the journal is not an archive
MAX_TEXT = 4000

_lock = Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _blank() -> dict:
    return {"facts": {}, "notes": [], "questions": []}


def load() -> dict:
    if not STORE.exists():
        return _blank()
    try:
        return {**_blank(), **json.loads(STORE.read_text(encoding="utf-8"))}
    except Exception:
        return _blank()


def _save(doc: dict):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(STORE, json.dumps(doc, indent=2, ensure_ascii=False),
                     encoding="utf-8")


# ------------------------------------------------------------------- facts

def put_fact(key: str, value, why: str, author: str) -> dict:
    """Record something established. `why` is not optional on purpose.

    A fact without its evidence is just an assertion, and the next agent has
    no way to tell a measured finding from a guess someone typed. Requiring
    the reason is what makes this worth reading rather than worth ignoring.
    """
    with _lock:
        doc = load()
        entry = {"value": value, "why": why, "by": author, "at": _now()}
        doc["facts"][key] = entry
        _save(doc)
        return entry


def drop_fact(key: str) -> bool:
    with _lock:
        doc = load()
        if key not in doc["facts"]:
            return False
        doc["facts"].pop(key)
        _save(doc)
        return True


# ------------------------------------------------------------------- notes

def add_note(text: str, author: str, tags: list[str] | None = None) -> dict:
    with _lock:
        doc = load()
        entry = {
            "id": uuid.uuid4().hex[:8],
            "at": _now(),
            "by": author,
            "tags": tags or [],
            "text": text[:MAX_TEXT],
        }
        doc["notes"].append(entry)
        doc["notes"] = doc["notes"][-MAX_NOTES:]
        _save(doc)
        return entry


# --------------------------------------------------------------- questions

def ask(question: str, author: str, blocking: str = "") -> dict:
    """See the code below."""
    with _lock:
        doc = load()
        entry = {
            "id": uuid.uuid4().hex[:8],
            "at": _now(),
            "by": author,
            "question": question[:MAX_TEXT],
            "blocking": blocking,
            "answer": None,
            "answered_at": None,
        }
        doc["questions"].append(entry)
        _save(doc)
        return entry


def answer(question_id: str, text: str) -> dict | None:
    with _lock:
        doc = load()
        for q in doc["questions"]:
            if q["id"] == question_id:
                q["answer"] = text[:MAX_TEXT]
                q["answered_at"] = _now()
                _save(doc)
                return q
        return None


def open_questions() -> list[dict]:
    return [q for q in load()["questions"] if q["answer"] is None]


def summary(limit: int = 25) -> dict:
    doc = load()
    return {
        "facts": doc["facts"],
        "open_questions": [q for q in doc["questions"] if q["answer"] is None],
        "answered_questions": [q for q in doc["questions"]
                               if q["answer"] is not None][-10:],
        "recent_notes": doc["notes"][-limit:],
        "counts": {
            "facts": len(doc["facts"]),
            "notes": len(doc["notes"]),
            "open_questions": len(open_questions()),
        },
    }
