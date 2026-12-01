import { appendFileSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import path from "node:path";

import { resolveAionConfigDirectory } from "../chatSettings.js";
import { createComposerInputState, type ComposerInputState } from "./composer.js";

/** How many of the latest submissions the history keeps. */
export const INPUT_HISTORY_LIMIT = 500;

/** The history file's name in the CLI's configuration directory. */
export const INPUT_HISTORY_FILE = "chat-history.jsonl";

/**
 * Where the history is kept: one file for every agent, environment and
 * conversation, beside the CLI's settings.
 */
export function resolveInputHistoryPath(
	env: NodeJS.ProcessEnv = process.env,
	homeDirectory?: string
): string {
	return path.join(resolveAionConfigDirectory(env, homeDirectory), INPUT_HISTORY_FILE);
}

/** Whether the chat keeps a history: `AION_CHAT_HISTORY=0` turns it off. */
export function isInputHistoryEnabled(env: NodeJS.ProcessEnv = process.env): boolean {
	return env.AION_CHAT_HISTORY !== "0";
}

/**
 * The submissions the history file holds, each once at the place it was last
 * sent, oldest first, at most the latest {@link INPUT_HISTORY_LIMIT}.
 *
 * Each line is one submission, `{"text": ...}`; a line that is not one is
 * skipped. Every chat only appends to the file, a submission sent again
 * included, so a text's last line is where it stands, whichever chat wrote
 * it. Once the file holds twice as many lines as the history keeps, it is
 * rewritten with the history alone. A file that cannot be read gives an empty
 * history.
 */
export function loadInputHistory(filePath: string): string[] {
	let lines: string[];
	try {
		lines = readFileSync(filePath, "utf8").split("\n");
	} catch {
		return [];
	}

	const entries: string[] = [];
	for (const line of lines) {
		const text = parseHistoryLine(line);
		if (text !== undefined) entries.push(text);
	}
	const kept = lastOccurrences(entries).slice(-INPUT_HISTORY_LIMIT);
	if (entries.length >= INPUT_HISTORY_LIMIT * 2) {
		rewriteInputHistory(filePath, kept);
	}
	return kept;
}

/**
 * The history with `text` submitted: unchanged when the text is blank or is
 * already the latest entry, else with the text as the latest entry, an earlier
 * copy of it removed and the oldest entries beyond the limit dropped.
 */
export function addInputHistoryEntry(entries: readonly string[], text: string): readonly string[] {
	if (text.trim().length === 0 || entries.at(-1) === text) return entries;
	return [...entries.filter((entry) => entry !== text), text].slice(-INPUT_HISTORY_LIMIT);
}

/** Each text once, at the place of its last occurrence, in order. */
function lastOccurrences(entries: readonly string[]): string[] {
	const seen = new Set<string>();
	const kept: string[] = [];
	for (let index = entries.length - 1; index >= 0; index--) {
		const entry = entries[index]!;
		if (seen.has(entry)) continue;
		seen.add(entry);
		kept.push(entry);
	}
	return kept.reverse();
}

/**
 * Append one submission to the history file, readable by its owner alone.
 * A failure to write leaves the chat as it is: the history is a convenience.
 */
export function appendInputHistory(filePath: string, text: string): void {
	try {
		mkdirSync(path.dirname(filePath), { recursive: true });
		appendFileSync(filePath, `${JSON.stringify({ text })}\n`, { encoding: "utf8", mode: 0o600 });
	} catch {
		// The submission stays in this chat's history in memory.
	}
}

function parseHistoryLine(line: string): string | undefined {
	if (line.trim().length === 0) return undefined;
	try {
		const value: unknown = JSON.parse(line);
		if (typeof value === "object" && value !== null && typeof (value as { text?: unknown }).text === "string") {
			return (value as { text: string }).text;
		}
	} catch {
		// A torn or foreign line is not a submission.
	}
	return undefined;
}

function rewriteInputHistory(filePath: string, entries: readonly string[]): void {
	const temporary = `${filePath}.${process.pid}.tmp`;
	try {
		writeFileSync(temporary, entries.map((text) => `${JSON.stringify({ text })}\n`).join(""), {
			encoding: "utf8",
			mode: 0o600
		});
		renameSync(temporary, filePath);
	} catch {
		// The file keeps its older entries; they are dropped on a later load.
	}
}

/**
 * Where browsing the history stands: the entry shown, and the draft that was
 * in the composer before browsing began, which browsing past the latest entry
 * brings back.
 */
export interface InputHistoryBrowse {
	index: number;
	entry: string;
	draft: ComposerInputState;
}

export interface InputHistoryStep {
	browse: InputHistoryBrowse | undefined;
	input: ComposerInputState;
}

/**
 * Whether the composer shows an entry of the history as it was recalled.
 * Editing the entry ends browsing: the edited text is the draft.
 */
export function isBrowsingInputHistory(
	browse: InputHistoryBrowse | undefined,
	draft: string
): browse is InputHistoryBrowse {
	return browse !== undefined && browse.entry === draft;
}

/**
 * The entry before the one shown, or the latest when browsing begins, with
 * the cursor at its end; undefined when there is none.
 */
export function recallPreviousInputHistory(
	entries: readonly string[],
	browse: InputHistoryBrowse | undefined,
	current: ComposerInputState
): InputHistoryStep | undefined {
	const browsing = isBrowsingInputHistory(browse, current.draft) ? browse : undefined;
	const index = browsing ? browsing.index - 1 : entries.length - 1;
	if (index < 0 || index >= entries.length) return undefined;
	const entry = entries[index]!;
	return {
		browse: { index, entry, draft: browsing?.draft ?? current },
		input: createComposerInputState(entry)
	};
}

/**
 * The entry after the one shown, or the draft from before browsing once the
 * latest entry is passed; undefined when not browsing.
 */
export function recallNextInputHistory(
	entries: readonly string[],
	browse: InputHistoryBrowse | undefined,
	current: ComposerInputState
): InputHistoryStep | undefined {
	if (!isBrowsingInputHistory(browse, current.draft)) return undefined;
	const index = browse.index + 1;
	if (index >= entries.length) {
		return { browse: undefined, input: browse.draft };
	}
	const entry = entries[index]!;
	return {
		browse: { index, entry, draft: browse.draft },
		input: createComposerInputState(entry)
	};
}
