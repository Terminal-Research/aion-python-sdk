import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
	INPUT_HISTORY_LIMIT,
	addInputHistoryEntry,
	appendInputHistory,
	createComposerInputState,
	isBrowsingInputHistory,
	isInputHistoryEnabled,
	loadInputHistory,
	recallNextInputHistory,
	recallPreviousInputHistory,
	resolveInputHistoryPath
} from "../src/lib/input/index.js";

let directory: string;
let historyPath: string;

beforeEach(() => {
	directory = mkdtempSync(path.join(os.tmpdir(), "aion-input-history-"));
	historyPath = path.join(directory, "aion", "chat-history.jsonl");
});
afterEach(() => {
	rmSync(directory, { recursive: true, force: true });
});

const lines = (count: number): string =>
	Array.from({ length: count }, (_, index) => `${JSON.stringify({ text: `message ${index}` })}\n`).join("");

describe("input history file", () => {
	it("lives beside the CLI's settings", () => {
		expect(resolveInputHistoryPath({ XDG_CONFIG_HOME: "/tmp/xdg" }, "/tmp/home")).toBe("/tmp/xdg/aion/chat-history.jsonl");
		expect(resolveInputHistoryPath({}, "/tmp/home")).toBe("/tmp/home/.config/aion/chat-history.jsonl");
	});

	it("is kept unless AION_CHAT_HISTORY=0", () => {
		expect(isInputHistoryEnabled({})).toBe(true);
		expect(isInputHistoryEnabled({ AION_CHAT_HISTORY: "1" })).toBe(true);
		expect(isInputHistoryEnabled({ AION_CHAT_HISTORY: "0" })).toBe(false);
	});

	it("is empty when there is no file", () => {
		expect(loadInputHistory(historyPath)).toEqual([]);
	});

	it("keeps each submission whole, a multi-line one included, in a file only its owner reads", () => {
		appendInputHistory(historyPath, "first");
		appendInputHistory(historyPath, "line one\nline two");

		expect(loadInputHistory(historyPath)).toEqual(["first", "line one\nline two"]);
		expect(statSync(historyPath).mode & 0o777).toBe(0o600);
	});

	it("skips the lines that are not a submission, a torn last line included", () => {
		appendInputHistory(historyPath, "kept");
		writeFileSync(historyPath, `${readFileSync(historyPath, "utf8")}{"text": 7}\nnot json\n{"tex`, { mode: 0o600 });
		appendInputHistory(historyPath, "\nalso kept");

		expect(loadInputHistory(historyPath)).toEqual(["kept"]);
	});

	it("gives each text once, where it was last sent, whichever chat sent it", () => {
		appendInputHistory(historyPath, "help");
		appendInputHistory(historyPath, "stream");
		appendInputHistory(historyPath, "help");
		appendInputHistory(historyPath, "deploy");
		appendInputHistory(historyPath, "stream");

		expect(loadInputHistory(historyPath)).toEqual(["help", "deploy", "stream"]);
	});

	it("gives the latest entries up to the limit", () => {
		appendInputHistory(historyPath, "seed");
		writeFileSync(historyPath, lines(INPUT_HISTORY_LIMIT + 10));

		const entries = loadInputHistory(historyPath);

		expect(entries).toHaveLength(INPUT_HISTORY_LIMIT);
		expect(entries[0]).toBe("message 10");
		expect(entries.at(-1)).toBe(`message ${INPUT_HISTORY_LIMIT + 9}`);
	});

	it("rewrites the file with each text once when repeats fill it", () => {
		appendInputHistory(historyPath, "seed");
		writeFileSync(historyPath, Array.from({ length: INPUT_HISTORY_LIMIT * 2 }, (_, index) =>
			`${JSON.stringify({ text: index % 2 === 0 ? "help" : "stream" })}\n`).join(""));

		expect(loadInputHistory(historyPath)).toEqual(["help", "stream"]);
		expect(readFileSync(historyPath, "utf8")).toBe(`${JSON.stringify({ text: "help" })}\n${JSON.stringify({ text: "stream" })}\n`);
	});

	it("rewrites the file with the latest entries once it holds twice the limit", () => {
		appendInputHistory(historyPath, "seed");
		writeFileSync(historyPath, lines(INPUT_HISTORY_LIMIT * 2));

		loadInputHistory(historyPath);

		const kept = readFileSync(historyPath, "utf8").trim().split("\n");
		expect(kept).toHaveLength(INPUT_HISTORY_LIMIT);
		expect(JSON.parse(kept[0]!)).toEqual({ text: `message ${INPUT_HISTORY_LIMIT}` });
		expect(statSync(historyPath).mode & 0o777).toBe(0o600);
	});
});

describe("adding a submission", () => {
	it("adds the text and keeps the latest entries up to the limit", () => {
		const full = Array.from({ length: INPUT_HISTORY_LIMIT }, (_, index) => `message ${index}`);

		const entries = addInputHistoryEntry(full, "newest");

		expect(entries).toHaveLength(INPUT_HISTORY_LIMIT);
		expect(entries[0]).toBe("message 1");
		expect(entries.at(-1)).toBe("newest");
	});

	it("skips a blank submission and a repeat of the latest entry", () => {
		const entries = ["hello", "/clear"];

		expect(addInputHistoryEntry(entries, "   ")).toBe(entries);
		expect(addInputHistoryEntry(entries, "/clear")).toBe(entries);
	});

	it("moves a text sent again to the newest place, once", () => {
		let entries: readonly string[] = [];
		for (const text of ["help", "stream", "help"]) entries = addInputHistoryEntry(entries, text);

		expect(entries).toEqual(["stream", "help"]);
	});
});

describe("browsing the history", () => {
	const entries = ["first", "second", "third"];

	it("recalls the latest entry first, then older ones, with the cursor at the end", () => {
		const typed = createComposerInputState("half-typed", 4);

		const latest = recallPreviousInputHistory(entries, undefined, typed)!;
		const older = recallPreviousInputHistory(entries, latest.browse, latest.input)!;

		expect(latest.input).toEqual({ draft: "third", cursor: 5 });
		expect(older.input).toEqual({ draft: "second", cursor: 6 });
		expect(older.browse).toEqual({ index: 1, entry: "second", draft: typed });
	});

	it("stays at the oldest entry", () => {
		const oldest = recallPreviousInputHistory(entries, { index: 0, entry: "first", draft: createComposerInputState() }, createComposerInputState("first"));

		expect(oldest).toBeUndefined();
	});

	it("goes back to newer entries and then to the draft from before browsing", () => {
		const typed = createComposerInputState("half-typed", 4);
		const latest = recallPreviousInputHistory(entries, undefined, typed)!;
		const older = recallPreviousInputHistory(entries, latest.browse, latest.input)!;

		const newer = recallNextInputHistory(entries, older.browse, older.input)!;
		const back = recallNextInputHistory(entries, newer.browse, newer.input)!;

		expect(newer.input.draft).toBe("third");
		expect(back).toEqual({ browse: undefined, input: typed });
	});

	it("does nothing going forward when not browsing", () => {
		expect(recallNextInputHistory(entries, undefined, createComposerInputState("draft"))).toBeUndefined();
	});

	it("ends when the recalled entry is edited, and begins again from the latest", () => {
		const latest = recallPreviousInputHistory(entries, undefined, createComposerInputState())!;
		const edited = createComposerInputState("third, edited");

		expect(isBrowsingInputHistory(latest.browse, "third")).toBe(true);
		expect(isBrowsingInputHistory(latest.browse, edited.draft)).toBe(false);
		expect(recallNextInputHistory(entries, latest.browse, edited)).toBeUndefined();
		const again = recallPreviousInputHistory(entries, latest.browse, edited)!;
		expect(again.input.draft).toBe("third");
		expect(again.browse!.draft).toEqual(edited);
	});

	it("recalls nothing from an empty history", () => {
		expect(recallPreviousInputHistory([], undefined, createComposerInputState())).toBeUndefined();
	});
});
