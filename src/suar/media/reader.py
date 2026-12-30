"""PDF reading for fetched pages: the ``reader`` hook of ``Research`` (B22, B26).

``Research(database, artifacts, config, reader=pdf_reader(config, paths))`` makes web.fetch
return passages from PDFs. The bytes are parsed by the confined helper, never in this process.
"""

from __future__ import annotations

import asyncio
import shutil
from typing import Final

from suar.config import Config
from suar.errors import ToolFailure
from suar.media.helper import Lines, run_helper, workspace_for
from suar.media.index import unit
from suar.media.model import Segment, clean
from suar.media.settings import MediaSettings
from suar.paths import AppPaths
from suar.research.extract import MAX_TEXT_CHARS, Document
from suar.research.net import FetchReceipt
from suar.research.service import Reader
from suar.storage.tasks import new_id

READ_SECONDS: Final = 30.0
MAX_WEB_PAGES: Final = 200
FEATURE: Final = "media"


def pdf_reader(config: Config, paths: AppPaths) -> Reader:
    """An ``async (FetchReceipt) -> Document`` that turns PDF bytes into text with page marks."""
    settings = MediaSettings.model_validate(config.features.get(FEATURE, {}))

    async def read(receipt: FetchReceipt) -> Document:
        if b"%PDF-" not in receipt.body[:1024]:
            raise ToolFailure("the response is not a PDF", reason="BAD_CONTENT")
        workspace = workspace_for(paths, f"reader-{new_id('pdf')[-12:]}")
        pages: list[Segment] = []

        def keep(lines: Lines) -> None:
            for line in lines:
                if isinstance(line.get("text"), str) and isinstance(line.get("page"), int):
                    locator: dict[str, object] = {"page": line["page"]}
                    if line.get("method") == "ocr":
                        locator["method"] = "ocr"
                    pages.append(Segment(str(line["text"]), locator))

        try:
            target = workspace / "input.pdf"
            await asyncio.to_thread(target.write_bytes, receipt.body)
            run = await run_helper(
                "pdf",
                target,
                {
                    "max-pages": min(settings.max_pages, MAX_WEB_PAGES),
                    "max-pixels": min(settings.max_image_megapixels, 16) * 1_000_000,
                    "languages": settings.locale,
                },
                workspace=workspace,
                paths=paths,
                config=config,
                memory_mb=settings.memory_ceiling_mb,
                timeout_s=READ_SECONDS,
                cancel=asyncio.Event(),
                on_lines=keep,
            )
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
        if run.stopped is not None:
            raise ToolFailure("reading the PDF took too long", reason="TIMEOUT")
        title = run.summary.get("title")
        name = clean(str(title)).strip()[:300] if isinstance(title, str) else ""
        text = "\n".join(unit("TEXT", page) for page in pages)
        return Document(name or receipt.final_url, text[:MAX_TEXT_CHARS])

    return read
