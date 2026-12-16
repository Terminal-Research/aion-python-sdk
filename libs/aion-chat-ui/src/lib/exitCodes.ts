import type { TaskState } from "@a2a-js/sdk";

import { taskStateLabel } from "./a2aProtocol.js";

/**
 * Exit codes of `aio run`, which `aion chat run` passes through unchanged.
 *
 * A script reads how the agent's task ended from the code alone:
 *
 * - 0: the task ended completed, or the agent answered with a message and no task.
 * - 1: the task ended failed, rejected or canceled; the response ended before the task
 *   reached a final or waiting state (a broken connection); or the CLI could not run.
 * - 2: the command line is wrong (`CliUsageError`): an unknown argument, a missing or
 *   malformed option value. The CLI exits with it before it sends anything, in `aio run`
 *   and in every other command.
 * - 3: the task waits for the caller: for an answer (input required) or a sign-in
 *   (auth required).
 */
export const RUN_EXIT_SUCCESS = 0;
export const RUN_EXIT_FAILURE = 1;
export const RUN_EXIT_USAGE = 2;
export const RUN_EXIT_WAITING = 3;

/** How the response to one `aio run` message ended, as far as the client saw it. */
export type RunOutcome =
	| { kind: "message" }
	| { kind: "task"; taskId: string; state: TaskState | string | undefined }
	| { kind: "none" };

const SUCCESS_STATES = new Set(["completed"]);
const FAILURE_STATES = new Set(["failed", "rejected", "canceled"]);
const WAITING_STATES = new Set(["input-required", "auth-required"]);

function stateName(state: TaskState | string | undefined): string {
	return taskStateLabel(state).toLowerCase().replace(/_/g, "-");
}

/** Returns the process exit code for the outcome of a run. */
export function runExitCode(outcome: RunOutcome): number {
	if (outcome.kind === "message") {
		return RUN_EXIT_SUCCESS;
	}
	if (outcome.kind === "none") {
		return RUN_EXIT_FAILURE;
	}
	const state = stateName(outcome.state);
	if (SUCCESS_STATES.has(state)) {
		return RUN_EXIT_SUCCESS;
	}
	if (WAITING_STATES.has(state)) {
		return RUN_EXIT_WAITING;
	}
	return RUN_EXIT_FAILURE;
}

/**
 * Returns the stderr line that explains a failing exit code, or `undefined` when the
 * run succeeded or the task waits for the caller, whose reply already says what it needs.
 */
export function runOutcomeNotice(outcome: RunOutcome): string | undefined {
	if (outcome.kind === "message") {
		return undefined;
	}
	if (outcome.kind === "none") {
		return "The response ended before the agent answered.";
	}
	const state = stateName(outcome.state);
	if (SUCCESS_STATES.has(state) || WAITING_STATES.has(state)) {
		return undefined;
	}
	if (FAILURE_STATES.has(state)) {
		return `Task ${outcome.taskId} ended ${state}.`;
	}
	return `Task ${outcome.taskId} ended before a final state (${state}).`;
}
