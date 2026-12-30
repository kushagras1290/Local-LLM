"""Built-in read-only host status tool."""

from __future__ import annotations

from typing import ClassVar

from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.resources.governor import host_facts, sample
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult


class NoArguments(Arguments):
    pass


class SystemStatus(Tool[NoArguments]):
    name = "system.status"
    output = "trusted"
    description = "Report macOS version, memory pressure, swap, thermal state, load and free disk."
    tags = ("system", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 5_000
    example: ClassVar[dict[str, object]] = {}
    arguments = NoArguments

    def prepare(self, args: NoArguments, context: ToolContext) -> Prepared:
        return Prepared(
            facts=Facts(capability=self.name, effect="READ"),
            preview={"summary": "Read system status", "effect": "READ"},
            timeout_ms=self.timeout_ms,
        )

    async def run(self, args: NoArguments, prepared: Prepared, context: ToolContext) -> ToolResult:
        return ToolResult("SUCCEEDED", {**host_facts(), **sample(context.paths.root).as_dict()})
