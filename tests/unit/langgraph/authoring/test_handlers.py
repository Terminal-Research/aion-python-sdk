import functools
from unittest.mock import Mock, patch

from langgraph.constants import END, START
from langgraph.graph import StateGraph
from langgraph.graph.state import CompiledStateGraph

from aion.langgraph.authoring.handlers import (
    _HandlerInvoker,
    AionEventRouter,
    create_event_router,
)
from aion.core.runtime.context.models import EventKind

from .helpers import (
    make_mock_context,
    make_mock_distribution_extension,
    make_mock_event,
    make_mock_inbox,
    make_mock_runtime,
)


class TestHandlerInvoker:
    async def test_sync_handler_invoked(self):
        # sync handler is transparently awaited and returns its value
        def handler(state):
            return f"got:{state}"

        invoker = _HandlerInvoker(handler)
        result = await invoker.invoke("my_state")
        assert result == "got:my_state"

    async def test_async_handler_invoked(self):
        # async handler is called and awaited correctly
        async def handler(state):
            return f"async:{state}"

        invoker = _HandlerInvoker(handler)
        result = await invoker.invoke("val")
        assert result == "async:val"

    async def test_only_declared_params_injected(self):
        # extra kwargs not declared by the handler are silently dropped
        received = {}

        async def handler(state):
            received["state"] = state

        invoker = _HandlerInvoker(handler)
        await invoker.invoke("my_state", runtime=Mock(), config=Mock())

        assert received["state"] == "my_state"
        assert "runtime" not in received
        assert "config" not in received

    async def test_langgraph_native_param_forwarded(self):
        # params not in _CONTEXT_PARAM_NAMES (e.g. config) are passed through
        received = {}

        async def handler(state, config):
            received["config"] = config

        invoker = _HandlerInvoker(handler)
        cfg = {"configurable": {}}
        await invoker.invoke("state", config=cfg)

        assert received["config"] is cfg

    async def test_context_param_triggers_runtime_resolution(self):
        # handler declaring 'context' receives it extracted from runtime
        received = {}

        async def handler(context):
            received["context"] = context

        mock_ctx = make_mock_context(event=None)
        mock_runtime = make_mock_runtime(mock_ctx)

        invoker = _HandlerInvoker(handler)
        await invoker.invoke({}, runtime=mock_runtime)

        assert received["context"] is mock_ctx

    async def test_no_context_params_skips_build(self):
        # _build_context_dependencies is never called when handler only needs state
        async def handler(state):
            return state

        invoker = _HandlerInvoker(handler)
        assert invoker._needs_runtime is False

        with patch("aion.langgraph.authoring.handlers._build_context_dependencies") as mock_build:
            await invoker.invoke("state")
            mock_build.assert_not_called()

    async def test_thread_param_injected(self):
        # handler declaring 'thread' receives a Thread instance built from context
        from aion.langgraph.authoring.invocation.thread import Thread

        received = {}

        async def handler(thread):
            received["thread"] = thread

        mock_ctx = make_mock_context(event=None)
        mock_runtime = make_mock_runtime(mock_ctx)

        invoker = _HandlerInvoker(handler)
        await invoker.invoke({}, runtime=mock_runtime)

        assert isinstance(received["thread"], Thread)

    async def test_distribution_context_params_injected(self):
        # distribution-derived handler params come from the distribution payload.
        received = {}

        async def handler(
            distribution,
            behavior,
            environment,
            principal_identity,
            service_identity,
        ):
            received["distribution"] = distribution
            received["behavior"] = behavior
            received["environment"] = environment
            received["principal_identity"] = principal_identity
            received["service_identity"] = service_identity

        payload = make_mock_distribution_extension(endpoint_type="slack", include_service=True)
        mock_ctx = make_mock_context(event=None, distribution_extension_payload=payload)
        mock_runtime = make_mock_runtime(mock_ctx)

        invoker = _HandlerInvoker(handler)
        await invoker.invoke({}, runtime=mock_runtime)

        assert received["distribution"].id == "dist-1"
        assert received["behavior"].behavior_key == "main"
        assert received["environment"].id == "env-1"
        assert received["principal_identity"].id == "agent-1"
        assert received["service_identity"].id == "svc-1"


class TestSelectHandler:
    def test_context_none_returns_invoke_handler(self):
        # no context means a direct invocation, so on_invoke is returned.
        def on_invoke(state): pass

        dispatcher = AionEventRouter(on_invoke=on_invoke)
        assert dispatcher._select_handler(None).handler is on_invoke

    def test_context_none_no_fallback_returns_none(self):
        # no context and no fallback handler → None
        dispatcher = AionEventRouter()
        assert dispatcher._select_handler(None) is None

    def test_routes_message_kind(self):
        # EventKind.MESSAGE routes to on_message
        def on_message(state): pass

        dispatcher = AionEventRouter(on_message=on_message)
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.MESSAGE))
        assert dispatcher._select_handler(ctx).handler is on_message

    def test_routes_reaction_kind(self):
        # EventKind.REACTION routes to on_reaction
        def on_reaction(state): pass

        dispatcher = AionEventRouter(on_reaction=on_reaction)
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.REACTION))
        assert dispatcher._select_handler(ctx).handler is on_reaction

    def test_routes_command_kind(self):
        # EventKind.COMMAND routes to on_command
        def on_command(state): pass

        dispatcher = AionEventRouter(on_command=on_command)
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.COMMAND))
        assert dispatcher._select_handler(ctx).handler is on_command

    def test_routes_card_action_kind(self):
        # EventKind.CARD_ACTION routes to on_card_action
        def on_card_action(state): pass

        dispatcher = AionEventRouter(on_card_action=on_card_action)
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.CARD_ACTION))
        assert dispatcher._select_handler(ctx).handler is on_card_action

    def test_unregistered_kind_falls_back_to_on_event(self):
        # event kind with no specific handler falls back to on_event
        def on_event(state): pass

        dispatcher = AionEventRouter(on_event=on_event)
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.REACTION))
        assert dispatcher._select_handler(ctx).handler is on_event

    def test_no_event_with_inbox_message_routes_to_invoke(self):
        # direct A2A inbox message without an Aion event routes to on_invoke.
        def on_invoke(state): pass

        inbox = make_mock_inbox(message=Mock())
        ctx = make_mock_context(event=None, inbox=inbox)
        dispatcher = AionEventRouter(on_invoke=on_invoke)
        assert dispatcher._select_handler(ctx).handler is on_invoke

    def test_no_event_no_inbox_message_routes_to_invoke(self):
        # no event and no inbox message also routes to on_invoke.
        def on_invoke(state): pass

        ctx = make_mock_context(event=None, inbox=make_mock_inbox(message=None))
        dispatcher = AionEventRouter(on_invoke=on_invoke)
        assert dispatcher._select_handler(ctx).handler is on_invoke

    def test_no_handlers_and_unknown_kind_returns_none(self):
        # dispatcher with no handlers registered → None for any kind
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.MESSAGE))
        dispatcher = AionEventRouter()
        assert dispatcher._select_handler(ctx) is None


class TestAionEventRouterCall:
    async def test_routes_and_returns_handler_result(self):
        # __call__ dispatches to the right handler and returns its result
        async def on_message(state):
            return {"routed": True}

        dispatcher = AionEventRouter(on_message=on_message)
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.MESSAGE, payload=None))
        runtime = make_mock_runtime(ctx)

        result = await dispatcher({"input": "data"}, runtime=runtime)
        assert result == {"routed": True}

    async def test_returns_none_and_warns_when_no_handler(self):
        # no matching handler → warning logged, None returned
        dispatcher = AionEventRouter()
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.MESSAGE, payload=None))
        runtime = make_mock_runtime(ctx)

        with patch("aion.langgraph.authoring.handlers.logger") as mock_logger:
            result = await dispatcher({}, runtime=runtime)

        assert result is None
        mock_logger.warning.assert_called_once()

    async def test_works_without_runtime(self):
        # runtime kwarg absent means context=None, so on_invoke is used.
        def on_invoke(state):
            return "invoke_result"

        dispatcher = AionEventRouter(on_invoke=on_invoke)
        result = await dispatcher({})
        assert result == "invoke_result"

    async def test_fallback_handler_called_for_unknown_event(self):
        # event kind not explicitly registered → on_event is called, not on_message
        results = []

        async def on_event(state):
            results.append("on_event")

        async def on_message(state):
            results.append("on_message")

        dispatcher = AionEventRouter(on_message=on_message, on_event=on_event)
        ctx = make_mock_context(event=make_mock_event(kind=EventKind.REACTION, payload=None))
        runtime = make_mock_runtime(ctx)

        await dispatcher({}, runtime=runtime)
        assert results == ["on_event"]


class TestHandlerIdentity:
    """Each handler answers for the role it was passed for, whatever its name."""

    @staticmethod
    def _runtime(kind):
        return make_mock_runtime(make_mock_context(event=make_mock_event(kind=kind, payload=None)))

    async def test_handlers_made_by_one_factory_keep_their_roles(self):
        # Both closures are named "handler"; each still answers its own event kind.
        def make_reply(text):
            async def handler(state):
                return {"reply": text}
            return handler

        router = AionEventRouter(
            on_message=make_reply("Got your message"),
            on_reaction=make_reply("Thanks for the reaction"),
        )

        assert await router({}, runtime=self._runtime(EventKind.MESSAGE)) == {"reply": "Got your message"}
        assert await router({}, runtime=self._runtime(EventKind.REACTION)) == {"reply": "Thanks for the reaction"}

    async def test_lambdas_keep_their_roles(self):
        # Every lambda is named "<lambda>".
        router = AionEventRouter(
            on_message=lambda state: {"reply": "message"},
            on_command=lambda state: {"reply": "command"},
            on_invoke=lambda state: {"reply": "invoke"},
        )

        assert await router({}, runtime=self._runtime(EventKind.MESSAGE)) == {"reply": "message"}
        assert await router({}, runtime=self._runtime(EventKind.COMMAND)) == {"reply": "command"}
        assert await router({}) == {"reply": "invoke"}

    async def test_one_handler_for_two_roles(self):
        calls = []

        async def handle(state, event):
            calls.append(event.kind)

        router = AionEventRouter(on_message=handle, on_event=handle)
        await router({}, runtime=self._runtime(EventKind.MESSAGE))
        await router({}, runtime=self._runtime(EventKind.REACTION))

        assert calls == [EventKind.MESSAGE, EventKind.REACTION]

    async def test_partial_handler(self):
        async def reply(state, text):
            return {"reply": text}

        router = AionEventRouter(on_message=functools.partial(reply, text="hi"))

        assert await router({}, runtime=self._runtime(EventKind.MESSAGE)) == {"reply": "hi"}

    async def test_async_callable_object_is_awaited(self):
        class Escalate:
            async def __call__(self, state, event):
                return {"reply": f"escalated {event.kind.value}"}

        router = AionEventRouter(on_command=Escalate())
        result = await router({}, runtime=self._runtime(EventKind.COMMAND))

        assert result == {"reply": f"escalated {EventKind.COMMAND.value}"}

    async def test_sync_callable_object(self):
        class Echo:
            def __call__(self, state):
                return {"echo": state["input"]}

        router = AionEventRouter(on_invoke=Echo())

        assert await router({"input": "ping"}) == {"echo": "ping"}

    async def test_partial_handler_in_a_compiled_graph(self):
        # The partial's bound keyword appears in the node signature; LangGraph
        # must still run the node and leave the bound value in place.
        async def reply(state, text):
            return {"reply": text}

        builder = StateGraph(dict)
        builder.add_node("aion_events", create_event_router(on_invoke=functools.partial(reply, text="hi")))
        builder.add_edge(START, "aion_events")
        builder.add_edge("aion_events", END)

        assert await builder.compile().ainvoke({}) == {"reply": "hi"}


class TestBuildSignature:
    def test_always_includes_state(self):
        # state is always the first param regardless of handlers
        sig = AionEventRouter._build_signature([])
        assert "state" in sig.parameters

    def test_adds_runtime_when_handler_needs_context(self):
        # handler requesting 'thread' triggers runtime injection
        def handler(thread): pass

        sig = AionEventRouter._build_signature([handler])
        assert "runtime" in sig.parameters

    def test_no_runtime_when_handler_only_needs_state(self):
        # pure state handler doesn't require runtime in signature
        def handler(state): pass

        sig = AionEventRouter._build_signature([handler])
        assert "runtime" not in sig.parameters

    def test_forwards_langgraph_native_params(self):
        # unknown params (e.g. config) are forwarded to LangGraph for native injection
        def handler(state, config): pass

        sig = AionEventRouter._build_signature([handler])
        assert "config" in sig.parameters

    def test_deduplicates_params_across_handlers(self):
        # same param declared by multiple handlers appears only once
        def h1(state, config): pass
        def h2(state, config, store): pass

        sig = AionEventRouter._build_signature([h1, h2])
        params = list(sig.parameters.keys())
        assert params.count("config") == 1
        assert "store" in params

    def test_context_param_names_not_forwarded(self):
        # context-derived params are resolved internally, not forwarded to LangGraph
        def handler(thread, message, principal_identity, service_identity): pass

        sig = AionEventRouter._build_signature([handler])
        assert "thread" not in sig.parameters
        assert "message" not in sig.parameters
        assert "principal_identity" not in sig.parameters
        assert "service_identity" not in sig.parameters
        assert "runtime" in sig.parameters

    def test_runtime_deduplication_across_handlers(self):
        # multiple handlers needing context → runtime appears exactly once
        def h1(thread): pass
        def h2(context): pass

        sig = AionEventRouter._build_signature([h1, h2])
        params = list(sig.parameters.keys())
        assert params.count("runtime") == 1


class TestCreateEventRouter:
    def test_returns_event_router_node(self):
        # Factory returns a callable router without mutating a graph.
        def on_message(state): pass

        router = create_event_router(on_message=on_message)

        assert isinstance(router, AionEventRouter)
        selected = router._select_handler(make_mock_context(event=make_mock_event(kind=EventKind.MESSAGE)))
        assert selected.handler is on_message

    def test_router_compiles_with_explicit_edges(self):
        # Event routers are ordinary LangGraph nodes; callers own the topology.
        def on_invoke(state):
            return {"handled": True}

        builder = StateGraph(dict)
        builder.add_node("aion_events", create_event_router(on_invoke=on_invoke))
        builder.add_edge(START, "aion_events")
        builder.add_edge("aion_events", END)

        assert isinstance(builder.compile(), CompiledStateGraph)
