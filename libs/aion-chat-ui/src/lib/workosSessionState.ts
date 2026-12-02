import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import path from "node:path";

import lockfile from "proper-lockfile";
import { resolveAionConfigDirectory } from "./chatSettings.js";
import { AION_CHAT_CREDENTIAL_HELPER_ENV, loginInstruction } from "./credentialStore.js";

interface RefreshWorkspace {
	organizationFor(refreshToken: string): Promise<string | undefined>;
	save(refreshToken: string, organizationId?: string, previousToken?: string): Promise<void>;
}

function digest(value: string): string {
	return createHash("sha256").update(value).digest("hex");
}

/**
 * Serialize refresh-token rotation across CLI processes. Only the selected
 * WorkOS organization and a token digest go on disk. A fresh login, a different
 * credential helper, or a legacy CLI login cannot inherit another session's pin.
 */
export async function withWorkOSSessionState<T>(
	profile: string, work: (state: RefreshWorkspace) => Promise<T>
): Promise<T> {
	const directory = path.join(resolveAionConfigDirectory(), "workos-sessions");
	await mkdir(directory, { recursive: true, mode: 0o700 });
	const namespace = process.env[AION_CHAT_CREDENTIAL_HELPER_ENV] ? "python" : "npm";
	const file = path.join(directory, `${digest(JSON.stringify([profile, namespace]))}.json`);
	const release = await lockfile.lock(file, {
		realpath: false, stale: 30_000, retries: { retries: 75, minTimeout: 50, maxTimeout: 500 }
	});
	try {
		return await work({
			async organizationFor(token) {
				try {
					const binding = JSON.parse(await readFile(file, "utf8"));
					if (!Array.isArray(binding?.tokenHashes) || typeof binding.organizationId !== "string") {
						throw new Error("Invalid workspace binding");
					}
					return binding.tokenHashes.includes(digest(token)) ? binding.organizationId : undefined;
				} catch (error) {
					if ((error as NodeJS.ErrnoException).code === "ENOENT") return undefined;
					throw new Error(`Could not read the saved workspace for this session. ${loginInstruction()} to sign in again.`, { cause: error });
				}
			},
			async save(token, organizationId, previousToken) {
				if (!organizationId) {
					await rm(file, { force: true });
					return;
				}
				const tokenHashes = [digest(token)];
				if (previousToken && previousToken !== token) tokenHashes.push(digest(previousToken));
				const temporary = `${file}.${randomUUID()}.tmp`;
				try {
					await writeFile(temporary, JSON.stringify({ tokenHashes, organizationId }), { mode: 0o600 });
					await rename(temporary, file);
				} finally {
					await rm(temporary, { force: true });
				}
			}
		});
	} finally {
		await release();
	}
}
