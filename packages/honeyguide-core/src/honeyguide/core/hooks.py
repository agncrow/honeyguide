"""Hooks around model calls: code that sees each request before it is sent and each answer
before the node gets it.

A hook can take personal data out of what a model sees (:class:`RedactPII`), shorten a long
conversation, or look at an answer. Give hooks to the runtime, and every model call of every
run goes through them::

    runtime = await Runtime.open(model=router, model_hooks=[RedactPII()])

Before a call the hooks run in the order given; after it, in the reverse order, so the first
hook is the outermost. The journal records what each hook did: the request it holds for the
call is the request that was sent, the answer is the answer that came back, and an event
``model.hooks`` names each hook that changed the request or the answer, with what it noted.
A hook that raises stops the call, and nothing is sent.

Hooks run again when a run resumes, so a hook must give the same result for the same
request. A hook that needs a model of its own calls ``call.ctx.model(...)``: that call is
journaled like any other, and it does not go through the hooks.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .canonical import to_jsonable
from .errors import ConfigurationError
from .llm import ModelRequest, ModelResponse
from .redaction import PII_PATTERNS

if TYPE_CHECKING:
    from .context import Context

__all__ = ["ModelCall", "ModelHook", "RedactPII", "call_with_hooks", "checked_hooks"]

_INSIDE: ContextVar[bool] = ContextVar("honeyguide_inside_model_hook", default=False)


@dataclass
class ModelCall:
    """One model call as a hook sees it. A hook changes it by assigning a new ``request``
    (before the call) or a new ``response`` (after it)."""

    ctx: Context
    """The context of the node that makes the call."""
    request: ModelRequest
    """The request as it will be sent."""
    response: ModelResponse | None = None
    """The answer, once there is one."""
    notes: dict[str, Any] = field(default_factory=dict)

    def note(self, **facts: Any) -> None:
        """Add facts to the journal entry of the hook that runs, such as how many values it
        replaced. Never the sensitive values themselves."""
        self.notes.update(to_jsonable(facts))


class ModelHook:
    """Code that runs around every model call. Override :meth:`before`, :meth:`after` or both."""

    name: str = "hook"
    """The name the journal gives this hook."""

    async def before(self, call: ModelCall) -> Any:
        """Change ``call.request`` before it is sent. What this returns is handed to :meth:`after`."""
        return None

    async def after(self, call: ModelCall, kept: Any) -> None:
        """Change ``call.response`` before the node gets it. ``kept`` is what :meth:`before` returned."""
        return None


def checked_hooks(hooks: Sequence[ModelHook]) -> tuple[ModelHook, ...]:
    """``hooks`` as a tuple, after checking that each is a :class:`ModelHook` instance."""
    if isinstance(hooks, ModelHook):
        hooks = [hooks]
    checked = tuple(hooks)
    for hook in checked:
        if isinstance(hook, type) and issubclass(hook, ModelHook):
            raise ConfigurationError(
                f"model_hooks takes hook instances: write {hook.__name__}(), not {hook.__name__}"
            )
        if not isinstance(hook, ModelHook):
            raise ConfigurationError(f"model_hooks takes ModelHook instances, not {type(hook).__name__}")
    return checked


async def call_with_hooks(
    ctx: Context,
    request: ModelRequest,
    hooks: Sequence[ModelHook],
    send: Callable[[ModelRequest], Awaitable[ModelResponse]],
) -> tuple[ModelResponse, list[dict[str, Any]]]:
    """Send ``request`` with ``send`` through ``hooks``. Returns the answer, and what each hook
    that did something did, for the journal. A model call that a hook makes skips the hooks."""
    if not hooks or _INSIDE.get():
        return await send(request), []
    call = ModelCall(ctx=ctx, request=request)
    effects: list[dict[str, Any]] = []
    kept: list[Any] = []
    inside = _INSIDE.set(True)
    try:
        for hook in hooks:
            was = call.request
            call.notes = {}
            kept.append(await hook.before(call))
            if not isinstance(call.request, ModelRequest):
                raise ConfigurationError(f"model hook {hook.name!r} set a request that is not a ModelRequest")
            _record(effects, hook, "before", call.request != was, call.notes)
    finally:
        _INSIDE.reset(inside)
    call.response = await send(call.request)
    inside = _INSIDE.set(True)
    try:
        for hook, held in reversed(list(zip(hooks, kept, strict=True))):
            answer = call.response
            call.notes = {}
            await hook.after(call, held)
            if not isinstance(call.response, ModelResponse):
                raise ConfigurationError(
                    f"model hook {hook.name!r} set a response that is not a ModelResponse"
                )
            _record(effects, hook, "after", call.response != answer, call.notes)
    finally:
        _INSIDE.reset(inside)
    return call.response, effects


def _record(
    effects: list[dict[str, Any]], hook: ModelHook, stage: str, changed: bool, notes: Mapping[str, Any]
) -> None:
    if changed or notes:
        entry: dict[str, Any] = {"hook": hook.name, "stage": stage, "changed": changed}
        if notes:
            entry["notes"] = dict(notes)
        effects.append(entry)


class RedactPII(ModelHook):
    """Keeps personal data away from the model, and puts it back into its answer.

    Before a call, every e-mail address, phone number and US social security number in the
    messages (their text, their data blocks and the arguments of their tool calls) is
    replaced with a placeholder such as ``[EMAIL_1]``. One value has one placeholder
    throughout the request, so the model can still tell two people apart. After the call,
    the placeholders in the answer (its text, its tool calls and its structured output) are
    replaced with the values again, so tools and the node get the real ones. The journal
    holds the request as it was sent and the answer as it came back, both with
    placeholders, and notes how many values of each kind were replaced.

    ``patterns`` maps a kind to a regular expression; the default is
    :data:`~honeyguide.core.redaction.PII_PATTERNS`. Kinds are tried in their order. With
    ``restore=False`` the answer keeps its placeholders. A provider's own record of an
    answer (``Message.native``) is left as the model wrote it, with placeholders.

    Patterns find what they describe, not everything personal: names and addresses in free
    text are not found. Add patterns for what your data holds, such as account numbers.
    """

    name = "redact_pii"

    def __init__(self, *, patterns: Mapping[str, str] | None = None, restore: bool = True) -> None:
        source = dict(PII_PATTERNS if patterns is None else patterns)
        if not source:
            raise ConfigurationError("RedactPII needs at least one pattern")
        self._patterns: list[tuple[str, re.Pattern[str]]] = []
        for kind, pattern in source.items():
            label = re.sub(r"[^A-Za-z0-9]+", "_", kind).strip("_").upper()
            if not label:
                raise ConfigurationError(f"RedactPII: {kind!r} cannot be used as the name of a kind")
            self._patterns.append((label, re.compile(pattern)))
        labels = "|".join(sorted({re.escape(label) for label, _ in self._patterns}, key=len, reverse=True))
        self._placeholder = re.compile(rf"\[(?:{labels})_\d+\]")
        self.restore = restore

    async def before(self, call: ModelCall) -> dict[str, str]:
        found: dict[str, str] = {}  # value -> placeholder
        counts: dict[str, int] = {}
        taken: set[str] = set()

        def look(text: str) -> str:
            taken.update(self._placeholder.findall(text))
            return text

        if self.restore:
            # Text that already looks like a placeholder is not one of ours. Its number is not
            # given out, or the answer would get somebody's address where the text said this.
            for message in call.request.messages:
                look(message.content)
                for block in message.data:
                    look(block.content)
                for tool_call in message.tool_calls:
                    _strings(tool_call.arguments, look)

        def placeholder(label: str, value: str) -> str:
            while value not in found:
                counts[label] = counts.get(label, 0) + 1
                candidate = f"[{label}_{counts[label]}]"
                if candidate not in taken:
                    found[value] = candidate
            return found[value]

        def mask(text: str) -> str:
            # Each pattern looks only at the text that is left between the placeholders, so
            # that a pattern for numbers does not find the number in ``[EMAIL_1]``.
            parts = [text]  # text, placeholder, text, placeholder, ..., text
            for label, pattern in self._patterns:
                split: list[str] = []
                for index, part in enumerate(parts):
                    if index % 2:
                        split.append(part)
                        continue
                    position = 0
                    for match in pattern.finditer(part):
                        if match.group(0):
                            split += [part[position : match.start()], placeholder(label, match.group(0))]
                            position = match.end()
                    split.append(part[position:])
                parts = split
            return "".join(parts)

        messages = []
        for message in call.request.messages:
            # In this order, so that the same conversation gets the same placeholders each time.
            content = mask(message.content)
            data = [block.model_copy(update={"content": mask(block.content)}) for block in message.data]
            tool_calls = [
                tool_call.model_copy(update={"arguments": _strings(tool_call.arguments, mask)})
                for tool_call in message.tool_calls
            ]
            messages.append(
                message.model_copy(update={"content": content, "data": data, "tool_calls": tool_calls})
            )
        if found:
            call.request = call.request.model_copy(update={"messages": messages})
            replaced = Counter(mark[1:-1].rpartition("_")[0].lower() for mark in found.values())
            call.note(replaced=dict(replaced))
        return {placeholder: value for value, placeholder in found.items()}

    async def after(self, call: ModelCall, kept: Any) -> None:
        if not self.restore or not kept or call.response is None:
            return
        mapping: dict[str, str] = kept
        restored = 0

        def unmask(text: str) -> str:
            nonlocal restored

            def back(match: re.Match[str]) -> str:
                nonlocal restored
                value = mapping.get(match.group(0))
                if value is None:
                    return match.group(0)
                restored += 1
                return value

            return self._placeholder.sub(back, text)

        response = call.response
        tool_calls = [
            tool_call.model_copy(update={"arguments": _strings(tool_call.arguments, unmask)})
            for tool_call in response.tool_calls
        ]
        answer = response.model_copy(
            update={
                "content": unmask(response.content),
                "tool_calls": tool_calls,
                "parsed": _strings(response.parsed, unmask),
            }
        )
        if restored:
            call.response = answer
            call.note(restored=restored)


def _strings(value: Any, change: Callable[[str], str]) -> Any:
    """``value`` with ``change`` applied to every string in it, keys of mappings excepted."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, Mapping):
        return {key: _strings(item, change) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_strings(item, change) for item in value]
    return value
