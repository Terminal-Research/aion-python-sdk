import React, { act } from "react";
import { render } from "ink-testing-library";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatApp } from "../src/app.js";
import { describeUnlistedSlashCommand } from "../src/lib/slashCommands.js";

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

describe("the line shown when no command matches", () => {
	it("is none while the menu lists commands, or the draft is no command", () => {
		expect(describeUnlistedSlashCommand("/", undefined)).toBeUndefined();
		expect(describeUnlistedSlashCommand("/cl", undefined)).toBeUndefined();
		expect(describeUnlistedSlashCommand("hello /cleass", undefined)).toBeUndefined();
	});

	it("says that a name is no command", () => {
		expect(describeUnlistedSlashCommand("/cleass", undefined)).toBe("No command /cleass. Esc clears it.");
		expect(describeUnlistedSlashCommand("  /deploy now", undefined)).toBe("No command /deploy. Esc clears it.");
	});

	it("says that a known command takes no arguments, and how /session is called", () => {
		expect(describeUnlistedSlashCommand("/clear now", undefined)).toBe("/clear takes no arguments.");
		expect(describeUnlistedSlashCommand("/Exit please", undefined)).toBe("/exit takes no arguments.");
		expect(describeUnlistedSlashCommand("/session again", undefined)).toBe(
			"Use /session retry <source-key> or /session new <source-key>."
		);
	});

	it("says that Enter runs a menu command given its arguments, or what is wrong with them", () => {
		expect(describeUnlistedSlashCommand("/workspace Terminal Research", "runnable")).toBe("Enter runs /workspace.");
		expect(describeUnlistedSlashCommand('/workspace "Terminal', { invalid: "Close the workspace name's quotation marks." }))
			.toBe("Close the workspace name's quotation marks.");
	});

	it("says nothing of a command kept out of the menu, and never that it is no command", () => {
		expect(describeUnlistedSlashCommand("/env", "runnable")).toBeUndefined();
		expect(describeUnlistedSlashCommand("/env staging", "runnable")).toBeUndefined();
		expect(describeUnlistedSlashCommand("/environment nowhere", { invalid: "Use /env <production|staging|development> [development-api-origin]." }))
			.toBeUndefined();
	});
});

describe("the hint in the chat", () => {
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

	async function type(text: string): Promise<void> {
		await act(async () => { app!.stdin.write(text); });
		await vi.waitFor(() => expect(app!.lastFrame()).toContain(`› ${text}`));
	}

	it("shows under the composer what Enter does with a command the menu does not list", async () => {
		app = render(<ChatApp options={{ agentId: "demo", headers: {}, pushNotifications: false, pushReceiver: "http://localhost:5000" }} />);
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("› "));

		await type("/cleass");
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("No command /cleass. Esc clears it."));

		await act(async () => { app!.stdin.write("\u001B"); });
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("› Send message"));
		await type("/workspace team");
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("Enter runs /workspace."));
	});

	it("shows nothing for a command kept out of the menu", async () => {
		app = render(<ChatApp options={{ agentId: "demo", headers: {}, pushNotifications: false, pushReceiver: "http://localhost:5000" }} />);
		await vi.waitFor(() => expect(app!.lastFrame()).toContain("› "));

		await type("/env staging");

		expect(app!.lastFrame()).not.toContain("Enter runs");
		expect(app!.lastFrame()).not.toContain("No command");
	});
});
