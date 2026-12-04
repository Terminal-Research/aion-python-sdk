import type { AccountCredential } from "./lib/accountRequests.js";
import { emitKeypressEvents, type Key } from "node:readline";

import { fileUploadOptions, requestCatalog } from "./lib/graphql/catalog.js";
import type { FileUploadOptionsQuery, FileUploadOptionsQueryVariables } from "./graphql/generated/graphql.js";

export const uuidPattern = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;

interface Candidate {
	id: string;
	versionId: string;
	revision: number;
	ownerName: string | null;
	byteSize: number;
	createdAt: string;
}
interface Replacement {
	fileId: string;
	expectedVersionId: string;
	expectedRevision: number;
}
interface UploadOptions {
	candidates: Candidate[];
	retry: { replacement: Replacement | null } | null;
	nextPageToken: string | null;
}
function isUploadRecord(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}
function isUuid(value: unknown): value is string {
	return typeof value === "string" && uuidPattern.test(value);
}
function isPositiveInteger(value: unknown): boolean {
	return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}
function isUploadCandidate(value: unknown): value is Candidate {
	return isUploadRecord(value) && isUuid(value.id) && isUuid(value.versionId) && isPositiveInteger(value.revision) &&
		(value.ownerName === null || typeof value.ownerName === "string") &&
		typeof value.byteSize === "number" && Number.isSafeInteger(value.byteSize) && value.byteSize >= 0 &&
		typeof value.createdAt === "string" && Number.isFinite(Date.parse(value.createdAt));
}
function isReplacementTarget(value: unknown): value is Replacement {
	return isUploadRecord(value) && isUuid(value.fileId) && isUuid(value.expectedVersionId) && isPositiveInteger(value.expectedRevision);
}
function isUploadOptions(value: unknown): value is UploadOptions {
	if (!isUploadRecord(value) || !Array.isArray(value.candidates) || !value.candidates.every(isUploadCandidate)) return false;
	if (value.nextPageToken !== null && (typeof value.nextPageToken !== "string" || !value.nextPageToken)) return false;
	return value.retry === null || (isUploadRecord(value.retry) && (value.retry.replacement === null || isReplacementTarget(value.retry.replacement)) &&
		value.candidates.length === 0 && value.nextPageToken === null);
}

/** Query only the active workspace's exact destination. No file bytes are sent. */
async function loadOptions(origin: string, token: AccountCredential, query: FileUploadOptionsQueryVariables): Promise<UploadOptions> {
	const all = new Map<string, Candidate>();
	const seen = new Set<string>();
	for (;;) {
		const { fileUploadOptions: page } = await requestCatalog<FileUploadOptionsQuery, FileUploadOptionsQueryVariables>(
			origin, token, fileUploadOptions, query, 30_000);
		if (!isUploadOptions(page)) throw new Error("Invalid response while checking the upload destination.");
		if (page.retry) return page;
		for (const copy of page.candidates) all.set(copy.id, copy);
		if (!page.nextPageToken) return { candidates: [...all.values()], retry: null, nextPageToken: null };
		if (seen.has(page.nextPageToken)) throw new Error("The server repeated a file search page.");
		seen.add(page.nextPageToken);
		query.pageToken = page.nextPageToken;
	}
}

const printable = (value: string) => value.replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu, " ");

/** Keep the numbered choices on screen and redraw only the active selection. */
export function pickUploadChoice(title: string, choices: string[]): Promise<number> {
	const input = process.stdin;
	const output = process.stderr;
	const wasRaw = input.isRaw;
	const wasFlowing = input.readableFlowing === true;
	let selected = choices.length - 1;
	let digits = "";
	output.write(`${title}\n${choices.map((label, index) => `${index + 1}. ${label}`).join("\n")}\n`);
	const draw = () => {
		output.clearLine(0);
		output.cursorTo(0);
		const number = digits || String(selected + 1);
		const index = Number(number) - 1;
		const action = index === choices.length - 1 ? "Keep both" : choices[index] ? "Replace" : "";
		output.write(`↑/↓ or number, Enter to confirm, Esc to cancel [${number}] ${action}`);
	};
	return new Promise((resolve, reject) => {
		const finish = (index?: number) => {
			input.off("keypress", keypress);
			input.off("end", cancel);
			input.off("close", cancel);
			input.setRawMode(Boolean(wasRaw));
			if (!wasFlowing) input.pause();
			output.write("\n");
			if (index === undefined) reject(new Error("Upload cancelled."));
			else resolve(index);
		};
		const cancel = () => finish();
		const keypress = (text: string | undefined, key: Key) => {
			if (key.name === "escape" || (key.ctrl && (key.name === "c" || key.name === "d"))) return cancel();
			if (key.name === "return" || key.name === "enter") {
				const index = digits ? Number(digits) - 1 : selected;
				if (index >= 0 && index < choices.length) return finish(index);
				digits = "";
			} else if (key.name === "up" || key.name === "down") {
				selected = (selected + (key.name === "up" ? -1 : 1) + choices.length) % choices.length;
				digits = "";
			} else if (text && /^\d$/.test(text)) {
				digits = digits.length < String(choices.length).length ? digits + text : text;
			} else if (key.name === "backspace") digits = digits.slice(0, -1);
			draw();
		};
		emitKeypressEvents(input);
		input.setRawMode(true);
		input.on("keypress", keypress);
		input.once("end", cancel);
		input.once("close", cancel);
		input.resume();
		draw();
	});
}

export interface UploadDestination {
	origin: string; token: AccountCredential; organizationId: string; fileName: string;
	agentIdentityId?: string; operationId?: string; keepBoth?: boolean; replaceId?: string;
}

/** Preserve an existing operation's choice. New replacements use its observed revision. */
export async function chooseUploadDestination(input: UploadDestination,
	pick?: (title: string, choices: string[]) => Promise<number>): Promise<Replacement | null> {
	const { origin, token, organizationId, fileName, agentIdentityId, operationId, keepBoth, replaceId } = input;
	if (keepBoth && !operationId) return null;
	const query: FileUploadOptionsQueryVariables = { organizationId, fileName };
	if (agentIdentityId) query.agentIdentityId = agentIdentityId;
	if (operationId) query.operationId = operationId;
	const { candidates, retry } = await loadOptions(origin, token, query);
	if (retry) {
		const target = retry.replacement;
		if ((keepBoth && target) || (replaceId && target?.fileId !== replaceId)) {
			throw new Error("This operation ID was already used for a different upload choice.");
		}
		return target;
	}
	if (keepBoth) return null;
	let selected: Candidate | undefined;
	if (replaceId) {
		selected = candidates.find(copy => copy.id === replaceId);
		if (!selected) throw new Error("--replace requires a writable file with the same path, purpose and owner in this workspace.");
	} else if (candidates.length) {
		const purpose = agentIdentityId ? "Agent Artifact" : "Organization Artifact";
		const labels = candidates.map(copy => {
			const owner = printable(copy.ownerName || agentIdentityId || organizationId);
			const created = new Date(copy.createdAt).toISOString().slice(0, 19).replace("T", " ");
			return `Replace ${owner} · ${purpose} · revision ${copy.revision} · ${copy.byteSize} bytes · ${created} UTC · ${copy.id}`;
		});
		const title = `A file already exists at ${printable(fileName)}.`;
		if (!pick) throw new Error([title, ...labels, "Use --replace FILE_ID to replace a copy or --keep-both to create another."].join("\n"));
		const index = await pick(title, [...labels, "Keep both"]);
		if (index === candidates.length) return null;
		selected = candidates[index];
		if (!selected) throw new Error("Invalid upload selection.");
	}
	return selected ? { fileId: selected.id, expectedVersionId: selected.versionId, expectedRevision: selected.revision } : null;
}
