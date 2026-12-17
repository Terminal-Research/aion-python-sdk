import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import type { Part } from "@a2a-js/sdk";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { buildMessageParts, FileAttachmentError } from "../src/lib/input/index.js";

/** Renders parts as short strings: the text itself, or `[file <name> <type> <size>]`. */
function describeParts(parts: Part[]): string[] {
	return parts.map((part) => {
		if (part.content?.$case === "text") return part.content.value;
		if (part.content?.$case === "raw") {
			return `[file ${part.filename} ${part.mediaType} ${part.content.value.length}]`;
		}
		return "[other]";
	});
}

describe("file attachments", () => {
	let folder: string;

	beforeEach(async () => {
		folder = await mkdtemp(path.join(tmpdir(), "aion-attach-"));
		await writeFile(path.join(folder, "app.py"), "def main():\n    pass\n");
		await writeFile(path.join(folder, ".env"), "OPENAI_API_KEY=sk-test\n");
		await writeFile(path.join(folder, "big.log"), "a".repeat(512 * 1024 + 1));
		await writeFile(path.join(folder, "data.bin"), Buffer.from([0, 1, 2]));
		await mkdir(path.join(folder, "src"));
		vi.spyOn(process, "cwd").mockReturnValue(folder);
	});

	afterEach(async () => {
		vi.restoreAllMocks();
		await rm(folder, { recursive: true, force: true });
	});

	it("sends a path without # as text", async () => {
		const parts = await buildMessageParts("Deploy fails, my config is in ./.env");

		expect(describeParts(parts)).toEqual(["Deploy fails, my config is in ./.env"]);
	});

	it("attaches a file marked with # and cuts the mention from the text", async () => {
		const parts = await buildMessageParts("Why does #./app.py fail?");

		expect(describeParts(parts)).toEqual(["Why does", "[file app.py text/x-python 21]", "fail?"]);
	});

	it("attaches an absolute path the # picker inserts", async () => {
		const parts = await buildMessageParts(`Read #${path.join(folder, "app.py")} please`);

		expect(describeParts(parts)).toEqual(["Read", "[file app.py text/x-python 21]", "please"]);
	});

	it("attaches a file in the working directory named without a slash", async () => {
		const parts = await buildMessageParts("Check #app.py.");

		expect(describeParts(parts)).toEqual(["Check", "[file app.py text/x-python 21]", "."]);
	});

	it("keeps # words that name no file as text", async () => {
		const parts = await buildMessageParts("Fix issue #123 for #release");

		expect(describeParts(parts)).toEqual(["Fix issue #123 for #release"]);
	});

	it.each([
		["#./big.log", "'./big.log' is not attached: it is larger than 512 KB"],
		["#./data.bin", "'./data.bin' is not attached: it is a binary file"],
		["#./missing.txt", "'./missing.txt' is not attached: no such file"],
		["#./src/", "'./src/' is not attached: it is a directory"]
	])("refuses %s with its reason", async (mention, reason) => {
		const result = buildMessageParts(`Look at ${mention} and tell me what broke`);

		await expect(result).rejects.toThrow(FileAttachmentError);
		await expect(result).rejects.toThrow(reason);
	});

	it("appends listed files after the text, in order", async () => {
		const parts = await buildMessageParts("Compare these", ["./app.py", ".env"]);

		expect(describeParts(parts)).toEqual([
			"Compare these",
			"[file app.py text/x-python 21]",
			"[file .env application/octet-stream 23]"
		]);
	});

	it("refuses a listed file that cannot be attached", async () => {
		await expect(buildMessageParts("Look", ["./big.log"])).rejects.toThrow(
			"'./big.log' is not attached: it is larger than 512 KB"
		);
	});
});
