import { AION_CHAT_CREDENTIAL_HELPER_ENV } from "./credentialHelperEnv.js";

/**
 * Where this process shows its messages: a one-shot command prints them in the
 * terminal, the chat UI shows them in its transcript.
 *
 * A hint names the command that fixes the problem, and that command depends on
 * where the reader is: `aio login` in a shell, `/login` inside the chat. The
 * process sets the place once, before it can fail; messages built afterwards
 * name the matching command.
 */
export type HintPlace = "terminal" | "chat";

let currentPlace: HintPlace = "terminal";

export function setHintPlace(place: HintPlace): void {
	currentPlace = place;
}

export function hintPlace(): HintPlace {
	return currentPlace;
}

/**
 * A message that ends with the commands to run, each on its own indented line.
 *
 * `reason` is one or more sentences without the final punctuation; the colon
 * that introduces the commands is added here. `note` is an optional paragraph
 * after them.
 */
export function formatHint(reason: string, commands: string[], note?: string): string {
	const lines = [`${reason}:`, "", ...commands.map((command) => `  ${command}`)];
	if (note) lines.push("", note);
	return lines.join("\n");
}

/**
 * The first part of a hint, as one sentence: for a list of statuses or any
 * other single line, where the hint itself has been shown on its own.
 */
export function hintSummary(message: string): string {
	const end = message.indexOf(":\n\n");
	return end === -1 ? message : `${message.slice(0, end)}.`;
}

/**
 * The shell command, as the launcher that started this process spells it.
 *
 * The Python package starts the CLI with its credential helper; its commands
 * are `aion …`, the npm package's are `aio …`.
 */
export function shellCommand(npm: string, python: string, env: NodeJS.ProcessEnv = process.env): string {
	return env[AION_CHAT_CREDENTIAL_HELPER_ENV] ? python : npm;
}

/** Ask the reader to sign in with the command that fits where the message is shown. */
export function signInHint(reason: string): string {
	return formatHint(reason, [currentPlace === "chat" ? "/login" : shellCommand("aio login", "aion chat login")]);
}

/** Ask the reader to choose a workspace with the command that fits where the message is shown. */
export function workspaceHint(reason: string): string {
	return formatHint(reason, [currentPlace === "chat" ? "/workspace" : shellCommand("aio workspace", "aion workspace")]);
}

/**
 * Ask the reader to replace a guest session: `/session new` in the chat, the
 * one-shot command with `--new-session` in a shell.
 */
export function newGuestSessionHint(reason: string, note: string): string {
	const command = currentPlace === "chat"
		? "/session new <source-key>"
		: `${shellCommand("aio run", "aion chat run")} --new-session --url <endpoint> "your message"`;
	return formatHint(reason, [command], note);
}
