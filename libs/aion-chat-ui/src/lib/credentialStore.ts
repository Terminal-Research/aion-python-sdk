import { spawn } from "node:child_process";

import { normalizeControlPlaneOrigin, type AionEnvironmentId } from "./environment.js";
import type { AnonymousSessionStore } from "./anonymousSession.js";

const SERVICE_NAME = "aion-chat";

/**
 * JSON-encoded argv for the Python credential helper used by `aion chat`.
 *
 * Direct npm/npx chat launches leave this unset and use the installed Node
 * keyring package. The Python launcher sets it so the bundled Node UI can
 * delegate WorkOS refresh-token reads and writes to Python `keyring`, avoiding
 * npm-native keyring artifacts inside the Python package. The helper owns a
 * separate Python keyring service, so it does not reuse or mutate credentials
 * created by direct npm/npx launches.
 */
export const AION_CHAT_CREDENTIAL_HELPER_ENV = "AION_CHAT_CREDENTIAL_HELPER";

/** Direct the user to the sign-in flow that owns this launcher's credentials. */
export function loginInstruction(): string {
	return process.env[AION_CHAT_CREDENTIAL_HELPER_ENV] ? "Open aion chat and enter /login" : "Run aio login";
}

export interface CredentialStore {
	getRefreshToken(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): Promise<string | undefined>;
	setRefreshToken(
		environmentId: AionEnvironmentId,
		refreshToken: string,
		controlPlaneOrigin?: string
	): Promise<void>;
	deleteRefreshToken(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): Promise<void>;
}

type CredentialHelperRequest = {
	action: "get" | "set" | "delete";
	environmentId: AionEnvironmentId;
	refreshToken?: string;
	controlPlaneOrigin?: string;
} | {
	action: "get-session" | "set-session";
	sessionKey: string;
	session?: string;
};

interface CredentialHelperResponse {
	refreshToken?: string | null;
	session?: string | null;
}

export function accountName(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): string {
	const origin = normalizeControlPlaneOrigin(environmentId, controlPlaneOrigin);
	return `${environmentId}:user${origin ? `:${encodeURIComponent(origin)}` : ""}`;
}

function originField(environmentId: AionEnvironmentId, origin?: string): { controlPlaneOrigin?: string } {
	const normalized = normalizeControlPlaneOrigin(environmentId, origin);
	return normalized ? { controlPlaneOrigin: normalized } : {};
}

function credentialError(action: string, error: unknown): Error {
	const message = error instanceof Error ? error.message : String(error);
	return new Error(
		`Unable to ${action} Aion login credentials from the operating system keychain: ${message}`
	);
}

async function loadKeyring(): Promise<typeof import("@napi-rs/keyring")> {
	const packageName = "@napi-rs/keyring";
	return import(packageName);
}

function parseCredentialHelperCommand(value: string): string[] {
	let parsed: unknown;
	try {
		parsed = JSON.parse(value);
	} catch (error) {
		throw new Error(
			`${AION_CHAT_CREDENTIAL_HELPER_ENV} must be a JSON-encoded argv array.`
		);
	}

	if (
		!Array.isArray(parsed) ||
		parsed.length === 0 ||
		!parsed.every((item): item is string => typeof item === "string" && item.length > 0)
	) {
		throw new Error(
			`${AION_CHAT_CREDENTIAL_HELPER_ENV} must be a non-empty JSON array of strings.`
		);
	}
	return parsed;
}

function parseCredentialHelperResponse(value: string): CredentialHelperResponse {
	if (!value.trim()) {
		return {};
	}
	let parsed: CredentialHelperResponse;
	try {
		parsed = JSON.parse(value) as CredentialHelperResponse;
	} catch {
		throw new Error("Credential helper returned invalid JSON.");
	}
	if (
		parsed.refreshToken !== undefined &&
		parsed.refreshToken !== null &&
		typeof parsed.refreshToken !== "string"
	) {
		throw new Error("Credential helper returned an invalid refreshToken value.");
	}
	return parsed;
}

export class HelperCredentialStore implements CredentialStore, AnonymousSessionStore {
	private readonly command: string[];

	constructor(commandValue: string) {
		this.command = parseCredentialHelperCommand(commandValue);
	}

	async getRefreshToken(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): Promise<string | undefined> {
		const response = await this.request({ action: "get", environmentId, ...originField(environmentId, controlPlaneOrigin) });
		return response.refreshToken?.trim() || undefined;
	}

	async setRefreshToken(
		environmentId: AionEnvironmentId,
		refreshToken: string,
		controlPlaneOrigin?: string
	): Promise<void> {
		await this.request({ action: "set", environmentId, refreshToken, ...originField(environmentId, controlPlaneOrigin) });
	}

	async deleteRefreshToken(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): Promise<void> {
		await this.request({ action: "delete", environmentId, ...originField(environmentId, controlPlaneOrigin) });
	}

	async getAnonymousSession(sessionKey: string): Promise<string | undefined> {
		const response = await this.request({ action: "get-session", sessionKey });
		return typeof response.session === "string" ? response.session : undefined;
	}

	async setAnonymousSession(sessionKey: string, session: string): Promise<void> {
		await this.request({ action: "set-session", sessionKey, session });
	}

	private request(request: CredentialHelperRequest): Promise<CredentialHelperResponse> {
		const [executable, ...args] = this.command;
		return new Promise((resolve, reject) => {
			const child = spawn(executable, args, {
				stdio: ["pipe", "pipe", "pipe"]
			});
			const timer = setTimeout(() => {
				child.kill();
				reject(new Error("Credential helper timed out."));
			}, 10_000);
			child.once("error", () => clearTimeout(timer));
			child.once("close", () => clearTimeout(timer));
			if (!child.stdin || !child.stdout || !child.stderr) {
				reject(new Error("Credential helper did not expose standard streams."));
				return;
			}
			let stdout = "";
			let stderr = "";

			child.stdout.setEncoding("utf8");
			child.stdout.on("data", (chunk: string) => {
				stdout += chunk;
			});
			child.stderr.setEncoding("utf8");
			child.stderr.on("data", (chunk: string) => {
				stderr += chunk;
			});
			child.on("error", reject);
			child.on("close", (code) => {
				if (code !== 0) {
					reject(
						new Error(
							stderr.trim() || `Credential helper exited with status ${code ?? "unknown"}.`
						)
					);
					return;
				}
				try {
					resolve(parseCredentialHelperResponse(stdout));
				} catch (error) {
					reject(error);
				}
			});
			child.stdin.end(JSON.stringify(request));
		});
	}
}

export class KeyringCredentialStore implements CredentialStore, AnonymousSessionStore {
	async getAnonymousSession(key: string): Promise<string | undefined> {
		const { AsyncEntry } = await loadKeyring();
		return (await new AsyncEntry(SERVICE_NAME, key).getPassword()) ?? undefined;
	}

	async setAnonymousSession(key: string, value: string): Promise<void> {
		const { AsyncEntry } = await loadKeyring();
		await new AsyncEntry(SERVICE_NAME, key).setPassword(value);
	}
	async getRefreshToken(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): Promise<string | undefined> {
		try {
			const { AsyncEntry } = await loadKeyring();
			const token = await new AsyncEntry(
				SERVICE_NAME,
				accountName(environmentId, controlPlaneOrigin)
			).getPassword();
			return token ?? undefined;
		} catch (error) {
			throw credentialError("read", error);
		}
	}

	async setRefreshToken(
		environmentId: AionEnvironmentId,
		refreshToken: string,
		controlPlaneOrigin?: string
	): Promise<void> {
		try {
			const { AsyncEntry } = await loadKeyring();
			await new AsyncEntry(SERVICE_NAME, accountName(environmentId, controlPlaneOrigin)).setPassword(
				refreshToken
			);
		} catch (error) {
			throw credentialError("store", error);
		}
	}

	async deleteRefreshToken(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): Promise<void> {
		try {
			const { AsyncEntry } = await loadKeyring();
			await new AsyncEntry(
				SERVICE_NAME,
				accountName(environmentId, controlPlaneOrigin)
			).deletePassword();
		} catch (error) {
			throw credentialError("delete", error);
		}
	}
}

export const keyringCredentialStore = new KeyringCredentialStore();

export function createDefaultCredentialStore(
	env: NodeJS.ProcessEnv = process.env
): CredentialStore & AnonymousSessionStore {
	const helperCommand = env[AION_CHAT_CREDENTIAL_HELPER_ENV];
	if (helperCommand) {
		return new HelperCredentialStore(helperCommand);
	}
	return keyringCredentialStore;
}

/**
 * Default credential store for chat UI authentication.
 *
 * Direct npm launches leave AION_CHAT_CREDENTIAL_HELPER unset and use the Node
 * keyring dependency installed by npm. Python launches set that variable to a
 * JSON-encoded helper argv so the Python package can own OS keychain access
 * without requiring npm-only native keyring dependencies inside the Poetry venv.
 */
export const defaultCredentialStore = createDefaultCredentialStore();
