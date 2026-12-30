"""Plug for learning from the owner: preferences and corrections in their own words.

Only text the owner typed is stored, never anything a model, file or page wrote. It is advice to
the model; policy and approvals are unaffected by it.
"""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import Field

from suar.features import Feature, Services
from suar.redaction import contains_secret
from suar.storage.tasks import new_id
from suar.supervisor.ipc import Method, Params

MAX_LESSON_CHARS = 300
MAX_LESSONS = 30
SHOWN_TO_MODEL = 10
_PREFERENCE = re.compile(
    r"(?i)\b(from now on|next time|always|never|remember|i prefer|i like|i use|i have|i want you|"
    r"my [\w ]{1,30} (is|are)|call me|don'?t|do not|instead of)\b"
)


def is_lesson(text: str) -> bool:
    """A short statement about what the owner wants. Questions are not."""
    said = text.strip()
    return (
        0 < len(said) <= MAX_LESSON_CHARS
        and not said.endswith("?")
        and _PREFERENCE.search(said) is not None
        and not contains_secret([said])
    )


class LearnParams(Params):
    text: Annotated[str, Field(min_length=1, max_length=8000)]


class ForgetParams(Params):
    lesson_id: Annotated[str, Field(min_length=1, max_length=64)]


class Empty(Params):
    pass


def build(services: Services) -> Feature:
    db = services.database

    async def learn(params: object) -> dict[str, object]:
        assert isinstance(params, LearnParams)  # noqa: S101 - guaranteed by Method
        said = " ".join(params.text.split())
        if not is_lesson(said):
            return {"learned": None}
        with db.tx() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO lessons(id,content,created_utc) VALUES(?,?,?)",
                (new_id("l"), said, db.now()),
            )
            # The oldest make room, so the list stays short enough to read.
            connection.execute(
                "DELETE FROM lessons WHERE id NOT IN"
                " (SELECT id FROM lessons ORDER BY rowid DESC LIMIT ?)",
                (MAX_LESSONS,),
            )
        return {"learned": said}

    async def listed(_: object) -> dict[str, object]:
        rows = db.all("SELECT id,content FROM lessons ORDER BY rowid DESC")
        return {"lessons": [{"lesson_id": r["id"], "content": r["content"]} for r in rows]}

    async def forget(params: object) -> dict[str, object]:
        assert isinstance(params, ForgetParams)  # noqa: S101
        with db.tx() as connection:
            removed = connection.execute(
                "DELETE FROM lessons WHERE id=?", (params.lesson_id,)
            ).rowcount
        return {"removed": bool(removed)}

    def context(_: str, objective: str) -> list[str]:
        rows = db.all(
            "SELECT content FROM lessons WHERE content<>? ORDER BY rowid DESC LIMIT ?",
            " ".join(objective.split()),
            SHOWN_TO_MODEL,
        )
        return [f'The owner told you earlier: "{row["content"]}"' for row in rows]

    return Feature(
        name="lessons",
        methods={
            "lesson.learn": Method(LearnParams, learn),
            "lesson.list": Method(Empty, listed),
            "lesson.delete": Method(ForgetParams, forget),
        },
        context=context,
    )
