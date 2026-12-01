import React, { act } from "react";
import { render } from "ink-testing-library";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentCard } from "@a2a-js/sdk";
import { ChatApp } from "../src/app.js";
import { runHeadless } from "../src/lib/headlessRun.js";
import { anonymousSessionKey } from "../src/lib/anonymousSession.js";
import { createAgentKey, createDefaultLocalAgentSource } from "../src/lib/agents/model.js";
import { WELCOME_MESSAGE_EXTENSION_URI } from "../src/lib/welcomeMessage.js";

const state = vi.hoisted(() => ({
	values: new Map<string, string>(), logs: [] as unknown[],
	settings: {} as import("../src/lib/chatSettings.js").ChatSettings
}));
vi.mock("../src/lib/credentialStore.js", () => ({
	defaultCredentialStore: {
		getAnonymousSession: async (key: string) => state.values.get(key),
		setAnonymousSession: async (key: string, value: string) => { state.values.set(key, value); }
	}
}));
vi.mock("../src/lib/workosAuth.js", () => ({
	getStoredAccessToken: async () => undefined,
	loginWithWorkOS: vi.fn()
}));
vi.mock("../src/lib/chatSettings.js", async (original) => ({
	...await original<typeof import("../src/lib/chatSettings.js")>(),
	loadChatSettings: () => ({ settings: state.settings }),
	saveChatSettings: (settings: typeof state.settings) => { state.settings = settings; }
}));
vi.mock("../src/lib/agents/sessionStore.js", () => ({
	resolveSessionFilePath: () => "/test-only/session.json",
	saveCompletedExchange: vi.fn(), loadMostRecentSession: () => undefined
}));
vi.mock("../src/lib/sessionLogger.js", () => {
	const log = (...args: unknown[]) => { state.logs.push(args); };
	return { createChatSessionLogger: () => ({ logger: {
		chatSessionId: "test", logFilePath: "/test-only/log.jsonl",
		debug: log, info: log, warn: log, error: log, flush: vi.fn()
	} }) };
});

const local = createDefaultLocalAgentSource();
const agentKey = createAgentKey(local.sourceKey, "demo");
const sessionKey = anonymousSessionKey({ controlPlaneUrl: "http://localhost:8080", environmentId: "development", sourceId: local.sourceKey, destinationOrigin: local.url });
const options = { agentId: "demo", headers: {}, pushNotifications: false, pushReceiver: "http://localhost:5000" };
let calls: Array<{ url: string; authorization: string | null; signal: AbortSignal; body?: Record<string, any> }>;
let sequence: number;
let supportsWelcome: boolean;
let endpoints: Record<string, string>;
let rpcReply: ((request: Request, body: Record<string, any>) => Promise<Response>) | undefined;
let app: ReturnType<typeof render> | undefined;

beforeEach(() => {
	state.values.clear(); state.logs = []; calls = []; sequence = 0;
	endpoints = { demo: "/agents/demo" }; rpcReply = undefined; supportsWelcome = true;
	const environment = { requestMode: "send-message" as const, responseMode: "message-output" as const, agentSources: {}, agents: {} };
	state.settings = { selectedEnvironment: "development", environments: {
		production: { ...environment }, staging: { ...environment }, development: {
			...environment, selectedAgentId: "demo", selectedAgentKey: agentKey,
			agents: { [agentKey]: { agentKey, sourceKey: local.sourceKey, agentId: "demo", agentCardUrl: local.url + "/agents/demo/.well-known/agent-card.json", lastSeenAt: new Date().toISOString(), activeContextId: "existing-context", credentialScope: "guest:00000000-0000-4000-8000-000000000001" } }
		}
	} };
	vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (input, init) => {
		const request = new Request(input, init);
		const body = request.method === "POST" && request.headers.has("Content-Type") ? await request.json() : undefined;
		calls.push({ url: request.url, authorization: request.headers.get("Authorization"), signal: request.signal, body });
		if (["http://localhost:8080/auth/anonymous-sessions", "https://dev.example.test/auth/anonymous-sessions"].includes(request.url)) {
			sequence++;
			return Response.json({ sessionId: `00000000-0000-4000-8000-${String(sequence).padStart(12, "0")}`, token: `secret-guest-${sequence}`, expiresAt: new Date(Date.now() + 30 * 86400000).toISOString() });
		}
		if (!request.url.startsWith(local.url)) throw new Error("Unexpected external request in controlled receiver.");
		if (request.headers.get("Authorization") !== `Bearer secret-guest-${sequence}`) return new Response(null, { status: 401 });
		if (request.url.endsWith("manifest.json")) return Response.json({ endpoints });
		if (request.url.endsWith("agent-card.json")) return Response.json(AgentCard.toJSON(AgentCard.fromJSON({
			name: "Controlled Agent", description: "Client delivery fixture", version: "1",
			supportedInterfaces: [{ url: local.url + "/agents/demo/", protocolBinding: "JSONRPC", protocolVersion: "1.0" }],
			capabilities: { streaming: true, extensions: supportsWelcome ? [{ uri: WELCOME_MESSAGE_EXTENSION_URI }] : [] },
			defaultInputModes: ["text/plain"], defaultOutputModes: ["text/plain"], skills: []
		})));
		if (rpcReply) return rpcReply(request, body);
		const message = { messageId: "reply", role: "ROLE_AGENT", contextId: body?.params.message.contextId ?? "ctx", parts: [{ text: "Controlled reply" }] };
		const result = { jsonrpc: "2.0", id: body?.id, result: { message } };
		if (body?.method === "SendStreamingMessage") {
			return new Response(`data: ${JSON.stringify(result)}\n\n`, { headers: { "Content-Type": "text/event-stream" } });
		}
		return Response.json(result);
	}));
});
afterEach(() => { app?.unmount(); app = undefined; vi.unstubAllGlobals(); });

async function enter(text: string): Promise<void> {
	await act(async () => { app!.stdin.write(text); });
	await vi.waitFor(() => expect(app!.lastFrame()).toContain(`› ${text}`));
	app!.stdin.write("\r");
}

/** Keep the real client/fetch lifecycle, including late replies after abort. */
function delayReply() {
	let finish!: (response: Response) => void;
	const pending = new Promise<Response>((resolve) => { finish = resolve; });
	rpcReply = () => pending;
	return (call: (typeof calls)[number], text: string): void => {
		const result = { jsonrpc: "2.0", id: call.body!.id, result: { message: {
			messageId: text, role: "ROLE_AGENT", contextId: call.body!.params.message.contextId,
			parts: [{ text }]
		} } };
		finish(call.body!.method === "SendStreamingMessage"
			? new Response(`data: ${JSON.stringify(result)}\n\n`, { headers: { "Content-Type": "text/event-stream" } })
			: Response.json(result));
	};
}

describe("client credential delivery (controlled receiver, not SDK authentication)", () => {
	it("switches development API origin without leaking a pending reply or reusing its guest context", async () => {
		const finish = delayReply();
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		await enter("hello");
		await vi.waitFor(() => expect(calls.some((call) => call.body?.method)).toBe(true));
		const oldPrompt = calls.find((call) => call.body?.method)!;
		rpcReply = undefined;
		await enter("/env development https://dev.example.test");
		await vi.waitFor(() => expect(state.settings.environments.development.controlPlaneOrigin).toBe("https://dev.example.test"));
		await vi.waitFor(() => expect(calls.some((call) => call.url === "https://dev.example.test/auth/anonymous-sessions")).toBe(true));
		await vi.waitFor(() => expect(state.settings.environments.development.agents[agentKey]?.credentialScope).toBe("guest:00000000-0000-4000-8000-000000000002"));
		await vi.waitFor(() => expect(oldPrompt.signal.aborted).toBe(true));
		finish(oldPrompt, "Retired origin reply");
		await enter("new origin prompt");
		await vi.waitFor(() => expect(calls.some((call) => call.body?.params.message.parts?.[0]?.text === "new origin prompt")).toBe(true));
		const newPrompt = calls.find((call) => call.body?.params.message.parts?.[0]?.text === "new origin prompt")!;
		expect(newPrompt.authorization).toBe("Bearer secret-guest-2");
		expect(newPrompt.body!.params.message.contextId).not.toBe("existing-context");
		expect(app.frames.join("\n")).not.toContain("Retired origin reply");
		await enter("/env development");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Current environment: development (https://dev.example.test)"));
		expect(sequence).toBe(2);
	});

	it("handles invalid /env arguments locally instead of sending them as an agent message", async () => {
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		for (const command of ["/env invalid", "/env development https://dev.test/path", "/env development https://dev.test extra"]) {
			await enter(command);
			await vi.waitFor(() => expect(app!.lastFrame()).not.toContain(`› ${command}`));
		}
		expect(calls.filter((call) => call.body?.method)).toHaveLength(0);
		expect(state.settings.environments.development.controlPlaneOrigin).toBeUndefined();
	});

	it("welcomes a fresh connection once and persists its ID before sending", async () => {
		state.settings.environments.development.agents[agentKey]!.activeContextId = undefined;
		const finish = delayReply();
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(1));
		const welcome = calls.find((call) => call.body?.method)!;
		const contextId = welcome.body!.params.message.contextId;
		expect(welcome.body!.params.message.extensions).toEqual([WELCOME_MESSAGE_EXTENSION_URI]);
		expect(state.settings.environments.development.agents[agentKey]!.activeContextId).toBe(contextId);
		rpcReply = undefined;
		await enter("hello");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(2));
		expect(calls.filter((call) => call.body?.method)[1]!.body!.params.message.contextId).toBe(contextId);
		expect(welcome.signal.aborted).toBe(false);
		finish(welcome, "Initial welcome");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Initial welcome"));
	});

	it("restores an existing context without a welcome or a context fetch", async () => {
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		expect(calls.filter((call) => call.body?.method)).toHaveLength(0);
		await enter("hello");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(1));
		expect(calls.find((call) => call.body?.method)!.body!.params.message.contextId).toBe("existing-context");
	});

	it("keeps a failed welcome's context across reconnect and restart without retrying", async () => {
		state.settings.environments.development.agents[agentKey]!.activeContextId = undefined;
		rpcReply = async () => { throw new Error("Welcome unavailable"); };
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Welcome failed:"));
		const contextId = calls.find((call) => call.body?.method)!.body!.params.message.contextId;
		rpcReply = undefined;
		await enter("/session retry");
		await vi.waitFor(() => expect(calls.filter((call) => call.url.endsWith("agent-card.json")).length).toBeGreaterThan(2));
		expect(calls.filter((call) => call.body?.method)).toHaveLength(1);
		app.unmount();
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		expect(calls.filter((call) => call.body?.method)).toHaveLength(1);
		await enter("hello");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(2));
		expect(calls.filter((call) => call.body?.method)[1]!.body!.params.message.contextId).toBe(contextId);
	});

	it("welcomes a new agent and reuses its context when switching back", async () => {
		endpoints.other = "/agents/other";
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		await enter("@other");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(1));
		const contextId = calls.find((call) => call.body?.method)!.body!.params.message.contextId;
		await enter("@demo");
		await vi.waitFor(() => expect(state.settings.environments.development.selectedAgentKey).toBe(agentKey));
		await enter("hello demo");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(2));
		expect(calls.filter((call) => call.body?.method)[1]!.body!.params.message.contextId).toBe("existing-context");
		await enter("@other");
		await vi.waitFor(() => expect(state.settings.environments.development.selectedAgentKey).toBe(createAgentKey(local.sourceKey, "other")));
		await enter("hello other");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(3));
		expect(calls.filter((call) => call.body?.method)[2]!.body!.params.message.contextId).toBe(contextId);
	});

	it("allocates a context even when the agent does not support welcome", async () => {
		supportsWelcome = false;
		state.settings.environments.development.agents[agentKey]!.activeContextId = undefined;
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		const contextId = state.settings.environments.development.agents[agentKey]!.activeContextId;
		expect(contextId).toBeTruthy();
		expect(calls.filter((call) => call.body?.method)).toHaveLength(0);
		await enter("hello");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(1));
		expect(calls.find((call) => call.body?.method)!.body!.params.message.contextId).toBe(contextId);
	});

	it("keeps a new-thread welcome alive and on the same context as foreground chat", async () => {
		const finish = delayReply();
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		await enter("/clear");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(1));
		const welcome = calls.find((call) => call.body?.method)!;
		expect(welcome.body!.params.message.extensions).toEqual([WELCOME_MESSAGE_EXTENSION_URI]);
		rpcReply = undefined;
		await enter("hello");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Controlled reply"));
		const prompt = calls.filter((call) => call.body?.method)[1]!;
		expect(prompt.body!.params.message.contextId).toBe(welcome.body!.params.message.contextId);
		expect(welcome.signal.aborted).toBe(false);
		finish(welcome, "Delayed welcome");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Delayed welcome"));
		expect(calls.filter((call) => call.body?.params.message.extensions?.includes(WELCOME_MESSAGE_EXTENSION_URI))).toHaveLength(1);
	});

	it.each(["send-message", "streaming-message"] as const)("preserves an active %s response while refreshing sources", async (requestMode) => {
		state.settings.environments.development.requestMode = requestMode;
		const finish = delayReply();
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		await enter("hello");
		await vi.waitFor(() => expect(calls.some((call) => call.body?.method)).toBe(true));
		const prompt = calls.find((call) => call.body?.method)!;
		endpoints.other = "/agents/other";
		await enter("/sources");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Type: manifest"));
		expect(prompt.signal.aborted).toBe(false);
		finish(prompt, "Uninterrupted reply");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Uninterrupted reply"));
		await vi.waitFor(() => expect(app!.lastFrame()).not.toContain("Working"));
		expect(calls.filter((call) => call.body?.method)).toHaveLength(1);
	});

	it.each(["send-message", "streaming-message"] as const)("cancels old %s work on clear without disturbing the new welcome", async (requestMode) => {
		state.settings.environments.development.requestMode = requestMode;
		const finish = delayReply();
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		await enter("hello");
		await vi.waitFor(() => expect(calls.some((call) => call.body?.method)).toBe(true));
		const oldPrompt = calls.find((call) => call.body?.method)!;
		rpcReply = undefined;
		await enter("/clear");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Controlled reply"));
		await vi.waitFor(() => expect(oldPrompt.signal.aborted).toBe(true));
		const welcome = calls.filter((call) => call.body?.method)[1]!;
		expect(welcome.body!.params.message.contextId).not.toBe(oldPrompt.body!.params.message.contextId);
		finish(oldPrompt, "Stale response");
		await enter("fresh prompt");
		await vi.waitFor(() => expect(calls.filter((call) => call.body?.method)).toHaveLength(3));
		await vi.waitFor(() => expect(app!.lastFrame()).not.toContain("Working"));
		expect(app.frames.join("\n")).not.toContain("Stale response");
	});

	it.each(["agent", "session"])("retires responses after a genuine %s change", async (change) => {
		endpoints.other = "/agents/other";
		const finish = delayReply();
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		await enter("hello");
		await vi.waitFor(() => expect(calls.some((call) => call.body?.method)).toBe(true));
		const oldPrompt = calls.find((call) => call.body?.method)!;
		rpcReply = undefined;
		await enter(change === "agent" ? "@other" : "/session new default-localhost-8000");
		await vi.waitFor(() => expect(oldPrompt.signal.aborted).toBe(true));
		finish(oldPrompt, "Retired caller reply");
		rpcReply = undefined;
		await enter("new caller prompt");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Controlled reply"));
		expect(app.frames.join("\n")).not.toContain("Retired caller reply");
		if (change === "session") expect(sequence).toBe(2);
	});

	it.each(["send-message", "streaming-message"] as const)("sends discovery and %s through the real A2A client using the same guest", async (requestMode) => {
		let output = "";
		await expect(runHeadless({ ...options, requestMode, responseMode: "message-output", message: "hello", readMessageFromStdin: false }, {
			stdout: { write: (text) => { output += text; } }, stderr: { write: () => undefined }
		})).resolves.toBe(0);
		expect(output).toContain("Controlled reply");
		expect(calls.filter((call) => call.url.startsWith(local.url)).every((call) => call.authorization === "Bearer secret-guest-1")).toBe(true);
		expect(sequence).toBe(1);
		expect(JSON.stringify(state.logs)).not.toContain("secret-guest");
	});

	it("uses the saved custom origin through headless discovery and delivery", async () => {
		state.settings.environments.development.controlPlaneOrigin = "https://dev.example.test";
		let output = "";
		await expect(runHeadless({ ...options, requestMode: "send-message", responseMode: "message-output", message: "hello", readMessageFromStdin: false }, {
			stdout: { write: (text) => { output += text; } }, stderr: { write: () => undefined }
		})).resolves.toBe(0);
		expect(calls[0].url).toBe("https://dev.example.test/auth/anonymous-sessions");
		expect(output).toContain("Controlled reply");
	});

	it("connects and sends interactively without restoring another caller's context", async () => {
		state.settings.environments.development.agents[agentKey]!.credentialScope = "guest:other";
		state.settings.environments.development.agents[agentKey]!.activeContextId = "someone-elses-context";
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		app.stdin.write("hello");
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("hello"));
		app.stdin.write("\r");
		await vi.waitFor(() => expect(calls.some((call) => call.body?.method === "SendMessage")).toBe(true));
		const request = calls.find((call) => call.body?.method === "SendMessage")!;
		expect(request.authorization).toBe("Bearer secret-guest-1");
		expect(request.body!.params.message.contextId).not.toBe("someone-elses-context");
		expect(JSON.stringify(state.logs)).not.toContain("secret-guest");
	});

	it("shows known expiry and creates no new identity until the explicit UI command", async () => {
		state.values.set(sessionKey, JSON.stringify({ version: 1, sessionId: "00000000-0000-4000-8000-000000000099", token: "expired-secret", expiresAt: "2026-01-01T00:00:00Z" }));
		app = render(<ChatApp options={options} />);
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("guest session has expired"));
		expect(calls).toHaveLength(0);
		app.stdin.write("/session new default-localhost-8000");
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("/session new default-localhost-8000"));
		app.stdin.write("\r");
		await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
		expect(sequence).toBe(1);
		expect(app.frames.join("\n")).toContain("previous session's conversations");
		expect(calls[0].authorization).toBeNull();
	});
});
