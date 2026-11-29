from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol


@dataclass
class ExecutionContext:
    run_id: str
    supplied: dict[str, Any]
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    reserve_provider_call: Callable[..., None] | None = None
    user_id: str = "local"
    record_provider_usage: Callable[[str, int | None, int | None], None] | None = None

    def reserve_provider(self, model: str, max_input_tokens: int, max_output_tokens: int) -> None:
        if not self.reserve_provider_call:
            return
        try:
            self.reserve_provider_call(self.run_id, model, max_input_tokens, max_output_tokens)
        except Exception as exc:
            detail = getattr(exc, "detail", None)
            if isinstance(detail, str):
                raise RuntimeError(detail) from None
            raise


@dataclass
class NodeResult:
    outputs: dict[str, Any]
    logs: list[Any]
    inputs: dict[str, Any] | None = None
    provider_metadata: dict[str, Any] | None = None


class NodeImplementation(Protocol):
    async def execute(
        self,
        inputs: dict[str, Any],
        config: dict[str, Any],
        context: ExecutionContext,
    ) -> NodeResult: ...


NodeProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]
