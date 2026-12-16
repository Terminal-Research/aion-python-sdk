import { describe, expect, it, vi } from "vitest";

import {
	parseArgs,
	parseCliArgs,
	parseRunArgs,
	printRunHelp
} from "../src/args.js";
import { runFiles } from "../src/files.js";
import { CliUsageError, readArguments, usageError } from "../src/lib/usageError.js";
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
		expect(() => parseCliArgs(["workspace", "Team", "extra"])).toThrow(CliUsageError);
		expect(() => parseCliArgs(["workspace", "--bad"])).toThrow("Unknown argument '--bad'. See the usage with:\n\n  aio workspace --help");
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

describe("a wrong command line", () => {
	const PYTHON_LAUNCHER = "AION_CHAT_CREDENTIAL_HELPER";

	function usageMessage(argv: string[]): string {
		try {
			parseCliArgs(argv);
		} catch (error) {
			expect(error).toBeInstanceOf(CliUsageError);
			return (error as Error).message;
		}
		throw new Error(`${JSON.stringify(argv)} was accepted`);
	}

	it.each([
		[["run", "--bogus"], "Unknown argument '--bogus'", "aio run --help"],
		[["run", "--url"], "Missing value for --url", "aio run --help"],
		[["run", "--agent", "--url", "http://localhost:8000"], "Missing value for --agent", "aio run --help"],
		[["run", "--response-mode", "json", "hi"], "Invalid --response-mode value, expected message or a2a", "aio run --help"],
		[["run", "--request-mode", "batch", "hi"], "Invalid --request-mode value, expected send-message or streaming-message", "aio run --help"],
		[["run", "--header", "novalue", "hi"], "Invalid --header value 'novalue', expected key=value", "aio run --help"],
		[["run", "--env", "moon", "hi"], "Unknown environment 'moon'", "aio run --help"],
		[["run", "--env", "production", "http://localhost:8081", "hi"], "A custom API origin is only supported for development", "aio run --help"],
		[["chat", "--bogus"], "Unknown argument '--bogus'", "aio chat --help"],
		[["chat", "help"], "Unknown argument 'help'", "aio chat --help"],
		[["chat", "--token"], "Missing value for --token", "aio chat --help"],
		[["--bogus"], "Unknown argument '--bogus'", "aio --help"],
		[["bogus"], "Unknown argument 'bogus'", "aio --help"],
		[["login", "extra"], "aio login takes no arguments", "aio login --help"],
		[["login", "--env", "staging"], "aio login takes no arguments", "aio login --help"],
		[["workspace", "--bogus"], "Unknown argument '--bogus'", "aio workspace --help"],
		[["env"], "Expected an environment and optional development API origin: production, staging, development", "aio --help"],
		[["env", "moon"], "Unknown environment 'moon', expected one of production, staging, development", "aio --help"]
	])("reports %j as a usage error that names the command's help", (argv, reason, help) => {
		expect(usageMessage(argv)).toBe(`${reason}. See the usage with:\n\n  ${help}`);
	});

	it("names the commands as the Python launcher spells them", () => {
		process.env[PYTHON_LAUNCHER] = "[\"python\"]";
		try {
			expect(usageMessage(["run", "--bogus"])).toBe("Unknown argument '--bogus'. See the usage with:\n\n  aion chat run --help");
			expect(usageMessage(["chat", "--bogus"])).toBe("Unknown argument '--bogus'. See the usage with:\n\n  aion chat --help");
			expect(usageMessage(["login", "extra"])).toBe("aion chat login takes no arguments. See the usage with:\n\n  aion chat login --help");
			expect(usageMessage(["workspace", "--bogus"])).toBe("Unknown argument '--bogus'. See the usage with:\n\n  aion workspace --help");
			expect(usageMessage(["workspace", "a", "b"])).toBe('aion workspace takes one name or UUID. Quote a name that contains spaces:\n\n  aion workspace "My Workspace"');
		} finally {
			delete process.env[PYTHON_LAUNCHER];
		}
	});

	it("keeps a usage error that already ends with its own command", () => {
		const own = new CliUsageError("Quote the name:\n\n  aio workspace \"My Workspace\"");
		expect(() => readArguments("aio --help", () => { throw own; })).toThrow(own);
		expect(usageError("Unknown argument '-x'.", "aio --help").message).toBe("Unknown argument '-x'. See the usage with:\n\n  aio --help");
	});

	it.each([
		[["bogus"], "aio files has one action. Upload a file with:\n\n  aio files upload PATH"],
		[["upload"], "Supply one local file: aio files upload PATH. See the usage with:\n\n  aio files upload --help"],
		[["upload", "a.txt", "b.txt"], "Supply one local file: aio files upload PATH. See the usage with:\n\n  aio files upload --help"],
		[["upload", "a.txt", "--ttl", "soon"], "--ttl requires a positive duration such as 24h or 7d. See the usage with:\n\n  aio files upload --help"],
		[["upload", "a.txt", "--replace", "not-a-uuid"], "--replace requires a file UUID. See the usage with:\n\n  aio files upload --help"],
		[["upload", "a.txt", "--media-type", "json"], "--media-type requires a MIME type such as application/json. See the usage with:\n\n  aio files upload --help"]
	])("reports files %j as a usage error before it reads the file", async (argv, message) => {
		const failure = await runFiles(argv).catch((error: unknown) => error);
		expect(failure).toBeInstanceOf(CliUsageError);
		expect((failure as Error).message).toBe(message);
	});

	it("reports an option the files parser does not know as a usage error", async () => {
		const failure = await runFiles(["upload", "a.txt", "--bogus"]).catch((error: unknown) => error);
		expect(failure).toBeInstanceOf(CliUsageError);
		expect((failure as Error).message).toMatch(/^Unknown option '--bogus'/);
		expect((failure as Error).message).toMatch(/\. See the usage with:\n\n  aio files upload --help$/);
	});

	it("leaves a file that does not exist a failure of the command, not of its arguments", async () => {
		const failure = await runFiles(["upload", "/nonexistent/aion-usage-test.txt"]).catch((error: unknown) => error);
		expect(failure).toBeInstanceOf(Error);
		expect(failure).not.toBeInstanceOf(CliUsageError);
	});

	it.each([
		[["bogus"], "Choose skills install or skills update. See the usage with:\n\n  aio skills --help"],
		[["install"], "aio skills install needs a skill name or ID. See the usage with:\n\n  aio skills --help"],
		[["install", "one", "two"], "aio skills install takes one skill name or ID. See the usage with:\n\n  aio skills --help"],
		[["update", "one", "two"], "aio skills update takes one skill name or ID. See the usage with:\n\n  aio skills --help"],
		[["install", " "], "The skill name or ID cannot be blank. See the usage with:\n\n  aio skills --help"],
		[["install", "one", "--release", "latest"], "--release requires install and a release UUID. See the usage with:\n\n  aio skills --help"],
		[["install", "one", "--agent", "emacs"], "Unknown host 'emacs'. Choose codex, claude-code, deepagents, antigravity. See the usage with:\n\n  aio skills --help"]
	])("reports skills %j as a usage error before it reaches the catalog", async (argv, message) => {
		const failure = await runSkills(argv).catch((error: unknown) => error);
		expect(failure).toBeInstanceOf(CliUsageError);
		expect((failure as Error).message).toBe(message);
	});

	it("reports an option the skills parser does not know as a usage error", async () => {
		const failure = await runSkills(["install", "one", "--bogus"]).catch((error: unknown) => error);
		expect(failure).toBeInstanceOf(CliUsageError);
		expect((failure as Error).message).toMatch(/^Unknown option '--bogus'/);
	});
});
