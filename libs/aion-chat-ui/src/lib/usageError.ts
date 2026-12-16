import { formatHint } from "./hints.js";

/**
 * A command line the CLI cannot act on: an unknown argument, an option without its
 * value, a value an option does not take, or arguments a command does not accept.
 *
 * The caller has to change the command, not retry it, so `cli.tsx` prints the message
 * on stderr, leaves stdout empty and exits with `RUN_EXIT_USAGE`. Every other error -
 * an agent out of reach, a missing sign-in, a rejected upload - is a plain `Error`.
 */
export class CliUsageError extends Error {
	constructor(message: string) {
		super(message);
		this.name = "CliUsageError";
	}
}

/**
 * A usage error that says what is wrong and ends with the command that prints the usage.
 *
 * `reason` is one sentence, with or without its final period. `helpCommand` is spelled
 * as the user launched the CLI, `aio ...` or `aion ...`.
 */
export function usageError(reason: string, helpCommand: string): CliUsageError {
	return new CliUsageError(formatHint(`${reason.replace(/\.$/, "")}. See the usage with`, [helpCommand]));
}

/**
 * Runs `read`, the part of a command that only looks at its arguments, and reports
 * whatever it throws as a usage error pointing at `helpCommand`.
 *
 * `read` reaches nothing outside the process, so an error in it can only mean the
 * command line is wrong; that covers the `TypeError` of `node:util`'s `parseArgs`. A
 * `CliUsageError` thrown inside already carries its own hint and passes through.
 */
export function readArguments<T>(helpCommand: string, read: () => T): T {
	try {
		return read();
	} catch (error) {
		if (error instanceof CliUsageError) throw error;
		throw usageError(error instanceof Error ? error.message : String(error), helpCommand);
	}
}
