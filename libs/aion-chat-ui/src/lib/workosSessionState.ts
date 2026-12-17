import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import path from "node:path";

import lockfile from "proper-lockfile";
import { resolveAionConfigDirectory } from "./chatSettings.js";
import { AION_CHAT_CREDENTIAL_HELPER_ENV } from "./credentialStore.js";
import { signInHint } from "./hints.js";

interface SavedLogin {
	loginId: string;
	organizationId?: string;
	workspaceScope?: string;
}

interface RefreshWorkspace {
	loginFor(refreshToken: string): Promise<SavedLogin>;
	save(refreshToken: string, workspaceScope: string, organizationId?: string,
		previous?: { token: string; loginId: string }): Promise<string>;
}

function digest(value: string): string {
	return createHash("sha256").update(value).digest("hex");
}

/**
 * Serialize refresh-token rotation across CLI processes. A login ID survives
 * ordinary refreshes and changes on sign-in or a confirmed workspace switch.
 * The observed token scope also detects a workspace change on an unscoped refresh.
 * Token digests bind this state to the keychain credential.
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
			async loginFor(token) {
				const tokenHash = digest(token);
				try {
					const binding = JSON.parse(await readFile(file, "utf8"));
					if (!Array.isArray(binding?.tokenHashes) || typeof binding.organizationId !== "string"
						|| (binding.loginId !== undefined && typeof binding.loginId !== "string")
						|| (binding.workspaceScope !== undefined && typeof binding.workspaceScope !== "string")) {
						throw new Error("Invalid workspace binding");
					}
					if (!binding.tokenHashes.includes(tokenHash)) return { loginId: tokenHash };
					return {
						loginId: binding.loginId ?? tokenHash,
						organizationId: binding.organizationId || undefined,
						workspaceScope: binding.workspaceScope
					};
				} catch (error) {
					if ((error as NodeJS.ErrnoException).code === "ENOENT") return { loginId: tokenHash };
					throw new Error(signInHint("Could not read the saved workspace for this session. Sign in again"), { cause: error });
				}
			},
			async save(token, workspaceScope, organizationId, previous) {
				const loginId = previous?.loginId ?? randomUUID();
				const tokenHashes = [digest(token)];
				if (previous && previous.token !== token) tokenHashes.push(digest(previous.token));
				// Older clients expect a string. An empty value leaves the refresh unscoped.
				const binding = { loginId, workspaceScope, organizationId: organizationId ?? "", tokenHashes };
				const temporary = `${file}.${randomUUID()}.tmp`;
				try {
					await writeFile(temporary, JSON.stringify(binding), { mode: 0o600 });
					await rename(temporary, file);
					return loginId;
				} finally {
					await rm(temporary, { force: true });
				}
			}
		});
	} finally {
		await release();
	}
}
