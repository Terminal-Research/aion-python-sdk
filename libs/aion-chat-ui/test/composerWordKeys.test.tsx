import React, { act } from "react";
import { render } from "ink-testing-library";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatApp } from "../src/app.js";

const state = vi.hoisted(() => ({
	settings: {} as import("../src/lib/chatSettings.js").ChatSettings
}));
vi.mock("../src/lib/credentialStore.js", () => ({ defaultCredentialStore: {
	getAnonymousSession: async () => undefined, setAnonymousSession: async () => undefined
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

// What terminals send for the keys, Alt as Meta: Esc before the key.
const ALT_BACKSPACE = "\u001B\u007F";
const CTRL_W = "\u0017";
const ALT_D = "\u001Bd";
const ALT_B = "\u001Bb";
const ALT_F = "\u001Bf";
const ALT_LEFT = "\u001B[1;3D";
const ALT_RIGHT = "\u001B[1;3C";

let app: ReturnType<typeof render> | undefined;

beforeEach(() => {
	const environment = { requestMode: "send-message" as const, responseMode: "message-output" as const, agentSources: {}, agents: {} };
	state.settings = { selectedEnvironment: "development", environments: {
		production: { ...environment }, staging: { ...environment }, development: { ...environment }
	} };
	// Nothing leaves the test, and the composer works without an agent.
	vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("No network in this test."); }));
});
afterEach(() => {
	app?.unmount();
	app = undefined;
	vi.unstubAllGlobals();
});

async function start(text: string): Promise<void> {
	app = render(<ChatApp options={{ agentId: "demo", headers: {}, pushNotifications: false, pushReceiver: "http://localhost:5000" }} />);
	await vi.waitFor(() => expect(app!.lastFrame()).toContain("› "));
	await act(async () => { app!.stdin.write(text); });
	await vi.waitFor(() => expect(composerLine()).toBe(`› ${text}`.trimEnd()));
}

/** Press keys, then type a marker where the cursor is, and expect the draft. */
async function press(keys: string, expected: string): Promise<void> {
	await act(async () => { app!.stdin.write(keys); });
	await act(async () => { app!.stdin.write("|"); });
	await vi.waitFor(() => expect(composerLine()).toBe(`› ${expected}`.trimEnd()));
	await act(async () => { app!.stdin.write("\u007F"); });
}

function composerLine(): string {
	const rows = app!.lastFrame()!.split("\n").filter((row) => row.trimStart().startsWith("›"));
	return rows.at(-1)!.trim();
}

describe("the word keys of the composer", () => {
	it("deletes the word before the cursor with Alt+Backspace, and back to the previous space with Ctrl+W", async () => {
		await start("deploy to https://dev.example.test");

		await press(ALT_BACKSPACE, "deploy to https://dev.example.|");
		await press(CTRL_W, "deploy to |");
	});

	it("deletes the word after the cursor with Alt+D", async () => {
		await start("hello big world");

		await press(ALT_B + ALT_B + ALT_D, "hello | world");
	});

	it("moves by word with Alt+B and Alt+F, and with Alt+Left and Alt+Right", async () => {
		await start("one two three");

		await press(ALT_B, "one two |three");
		await press(ALT_LEFT, "one |two three");
		await press(ALT_F, "one two| three");
		await press(ALT_RIGHT, "one two three|");
	});
});
