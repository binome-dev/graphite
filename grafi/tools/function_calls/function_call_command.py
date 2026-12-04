from typing import TYPE_CHECKING
from typing import List
from typing import cast

from grafi.common.events.topic_events.consume_from_topic_event import (
    ConsumeFromTopicEvent,
)
from grafi.common.models.invoke_context import InvokeContext
from grafi.common.models.message import Messages
from grafi.runtime.wiring import wiring
from grafi.tools.command import Command

if TYPE_CHECKING:
    from grafi.tools.function_calls.function_call_tool import FunctionCallTool


class FunctionCallCommand(Command):
    """Passes a function-call tool the calls it should answer: those it
    consumed that no result answers yet, and that it answers, each message
    keeping only those calls.

    A tool answers the calls to the functions it offers. So that every call
    gets one result, a workflow wires the function-call nodes reading a topic
    that carries calls (see :mod:`grafi.runtime.wiring`): a function two of
    them offer is answered by the first that the topic alone sets running,
    and one of them also answers, with an error, the calls naming a function
    no LLM calling there knows.
    """

    async def get_tool_input(
        self, _: InvokeContext, node_input: List[ConsumeFromTopicEvent]
    ) -> Messages:
        answered = {
            message.tool_call_id for event in node_input for message in event.data
        }
        tool = cast("FunctionCallTool", self.tool)
        own = frozenset(spec.name for spec in tool.get_function_specs())
        wired = wiring(tool.tool_id)
        pending = []
        for event in node_input:
            answers = wired.answers.get(event.name, own)
            known = wired.known.get(event.name)
            for message in event.data:
                calls = [
                    call
                    for call in message.tool_calls or []
                    if call.id not in answered
                    and (
                        call.function.name in answers
                        or (known is not None and call.function.name not in known)
                    )
                ]
                if calls:  # Once each, though a message came on several topics.
                    answered.update(call.id for call in calls)
                    pending.append(message.model_copy(update={"tool_calls": calls}))
        return pending
