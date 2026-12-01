import React, { act } from "react";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { render } from "ink-testing-library";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentCard } from "@a2a-js/sdk";
import { ChatApp } from "../src/app.js";
import { createAgentKey, createDefaultLocalAgentSource } from "../src/lib/agents/model.js";

const state = vi.hoisted(() => ({
	values: new Map<string, string>(),
	settings: {} as import("../src/lib/chatSettings.js").ChatSettings
}));
vi.mock("../src/lib/credentialStore.js", () => ({ defaultCredentialStore: {
	getAnonymousSession: async (key: string) => state.values.get(key),
	setAnonymousSession: async (key: string, value: string) => { state.values.set(key, value); }
} }));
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
vi.mock("../src/lib/sessionLogger.js", () => ({
	createChatSessionLogger: () => ({ logger: {
		chatSessionId: "test", logFilePath: "/test-only/log.jsonl",
		debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn(), flush: vi.fn()
	} })
}));

const UP = "\u001B[A";
const DOWN = "\u001B[B";
/** Shift+Enter in the kitty keyboard protocol, which inserts a newline. */
const SHIFT_ENTER = "\u001B[13;2u";
/** What the composer shows with an empty draft. */
const EMPTY = "› Send message";
const options = { agentId: "demo", headers: {}, pushNotifications: false, pushReceiver: "http://localhost:5000" };
const local = createDefaultLocalAgentSource();
const agentKey = createAgentKey(local.sourceKey, "demo");
let configHome: string;
let historyPath: string;
let app: ReturnType<typeof render> | undefined;

beforeEach(() => {
	configHome = mkdtempSync(path.join(os.tmpdir(), "aion-chat-history-"));
	historyPath = path.join(configHome, "aion", "chat-history.jsonl");
	vi.stubEnv("XDG_CONFIG_HOME", configHome);
	vi.stubEnv("AION_CHAT_HISTORY", "1");
	state.values.clear();
	const environment = { requestMode: "send-message" as const, responseMode: "message-output" as const, agentSources: {}, agents: {} };
	state.settings = { selectedEnvironment: "development", environments: {
		production: { ...environment }, staging: { ...environment }, development: {
			...environment, selectedAgentId: "demo", selectedAgentKey: agentKey
		}
	} };
	// A local agent answers every message; nothing leaves the test.
	vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (input, init) => {
		const request = new Request(input, init);
		const body = request.method === "POST" && request.headers.has("Content-Type") ? await request.json() : undefined;
		if (request.url === "http://localhost:8080/auth/anonymous-sessions") {
			return Response.json({ sessionId: "00000000-0000-4000-8000-000000000001", token: "secret-guest", expiresAt: new Date(Date.now() + 86400000).toISOString() });
		}
		if (!request.url.startsWith(local.url)) throw new Error("No network in this test.");
		if (request.url.endsWith("manifest.json")) return Response.json({ endpoints: { demo: "/agents/demo" } });
		if (request.url.endsWith("agent-card.json")) return Response.json(AgentCard.toJSON(AgentCard.fromJSON({
			name: "History Agent", description: "Input history fixture", version: "1",
			supportedInterfaces: [{ url: local.url + "/agents/demo/", protocolBinding: "JSONRPC", protocolVersion: "1.0" }],
			capabilities: { streaming: false, extensions: [] },
			defaultInputModes: ["text/plain"], defaultOutputModes: ["text/plain"], skills: []
		})));
		const message = { messageId: `reply-${body?.id}`, role: "ROLE_AGENT", contextId: body?.params.message.contextId ?? "ctx", parts: [{ text: "Controlled reply" }] };
		return Response.json({ jsonrpc: "2.0", id: body?.id, result: { message } });
	}));
});
afterEach(() => {
	app?.unmount();
	app = undefined;
	vi.unstubAllGlobals();
	vi.unstubAllEnvs();
	rmSync(configHome, { recursive: true, force: true });
});

function seedHistory(...entries: string[]): void {
	mkdirSync(path.dirname(historyPath), { recursive: true });
	writeFileSync(historyPath, entries.map((text) => `${JSON.stringify({ text })}\n`).join(""));
}

function recorded(): string[] {
	if (!existsSync(historyPath)) return [];
	return readFileSync(historyPath, "utf8").trim().split("\n").filter(Boolean).map((line) => JSON.parse(line).text);
}

async function start(): Promise<void> {
	app = render(<ChatApp options={options} />);
	await vi.waitFor(() => expect(app!.frames.join("\n")).toContain("Connected to"));
}

async function type(text: string): Promise<void> {
	await act(async () => { app!.stdin.write(text); });
	await vi.waitFor(() => expect(app!.lastFrame()).toContain(`› ${text}`));
}

async function press(key: string, expected: string): Promise<void> {
	await act(async () => { app!.stdin.write(key); });
	await vi.waitFor(() => expect(composerLine()).toBe(`› ${expected}`.trimEnd()));
}

async function send(text: string): Promise<void> {
	await type(text);
	await act(async () => { app!.stdin.write("\r"); });
	await vi.waitFor(() => expect(recorded()).toContain(text));
}

/** The composer's draft row as it is drawn: its prompt and the text after it. */
function composerLine(): string {
	const rows = app!.lastFrame()!.split("\n").filter((row) => row.trimStart().startsWith("›"));
	return rows.at(-1)!.trim();
}

describe("input history in the chat", () => {
	it("recalls earlier submissions with the up arrow and brings back the draft with the down arrow", async () => {
		seedHistory("first", "second");
		await start();
		await type("half-typed");

		await press(UP, "second");
		await press(UP, "first");
		await press(UP, "first");
		await press(DOWN, "second");
		await press(DOWN, "half-typed");
	});

	it("records what is sent, a command included, once when it is sent again at once", async () => {
		await start();

		await send("hello");
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("Controlled reply"));
		await send("/clear");
		await type("/clear");
		await act(async () => { app!.stdin.write("\r"); });
		await vi.waitFor(() => expect(composerLine()).toBe(EMPTY));
		await send("hello");

		expect(recorded()).toEqual(["hello", "/clear", "hello"]);
	});

	it("recalls a text sent again once, at the place it was last sent", async () => {
		await start();

		await send("help");
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("Controlled reply"));
		await send("stream");
		await send("help");
		await vi.waitFor(() => expect(composerLine()).toBe(EMPTY));

		await press(UP, "help");
		await press(UP, "stream");
		await press(UP, "stream");
	});

	it("records a command the menu runs by its name", async () => {
		await start();

		await type("/cl");
		await act(async () => { app!.stdin.write("\r"); });
		await vi.waitFor(() => expect(recorded()).toEqual(["/clear"]));
	});

	it("goes on browsing over a recalled command that opens the command menu", async () => {
		seedHistory("hello", "/clear");
		await start();

		await press(UP, "/clear");
		await press(UP, "hello");
		await press(DOWN, "/clear");
	});

	it("ends browsing when a recalled entry is edited, and keeps the edit as the draft", async () => {
		seedHistory("first", "second");
		await start();

		await press(UP, "second");
		await act(async () => { app!.stdin.write("!"); });
		await vi.waitFor(() => expect(composerLine()).toBe("› second!"));
		await press(UP, "second");
		await press(DOWN, "second!");
	});

	it("moves the cursor through a multi-line draft before it recalls the history", async () => {
		seedHistory("earlier");
		await start();
		await type("line one");
		await act(async () => { app!.stdin.write(SHIFT_ENTER); });
		await act(async () => { app!.stdin.write("line two"); });
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("\n  line two"));

		await act(async () => { app!.stdin.write(UP); });
		await act(async () => { app!.stdin.write("^"); });
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("line one^"));
		await press(UP, "earlier");
		await press(DOWN, "line one^");
	});

	it("keeps no history with AION_CHAT_HISTORY=0", async () => {
		vi.stubEnv("AION_CHAT_HISTORY", "0");
		seedHistory("earlier");
		await start();

		await act(async () => { app!.stdin.write(UP); });
		await type("hello");
		await act(async () => { app!.stdin.write("\r"); });
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("Controlled reply"));

		expect(composerLine()).toBe(EMPTY);
		expect(recorded()).toEqual(["earlier"]);
	});
});
