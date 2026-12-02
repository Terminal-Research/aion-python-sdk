import { describe, expect, it, vi } from "vitest";

import {
	parseArgs,
	parseCliArgs,
	parseRunArgs,
	printRunHelp
} from "../src/args.js";

describe("parseArgs", () => {
	it("requires explicit guest replacement in headless arguments", () => {
		expect(parseRunArgs(["--url", "http://localhost:8000", "--new-session", "hello"]).newSession).toBe(true);
		expect(parseRunArgs(["hello"]).newSession).toBeUndefined();
	});
	it("parses the core chat2 flags", () => {
		expect(
			parseArgs([
				"--url",
				"http://localhost:8000",
				"--agent-id",
				"demo-agent",
				"--token",
				"secret-token",
				"--header",
				"X-Test=one",
				"--push-notifications",
				"--push-receiver",
				"http://localhost:5050"
			])
		).toEqual({
			url: "http://localhost:8000",
			agentId: "demo-agent",
			token: "secret-token",
			headers: { "X-Test": "one" },
			pushNotifications: true,
			pushReceiver: "http://localhost:5050"
		});
	});

	it("leaves the A2A endpoint unset when no endpoint is provided", () => {
		expect(parseArgs([]).url).toBeUndefined();
	});

	it("selects help for the root command", () => {
		expect(parseCliArgs([])).toEqual({ kind: "help" });
		expect(parseCliArgs(["--help"])).toEqual({ kind: "help" });
	});

	it("opens chat with default or explicit options", () => {
		expect(parseCliArgs(["chat"])).toEqual({ kind: "chat", options: parseArgs([]) });
		expect(parseCliArgs(["chat", "--workspace=Team"])).toEqual({
			kind: "chat",
			options: parseArgs(["--workspace", "Team"])
		});
		const endpoint = ["--url", "http://localhost:8000"];
		expect(parseCliArgs(["chat", ...endpoint])).toEqual(parseCliArgs(endpoint));
	});

	it("parses login as a command", () => {
		expect(parseCliArgs(["login"])).toEqual({
			kind: "login"
		});
	});

	it("parses hidden environment commands", () => {
		expect(parseCliArgs(["environment", "development"])).toEqual({
			kind: "environment",
			environmentId: "development"
		});
		expect(parseCliArgs(["env", "staging"])).toEqual({
			kind: "environment",
			environmentId: "staging"
		});
	});

	it("parses headless run flags and message text", () => {
		expect(
			parseRunArgs([
				"--url",
				"http://localhost:8000",
				"--agent-id",
				"demo-agent",
				"--agent",
				"@team-agent",
				"--request-mode",
				"stream",
				"--response-mode",
				"a2a",
				"hello",
				"there"
			])
		).toEqual({
			url: "http://localhost:8000",
			agentId: "demo-agent",
			agentSelector: "@team-agent",
			token: undefined,
			headers: {},
			pushNotifications: false,
			pushReceiver: "http://localhost:5000",
			requestMode: "streaming-message",
			responseMode: "a2a-protocol",
			readMessageFromStdin: false,
			message: "hello there"
		});
	});

	it("parses run as a command", () => {
		expect(parseCliArgs(["run", "--agent", "team", "-"])).toEqual({
			kind: "run",
			options: {
				agentId: undefined,
				agentSelector: "team",
				token: undefined,
				headers: {},
				pushNotifications: false,
				pushReceiver: "http://localhost:5000",
				requestMode: "send-message",
				responseMode: "message-output",
				readMessageFromStdin: true
			}
		});
	});

	it("prints dedicated headless run help", () => {
		let output = "";
		const write = vi
			.spyOn(process.stdout, "write")
			.mockImplementation((chunk: string | Uint8Array) => {
				output += chunk.toString();
				return true;
			});

		try {
			printRunHelp();
		} finally {
			write.mockRestore();
		}

		expect(output).toContain("Usage:\n  aio run [options] [message]");
		expect(output).toContain("Agent selection:");
		expect(output).toContain("Streaming a2a mode writes JSONL events.");
	});
});

describe("workspace CLI arguments", () => {
	it("lists or switches the signed-in workspace by one name or UUID", () => {
		expect(parseCliArgs(["workspace"])).toEqual({ kind: "workspace" });
		for (const selector of ["Personal Workspace", "019ea602-925f-7d7d-b319-2f257e59b0fb"]) {
			expect(parseCliArgs(["workspace", selector])).toEqual({ kind: "workspace", selector });
		}
		expect(() => parseCliArgs(["workspace", " ", "extra"])).toThrow("Usage");
		expect(() => parseCliArgs(["workspace", "--bad"])).toThrow("Usage");
	});
	it("preserves names with spaces and messages after the terminator", () => {
		expect(parseArgs(["--workspace", "Terminal Research"]).workspace).toBe("Terminal Research");
		expect(parseRunArgs(["--env", "development", "https://dev.test", "--workspace", "Terminal Research", "--", "--env hello"])).toMatchObject({
			workspace: "Terminal Research", controlPlaneOrigin: "https://dev.test", message: "--env hello"
		});
		expect(parseCliArgs(["run", "--workspace=team-id", "hello"])).toMatchObject({ kind: "run", options: { workspace: "team-id" } });
	});
	it.each([parseArgs, parseRunArgs])("rejects empty names and direct endpoint conflicts", (parse) => {
		expect(() => parse(["--workspace", " "])).toThrow("name or ID");
		expect(() => parse(["--workspace", "Team", "--url", "http://localhost:8000"])).toThrow("cannot be combined");
	});
});
