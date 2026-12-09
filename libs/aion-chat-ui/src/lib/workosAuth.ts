import { fetchCliAuthConfig, type CliAuthConfig } from "./authConfig.js";
import {
	defaultCredentialStore,
	type CredentialStore
} from "./credentialStore.js";
import { signInHint } from "./hints.js";
import { getControlPlaneApiBaseUrl, normalizeControlPlaneOrigin, type AionEnvironmentId } from "./environment.js";
import { AccountRequests, AccountSessionError, registryTokenScopes } from "./accountRequests.js";
import { withWorkOSSessionState } from "./workosSessionState.js";

const DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code";
const REFRESH_TOKEN_GRANT_TYPE = "refresh_token";
const DEFAULT_POLL_INTERVAL_SECONDS = 5;
const SLOW_DOWN_INCREMENT_SECONDS = 5;
const REFRESH_SKEW_SECONDS = 60;

interface DeviceAuthorizationResponse {
	device_code?: string;
	user_code?: string;
	verification_uri?: string;
	verification_uri_complete?: string;
	expires_in?: number;
	interval?: number;
}

interface WorkOSTokenResponse {
	access_token?: string;
	refresh_token?: string;
	accessToken?: string;
	refreshToken?: string;
	expires_in?: number;
	expiresIn?: number;
}

interface OAuthErrorResponse {
	error?: string;
	error_description?: string;
}

export interface DeviceAuthorizationPrompt {
	userCode: string;
	verificationUri: string;
	verificationUriComplete?: string;
	expiresInSeconds: number;
}

export interface LoginCallbacks {
	onDeviceAuthorization?: (
		prompt: DeviceAuthorizationPrompt
	) => void | Promise<void>;
	onPending?: () => void;
	onSlowDown?: (nextIntervalSeconds: number) => void;
}

export interface AuthSession {
	accessToken: string;
	refreshToken: string;
	expiresAt?: number;
}

export interface AuthOptions {
	controlPlaneOrigin?: string;
	fetchImpl?: typeof fetch;
	credentialStore?: CredentialStore;
	forceRefresh?: boolean;
	rejectedAccessToken?: string;
}

type CachedAccessToken = Pick<AuthSession, "accessToken" | "expiresAt"> & { loginId: string; workspaceScope: string };
const accessTokenCache = new Map<string, CachedAccessToken>();

function cacheAccessToken(profile: string, { accessToken, expiresAt }: AuthSession, loginId: string): CachedAccessToken {
	const token = { accessToken, expiresAt, loginId, workspaceScope: registryTokenScopes(accessToken).workspace };
	accessTokenCache.set(profile, token);
	return token;
}

function cacheKey(id: AionEnvironmentId, origin?: string): string {
	return JSON.stringify([id, getControlPlaneApiBaseUrl(id, origin)]);
}

// Keep the original keychain protocol for built-in environments.
function originArgs(id: AionEnvironmentId, origin?: string): [] | [string] {
	const normalized = normalizeControlPlaneOrigin(id, origin);
	return normalized ? [normalized] : [];
}

function wait(ms: number): Promise<void> {
	return new Promise((resolve) => {
		setTimeout(resolve, ms);
	});
}

function requireString(value: string | undefined, name: string): string {
	if (!value) {
		throw new Error(`WorkOS response was missing ${name}`);
	}
	return value;
}

function decodeJwtPayload(token: string): Record<string, unknown> | undefined {
	const [, payload] = token.split(".");
	if (!payload) {
		return undefined;
	}

	try {
		const decoded = Buffer.from(payload, "base64url").toString("utf8");
		const value = JSON.parse(decoded) as unknown;
		return value && typeof value === "object" && !Array.isArray(value)
			? (value as Record<string, unknown>)
			: undefined;
	} catch {
		return undefined;
	}
}

function getAccessTokenExpiresAt(
	accessToken: string,
	expiresIn: number | undefined
): number | undefined {
	if (typeof expiresIn === "number") {
		return Date.now() + expiresIn * 1000;
	}

	const exp = decodeJwtPayload(accessToken)?.exp;
	return typeof exp === "number" ? exp * 1000 : undefined;
}

function normalizeTokenResponse(response: WorkOSTokenResponse): AuthSession {
	const accessToken = requireString(
		response.access_token ?? response.accessToken,
		"access token"
	);
	const refreshToken = response.refresh_token ?? response.refreshToken;
	const expiresIn = response.expires_in ?? response.expiresIn;
	const expiresAt = getAccessTokenExpiresAt(accessToken, expiresIn);
	return {
		accessToken,
		refreshToken: requireString(refreshToken, "refresh token"),
		...(typeof expiresAt === "number" ? { expiresAt } : {})
	};
}

function tokenNeedsRefresh(session: CachedAccessToken): boolean {
	if (!session.expiresAt) {
		return false;
	}
	return Date.now() >= session.expiresAt - REFRESH_SKEW_SECONDS * 1000;
}

async function postJson(
	url: string,
	body: Record<string, string>,
	fetchImpl: typeof fetch
): Promise<Response> {
	return fetchImpl(url, {
		method: "POST",
		headers: {
			"Content-Type": "application/json"
		},
		body: JSON.stringify(body)
	});
}

async function postForm(
	url: string,
	body: Record<string, string>,
	fetchImpl: typeof fetch
): Promise<Response> {
	return fetchImpl(url, {
		method: "POST",
		headers: {
			"Content-Type": "application/x-www-form-urlencoded"
		},
		body: new URLSearchParams(body)
	});
}

async function readOAuthError(response: Response): Promise<OAuthErrorResponse> {
	try {
		return (await response.json()) as OAuthErrorResponse;
	} catch {
		return {};
	}
}

async function requestDeviceAuthorization(
	config: CliAuthConfig,
	fetchImpl: typeof fetch
): Promise<Required<Pick<DeviceAuthorizationResponse, "device_code" | "user_code" | "verification_uri" | "expires_in">> &
	Pick<DeviceAuthorizationResponse, "verification_uri_complete" | "interval">> {
	const response = await postJson(
		config.workos.deviceAuthorizationUrl,
		{ client_id: config.workos.clientId },
		fetchImpl
	);
	if (!response.ok) {
		throw new Error(
			`Failed to start WorkOS CLI login: ${response.status} ${response.statusText}`
		);
	}

	const payload = (await response.json()) as DeviceAuthorizationResponse;
	return {
		device_code: requireString(payload.device_code, "device code"),
		user_code: requireString(payload.user_code, "user code"),
		verification_uri: requireString(payload.verification_uri, "verification URI"),
		expires_in:
			typeof payload.expires_in === "number" ? payload.expires_in : 300,
		...(payload.verification_uri_complete
			? { verification_uri_complete: payload.verification_uri_complete }
			: {}),
		...(typeof payload.interval === "number" ? { interval: payload.interval } : {})
	};
}

async function pollForToken(
	config: CliAuthConfig,
	deviceCode: string,
	expiresInSeconds: number,
	initialIntervalSeconds: number,
	callbacks: LoginCallbacks,
	fetchImpl: typeof fetch
): Promise<AuthSession> {
	let intervalSeconds = Math.max(1, initialIntervalSeconds);
	const expiresAt = Date.now() + expiresInSeconds * 1000;

	while (Date.now() < expiresAt) {
		await wait(intervalSeconds * 1000);
		const response = await postForm(
			config.workos.tokenUrl,
			{
				grant_type: DEVICE_CODE_GRANT_TYPE,
				device_code: deviceCode,
				client_id: config.workos.clientId
			},
			fetchImpl
		);

		if (response.ok) {
			return normalizeTokenResponse((await response.json()) as WorkOSTokenResponse);
		}

		const error = await readOAuthError(response);
		switch (error.error) {
			case "authorization_pending":
				callbacks.onPending?.();
				break;
			case "slow_down":
				intervalSeconds += SLOW_DOWN_INCREMENT_SECONDS;
				callbacks.onSlowDown?.(intervalSeconds);
				break;
			case "access_denied":
				throw new Error("WorkOS login was denied.");
			case "expired_token":
				throw new Error("WorkOS login expired before authorization completed.");
			default:
				throw new Error(
					`WorkOS login failed: ${
						error.error_description ?? error.error ?? response.statusText
					}`
				);
		}
	}

	throw new Error("WorkOS login expired before authorization completed.");
}

async function refreshSession(
	config: CliAuthConfig,
	refreshToken: string,
	fetchImpl: typeof fetch,
	organizationId?: string
): Promise<AuthSession> {
	if (!config.workos.supportsDirectRefresh) {
		throw new AccountSessionError(signInHint("This sign-in cannot be renewed automatically. Sign in again to reconnect"));
	}

	const response = await postForm(
		config.workos.refreshTokenUrl,
		{
			grant_type: REFRESH_TOKEN_GRANT_TYPE,
			refresh_token: refreshToken,
			client_id: config.workos.clientId,
			...(organizationId ? { organization_id: organizationId } : {})
		},
		fetchImpl
	).catch((cause) => {
		throw new AccountSessionError("Could not reach the sign-in service to refresh the session. Try again.", { cause });
	});
	if (!response.ok) {
		const error = await readOAuthError(response);
		const temporary = response.status >= 500 || response.status === 429
			|| error.error === "temporarily_unavailable" || error.error === "server_error";
		if (!temporary) {
			if (response.status === 401 || error.error === "invalid_grant" || error.error === "expired_token") {
				throw new AccountSessionError();
			}
			if (response.status === 400 || response.status === 403) {
				throw new AccountSessionError(organizationId
					? signInHint("WorkOS could not authorize that workspace for this session. Sign in again and choose the workspace during sign-in")
					: signInHint(`The sign-in service rejected this login (HTTP ${response.status}). Sign in again to reconnect`));
			}
		}
		throw new AccountSessionError(`The sign-in service could not refresh the session (HTTP ${response.status}). Try again.`);
	}

	return normalizeTokenResponse((await response.json()) as WorkOSTokenResponse);
}

export async function loginWithWorkOS(
	environmentId: AionEnvironmentId,
	callbacks: LoginCallbacks = {},
	options: AuthOptions = {}
): Promise<AuthSession> {
	const controlPlaneOrigin = normalizeControlPlaneOrigin(environmentId, options.controlPlaneOrigin);
	const fetchImpl = options.fetchImpl ?? fetch;
	const credentialStore = options.credentialStore ?? defaultCredentialStore;
	const config = await fetchCliAuthConfig(environmentId, fetchImpl, controlPlaneOrigin);
	const deviceAuthorization = await requestDeviceAuthorization(config, fetchImpl);
	await callbacks.onDeviceAuthorization?.({
		userCode: deviceAuthorization.user_code,
		verificationUri: deviceAuthorization.verification_uri,
		...(deviceAuthorization.verification_uri_complete
			? { verificationUriComplete: deviceAuthorization.verification_uri_complete }
			: {}),
		expiresInSeconds: deviceAuthorization.expires_in
	});

	const session = await pollForToken(
		config,
		deviceAuthorization.device_code,
		deviceAuthorization.expires_in,
		deviceAuthorization.interval ?? DEFAULT_POLL_INTERVAL_SECONDS,
		callbacks,
		fetchImpl
	);
	const profile = cacheKey(environmentId, controlPlaneOrigin);
	await withWorkOSSessionState(profile, async (state) => {
		await credentialStore.setRefreshToken(environmentId, session.refreshToken, ...originArgs(environmentId, controlPlaneOrigin));
		const loginId = await state.save(session.refreshToken, registryTokenScopes(session.accessToken).workspace);
		cacheAccessToken(profile, session, loginId);
	});
	return session;
}

interface WorkspaceLoginSession {
	requests: AccountRequests;
	organizationId?: string;
	switchOrganization(organizationId: string, confirm: (requests: AccountRequests) => Promise<void>): Promise<void>;
}

/** Read or switch the same device login while holding its credential lock. */
export async function withStoredWorkOSLogin<T>(
	environmentId: AionEnvironmentId, options: AuthOptions, use: (login: WorkspaceLoginSession) => Promise<T>
): Promise<T | undefined> {
	const origin = normalizeControlPlaneOrigin(environmentId, options.controlPlaneOrigin);
	const profile = cacheKey(environmentId, origin);
	const store = options.credentialStore ?? defaultCredentialStore;
	const args = originArgs(environmentId, origin);
	const fetchImpl = options.fetchImpl ?? fetch;
	return withWorkOSSessionState(profile, async (state) => {
		const stored = await store.getRefreshToken(environmentId, ...args);
		if (!stored) {
			accessTokenCache.delete(profile);
			return undefined;
		}
		const { loginId, organizationId: pin, workspaceScope } = await state.loginFor(stored);
		let refreshToken = stored;
		let config: CliAuthConfig | undefined;
		async function rotate(requestedOrganization?: string, retainedOrganization?: string, retainedScope?: string) {
			config ??= await fetchCliAuthConfig(environmentId, fetchImpl, origin).catch(cause => {
				throw new AccountSessionError("Could not load the sign-in configuration to refresh the session. Try again.", { cause });
			});
			const next = await refreshSession(config, refreshToken, fetchImpl, requestedOrganization);
			// Both keychain values resolve to the retained workspace if interrupted.
			// Always save the provider's rotated credential, even if the metadata write fails.
			try {
				const scope = retainedScope ?? registryTokenScopes(next.accessToken).workspace;
				await state.save(next.refreshToken, scope, retainedOrganization, { token: refreshToken, loginId });
			} finally {
				accessTokenCache.delete(profile);
				await store.setRefreshToken(environmentId, next.refreshToken, ...args);
				refreshToken = next.refreshToken;
			}
			return next;
		}
		async function renewCurrent() {
			const next = await rotate(pin, pin);
			if (pin && decodeJwtPayload(next.accessToken)?.org_id !== pin) {
				throw new AccountSessionError(signInHint("WorkOS returned a different workspace for this login. Sign in again"));
			}
			return cacheAccessToken(profile, next, loginId);
		}
		let session = accessTokenCache.get(profile);
		if (!session || session.loginId !== loginId || tokenNeedsRefresh(session)
			|| (options.forceRefresh && (!options.rejectedAccessToken || session.accessToken === options.rejectedAccessToken))
			|| (workspaceScope !== undefined && session.workspaceScope !== workspaceScope)
			|| (pin && decodeJwtPayload(session.accessToken)?.org_id !== pin)) {
			session = await renewCurrent();
		}
		const currentScope = session.workspaceScope;
		const current = new AccountRequests(session.accessToken, async () => (await renewCurrent()).accessToken);
		const claim = decodeJwtPayload(current.accessToken)?.org_id;
		const currentOrganizationId = typeof claim === "string" ? claim : undefined;
		return use({
			requests: current,
			organizationId: currentOrganizationId,
			async switchOrganization(organizationId, confirm) {
				// Preserve the original binding until Aion confirms the target workspace.
				async function issueForTarget() {
					const next = await rotate(organizationId, pin ?? currentOrganizationId, currentScope);
					if (decodeJwtPayload(next.accessToken)?.org_id !== organizationId) {
						throw new Error("WorkOS returned a token for a different organization.");
					}
					return next;
				}
				let next = await issueForTarget();
				await confirm(new AccountRequests(next.accessToken, async () => {
					next = await issueForTarget();
					return next.accessToken;
				}));
				const selectedLoginId = await state.save(next.refreshToken, registryTokenScopes(next.accessToken).workspace, organizationId);
				cacheAccessToken(profile, next, selectedLoginId);
			}
		});
	});
}

/** Reuse an unexpired access token only while the same saved login and workspace are active. */
export async function getStoredAccessToken(
	environmentId: AionEnvironmentId,
	options: AuthOptions = {}
): Promise<string | undefined> {
	return withStoredWorkOSLogin(environmentId, options, async (login) => login.requests.accessToken);
}
