import warnings
from unittest.mock import AsyncMock, Mock, patch

import pytest
from a2a.types import Artifact, Part, TaskArtifactUpdateEvent
from aion.core.a2a import ArtifactId

from aion.langgraph.server.execution.event_converter import LangGraphA2AConverter
from aion.langgraph.server.execution.stream_executor import STREAM_MODES, WHOLE_STREAM_MODES, StreamExecutor

TASK_ID = "task-1"
CONTEXT_ID = "ctx-1"


async def make_astream(*events):
    """Async generator yielding what astream yields with subgraphs: (namespace, event_type, event_data).

    An event given as (event_type, event_data) is the parent graph's own,
    under the empty namespace.
    """
    for event in events:
        yield event if len(event) == 3 else ((), *event)


def make_stream_delta_event(text="chunk"):
    """Create a TaskArtifactUpdateEvent with STREAM_DELTA artifact."""
    return TaskArtifactUpdateEvent(
        task_id=TASK_ID,
        context_id=CONTEXT_ID,
        artifact=Artifact(
            artifact_id=ArtifactId.STREAM_DELTA.value,
            name="Stream Delta",
            parts=[Part(text=text)],
        ),
        append=False,
        last_chunk=False,
    )


def make_executor(converter=None, graph=None, preprocessor=None):
    """Create a StreamExecutor with optional mocks."""
    if converter is None:
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []
    if graph is None:
        graph = Mock()
        graph.astream.return_value = make_astream()
    return StreamExecutor(compiled_graph=graph, converter=converter, preprocessor=preprocessor)


class TestExecute:
    """execute() streams graph events through converter and yields A2A events."""

    async def test_yields_a2a_events_from_converter(self):
        """Each event returned by converter.convert is yielded to the caller."""
        a2a_event = make_stream_delta_event("hello")
        graph = Mock()
        graph.astream.return_value = make_astream(("custom", object()))
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = [a2a_event]
        executor = StreamExecutor(compiled_graph=graph, converter=converter)

        collected = [e async for e in executor.execute({}, {})]
        assert collected == [a2a_event]

    async def test_messages_event_data_is_unpacked(self):
        """For 'messages' events, event_data tuple is unpacked before converter call."""
        msg = Mock()
        graph = Mock()
        graph.astream.return_value = make_astream(("messages", (msg, {"metadata": True})))
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []
        executor = StreamExecutor(compiled_graph=graph, converter=converter)

        [e async for e in executor.execute({}, {})]
        # converter should receive the unwrapped message, not the tuple
        converter.convert.assert_called_once_with("messages", msg)

    async def test_preprocessor_is_called_for_each_event(self):
        """If preprocessor is set, process() is called with each raw event."""
        graph = Mock()
        graph.astream.return_value = make_astream(("values", {"state": 1}), ("updates", {"node": {}}))
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []
        preprocessor = Mock()
        executor = StreamExecutor(compiled_graph=graph, converter=converter, preprocessor=preprocessor)

        [e async for e in executor.execute({}, {})]
        assert preprocessor.process.call_count == 2
        preprocessor.process.assert_any_call("values", {"state": 1})
        preprocessor.process.assert_any_call("updates", {"node": {}})

    async def test_preprocessor_not_set_does_not_raise(self):
        """Missing preprocessor is handled gracefully."""
        graph = Mock()
        graph.astream.return_value = make_astream(("values", {}))
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []
        executor = StreamExecutor(compiled_graph=graph, converter=converter, preprocessor=None)

        events = [e async for e in executor.execute({}, {})]

        assert isinstance(events, list)

    async def test_runtime_context_passed_to_astream(self):
        """runtime_context is forwarded to astream as the 'context' kwarg."""
        graph = Mock()
        graph.astream.return_value = make_astream()
        converter = Mock(spec=LangGraphA2AConverter)
        executor = StreamExecutor(compiled_graph=graph, converter=converter)
        runtime_ctx = object()

        [e async for e in executor.execute({}, {}, runtime_context=runtime_ctx)]
        _, kwargs = graph.astream.call_args
        assert kwargs.get("context") is runtime_ctx

    async def test_an_agent_that_streams_its_answer_runs_with_the_messages_stream(self):
        graph = Mock()
        graph.astream.return_value = make_astream()
        executor = StreamExecutor(compiled_graph=graph, converter=Mock(spec=LangGraphA2AConverter))

        [e async for e in executor.execute({}, {})]

        assert graph.astream.call_args.kwargs["stream_mode"] == STREAM_MODES
        assert "messages" in STREAM_MODES

    async def test_an_agent_that_does_not_stream_its_answer_runs_without_the_messages_stream(self):
        graph = Mock()
        graph.astream.return_value = make_astream()
        executor = StreamExecutor(compiled_graph=graph, converter=Mock(spec=LangGraphA2AConverter), streaming=False)

        [e async for e in executor.execute({}, {})]

        assert graph.astream.call_args.kwargs["stream_mode"] == WHOLE_STREAM_MODES
        assert "messages" not in WHOLE_STREAM_MODES
        assert set(WHOLE_STREAM_MODES) == set(STREAM_MODES) - {"messages"}

    async def test_no_runtime_context_omits_context_kwarg(self):
        """Without runtime_context, 'context' kwarg is not passed to astream."""
        graph = Mock()
        graph.astream.return_value = make_astream()
        converter = Mock(spec=LangGraphA2AConverter)
        executor = StreamExecutor(compiled_graph=graph, converter=converter)

        [e async for e in executor.execute({}, {})]
        _, kwargs = graph.astream.call_args
        assert "context" not in kwargs

    async def test_events_of_several_graph_events_are_yielded_in_order(self):
        """The converter's events reach the caller as they are, in the graph's order."""
        event1 = make_stream_delta_event("Hello ")
        event2 = make_stream_delta_event("world")
        graph = Mock()
        graph.astream.return_value = make_astream(("custom", None), ("custom", None))
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.side_effect = [[event1], [event2]]
        executor = StreamExecutor(compiled_graph=graph, converter=converter)

        collected = [e async for e in executor.execute({}, {})]
        assert collected == [event1, event2]

    async def test_the_graph_is_streamed_with_its_subgraphs(self):
        """astream is asked for the events of subgraphs too."""
        graph = Mock()
        graph.astream.return_value = make_astream()
        executor = StreamExecutor(compiled_graph=graph, converter=Mock(spec=LangGraphA2AConverter))

        [e async for e in executor.execute({}, {})]
        _, kwargs = graph.astream.call_args
        assert kwargs["subgraphs"] is True

    async def test_events_of_a_subgraph_are_converted_like_the_graphs_own(self):
        """A custom event and a message from a subgraph's namespace reach the converter."""
        emitted, message = object(), Mock()
        graph = Mock()
        graph.astream.return_value = make_astream(
            (("worker:1",), "custom", emitted),
            (("worker:1",), "messages", (message, {})),
        )
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []
        executor = StreamExecutor(compiled_graph=graph, converter=converter)

        [e async for e in executor.execute({}, {})]
        assert converter.convert.call_args_list == [(("custom", emitted),), (("messages", message),)]


class TestOutbox:
    """The outbox of a cycle is what a node of the parent graph wrote."""

    async def _outbox_after(self, *events):
        graph = Mock()
        graph.astream.return_value = make_astream(*events)
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []
        executor = StreamExecutor(compiled_graph=graph, converter=converter)
        [e async for e in executor.execute({}, {})]
        return executor.result.outbox

    async def test_a_write_inside_a_subgraph_is_not_the_graphs_until_its_node_returns_it(self):
        """A subgraph's own update is not the parent's; the node that runs it reports what it returned."""
        inner, returned = object(), object()
        assert await self._outbox_after((("worker:1",), "updates", {"inner": {"a2a_outbox": inner}})) is None
        assert await self._outbox_after(
            (("worker:1",), "updates", {"inner": {"a2a_outbox": inner}}),
            ("updates", {"worker": {"a2a_outbox": returned}}),
        ) is returned


class TestInternalModelCalls:
    """A model call a langchain middleware makes for itself is not the agent's answer."""

    @staticmethod
    def _internal_call_metadata():
        """The metadata langchain puts on a middleware's own model call, read without its deprecation warning."""
        pytest.importorskip(
            "langchain.agents.middleware.internal_call_transformer",
            reason="langchain marks a middleware's own model calls from 1.3.15",
        )
        from aion.langgraph.server.execution import stream_executor

        key, token = stream_executor._INTERNAL_CALL
        return {key: token}

    def test_the_marker_is_read_without_langchains_deprecation_warning(self):
        """langchain 1.7 deprecates the helper the token is read through; reading it warns nobody.

        The server is imported by every ``aion`` command, so a warning here
        would be printed into the output of each of them.
        """
        pytest.importorskip(
            "langchain.agents.middleware.internal_call_transformer",
            reason="langchain marks a middleware's own model calls from 1.3.15",
        )
        from aion.langgraph.server.execution import stream_executor

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            marker = stream_executor._internal_call_marker()

        assert marker == stream_executor._INTERNAL_CALL
        assert [str(warning.message) for warning in caught] == []

    async def test_a_call_langchain_marks_internal_is_left_out(self):
        """A summary of the history streams before the answer; only the answer is converted."""
        summary, answer = Mock(), Mock()
        graph = Mock()
        graph.astream.return_value = make_astream(
            ("messages", (summary, {"langgraph_node": "SummarizationMiddleware.before_model", **self._internal_call_metadata()})),
            ("messages", (answer, {"langgraph_node": "model"})),
        )
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []
        preprocessor = Mock()

        [e async for e in make_executor(converter=converter, graph=graph, preprocessor=preprocessor).execute({}, {})]

        converter.convert.assert_called_once_with("messages", answer)
        preprocessor.process.assert_called_once_with("messages", answer)

    async def test_the_marker_with_a_value_of_the_callers_own_does_not_hide_a_call(self):
        """The marker's value is a token of the process, so metadata a user sets cannot hide the answer."""
        (key,) = self._internal_call_metadata()
        answer = Mock()
        graph = Mock()
        graph.astream.return_value = make_astream(("messages", (answer, {key: "set by the user"})))
        converter = Mock(spec=LangGraphA2AConverter)
        converter.convert.return_value = []

        [e async for e in make_executor(converter=converter, graph=graph).execute({}, {})]

        converter.convert.assert_called_once_with("messages", answer)
