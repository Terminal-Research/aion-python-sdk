import ansiEscapes from "ansi-escapes";

import { formatHint, shellCommand } from "./hints.js";

/**
 * The column count of the terminal Ink renders to, else of the process's stdout, else `fallback`.
 *
 * Ink types its stdout as a plain writable stream; the column count is a
 * property of the terminal stream behind it, read when it has one.
 */
export function terminalColumns(stdout: NodeJS.WritableStream | undefined, fallback: number): number {
	return (stdout as NodeJS.WriteStream | undefined)?.columns ?? process.stdout.columns ?? fallback;
}

/** Whether the stream Ink renders to is a terminal. */
export function isTerminal(stdout: NodeJS.WritableStream | undefined): boolean | undefined {
	return (stdout as NodeJS.WriteStream | undefined)?.isTTY;
}

export interface TerminalClearRequest {
	isTTY: boolean | undefined;
	terminalType: string | undefined;
	write: (data: string) => void;
}

/**
 * Ask a compatible terminal to erase its visible screen and saved scrollback.
 *
 * A true result means the clear sequence was handed to Ink's stdout writer;
 * terminal emulators may still ignore all or part of the request.
 */
export function requestTerminalClear({
	isTTY,
	terminalType,
	write
}: TerminalClearRequest): boolean {
	if (!isTTY || terminalType?.toLowerCase() === "dumb") {
		return false;
	}

	try {
		write(ansiEscapes.clearTerminal);
		return true;
	} catch {
		return false;
	}
}

/**
 * Why the chat UI cannot open on this process, or undefined when it can.
 *
 * The chat reads keys in raw mode, which needs stdin to be a terminal; in a
 * pipe or a script Ink cannot start. The message names the command that sends
 * one message without the UI, as the launcher spells it: `aion chat run` when
 * the Python package started the CLI, `aio run` otherwise.
 */
export function chatCannotOpen(
	stdin: { isTTY?: boolean },
	env: NodeJS.ProcessEnv = process.env
): string | undefined {
	if (stdin.isTTY) {
		return undefined;
	}
	const run = shellCommand("aio run", "aion chat run", env);
	return formatHint(
		"The chat needs a terminal to read keys from. To send a message from a script or a pipe, use",
		[`${run} "your message"`]
	);
}
