import { randomUUID } from "node:crypto";
import { openAsBlob } from "node:fs";
import { stat } from "node:fs/promises";
import { basename, extname } from "node:path";
import { parseArgs } from "node:util";
import mime from "mime";

import { chooseUploadDestination, pickUploadChoice, uuidPattern as uuid } from "./fileUploadChoice.js";
import { AccountRequests } from "./lib/accountRequests.js";
import { loadChatSettings } from "./lib/chatSettings.js";
import { AION_CHAT_CREDENTIAL_HELPER_ENV } from "./lib/credentialStore.js";
import { formatHint, signInHint } from "./lib/hints.js";
import { CliUsageError, readArguments } from "./lib/usageError.js";
import { getControlPlaneApiBaseUrl, getGraphQLHttpUrl } from "./lib/environment.js";
import { runLoginBootstrap } from "./lib/graphql/authBootstrap.js";
import { getStoredAccessToken } from "./lib/workosAuth.js";

const units = { s: 1_000, m: 60_000, h: 3_600_000, d: 86_400_000, w: 604_800_000 } as const;

function uploadHelp(command: string): string {
	return `Usage: ${command} files upload PATH [options]

Upload one local file to the active workspace.

  --file-name NAME         Destination name or folder/name (default: local filename)
  --media-type TYPE        File MIME type (default: infer from the local filename extension)
  --keep-both              Create another file when the destination already exists
  --replace FILE_ID        Replace this matching file and retain its expiry
  --tag TAG                Add a tag (repeatable)
  --agent-identity-id ID   Assign ownership to this agent identity (default: workspace)
  --ttl DURATION           Retain for a positive number of seconds, minutes, hours, days or weeks (e.g. 7d)
  --expires-at TIMESTAMP   Set a future timestamp with a time zone instead of --ttl
  --operation-id UUID      Reuse the ID when retrying the same upload (default: generated)
  --json                   Print the file ID, version ID, revision, protected version URL and expiry
  -h, --help               Show this help`;
}

/** Resolve relative or zoned expiry once, preserving the Files API's microsecond precision. */
function retentionDeadline(ttl?: string, expiresAt?: string): string | undefined {
	if (ttl === undefined && expiresAt === undefined) return undefined;
	if (ttl !== undefined && expiresAt !== undefined) throw new Error("Choose either --ttl or --expires-at.");
	const now = Date.now();
	if (ttl !== undefined) {
		const match = /^(\d+)([smhdw])$/.exec(ttl);
		if (!match) throw new Error("--ttl requires a positive duration such as 24h or 7d.");
		const deadline = new Date(now + Number(match[1]) * units[match[2] as keyof typeof units]);
		if (!(deadline.getTime() > now) || deadline.getUTCFullYear() > 9999) throw new Error("--ttl is outside the supported range.");
		return deadline.toISOString();
	}
	const zonedTimestamp = /^(\d{4}-\d{2}-\d{2})T(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.(\d{1,6}))?)?(?:Z|[+-]\d{2}:\d{2})$/i;
	const match = zonedTimestamp.exec(expiresAt!);
	const instant = new Date(expiresAt!);
	if (!match || !(instant.getTime() > now) ||
		new Date(match[1] + "T00:00:00Z").toISOString().slice(0, 10) !== match[1]) {
		throw new Error("--expires-at requires a future ISO timestamp with a time zone and at most six fractional digits.");
	}
	return instant.toISOString().replace("Z", (match[2]?.slice(3) ?? "") + "Z");
}

function destinationName(path: string, override?: string): string {
	const name = override === undefined ? basename(path) : override.replaceAll("\\", "/");
	const parts = name.split("/");
	if (name.includes("\\") || /^\p{L}:/u.test(name) ||
		parts.some(part => !part.trim() || part === "." || part === ".." || /\p{Cc}/u.test(part)) ||
		[...parts.at(-1)!].length > 512 || Buffer.byteLength(parts.slice(0, -1).join("/")) > 2048) {
		throw new Error("Use --file-name with a workspace-relative filename such as reports/stats.csv.");
	}
	return name;
}

function checkMediaType(override?: string): void {
	if (override !== undefined && !/^[a-z0-9!#$&^_.+-]+\/[a-z0-9!#$&^_.+-]+$/i.test(override)) {
		throw new Error("--media-type requires a MIME type such as application/json.");
	}
}

/** Use the local extension for inference. A destination rename only changes the stored name. */
function uploadMediaType(path: string, override?: string): string {
	if (override !== undefined) return override.toLowerCase();
	const inferred = mime.getType(extname(path).slice(1));
	if (inferred) return inferred;
	console.warn(`No recognized extension in ${JSON.stringify(basename(path))}. Using application/octet-stream. Use --media-type to specify the type.`);
	return "application/octet-stream";
}

interface FileCreateResponse {
	id: string;
	versionId: string;
	revision: number;
	metadata: { retentionExpiresAt?: string | null };
}

function isUploadReceipt(result: Partial<FileCreateResponse> | null, timed: boolean): result is FileCreateResponse {
	if (!result || typeof result.id !== "string" || !uuid.test(result.id) ||
		typeof result.versionId !== "string" || !uuid.test(result.versionId) ||
		typeof result.revision !== "number" || !Number.isSafeInteger(result.revision) || result.revision < 1 ||
		typeof result.metadata !== "object" || !result.metadata || Array.isArray(result.metadata)) return false;
	const expiry = result.metadata.retentionExpiresAt;
	return expiry == null ? !timed : typeof expiry === "string" && Number.isFinite(Date.parse(expiry));
}

/** Upload with the same user token that Aion confirmed for the active workspace. */
export async function runFiles(argv: string[], pick = process.stdin.isTTY && process.stderr.isTTY ? pickUploadChoice : undefined): Promise<string> {
	const command = process.env[AION_CHAT_CREDENTIAL_HELPER_ENV] ? "aion" : "aio";
	const [action, ...rest] = argv;
	if (!action || action === "--help" || action === "-h") return uploadHelp(command);
	if (action !== "upload") throw new CliUsageError(formatHint(`${command} files has one action. Upload a file with`, [`${command} files upload PATH`]));
	// Everything read from the arguments alone is checked here, before the file, the
	// login or the network: what it rejects is a wrong command line.
	const upload = readArguments(`${command} files upload --help`, () => {
		const { values, positionals } = parseArgs({ args: rest, allowPositionals: true, options: {
			"file-name": { type: "string" }, "media-type": { type: "string" }, "keep-both": { type: "boolean" },
			replace: { type: "string" }, tag: { type: "string", multiple: true },
			"agent-identity-id": { type: "string" }, ttl: { type: "string" }, "expires-at": { type: "string" },
			"operation-id": { type: "string" }, json: { type: "boolean" }, help: { type: "boolean", short: "h" }
		} });
		if (values.help) return undefined;
		if (positionals.length !== 1 || !positionals[0]) throw new Error(`Supply one local file: ${command} files upload PATH.`);
		const [path] = positionals;
		const agentId = values["agent-identity-id"];
		const operationId = values["operation-id"] ?? randomUUID();
		if (values["keep-both"] && values.replace !== undefined) throw new Error("Choose either --keep-both or --replace FILE_ID.");
		if (values.replace !== undefined && !uuid.test(values.replace)) throw new Error("--replace requires a file UUID.");
		if (agentId !== undefined && !uuid.test(agentId)) throw new Error("--agent-identity-id requires a UUID.");
		if (!uuid.test(operationId)) throw new Error("--operation-id requires a UUID.");
		const expiresAt = retentionDeadline(values.ttl, values["expires-at"]);
		const name = destinationName(path, values["file-name"]);
		checkMediaType(values["media-type"]);
		return { values, path, agentId, operationId, expiresAt, name };
	});
	if (!upload) return uploadHelp(command);
	const { values, path, agentId, operationId, expiresAt, name } = upload;
	if (!(await stat(path)).isFile()) throw new Error("PATH must be a regular file.");
	const file = await openAsBlob(path, { type: uploadMediaType(path, values["media-type"]) });

	const { settings } = loadChatSettings();
	const environmentId = settings.selectedEnvironment;
	const controlPlaneOrigin = settings.environments[environmentId].controlPlaneOrigin;
	const origin = getControlPlaneApiBaseUrl(environmentId, controlPlaneOrigin);
	const token = await getStoredAccessToken(environmentId, { controlPlaneOrigin });
	if (!token) throw new Error(signInHint("Sign in before uploading a file"));
	const requests = new AccountRequests(token, rejectedAccessToken => getStoredAccessToken(environmentId,
		{ controlPlaneOrigin, forceRefresh: true, rejectedAccessToken }));
	const { activeOrganizationId: workspace } = await runLoginBootstrap({
		environmentId, accessToken: requests, graphQLUrl: getGraphQLHttpUrl(environmentId, controlPlaneOrigin),
		fetchImpl: (url, init) => fetch(url, { ...init, redirect: "error" })
	});
	if (!workspace || !uuid.test(workspace)) throw new Error(`Select an active workspace with ${command} workspace before uploading.`);

	const target = await chooseUploadDestination({ origin, token: requests, organizationId: workspace,
		fileName: name, agentIdentityId: agentId, operationId: values["operation-id"],
		replaceId: values.replace?.toLowerCase(), keepBoth: values["keep-both"] }, values.json ? undefined : pick);
	if (target && expiresAt) throw new Error("Replacement keeps the existing expiry. Omit --ttl or --expires-at to replace, or use --keep-both to create a new file.");
	const url = new URL(target ? `/files/${target.fileId}` : "/files", origin);
	url.search = new URLSearchParams(target ? {
		operationId, byteSize: String(file.size), expectedVersionId: target.expectedVersionId, expectedRevision: String(target.expectedRevision)
	} : {
		organizationId: workspace, purpose: agentId ? "AgentArtifact" : "OrganizationArtifact", operationId,
		byteSize: String(file.size), ...(agentId && { agentIdentityId: agentId }), ...(expiresAt && { retentionExpiresAt: expiresAt })
	}).toString();
	const body = new FormData();
	body.append("metadata", new Blob([JSON.stringify({ fileName: name, tags: values.tag })], { type: "application/json" }), "");
	body.append("file", file, name.split("/").at(-1)!);

	const retry = `Retry under the same login in workspace ${workspace} with --operation-id ${operationId}` +
		(expiresAt ? ` and --expires-at ${expiresAt} in place of any --ttl.` : ".");
	const uncertain = `The upload could not be confirmed. ${retry}`;
	const response = await requests.run(accessToken => fetch(url, {
		method: target ? "PUT" : "POST", headers: { Authorization: `Bearer ${accessToken}` },
		body, redirect: "error", signal: AbortSignal.timeout(120_000)
	}).catch(() => { throw new Error(uncertain); }));
	if (!response.ok) {
		if (response.status >= 500 || response.status === 408) throw new Error(`HTTP ${response.status}. ${uncertain}`);
		if (response.status === 403) throw new Error("You do not have permission to upload for this owner (HTTP 403).");
		if (response.status === 413) throw new Error("The file exceeds the server's upload size limit (HTTP 413).");
		if (response.status === 409) {
			const failure = await response.json().catch(() => null);
			if (failure?.error?.code === "file_in_progress") {
				throw new Error(`The upload is still in progress (HTTP 409). Wait for it to finish. ${retry}`);
			}
			if (failure?.error?.code === "file_replay_content_mismatch") {
				throw new Error("This operation ID was already used to upload different file contents (HTTP 409).");
			}
			if (target) throw new Error("Replacement conflict (HTTP 409). Check the file’s current revision and your original upload parameters before retrying.");
			throw new Error("Upload conflict (HTTP 409). Check the original file, owner, metadata and absolute expiry before retrying this operation ID.");
		}
		if (response.status === 400) throw new Error("File upload rejected (HTTP 400). Check the destination name, tags and expiry.");
		throw new Error(`File upload rejected (HTTP ${response.status}).`);
	}
	const result = await response.json().catch(() => null);
	if (!isUploadReceipt(result, expiresAt !== undefined) ||
		(target && (result.id !== target.fileId || result.revision !== target.expectedRevision + 1 ||
			result.versionId === target.expectedVersionId))) {
		throw new Error(uncertain);
	}
	const receipt = { fileId: result.id, versionId: result.versionId, revision: result.revision,
		versionUrl: `${origin}/files/${result.id}/versions/${result.versionId}/content`,
		retentionExpiresAt: result.metadata.retentionExpiresAt ?? null };
	if (values.json) return JSON.stringify(receipt);
	return [`${target ? "Replaced" : "Uploaded"} ${name} to workspace ${workspace}.`, `Owner: ${agentId ?? "Workspace"}`, receipt.versionUrl,
		`Expires: ${receipt.retentionExpiresAt ?? "Until deleted"}`].join("\n");
}
