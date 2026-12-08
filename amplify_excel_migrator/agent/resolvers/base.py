"""A resolver turns one decision into one stateless structured-output round-trip."""

import logging
from typing import Any, Callable, Dict, List, Optional

from amplify_excel_migrator.agent.llm.base import (
    OUTPUT_LIMIT,
    RETRY_REASON,
    AssistantMessage,
    LLMProvider,
    ToolSpec,
    UserMessage,
)

logger = logging.getLogger(__name__)

Validator = Callable[[Dict[str, Any]], Optional[str]]

# Well above a normal answer of one small object, so it only stops a runaway.
RESOLVER_MAX_TOKENS = 600


def structured_call(
    provider: LLMProvider,
    system: str,
    user: str,
    tool: ToolSpec,
    validate: Optional[Validator] = None,
    max_retries: int = 1,
    max_tokens: int = RESOLVER_MAX_TOKENS,
) -> Optional[Dict[str, Any]]:
    messages: List[Any] = [UserMessage(content=user)]
    reason: Optional[str] = None
    for _ in range(max_retries + 1):
        reason_token = RETRY_REASON.set(reason)
        limit_token = OUTPUT_LIMIT.set(max_tokens)
        try:
            turn = provider.generate(system, messages, [tool])
        finally:
            OUTPUT_LIMIT.reset(limit_token)
            RETRY_REASON.reset(reason_token)
        if turn.truncated:
            # Resending a runaway answer invites another one, so the retry starts over.
            reason = "cut off"
            logger.warning(
                "The model's `%s` answer was cut off (max_tokens=%d). If this repeats, as with a thinking model, "
                "raise the resolver's max_tokens (--max-tokens in eval_pipeline.py).",
                tool.name,
                max_tokens,
            )
            messages = [UserMessage(content=user)]
            continue
        call = turn.tool_calls[0] if turn.tool_calls else None
        if call is not None and call.name == tool.name:
            error = validate(call.arguments) if validate else None
            if error is None:
                return call.arguments
            nudge = reason = error
        else:
            reason = "no tool call"
            nudge = f"You must call the `{tool.name}` tool with the required fields. Do it now."
        messages.append(AssistantMessage(text=turn.text, tool_calls=turn.tool_calls, raw=turn.raw))
        messages.append(UserMessage(content=nudge))
    return None
