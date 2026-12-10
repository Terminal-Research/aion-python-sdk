import { existsSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, extname, join, resolve } from "node:path";

import type { Part } from "@a2a-js/sdk";

import { makeRawFilePart } from "../../../a2aProtocol.js";

import type { DetectedSpan, PartExtractor } from "../types";

/** Files larger than this are refused to avoid bloating the A2A message payload. */
const MAX_FILE_SIZE = 512 * 1024;  // ~0.5 MB

/**
 * Matches a `#` mention at the start of the text or after whitespace, such as
 * `#./app.py`, `#/home/me/notes.md` or `#~/report.csv`. A path without `#`
 * stays text: a file is attached only when the user marks it.
 */
const MENTION_PATTERN = /(?:^|\s)#([^\s"'`)\]]+)/gm;

/**
 * Explicit MIME map for extensions common in agent-testing workflows.
 * We avoid the `mime` package because `.ts` maps to `video/mp2t` there,
 * which is wrong for TypeScript source files.
 */
const MIME_TYPES: Record<string, string> = {
	".txt": "text/plain",
	".log": "text/plain",
	".md": "text/markdown",
	".json": "application/json",
	".yaml": "text/yaml",
	".yml": "text/yaml",
	".toml": "text/toml",
	".csv": "text/csv",
	".ts": "text/x-typescript",
	".js": "text/javascript",
	".py": "text/x-python",
	".sh": "text/x-sh",
	".html": "text/html",
	".xml": "text/xml",
	".css": "text/css",
	".env": "text/plain",
	".conf": "text/plain",
	".ini": "text/plain",
};

/** A file the user marked for sending that cannot be attached; the message is not sent. */
export class FileAttachmentError extends Error {
	constructor(path: string, reason: string) {
		super(`'${path}' is not attached: ${reason}`);
		this.name = "FileAttachmentError";
	}
}

/** Heuristic binary check: presence of a null byte in the first 512 bytes. */
function isBinary(buffer: Buffer): boolean {
	const limit = Math.min(buffer.length, 512);
	for (let i = 0; i < limit; i++) {
		if (buffer[i] === 0) return true;
	}
	return false;
}

function getMimeType(filePath: string): string {
	return MIME_TYPES[extname(filePath).toLowerCase()] ?? "application/octet-stream";
}

function resolvePath(path: string): string {
	return resolve(path === "~" || path.startsWith("~/") ? join(homedir(), path.slice(1)) : path);
}

/**
 * A mention names a file when it looks like a path or names an existing entry,
 * so `#./app.py` and `#README.md` are files while `#123` or `#release` stay text.
 */
function isFileMention(token: string): boolean {
	return token.includes("/") || token.startsWith("~") || existsSync(resolvePath(token));
}

/**
 * Reads a file the user chose to send and returns it as an A2A raw file part.
 *
 * @param path The path as the user wrote it, relative to the working directory or with `~/`.
 * @throws FileAttachmentError When the file does not exist, is not a regular file,
 *   is larger than {@link MAX_FILE_SIZE} or looks binary.
 */
export function readFileAttachment(path: string): Part {
	const absolute = resolvePath(path);
	let size: number;
	try {
		const stat = statSync(absolute);
		if (stat.isDirectory()) throw new FileAttachmentError(path, "it is a directory");
		if (!stat.isFile()) throw new FileAttachmentError(path, "it is not a regular file");
		size = stat.size;
	} catch (error) {
		if (error instanceof FileAttachmentError) throw error;
		throw new FileAttachmentError(path, "no such file");
	}
	if (size > MAX_FILE_SIZE) throw new FileAttachmentError(path, "it is larger than 512 KB");

	const buffer = readFileSync(absolute);
	if (isBinary(buffer)) throw new FileAttachmentError(path, "it is a binary file");

	return makeRawFilePart({
		filename: basename(absolute),
		mediaType: getMimeType(absolute),
		bytes: buffer
	});
}

/**
 * Detects `#` file mentions in user input and converts them to A2A raw file parts.
 *
 * The mention, `#` included, is cut from the text. A mentioned file that cannot be
 * attached raises {@link FileAttachmentError} instead of being skipped.
 */
export const filePathExtractor: PartExtractor<Part> = {
	detect(text: string): DetectedSpan[] {
		const spans: DetectedSpan[] = [];
		const regex = new RegExp(MENTION_PATTERN.source, MENTION_PATTERN.flags);
		let match: RegExpExecArray | null;

		while ((match = regex.exec(text)) !== null) {
			const raw = match[1].replace(/[,;:.!?]+$/, "");
			if (!raw || !isFileMention(raw)) continue;

			const start = match.index + match[0].indexOf("#");
			spans.push({ start, end: start + 1 + raw.length, raw });
		}

		return spans;
	},

	async parse(span: DetectedSpan): Promise<Part> {
		return readFileAttachment(span.raw);
	},
};
