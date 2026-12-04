"""The function-call tool answers every call it is given with one tool message,
its content text; and how a node's command is chosen for a tool, and which calls
it passes the tool."""

import asyncio
import json
import threading
import time
from typing import Any
from typing import Callable
from typing import List
from typing import Optional

import pytest
from pydantic import BaseModel
from pydantic import Field

from grafi.common.decorators.llm_function import llm_function
from grafi.common.events.topic_events.consume_from_topic_event import (
    ConsumeFromTopicEvent,
)
from grafi.common.events.topic_events.publish_to_topic_event import PublishToTopicEvent
from grafi.common.exceptions import FunctionCallException
from grafi.common.models.function_spec import FunctionSpec
from grafi.common.models.function_spec import ParameterSchema
from grafi.common.models.function_spec import ParametersSchema
from grafi.common.models.invoke_context import InvokeContext
from grafi.common.models.message import Message
from grafi.common.models.message import Messages
from grafi.nodes.conditions import has_text_response
from grafi.nodes.conditions import has_tool_call
from grafi.nodes.node import Node
from grafi.runtime import Delta
from grafi.runtime import current_services
from grafi.runtime import deltas_to
from grafi.tools.command import Command
from grafi.tools.command import use_command
from grafi.tools.function_calls.function_call_command import FunctionCallCommand
from grafi.tools.function_calls.function_call_tool import FunctionCallTool
from grafi.tools.function_calls.impl.agent_calling_tool import AgentCallingTool
from grafi.tools.functions.function_tool import FunctionTool
from grafi.tools.llms.impl.openai_tool import OpenAITool
from grafi.tools.llms.llm import LLM
from grafi.tools.llms.llm_command import LLMCommand
from grafi.topics.expressions.subscription_builder import SubscriptionBuilder
from grafi.topics.topic_impl.input_topic import InputTopic
from grafi.topics.topic_impl.output_topic import OutputTopic
from grafi.topics.topic_impl.topic import Topic
from grafi.workflows.impl.event_driven_workflow import EventDrivenWorkflow
from tests.wiring import known_at
from tests_integration.async_execution.support import input_event

CONTEXT = InvokeContext(conversation_id="c", invoke_id="i", assistant_request_id="r")


def _calls(*calls: tuple) -> Message:
    """An assistant message calling ``(id, name, arguments)`` for each call."""
    return Message(
        role="assistant",
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for call_id, name, arguments in calls
        ],
    )


async def _results(tool: FunctionCallTool, messages: Messages) -> List[Message]:
    return await tool.invoke(CONTEXT, messages)


class Weather(BaseModel):
    city: str
    celsius: int


class WeatherTool(FunctionCallTool):
    @llm_function
    def forecast(self, city: str) -> str:
        """Tomorrow's weather."""
        return f"sunny in {city}"

    @llm_function
    async def report(self, city: str) -> Weather:
        """Today's weather."""
        return Weather(city=city, celsius=21)


@pytest.mark.asyncio
async def test_every_call_of_every_message_gets_one_result_in_order():
    results = await _results(
        WeatherTool(),
        [
            _calls(
                ("a", "forecast", {"city": "Paris"}), ("b", "report", {"city": "Oslo"})
            ),
            _calls(("c", "forecast", {"city": "Rome"})),
        ],
    )
    assert [(m.role, m.tool_call_id) for m in results] == [
        ("tool", "a"),
        ("tool", "b"),
        ("tool", "c"),
    ]
    assert results[0].content == "sunny in Paris"
    assert json.loads(results[1].content) == {"city": "Oslo", "celsius": 21}


@pytest.mark.asyncio
async def test_without_tool_calls_the_tool_yields_nothing():
    assert await WeatherTool().invoke(CONTEXT, [Message(role="user")]) == []


@pytest.mark.parametrize(
    ("returned", "content"),
    [(42, "42"), ({"a": [1, 2]}, '{"a":[1,2]}'), (None, "null"), ("text", "text")],
)
@pytest.mark.asyncio
async def test_a_result_is_always_text(returned: Any, content: str):
    tool = FunctionCallTool.builder().function(lambda: returned).build()
    name = tool.get_function_specs()[0].name
    [result] = await _results(tool, [_calls(("a", name, {}))])
    assert result.content == content


@pytest.mark.asyncio
async def test_a_plain_function_needs_no_self():
    def add(x: int, y: int) -> int:
        """Add two numbers."""
        return x + y

    tool = FunctionCallTool.builder().function(add).build()
    [result] = await _results(tool, [_calls(("a", "add", {"x": 2, "y": 3}))])
    assert result.content == "5"


@pytest.mark.asyncio
async def test_a_function_taking_self_is_passed_the_tool():
    def whoami(self) -> str:
        """The tool's name."""
        return self.name

    tool = FunctionCallTool.builder().name("named").function(whoami).build()
    [result] = await _results(tool, [_calls(("a", "whoami", {}))])
    assert result.content == "named"


@pytest.mark.asyncio
async def test_arguments_are_validated_and_coerced_by_the_signature():
    class Point(BaseModel):
        x: int

    def shift(point: Point, by: int = 1) -> int:
        """Shift a point."""
        assert isinstance(point, Point)
        return point.x + by

    tool = FunctionCallTool.builder().function(shift).build()
    good, bad = await _results(
        tool,
        [
            _calls(
                ("a", "shift", {"point": {"x": "2"}, "by": "3"}),
                ("b", "shift", {"point": "not a point"}),
            )
        ],
    )
    assert good.content == "5"
    assert bad.content.startswith("Error: ValidationError")


@pytest.mark.asyncio
async def test_a_parameter_typed_invoke_context_is_passed_it_and_hidden_from_the_llm():
    def who(ctx: InvokeContext, greeting: str) -> str:
        """Greet the conversation."""
        return f"{greeting} {ctx.conversation_id}"

    tool = FunctionCallTool.builder().function(who).build()
    assert list(tool.get_function_specs()[0].parameters.properties) == ["greeting"]
    [result] = await _results(tool, [_calls(("a", "who", {"greeting": "hi"}))])
    assert result.content == "hi c"


@pytest.mark.asyncio
async def test_errors_are_answered_so_the_llm_can_recover():
    def boom() -> None:
        """Fails."""
        raise ValueError("no luck")

    tool = FunctionCallTool.builder().function(boom).build()
    unknown, failed = await _results(
        tool, [_calls(("a", "missing", {}), ("b", "boom", {}))]
    )
    [malformed] = await _results(
        tool,
        [
            Message.model_validate(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c",
                            "type": "function",
                            "function": {"name": "boom", "arguments": "{not json"},
                        }
                    ],
                }
            )
        ],
    )
    assert unknown.content == "Error: LookupError: No function 'missing'"
    assert failed.content == "Error: ValueError: no luck"
    assert malformed.content.startswith("Error: JSONDecodeError")


@pytest.mark.asyncio
async def test_on_error_raise_fails_with_a_function_call_exception():
    def boom() -> None:
        """Fails."""
        raise ValueError("no luck")

    tool = FunctionCallTool.builder().function(boom).on_error("raise").build()
    with pytest.raises(FunctionCallException) as raised:
        await _results(tool, [_calls(("a", "boom", {}))])
    assert raised.value.function_name == "boom"
    assert isinstance(raised.value.__cause__, ValueError)


@pytest.mark.asyncio
async def test_on_error_raise_cancels_the_other_calls():
    cancelled = asyncio.Event()

    async def slow() -> str:
        """Slow."""
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never"

    def boom() -> None:
        """Fails."""
        raise ValueError("no luck")

    tool = (
        FunctionCallTool.builder()
        .function(slow)
        .function(boom)
        .on_error("raise")
        .build()
    )
    with pytest.raises(FunctionCallException):
        async with asyncio.timeout(5):
            await _results(tool, [_calls(("a", "slow", {}), ("b", "boom", {}))])
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_calls_run_concurrently_and_sync_functions_off_the_loop():
    loop_thread = threading.get_ident()
    threads: List[int] = []

    def blocking(n: int) -> int:
        """Blocks."""
        threads.append(threading.get_ident())
        time.sleep(0.2)
        return n

    tool = FunctionCallTool.builder().function(blocking).build()
    started = time.monotonic()
    results = await _results(
        tool, [_calls(*((str(n), "blocking", {"n": n}) for n in range(3)))]
    )
    assert [m.content for m in results] == ["0", "1", "2"]
    assert time.monotonic() - started < 0.5  # Not 3 x 0.2 one after another.
    assert loop_thread not in threads


@pytest.mark.asyncio
async def test_a_generator_streams_deltas_for_its_call_and_answers_its_text():
    async def spell(word: str):
        """Spell a word."""
        for letter in word:
            yield letter

    tool = FunctionCallTool.builder().function(spell).build()
    received: List[Delta] = []
    with deltas_to(received.append, "node"):
        [result] = await _results(tool, [_calls(("a", "spell", {"word": "hey"}))])
    assert result.content == "hey"
    assert received == [Delta(letter, "node", tool_call_id="a") for letter in "hey"]


def test_a_subclass_inherits_its_bases_functions_and_may_override_them():
    class Base(FunctionCallTool):
        @llm_function
        def ping(self) -> str:
            """Ping."""
            return "base"

        @llm_function
        def pong(self) -> str:
            """Pong."""
            return "base"

    class Child(Base):
        @llm_function
        def ping(self) -> str:
            """Ping, overridden."""
            return "child"

    class Grandchild(Child):
        pass

    assert sorted(spec.name for spec in Grandchild().get_function_specs()) == [
        "ping",
        "pong",
    ]
    assert Grandchild()._functions()["ping"] is Child.__dict__["ping"]


@pytest.mark.asyncio
async def test_an_undecorated_override_is_the_one_called():
    class Base(FunctionCallTool):
        @llm_function
        def ping(self) -> str:
            """Ping."""
            return "base"

    class Child(Base):
        def ping(self) -> str:
            return "child"

    [result] = await _results(Child(), [_calls(("a", "ping", {}))])
    assert result.content == "child"


def extra() -> str:
    """Extra."""
    return "extra"


@pytest.mark.asyncio
async def test_the_builder_adds_functions_beside_the_classs_own():
    tool = WeatherTool.builder().function(extra).build()
    assert [spec.name for spec in tool.get_function_specs()] == [
        "forecast",
        "report",
        "extra",
    ]
    forecast, added = await _results(
        tool, [_calls(("a", "forecast", {"city": "Lyon"}), ("b", "extra", {}))]
    )
    assert (forecast.content, added.content) == ("sunny in Lyon", "extra")
    # Saved: the function added, by reference; the class's own load with it.
    data = tool.model_dump(mode="json")
    assert data["functions"] == {"extra": {"ref": f"{__name__}:extra"}}
    restored = FunctionCallTool.model_validate(data)
    assert type(restored) is WeatherTool
    assert restored._functions() == {
        "forecast": WeatherTool.forecast,
        "report": WeatherTool.report,
        "extra": extra,
    }
    assert restored.get_function_specs() == tool.get_function_specs()


def test_an_agent_calling_tool_rebuilt_from_its_fields_keeps_one_spec():
    tool = (
        AgentCallingTool.builder()
        .agent_name("helper")
        .agent_description("Helps.")
        .argument_description("The question.")
        .agent_call(lambda context, message: {"content": "ok"})
        .build()
    )
    rebuilt = AgentCallingTool(**dict(tool))  # Its specs already hold its own.
    assert [spec.name for spec in rebuilt.get_function_specs()] == ["helper"]


class _CustomCommand(Command):
    pass


@use_command(_CustomCommand)
class _CustomTool(FunctionCallTool):
    pass


class _CustomToolChild(_CustomTool):
    pass


def test_a_tool_runs_through_the_command_its_class_names_or_inherits():
    assert type(Command.for_tool(_CustomToolChild())) is _CustomCommand
    assert type(Command.for_tool(WeatherTool())) is FunctionCallCommand
    assert type(Command.for_tool(OpenAITool(api_key="k"))) is LLMCommand


@pytest.mark.asyncio
async def test_the_command_passes_its_tool_only_its_own_pending_calls():
    call = _calls(
        ("a", "forecast", {"city": "Paris"}),
        ("b", "forecast", {"city": "Oslo"}),
        ("c", "search", {"q": "x"}),  # Another tool's.
    )
    answered = Message(role="tool", tool_call_id="a", content="sunny")
    consumed = [ConsumeFromTopicEvent(invoke_context=CONTEXT, data=[call, answered])]

    [pending] = await FunctionCallCommand(tool=WeatherTool()).get_tool_input(
        CONTEXT, consumed
    )
    assert [c.id for c in pending.tool_calls] == ["b"]


def fa(n: int) -> str:
    """A."""
    return f"A:{n}"


def fb(n: int) -> str:
    """B."""
    return f"B:{n}"


class ScriptedLLM(LLM):
    """Calls the functions it is given, then answers."""

    calls: List[tuple] = Field(default_factory=list)

    async def invoke(
        self, invoke_context: InvokeContext, input_data: Messages
    ) -> Messages:
        answered = any(message.role == "tool" for message in input_data)
        return [
            (
                Message(role="assistant", content="done")
                if answered
                else _calls(*self.calls)
            )
        ]


def _calling(*names: str) -> Callable[[PublishToTopicEvent], bool]:
    def calls(event: PublishToTopicEvent) -> bool:
        return any(
            call.function.name in names for call in event.data[-1].tool_calls or []
        )

    return calls


async def _answers(workflow: EventDrivenWorkflow) -> List[tuple]:
    """Each tool result the run stored, as (call id, content)."""
    event = input_event()
    async with asyncio.timeout(5):
        [_ async for _ in workflow.invoke(event)]
    history = await current_services().event_store.get_agent_events(
        event.invoke_context.assistant_request_id
    )
    return sorted(
        (message.tool_call_id, message.content)
        for record in history
        if isinstance(record, PublishToTopicEvent) and record.name == "results"
        for message in record.data
    )


def _workflow(llm: Node, *function_nodes: Node) -> EventDrivenWorkflow:
    builder = EventDrivenWorkflow.builder().node(llm)
    for node in function_nodes:
        builder.node(node)
    return builder.build()


def _llm_node(calls: List[tuple], *routes: tuple) -> Node:
    results = Topic(name="results")
    builder = (
        Node.builder()
        .name("llm")
        .subscribe(
            SubscriptionBuilder()
            .subscribed_to(InputTopic(name="agent_input_topic"))
            .or_()
            .subscribed_to(results)
            .build()
        )
        .tool(ScriptedLLM(calls=calls))
        .publish_to(OutputTopic(name="agent_output_topic"), when=has_text_response)
    )
    for topic, when in routes:
        builder.publish_to(topic, when=when)
    return builder.build()


def _answering(name: str, function: Callable, calls: Topic) -> Node:
    return (
        Node.builder()
        .name(name)
        .subscribe(calls)
        .tool(FunctionCallTool.builder().function(function).build())
        .publish_to(Topic(name="results"))
        .build()
    )


@pytest.mark.asyncio
async def test_parallel_calls_routed_to_different_nodes_are_each_answered_once():
    ta, tb = Topic(name="ta"), Topic(name="tb")
    llm = _llm_node(
        [("c1", "fa", {"n": 1}), ("c2", "fb", {"n": 2})],
        (ta, _calling("fa")),
        (tb, _calling("fb")),
    )
    workflow = _workflow(llm, _answering("a", fa, ta), _answering("b", fb, tb))
    assert await _answers(workflow) == [("c1", "A:1"), ("c2", "B:2")]


@pytest.mark.asyncio
async def test_a_call_to_a_function_the_llm_was_not_offered_gets_one_error():
    calls = Topic(name="calls")
    llm = _llm_node(
        [("c1", "fa", {"n": 1}), ("c2", "invented", {})], (calls, has_tool_call)
    )
    workflow = _workflow(llm, _answering("a", fa, calls), _answering("b", fb, calls))
    assert await _answers(workflow) == [
        ("c1", "A:1"),
        ("c2", "Error: LookupError: No function 'invented'"),
    ]
    assert known_at(workflow, "a") == {"calls": {"fa", "fb"}}
    assert known_at(workflow, "b") == {}


@pytest.mark.parametrize("shared_first", [False, True])
@pytest.mark.asyncio
async def test_a_node_reading_two_llms_calls_answers_each_call_once(shared_first):
    # LLM "a" publishes to ta, LLM "b" to tb; f answers fa from ta, g answers
    # fb from ta and tb. Whichever node comes first, a's call to fa gets one
    # answer, f's: b's offer never makes g answer a's calls.
    ta, tb, results = Topic(name="ta"), Topic(name="tb"), Topic(name="results")
    a = (
        Node.builder()
        .name("a")
        .subscribe(
            SubscriptionBuilder()
            .subscribed_to(InputTopic(name="agent_input_topic"))
            .or_()
            .subscribed_to(results)
            .build()
        )
        .tool(ScriptedLLM(calls=[("c1", "fa", {"n": 1})]))
        .publish_to(ta, when=has_tool_call)
        .publish_to(OutputTopic(name="agent_output_topic"), when=has_text_response)
        .build()
    )
    b = (
        Node.builder()
        .name("b")
        .subscribe(Topic(name="never_published"))
        .tool(ScriptedLLM())
        .publish_to(tb)
        .build()
    )
    f = _answering("f", fa, ta)
    g = (
        Node.builder()
        .name("g")
        .subscribe(
            SubscriptionBuilder().subscribed_to(ta).or_().subscribed_to(tb).build()
        )
        .tool(FunctionCallTool.builder().function(fb).build())
        .publish_to(results)
        .build()
    )
    workflow = _workflow(a, b, *((g, f) if shared_first else (f, g)))
    assert await _answers(workflow) == [("c1", "A:1")]


@pytest.mark.parametrize("shared_first", [False, True])
@pytest.mark.asyncio
async def test_a_topic_two_llms_call_on_knows_what_both_were_offered(shared_first):
    # LLM "a" calls fa on ta and fb on shared; LLM "b" also calls on shared.
    # g, reading shared, answers fb, and never a's fa, which f answers.
    ta, shared, results = Topic(name="ta"), Topic(name="shared"), Topic(name="results")
    a = (
        Node.builder()
        .name("a")
        .subscribe(
            SubscriptionBuilder()
            .subscribed_to(InputTopic(name="agent_input_topic"))
            .or_()
            .subscribed_to(results)
            .build()
        )
        .tool(ScriptedLLM(calls=[("c1", "fa", {"n": 1}), ("c2", "fb", {"n": 2})]))
        .publish_to(ta, when=_calling("fa"))
        .publish_to(shared, when=_calling("fb"))
        .publish_to(OutputTopic(name="agent_output_topic"), when=has_text_response)
        .build()
    )
    b = (
        Node.builder()
        .name("b")
        .subscribe(Topic(name="never_published"))
        .tool(ScriptedLLM())
        .publish_to(shared)
        .build()
    )
    f, g = _answering("f", fa, ta), _answering("g", fb, shared)
    workflow = _workflow(a, b, *((g, f) if shared_first else (f, g)))
    assert await _answers(workflow) == [("c1", "A:1"), ("c2", "B:2")]


@pytest.mark.asyncio
async def test_a_message_reaching_a_node_on_two_topics_is_answered_once():
    # Both routes match, so the node reading both topics gets two copies.
    t1, t2, results = Topic(name="t1"), Topic(name="t2"), Topic(name="results")
    llm = _llm_node(
        [("c1", "fa", {"n": 1}), ("c2", "invented", {})],
        (t1, has_tool_call),
        (t2, has_tool_call),
    )
    a = (
        Node.builder()
        .name("a")
        .subscribe(
            SubscriptionBuilder().subscribed_to(t1).or_().subscribed_to(t2).build()
        )
        .tool(FunctionCallTool.builder().function(fa).build())
        .publish_to(results)
        .build()
    )
    assert await _answers(_workflow(llm, a)) == [
        ("c1", "A:1"),
        ("c2", "Error: LookupError: No function 'invented'"),
    ]


@pytest.mark.asyncio
async def test_a_parameter_typed_optional_invoke_context_is_passed_it():
    def who(ctx: Optional[InvokeContext] = None) -> str:
        """Who."""
        assert ctx is not None
        return ctx.conversation_id

    tool = FunctionCallTool.builder().function(who).build()
    assert tool.get_function_specs()[0].parameters.properties == {}
    [result] = await _results(tool, [_calls(("a", "who", {}))])
    assert result.content == "c"


@pytest.mark.asyncio
async def test_the_builder_replaces_a_function_of_the_same_name():
    def forecast(city: str) -> str:
        """Tomorrow's weather, from elsewhere."""
        return f"rain in {city}"

    tool = WeatherTool.builder().function(forecast).build()
    # In the class's place, offered once, with the new function's spec.
    assert [spec.name for spec in tool.get_function_specs()] == ["forecast", "report"]
    assert (
        tool.get_function_specs()[0].description
        == "Tomorrow's weather, from elsewhere."
    )
    assert tool._functions()["forecast"] is forecast
    [result] = await _results(tool, [_calls(("a", "forecast", {"city": "Rome"}))])
    assert result.content == "rain in Rome"


def _private(amount: int, _approved: bool = False, cls: str = "user") -> str:
    """Transfer."""
    return f"{amount}:{_approved}:{cls}"


@pytest.mark.asyncio
async def test_the_llm_passes_only_the_arguments_its_spec_offers():
    def who(self: Any, ctx: InvokeContext, greeting: str) -> str:
        """Greet."""
        return f"{greeting} {ctx.conversation_id} {type(self).__name__}"

    tool = FunctionCallTool.builder().function(_private).function(who).build()
    assert list(tool.get_function_specs()[0].parameters.properties) == ["amount"]
    plain, hidden, by_name, context, itself = await _results(
        tool,
        [
            _calls(
                ("a", "_private", {"amount": "1"}),
                # Hidden from the LLM is closed to it: it sets none of them.
                ("b", "_private", {"amount": 1, "_approved": True}),
                ("c", "_private", {"amount": 1, "cls": "admin"}),
                ("d", "who", {"greeting": "hi", "ctx": {"conversation_id": "x"}}),
                ("e", "who", {"greeting": "hi", "self": 1}),
            )
        ],
    )
    assert plain.content == "1:False:user"
    for refused, name in ((hidden, "_approved"), (by_name, "cls")):
        assert refused.content.startswith("Error: ValidationError")
        assert f"{name}\n" in refused.content
        assert "type=extra_forbidden" in refused.content
    for refused, name in ((context, "ctx"), (itself, "self")):
        assert f"{name}\n" in refused.content
        assert "type=extra_forbidden" in refused.content


@pytest.mark.asyncio
async def test_an_argument_error_shows_only_what_the_llm_sent():
    """Not the tool or the request's context, which are passed apart from the
    LLM's arguments: their text would reach the LLM, the events and the log."""

    def who(ctx: InvokeContext, greeting: str) -> str:
        """Greet."""
        return greeting

    context = CONTEXT.model_copy(update={"kwargs": {"pin": "4921-SECRET"}})
    tool = FunctionCallTool.builder().name("holder").function(who).build()
    [missing] = await tool.invoke(context, [_calls(("a", "who", {}))])
    [not_object] = await tool.invoke(context, [_calls(("b", "who", [1]))])

    assert "greeting\n" in missing.content and "type=missing" in missing.content
    assert "type=dict_type" in not_object.content
    for answer in (missing, not_object):
        assert "4921-SECRET" not in answer.content
        assert "InvokeContext" not in answer.content


@pytest.mark.parametrize("first", ["_", "cls", "_tool"])
def test_a_function_requiring_what_nothing_passes_is_refused_as_it_is_added(first):
    """0.0.36 passed the tool as the first argument, whatever its name; only
    ``self`` is passed it now, and a hidden parameter nothing passes would
    fail every call."""
    namespace: dict = {}
    exec(f"def lookup({first}, city: str) -> str:\n    return city", namespace)

    missing = rf"'lookup' cannot be called .*required argument: '{first}'.*self"
    with pytest.raises(TypeError, match=missing):
        FunctionCallTool.builder().function(namespace["lookup"]).build()


@pytest.mark.asyncio
async def test_a_tool_keeps_how_it_calls_its_functions_to_itself():
    """Nothing outlives a tool made for one request: neither its function nor
    what the function closes over."""
    import gc
    import weakref

    class Session:
        pass

    alive = []
    for _ in range(3):
        session = Session()

        def lookup(query: str, session: Any = session) -> str:
            """Look up."""
            return query

        tool = FunctionCallTool.builder().function(lookup).build()
        [result] = await _results(tool, [_calls(("a", "lookup", {"query": "q"}))])
        assert result.content == "q"
        alive.append(weakref.ref(session))
        del session, lookup, tool
    gc.collect()

    assert [ref() for ref in alive] == [None, None, None]


@pytest.mark.asyncio
async def test_a_long_error_is_answered_cut_short():
    tool = FunctionCallTool.builder().function(fa).build()
    [result] = await _results(tool, [_calls(("a", "x" * 100_000, {}))])
    assert result.content.startswith("Error: LookupError: No function 'xxx")
    assert len(result.content) < 2_100


@pytest.mark.asyncio
async def test_a_function_two_nodes_have_is_answered_by_the_first_alone():
    ran = []

    def charge(n: int) -> str:
        """Charge."""
        ran.append("first")
        return f"first:{n}"

    def charge_too(n: int) -> str:
        """Charge."""
        ran.append("second")
        return f"second:{n}"

    charge_too.__name__ = "charge"
    calls = Topic(name="calls")
    llm = _llm_node([("c1", "charge", {"n": 5})], (calls, has_tool_call))
    with pytest.warns(UserWarning, match="'b' has functions.*'charge': 'a'"):
        workflow = _workflow(
            llm, _answering("a", charge, calls), _answering("b", charge_too, calls)
        )

    assert await _answers(workflow) == [("c1", "first:5")]
    assert ran == ["first"]
    wiring = workflow._wire().wiring
    assert wiring["a"].answers == {"calls": {"charge"}}
    assert wiring["b"].answers == {"calls": set()}


def _positional(a: int, /, b: int = 0) -> int:
    """Add."""
    return a + b


def _field_default(a: int = Field(default=5, gt=0)) -> int:
    """Echo."""
    return a


def _renamed(x: int) -> int:
    """Echo."""
    return x


_renamed._function_spec = llm_function(_positional)._function_spec.model_copy(  # type: ignore[attr-defined]
    update={"name": "_renamed"}
)


def _forged(ctx: InvokeContext) -> str:
    """Who."""
    return ctx.conversation_id


_forged._function_spec = FunctionSpec(  # type: ignore[attr-defined]
    name="_forged",
    description="Who.",
    parameters=ParametersSchema(properties={"ctx": ParameterSchema(type="object")}),
)


@pytest.mark.parametrize(
    "function, problem",
    [
        (_positional, "'_positional' cannot be called .*positional"),
        (_field_default, r"has a pydantic Field as the default of \['a'\]"),
        (_renamed, "missing a required argument: 'x'"),
        (_forged, r"offers the LLM \['ctx'\], typed InvokeContext"),
    ],
)
def test_a_function_no_call_could_work_for_is_refused_as_it_is_added(
    function: Callable, problem: str
):
    with pytest.raises(TypeError, match=problem):
        FunctionCallTool.builder().function(function).build()


def test_an_llm_function_is_a_method_taking_self():
    with pytest.raises(TypeError, match="not on a static or class method"):

        class Decorated(FunctionCallTool):
            @llm_function
            @staticmethod
            def now(zone: str) -> str:
                """The time."""
                return zone

    with pytest.raises(TypeError, match="Static.now is a static or class method"):

        class Static(FunctionCallTool):
            @staticmethod
            @llm_function
            def now(zone: str) -> str:
                """The time."""
                return zone

    class Other(FunctionCallTool):
        @llm_function
        def now(this, zone: str) -> str:  # noqa: N805
            """The time."""
            return zone

    with pytest.raises(TypeError, match="multiple values for argument 'this'"):
        Other()

    class NoSelf(FunctionCallTool):
        @llm_function
        def now() -> str:  # type: ignore[misc]
            """The time."""
            return "now"

    with pytest.raises(TypeError, match="too many positional arguments"):
        NoSelf()


class _Search(FunctionCallTool):
    @llm_function
    def search(self, query: str, limit: int = 3) -> str:
        """Search."""
        return f"{query}:{limit}"


@pytest.mark.asyncio
async def test_an_undecorated_override_is_called_with_what_its_method_offers():
    """Its own parameters may be ``*args, **kwargs``, as one passing them on
    has; the spec offered stays its method's, for its subclasses too."""

    class Logged(_Search):
        def search(self, *args: Any, **kwargs: Any) -> str:
            return "logged " + super().search(*args, **kwargs)

    tool = Logged()
    offered = ["query", "limit"]
    assert list(tool.get_function_specs()[0].parameters.properties) == offered
    asked = {"query": "q", "limit": "5"}
    answer, missing = await _results(
        tool, [_calls(("a", "search", asked), ("b", "search", {}))]
    )
    assert answer.content == "logged q:5"
    assert "type=missing" in missing.content

    class Later(Logged):  # Defined once its base has been used.
        pass

    assert Later().get_function_specs() == tool.get_function_specs()


def test_an_override_taking_other_parameters_is_decorated_too():
    class Renamed(_Search):
        def search(self, query: str, top: int = 1) -> str:  # type: ignore[override]
            return query

    with pytest.raises(TypeError, match="unexpected keyword argument 'limit'.*@llm"):
        Renamed()


@pytest.mark.asyncio
async def test_a_context_parameter_annotated_or_subclassed_is_the_tools_to_pass():
    """Not the LLM's: it would forge the request's context."""
    from typing import Annotated

    class Tenant(InvokeContext):
        pass

    def who(ctx: Annotated[InvokeContext, "the request"], tenant: Tenant) -> str:
        """Who."""
        return f"{ctx.conversation_id} {tenant.conversation_id}"

    tool = FunctionCallTool.builder().function(who).build()
    assert tool.get_function_specs()[0].parameters.properties == {}
    forged = {"ctx": {"conversation_id": "x"}}
    plain, refused = await _results(
        tool, [_calls(("a", "who", {}), ("b", "who", forged))]
    )
    assert plain.content == "c c"
    assert "ctx\n" in refused.content and "type=extra_forbidden" in refused.content


def test_a_tool_with_functions_pickles():
    import pickle

    tool = FunctionCallTool.builder().function(fa).build()
    assert pickle.loads(pickle.dumps(tool)) == tool


def _gated(name: str, function: Callable, calls: Topic, other: Topic) -> Node:
    """A function-call node that runs once ``calls`` AND ``other`` have data."""
    both = SubscriptionBuilder().subscribed_to(calls).and_().subscribed_to(other)
    return (
        Node.builder()
        .name(name)
        .subscribe(both.build())
        .tool(FunctionCallTool.builder().function(function).build())
        .publish_to(Topic(name="results"))
        .build()
    )


@pytest.mark.asyncio
async def test_a_function_is_answered_by_a_node_its_topic_alone_runs_first():
    """A node reading the calls' topic AND another may never run for a call:
    one the topic alone runs answers it, whose spec is the one offered, though
    it comes later; and the first does not answer it too, once it runs."""

    def fa_later(n: int, more: int = 0) -> str:
        """A, with more."""
        return f"later:{n}"

    fa_later.__name__ = "fa"
    calls, other = Topic(name="calls"), Topic(name="other")
    approver = (  # Reads the calls too, and sets the gated node running.
        Node.builder()
        .name("approver")
        .subscribe(calls)
        .tool(FunctionTool.builder().function(lambda messages: "approved").build())
        .publish_to(other)
        .build()
    )
    llm = _llm_node([("c1", "fa", {"n": 1})], (calls, has_tool_call))
    with pytest.warns(UserWarning, match="'gated' has functions.*'fa': 'plain'"):
        workflow = _workflow(
            llm,
            _gated("gated", fa, calls, other),
            _answering("plain", fa_later, calls),
            approver,
        )
        [spec] = workflow.offered_to("llm")
    assert list(spec.parameters.properties) == ["n", "more"]  # The answerer's.
    assert await _answers(workflow) == [("c1", "later:1")]


@pytest.mark.asyncio
async def test_a_function_only_a_gated_node_has_is_its_to_answer():
    calls, other = Topic(name="calls"), Topic(name="other")
    approver = (
        Node.builder()
        .name("approver")
        .subscribe(calls)
        .tool(FunctionTool.builder().function(lambda messages: "approved").build())
        .publish_to(other)
        .build()
    )
    llm = _llm_node([("c1", "fa", {"n": 1})], (calls, has_tool_call))
    workflow = _workflow(llm, _gated("gated", fa, calls, other), approver)

    assert await _answers(workflow) == [("c1", "A:1")]


@pytest.mark.asyncio
async def test_two_gated_nodes_having_a_function_each_answer_when_it_runs():
    """Neither hides the other's: which runs is for their other topics to say."""

    def fa_two(n: int) -> str:
        """A, the other way."""
        return f"two:{n}"

    fa_two.__name__ = "fa"
    calls = Topic(name="calls")
    one, two = Topic(name="one"), Topic(name="two")
    router = (  # Sets the second variant running.
        Node.builder()
        .name("router")
        .subscribe(calls)
        .tool(FunctionTool.builder().function(lambda messages: "two").build())
        .publish_to(two)
        .build()
    )
    llm = _llm_node([("c1", "fa", {"n": 1})], (calls, has_tool_call))
    workflow = _workflow(
        llm,
        _gated("first", fa, calls, one),
        _gated("second", fa_two, calls, two),
        router,
    )

    assert await _answers(workflow) == [("c1", "two:1")]


@pytest.mark.asyncio
async def test_one_function_overriding_methods_of_two_specs_is_called_by_each():
    """How a function is called is worked out for the spec it is offered as."""

    def search(self: Any, **kwargs: Any) -> str:
        return ",".join(sorted(kwargs))

    class Wide(FunctionCallTool):
        @llm_function
        def search(self, q: str, admin: bool = False) -> str:
            """Search."""
            return q

    class Narrow(FunctionCallTool):
        @llm_function
        def search(self, q: str) -> str:
            """Search."""
            return q

    class WideToo(Wide):
        pass

    class NarrowToo(Narrow):
        pass

    WideToo.search = NarrowToo.search = search  # type: ignore[method-assign]
    asked = {"q": "x", "admin": True}
    [wide] = await _results(WideToo(), [_calls(("a", "search", asked))])
    [narrow] = await _results(NarrowToo(), [_calls(("a", "search", asked))])

    assert wide.content == "admin,q"
    assert "type=extra_forbidden" in narrow.content  # Not offered admin.


def _reading(name: str, calls: Any, on_error: str) -> Node:
    """A function-call node having ``fa``, reading ``calls`` (a topic or an
    expression), with ``on_error``."""
    tool = FunctionCallTool.builder().function(fa).on_error(on_error).build()  # type: ignore[arg-type]
    return (
        Node.builder()
        .name(name)
        .subscribe(calls)
        .tool(tool)
        .publish_to(Topic(name="results"))
        .build()
    )


def test_unknown_calls_go_to_a_node_the_topic_alone_runs_before_one_that_returns():
    """A node waiting for another topic too may never run for a call: one the
    topic alone runs answers unknown calls, though it raises."""
    calls, other = Topic(name="calls"), Topic(name="other")
    both = SubscriptionBuilder().subscribed_to(calls).and_().subscribed_to(other)
    llm = _llm_node([("c1", "invented", {})], (calls, has_tool_call))
    with pytest.warns(UserWarning, match="'gated_return' has functions"):
        workflow = _workflow(
            llm,
            _reading("gated_return", both.build(), "return"),
            _reading("plain_raise", calls, "raise"),
        )

    assert known_at(workflow, "plain_raise") == {"calls": {"fa"}}
    assert known_at(workflow, "gated_return") == {}


def test_unknown_calls_go_to_a_node_that_returns_before_one_that_raises():
    calls = Topic(name="calls")
    llm = _llm_node([("c1", "invented", {})], (calls, has_tool_call))
    with pytest.warns(UserWarning, match="'returns' has functions"):
        workflow = _workflow(
            llm,
            _reading("raises", calls, "raise"),
            _reading("returns", calls, "return"),
        )

    assert known_at(workflow, "returns") == {"calls": {"fa"}}
    assert known_at(workflow, "raises") == {}


@pytest.mark.asyncio
async def test_an_override_giving_a_parameter_a_default_is_called_without_it():
    """Whether the LLM must pass a parameter is the function's to say, where
    it names it."""

    class Defaulted(_Search):
        def search(self, query: str = "all", limit: int = 3) -> str:
            return f"{query}:{limit}"

    [answer] = await _results(Defaulted(), [_calls(("a", "search", {}))])

    assert answer.content == "all:3"


class _Book(FunctionCallTool):
    @llm_function
    def book(self, nights: int, guests: int = 1) -> str:
        """Book."""
        return f"{type(nights).__name__}:{nights}"


@pytest.mark.asyncio
async def test_an_override_passing_arguments_on_has_them_typed_as_its_method():
    class Logged(_Book):
        def book(self, *args: Any, **kwargs: Any) -> str:
            return "logged " + super().book(*args, **kwargs)

    good, bad = await _results(
        Logged(),
        [_calls(("a", "book", {"nights": "2"}), ("b", "book", {"nights": "many"}))],
    )

    assert good.content == "logged int:2"
    assert "type=int_parsing" in bad.content


def test_a_method_missing_self_is_refused_though_it_takes_the_context_first():
    class Forgot(FunctionCallTool):
        @llm_function
        def now(ctx: InvokeContext) -> str:  # type: ignore[misc]
            """Now."""
            return ctx.conversation_id

    with pytest.raises(TypeError, match="multiple values for argument 'ctx'"):
        Forgot()


class _Who(FunctionCallTool):
    @llm_function
    def who(self, greeting: str, ctx: InvokeContext) -> str:
        """Who."""
        return f"{greeting} {ctx.conversation_id}"


@pytest.mark.asyncio
async def test_an_override_passing_arguments_on_is_passed_its_methods_context():
    class Logged(_Who):
        def who(self, *args: Any, **kwargs: Any) -> str:
            return "logged " + super().who(*args, **kwargs)

    class Untyped(_Who):
        def who(self, greeting, ctx):  # type: ignore[no-untyped-def]
            return "untyped " + super().who(greeting, ctx)

    for tool, said in ((Logged(), "logged hi c"), (Untyped(), "untyped hi c")):
        [answer] = await _results(tool, [_calls(("a", "who", {"greeting": "hi"}))])
        assert answer.content == said
