import {
	type AionEnvironmentId,
	AION_ENVIRONMENT_IDS,
	isAionEnvironmentId,
	getControlPlaneApiBaseUrl
} from "./lib/environment.js";
import { formatHint, shellCommand } from "./lib/hints.js";
import { CliUsageError, readArguments } from "./lib/usageError.js";
import {
	type RequestMode,
	type ResponseMode
} from "./lib/slashCommands.js";
import { getPackageInfo } from "./packageInfo.js";

export interface ChatCliOptions {
	environmentId?: AionEnvironmentId;
	controlPlaneOrigin?: string;
	newSession?: boolean;
	url?: string;
	agentId?: string;
	token?: string;
	headers: Record<string, string>;
	pushNotifications: boolean;
	pushReceiver: string;
}

export interface HeadlessRunOptions extends ChatCliOptions {
	agentSelector?: string;
	requestMode: RequestMode;
	responseMode: ResponseMode;
	message?: string;
	readMessageFromStdin: boolean;
	/** Files to attach after the message text, in the order given with `--file`. */
	files?: string[];
}

export type CliCommand =
	/** Print a help text: the one of `command` when it has its own, the general one otherwise. */
	| { kind: "help"; command?: "run" }
	| { kind: "version" }
	| { kind: "files"; args: string[] }
	| { kind: "skills"; args: string[] }
	| { kind: "workspace"; selector?: string }
	| {
			kind: "chat";
			options: ChatCliOptions;
	  }
	| {
			kind: "run";
			options: HeadlessRunOptions;
	  }
	| {
			kind: "login";
	  }
	| {
			kind: "environment";
			environmentId: AionEnvironmentId;
			controlPlaneOrigin?: string;
	  };

const HELP_TEXT = `
Usage:
  aio chat [options]
  aio run [options] [message]
  aio login
  aio workspace [name-or-uuid]  List workspaces or switch your login
  aio files upload PATH [options]
  aio skills install <skill> [options]
  aio skills update [skill] [options]
  aion-chat [options]
  aion-chat run [options] [message]

Options:
      --env <environment> [origin]  production, staging, or development; saves selection
                                   Optional HTTP(S) API origin for development only
  -u, --url, --host <endpoint>   Agent or proxy URL to connect to
      --agent-id <agent-id>      Agent identifier for proxy-aware routing
      --token <token>            Bearer token for the explicit --url endpoint
      --header <key=value>       Repeatable custom HTTP header for the explicit --url endpoint
      --push-notifications       Enable the local push notification receiver
      --push-receiver <url>      Push notification receiver URL
  -h, --help                     Show this help text
      --version                  Print the package version

Composer controls:
  Enter          Send message or select the active menu item
  Shift+Enter    Insert newline
  Arrow keys     Move the cursor or navigate an open menu
  Up/Down        Recall what you sent before, from the first or last row of the draft
  Alt+Left/Right Move by word (Alt+B/Alt+F as well)
  Alt+Backspace  Delete the word before the cursor
  Ctrl+W         Delete back to the previous space
  Alt+D          Delete the word after the cursor
  Home/End       Move to the start/end of the current composer row
  @              Open the agent picker
  /              Open the slash command picker
  Esc            Dismiss the active menu or clear the draft
  Ctrl+C         Clear the draft or exit when empty
`.trim();

const RUN_HELP_TEXT = `
Usage:
  aio run [options] [message]
  aion-chat run [options] [message]

Send one non-interactive message to an Aion agent without opening the terminal UI.

Message input:
  Pass the message as positional text, pass "-" to read stdin, or pipe stdin with no
  positional message.

Files:
      --file <path>              Repeatable. Attach a text file of up to 512 KB to the message
  A path in the message is sent as text. Write #<path> to attach that file instead, as
  in "Why does #./app.py fail?". A file that cannot be attached stops the run.

Agent selection:
      --agent <selector>         Discovered agent handle, display id, identity id, or agent key
      --agent-id <agent-id>      Agent identifier for proxy-aware routing with --url
  -u, --url, --host <endpoint>   Explicit A2A endpoint or proxy URL

Authentication:
      --env <environment> [origin]  production, staging, or development; saves selection
                                   Optional HTTP(S) API origin for development only
      --new-session              Replace guest identity for --url; prior history becomes inaccessible
      --token <token>            Bearer token for the explicit --url endpoint
      --header <key=value>       Repeatable custom HTTP header for the explicit --url endpoint

Modes:
      --request-mode <mode>      send-message or streaming-message (default: send-message)
      --response-mode <mode>     message or a2a (default: message)

Push notifications:
      --push-notifications       Include local push notification configuration
      --push-receiver <url>      Push notification receiver URL

Help:
  -h, --help                     Show this help text

Output:
  message mode writes rendered agent output to stdout and diagnostics to stderr.
  a2a mode writes the A2A SendMessageResponse JSON to stdout, one line; streaming
  a2a mode writes one A2A StreamResponse JSON line per event.
  If streaming is requested but unsupported, aio falls back to send-message and
  writes a notice to stderr.

Exit codes:
  0  The task completed, or the agent answered with a message
  1  The task failed, was rejected or canceled, or ended before a final state, as when
     the connection breaks; message mode names the task and its state on stderr.
     Also when aio cannot run, as when it cannot reach the agent
  2  Wrong arguments
  3  The task waits for an answer or a sign-in (input-required, auth-required)

Examples:
  aio run --agent @team-agent "Summarize the latest status"
  aio run --env development http://localhost:8081 --agent @team-agent "Hello"
  cat prompt.txt | aio run --agent @team-agent -
  aio run --url http://localhost:8000 --agent-id demo-agent "Hello"
  aio run --agent @team-agent --request-mode streaming-message "Hello"
  aio run --agent @team-agent --response-mode a2a "Hello"
`.trim();

const REQUEST_MODE_ALIASES: Record<string, RequestMode> = {
	"send-message": "send-message",
	send: "send-message",
	message: "send-message",
	"streaming-message": "streaming-message",
	streaming: "streaming-message",
	stream: "streaming-message"
};

const RESPONSE_MODE_ALIASES: Record<string, ResponseMode> = {
	message: "message-output",
	"message-output": "message-output",
	a2a: "a2a-protocol",
	"a2a-protocol": "a2a-protocol"
};

function requireValue(argv: string[], index: number, option: string): string {
	const value = argv[index + 1];
	if (!value || value.startsWith("-")) {
		throw new Error(`Missing value for ${option}`);
	}

	return value;
}

function parseHeader(rawHeader: string): [string, string] {
	const separator = rawHeader.indexOf("=");
	if (separator <= 0) {
		throw new Error(`Invalid --header value '${rawHeader}', expected key=value`);
	}

	return [rawHeader.slice(0, separator), rawHeader.slice(separator + 1)];
}

function parseRequestMode(value: string): RequestMode {
	const mode = REQUEST_MODE_ALIASES[value];
	if (!mode) {
		throw new Error(
			"Invalid --request-mode value, expected send-message or streaming-message"
		);
	}
	return mode;
}

function parseResponseMode(value: string): ResponseMode {
	const mode = RESPONSE_MODE_ALIASES[value];
	if (!mode) {
		throw new Error("Invalid --response-mode value, expected message or a2a");
	}
	return mode;
}

export function printVersion(): void {
	process.stdout.write(`${getPackageInfo().version}\n`);
}

export function printHelp(): void {
	process.stdout.write(`${HELP_TEXT}\n`);
}

export function printRunHelp(): void {
	process.stdout.write(`${RUN_HELP_TEXT}\n`);
}

function parseEnvironmentCommand(argv: string[]): CliCommand | undefined {
	const [command, environmentId, controlPlaneOrigin, extra] = argv;
	if (command !== "environment" && command !== "env") {
		return undefined;
	}
	if (!environmentId || extra) {
		throw new Error(
			`Expected an environment and optional development API origin: ${AION_ENVIRONMENT_IDS.join(", ")}`
		);
	}
	if (!isAionEnvironmentId(environmentId)) {
		throw new Error(
			`Unknown environment '${environmentId}', expected one of ${AION_ENVIRONMENT_IDS.join(", ")}`
		);
	}

	return {
		kind: "environment",
		environmentId,
		...(controlPlaneOrigin !== undefined ? { controlPlaneOrigin: getControlPlaneApiBaseUrl(environmentId, controlPlaneOrigin) } : {})
	};
}

function readEnvironmentFlag(argv: string[], index: number): {
	environmentId: AionEnvironmentId; controlPlaneOrigin?: string; consumed: number
} {
	const environmentId = requireValue(argv, index, "--env");
	if (!isAionEnvironmentId(environmentId)) throw new Error(`Unknown environment '${environmentId}'.`);
	const candidate = argv[index + 2];
	const hasOrigin = !!candidate && /^[a-z][a-z0-9+.-]*:\/\//i.test(candidate);
	return { environmentId, consumed: hasOrigin ? 2 : 1,
		...(hasOrigin ? { controlPlaneOrigin: getControlPlaneApiBaseUrl(environmentId, candidate) } : {}) };
}

/** Options that take the next argument as their value. */
const VALUE_OPTIONS = [
	"--url", "--host", "-u", "--agent-id", "--agent", "--token", "--header", "--push-receiver",
	"--request-mode", "--response-mode", "--file", "--env"
];

function isHelpFlag(arg: string): boolean {
	return arg === "--help" || arg === "-h";
}

/**
 * The first request for help or for the version among the arguments of `chat` or `run`.
 *
 * An option's value and everything after `--` are not flags: `aio run -- -h` sends `-h`
 * to the agent, and so does the word `help` anywhere in a message.
 */
function requestedInfo(argv: string[]): "help" | "version" | undefined {
	for (let index = 0; index < argv.length; index += 1) {
		const arg = argv[index];
		if (arg === "--") return undefined;
		if (isHelpFlag(arg)) return "help";
		if (arg === "--version") return "version";
		if (VALUE_OPTIONS.includes(arg)) index += 1;
	}
	return undefined;
}

/** Parses the options of `aio chat`; help and version flags are `parseCliArgs`'s to find. */
export function parseArgs(argv: string[]): ChatCliOptions {
	let environment: Pick<ChatCliOptions, "environmentId" | "controlPlaneOrigin"> = {};
	let url: string | undefined;
	let agentId: string | undefined;
	let token: string | undefined;
	let pushNotifications = false;
	let pushReceiver = "http://localhost:5000";
	const headers: Record<string, string> = {};

	for (let index = 0; index < argv.length; index += 1) {
		const arg = argv[index];
		switch (arg) {
			case "--env": {
				const { consumed, ...selection } = readEnvironmentFlag(argv, index);
				environment = selection;
				index += consumed;
				break;
			}
			case "--url":
			case "--host":
			case "-u":
				url = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--agent-id":
				agentId = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--token":
				token = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--header": {
				const headerValue = requireValue(argv, index, arg);
				const [key, value] = parseHeader(headerValue);
				headers[key] = value;
				index += 1;
				break;
			}
			case "--push-notifications":
				pushNotifications = true;
				break;
			case "--no-push-notifications":
				pushNotifications = false;
				break;
			case "--push-receiver":
				pushReceiver = requireValue(argv, index, arg);
				index += 1;
				break;
			default:
				throw new Error(`Unknown argument '${arg}'`);
		}
	}

	return {
		...environment,
		...(url ? { url } : {}),
		agentId,
		token,
		headers,
		pushNotifications,
		pushReceiver
	};
}

/** Parses the options and the message of `aio run`; help and version flags are `parseCliArgs`'s to find. */
export function parseRunArgs(argv: string[]): HeadlessRunOptions {
	let newSession = false;
	let environment: Pick<ChatCliOptions, "environmentId" | "controlPlaneOrigin"> = {};
	let url: string | undefined;
	let agentId: string | undefined;
	let agentSelector: string | undefined;
	let token: string | undefined;
	let pushNotifications = false;
	let pushReceiver = "http://localhost:5000";
	let requestMode: RequestMode = "send-message";
	let responseMode: ResponseMode = "message-output";
	let readMessageFromStdin = false;
	const headers: Record<string, string> = {};
	const messageArgs: string[] = [];
	const files: string[] = [];

	for (let index = 0; index < argv.length; index += 1) {
		const arg = argv[index];
		switch (arg) {
			case "--env": {
				const { consumed, ...selection } = readEnvironmentFlag(argv, index);
				environment = selection;
				index += consumed;
				break;
			}
			case "--url":
			case "--host":
			case "-u":
				url = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--agent-id":
				agentId = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--agent":
				agentSelector = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--new-session":
				newSession = true;
				break;
			case "--token":
				token = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--header": {
				const headerValue = requireValue(argv, index, arg);
				const [key, value] = parseHeader(headerValue);
				headers[key] = value;
				index += 1;
				break;
			}
			case "--push-notifications":
				pushNotifications = true;
				break;
			case "--no-push-notifications":
				pushNotifications = false;
				break;
			case "--push-receiver":
				pushReceiver = requireValue(argv, index, arg);
				index += 1;
				break;
			case "--request-mode":
				requestMode = parseRequestMode(requireValue(argv, index, arg));
				index += 1;
				break;
			case "--response-mode":
				responseMode = parseResponseMode(requireValue(argv, index, arg));
				index += 1;
				break;
			case "--file":
				files.push(requireValue(argv, index, arg));
				index += 1;
				break;
			case "--":
				messageArgs.push(...argv.slice(index + 1));
				index = argv.length;
				break;
			case "-":
				readMessageFromStdin = true;
				break;
			default:
				if (arg.startsWith("-")) {
					throw new Error(`Unknown argument '${arg}'`);
				}
				messageArgs.push(arg);
		}
	}

	return {
		...environment,
		...(url ? { url } : {}),
		agentId,
		agentSelector,
		...(newSession ? { newSession: true } : {}),
		token,
		headers,
		pushNotifications,
		pushReceiver,
		requestMode,
		responseMode,
		readMessageFromStdin,
		...(files.length > 0 ? { files } : {}),
		...(messageArgs.length > 0 ? { message: messageArgs.join(" ") } : {})
	};
}

/**
 * The command that prints the usage of the command `argv` starts with, spelled as the
 * user launched the CLI: `aio ...` from npm, `aion ...` from the Python package.
 */
function helpCommandFor(argv: string[]): string {
	switch (argv[0]) {
		case "run":
			return shellCommand("aio run --help", "aion chat run --help");
		case "login":
			return shellCommand("aio login --help", "aion chat login --help");
		case "workspace":
			return shellCommand("aio workspace --help", "aion workspace --help");
		case "chat":
			return shellCommand("aio chat --help", "aion chat --help");
		default:
			return shellCommand("aio --help", "aion chat --help");
	}
}

/**
 * Turns the command line into the command to run.
 *
 * `-h` and `--help` ask for help in every command, and `aio help` for the general help;
 * the caller prints it, so parsing never writes or exits. `files` and `skills` take their
 * arguments as they are and answer their own help flags.
 *
 * Parsing reads nothing but `argv`, so whatever it rejects is a wrong command line: it
 * throws a `CliUsageError` whose message ends with the command that prints the usage.
 */
export function parseCliArgs(argv: string[]): CliCommand {
	return readArguments(helpCommandFor(argv), () => parseCommand(argv));
}

function parseCommand(argv: string[]): CliCommand {
	if (argv[0] === "files") return { kind: "files", args: argv.slice(1) };
	if (argv[0] === "skills") return { kind: "skills", args: argv.slice(1) };
	if (argv.length === 0 || argv[0] === "help") {
		return { kind: "help" };
	}
	if (argv[0] === "workspace") {
		if (argv.length === 1) return { kind: "workspace" };
		if (argv.slice(1).some(isHelpFlag)) return { kind: "help" };
		const selector = argv[1].trim();
		if (argv.length === 2 && selector.startsWith("-")) {
			throw new Error(`Unknown argument '${selector}'`);
		}
		if (argv.length !== 2 || !selector) {
			const workspace = shellCommand("aio workspace", "aion workspace");
			throw new CliUsageError(formatHint(`${workspace} takes one name or UUID. Quote a name that contains spaces`, [`${workspace} "My Workspace"`]));
		}
		return { kind: "workspace", selector };
	}

	const normalized: string[] = [];
	for (let index = 0; index < argv.length; index++) {
		const arg = argv[index];
		if (arg === "--") { normalized.push(...argv.slice(index)); break; }
		if (arg.startsWith("--env=")) normalized.push("--env", arg.slice(6));
		else {
			normalized.push(arg);
			if (VALUE_OPTIONS.includes(arg) && index + 1 < argv.length) {
				normalized.push(argv[++index]);
			}
		}
	}
	argv = normalized;
	if (argv[0] === "run") {
		const runArgs = argv.slice(1);
		const info = requestedInfo(runArgs);
		if (info === "help") return { kind: "help", command: "run" };
		if (info === "version") return { kind: "version" };
		return {
			kind: "run",
			options: parseRunArgs(runArgs)
		};
	}

	if (argv[0] === "login") {
		if (argv.slice(1).some(isHelpFlag)) return { kind: "help" };
		if (argv.length > 1) {
			throw new Error(`${shellCommand("aio login", "aion chat login")} takes no arguments`);
		}
		return { kind: "login" };
	}

	if ((argv[0] === "environment" || argv[0] === "env") && argv.slice(1).some(isHelpFlag)) {
		return { kind: "help" };
	}
	const environmentCommand = parseEnvironmentCommand(argv);
	if (environmentCommand) {
		return environmentCommand;
	}

	const chatArgs = argv[0] === "chat" ? argv.slice(1) : argv;
	const info = requestedInfo(chatArgs);
	if (info) return { kind: info };
	return {
		kind: "chat",
		options: parseArgs(chatArgs)
	};
}
