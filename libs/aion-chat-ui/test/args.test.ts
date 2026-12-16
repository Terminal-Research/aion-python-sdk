import { describe, expect, it, vi } from "vitest";

import {
	parseArgs,
	parseCliArgs,
	parseRunArgs,
	printRunHelp
} from "../src/args.js";
import { runFiles } from "../src/files.js";
import { runSkills } from "../src/skills/commands.js";

describe("parseArgs", () => {
	it("collects repeated --file paths of the run command in order", () => {
		expect(parseRunArgs(["--file", "./app.py", "--file", "notes.md", "Why does it fail?"])).toMatchObject({
			files: ["./app.py", "notes.md"],
			message: "Why does it fail?"
		});
		expect(parseRunArgs(["hello"]).files).toBeUndefined();
		expect(parseCliArgs(["run", "--file", "./app.py", "hello"])).toMatchObject({
			kind: "run",
			options: { files: ["./app.py"], message: "hello" }
		});
	});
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
		expect(parseCliArgs(["-h"])).toEqual({ kind: "help" });
		expect(parseCliArgs(["help"])).toEqual({ kind: "help" });
	});

	it.each(["-h", "--help"])("selects help with %s in every command", (flag) => {
		for (const command of ["chat", "login", "workspace", "env"]) {
			expect(parseCliArgs([command, flag])).toEqual({ kind: "help" });
		}
		expect(parseCliArgs(["run", flag])).toEqual({ kind: "help", command: "run" });
		expect(parseCliArgs(["run", "--agent", "@team-agent", flag, "hello"])).toEqual({ kind: "help", command: "run" });
		expect(parseCliArgs(["chat", "--url", "http://localhost:8000", flag])).toEqual({ kind: "help" });
		// `files` and `skills` take their arguments as they are and answer the flag themselves.
		expect(parseCliArgs(["files", flag])).toEqual({ kind: "files", args: [flag] });
		expect(parseCliArgs(["skills", flag])).toEqual({ kind: "skills", args: [flag] });
		expect(parseCliArgs(["skills", "install", flag])).toEqual({ kind: "skills", args: ["install", flag] });
	});

	it("sends the word help and anything after -- to the agent as the run message", () => {
		expect(parseCliArgs(["run", "help"])).toMatchObject({ kind: "run", options: { message: "help" } });
		expect(parseCliArgs(["run", "--", "-h"])).toMatchObject({ kind: "run", options: { message: "-h" } });
		expect(parseCliArgs(["run", "--", "--help"])).toMatchObject({ kind: "run", options: { message: "--help" } });
	});

	it("selects the version for the root, chat and run commands", () => {
		for (const argv of [["--version"], ["chat", "--version"], ["run", "--version"]]) {
			expect(parseCliArgs(argv)).toEqual({ kind: "version" });
		}
	});

	it("parses without writing or exiting", () => {
		const write = vi.spyOn(process.stdout, "write").mockImplementation(() => true);
		const exit = vi.spyOn(process, "exit").mockImplementation((() => undefined) as never);
		try {
			for (const argv of [["-h"], ["run", "--help"], ["--version"], ["login", "-h"]]) {
				parseCliArgs(argv);
			}
			expect(write).not.toHaveBeenCalled();
			expect(exit).not.toHaveBeenCalled();
		} finally {
			write.mockRestore();
			exit.mockRestore();
		}
	});

	it("opens chat with default or explicit options", () => {
		expect(parseCliArgs(["chat"])).toEqual({ kind: "chat", options: parseArgs([]) });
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
		expect(output).toContain("a2a mode writes one A2A StreamResponse JSON line per event.");
	});
});

describe("workspace CLI arguments", () => {
	it("lists or switches the signed-in workspace by one name or UUID", () => {
		expect(parseCliArgs(["workspace"])).toEqual({ kind: "workspace" });
		for (const selector of ["Personal Workspace", "019ea602-925f-7d7d-b319-2f257e59b0fb"]) {
			expect(parseCliArgs(["workspace", selector])).toEqual({ kind: "workspace", selector });
		}
		expect(() => parseCliArgs(["workspace", " ", "extra"])).toThrow('aio workspace takes one name or UUID. Quote a name that contains spaces:\n\n  aio workspace "My Workspace"');
		expect(() => parseCliArgs(["workspace", "--bad"])).toThrow('aio workspace takes one name or UUID. Quote a name that contains spaces:\n\n  aio workspace "My Workspace"');
	});
	it("treats option-like text after the run terminator as a message", () => {
		expect(parseCliArgs(["run", "--", "--workspace", "Team"])).toMatchObject({
			kind: "run", options: { message: "--workspace Team" }
		});
	});
	it.each(["chat", "run"])("rejects per-command workspace overrides on %s", (command) => {
		expect(() => parseCliArgs([command, "--workspace", "Team"])).toThrow("Unknown argument");
		expect(() => parseCliArgs([command, "--workspace=Team"])).toThrow("Unknown argument");
	});
});

describe("help of the commands that parse their own arguments", () => {
	it.each([["-h"], ["--help"], ["install", "-h"], ["update", "--help"], []])("prints the skills help for %j", async (...argv) => {
		const log = vi.spyOn(console, "log").mockImplementation(() => undefined);
		try {
			await runSkills(argv);
			expect(log).toHaveBeenCalledTimes(1);
			expect(String(log.mock.calls[0][0])).toContain("skills install <catalog-id-or-name> [options]");
		} finally {
			log.mockRestore();
		}
	});

	it.each([["-h"], ["--help"], ["upload", "-h"], []])("returns the files help for %j", async (...argv) => {
		expect(await runFiles(argv)).toContain("files upload PATH [options]");
	});
});
