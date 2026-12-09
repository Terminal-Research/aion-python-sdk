import { AccountRequests, registryTokenScopes, type AccessTokenProvider } from "./accountRequests.js";
import type { ChatCliOptions } from "../args.js";
import { AnonymousSession, trustedUrl, type AnonymousSessionStore } from "./anonymousSession.js";
import { defaultCredentialStore } from "./credentialStore.js";
import { CredentialDestinationError } from "./credentialErrors.js";
import { mergeRequestHeaders } from "./requestHeaders.js";
import { signInHint } from "./hints.js";
import { getControlPlaneApiBaseUrl, type AionEnvironmentId } from "./environment.js";
import { hashValue, isTransientAgentSource, normalizeSourceUrl, type RuntimeAgentSource } from "./agents/model.js";

/** Shared by discovery, interactive connections and headless requests. */
export class SourceCredentials {
	private readonly guests = new Map<string, AnonymousSession>();
	private readonly owners = new Map<string, string>();
	private lifetime = new AbortController();
	private readonly fetcher: typeof fetch;

	constructor(private readonly options: {
		environmentId: AionEnvironmentId;
		controlPlaneOrigin?: string;
		cli: Pick<ChatCliOptions, "token" | "headers">;
		accountToken: AccessTokenProvider;
		store?: AnonymousSessionStore;
		fetch?: typeof fetch;
	}) { this.fetcher = options.fetch ?? fetch; }

	get signal(): AbortSignal { return this.lifetime.signal; }

	isRegistry(source: RuntimeAgentSource): boolean {
		return source.type === "registry" && normalizeSourceUrl(source.url) ===
			normalizeSourceUrl(getControlPlaneApiBaseUrl(this.options.environmentId, this.options.controlPlaneOrigin));
	}

	private explicitHeaders(source: RuntimeAgentSource): Headers {
		const headers = new Headers(isTransientAgentSource(source) ? this.options.cli.headers : {});
		if (isTransientAgentSource(source) && this.options.cli.token) {
			headers.set("Authorization", `Bearer ${this.options.cli.token}`);
		}
		return headers;
	}

	private guest(source: RuntimeAgentSource): AnonymousSession {
		if (source.type === "registry" || this.explicitHeaders(source).has("Authorization")) {
			throw new Error("This source does not use a guest session.");
		}
		const key = `${source.sourceKey}:${trustedUrl(source.url).origin}`;
		let guest = this.guests.get(key);
		if (!guest) {
			guest = new AnonymousSession({
				controlPlaneUrl: getControlPlaneApiBaseUrl(this.options.environmentId, this.options.controlPlaneOrigin),
				environmentId: this.options.environmentId, sourceId: source.sourceKey,
				destinationOrigin: trustedUrl(source.url).origin,
				store: this.options.store ?? defaultCredentialStore, fetch: this.fetcher
			});
			this.guests.set(key, guest);
		}
		return guest;
	}

	/** Non-secret cache namespace, never used as an authorization assertion. */
	owner(source: RuntimeAgentSource): string | undefined { return this.owners.get(source.sourceKey); }

	async startNew(source: RuntimeAgentSource): Promise<void> {
		const guest = this.guest(source);
		this.cancelPending();
		await guest.startNew();
	}
	async retry(source: RuntimeAgentSource): Promise<void> { await this.guest(source).retry(); }

	cancelSource(source: RuntimeAgentSource): void {
		const key = `${source.sourceKey}:${trustedUrl(source.url).origin}`;
		this.guests.get(key)?.cancelPending();
	}

	/** Pin credentials to the source origin and a discovered agent to its workspace login. */
	fetch(source: RuntimeAgentSource, signal?: AbortSignal, expectedWorkspace?: string): typeof fetch {
		const destination = trustedUrl(source.url).origin;
		const epoch = this.signal;
		return async (input, init) => {
			const request = input instanceof Request ? input : undefined;
			const url = new URL(request?.url ?? String(input));
			if (url.origin !== destination || url.username || url.password) {
				throw new CredentialDestinationError(
					source, destination, url.origin, Boolean(url.username || url.password)
				);
			}
			const signals = [epoch, signal, init?.signal, request?.signal].filter(
				(value): value is AbortSignal => !!value
			);
			let lifetime = AbortSignal.any(signals);
			lifetime.throwIfAborted();
			const explicit = this.explicitHeaders(source);
			const headers = mergeRequestHeaders(init?.headers ?? request?.headers, explicit);
			const send = async (url = input, options = init) => {
				lifetime.throwIfAborted();
				const response = await this.fetcher(url, {
					...options, headers, credentials: "omit", redirect: "error", signal: lifetime
				});
				lifetime.throwIfAborted();
				return response;
			};
			let guest: AnonymousSession | undefined;
			if (this.isRegistry(source)) {
				const token = await this.options.accountToken();
				lifetime.throwIfAborted();
				if (!token) throw new Error(signInHint("This registry requires an account. Sign in"));
				const scopes = registryTokenScopes(token, this.options.controlPlaneOrigin &&
					getControlPlaneApiBaseUrl(this.options.environmentId, this.options.controlPlaneOrigin));
				if (expectedWorkspace && scopes.workspace !== expectedWorkspace) {
					throw new Error("The login workspace changed. Select the workspace again before messaging this agent.");
				}
				this.owners.set(source.sourceKey, scopes.owner);
				const session = new AccountRequests(token, rejectedAccessToken => {
					lifetime.throwIfAborted();
					return this.options.accountToken({ forceRefresh: true, rejectedAccessToken });
				});
				// Fetch consumes a Request or stream body. Keep a copy for the one possible replay.
				const streamingBody = init?.body && typeof init.body === "object" && Symbol.asyncIterator in init.body;
				let bodyRequest = request?.body || streamingBody ? new Request(input, init) : undefined;
				let first = true;
				try {
					return await session.run(accessToken => {
						headers.set("Authorization", `Bearer ${accessToken}`);
						if (!bodyRequest) return send();
						const outgoing = bodyRequest;
						bodyRequest = first ? outgoing.clone() : undefined;
						first = false;
						return send(outgoing, {});
					});
				} finally {
					if (bodyRequest?.body) void bodyRequest.body.cancel().catch(() => {});
				}
			} else if (source.type === "registry") {
				throw new Error("Account credentials are restricted to the selected control-plane registry.");
			} else if (explicit.has("Authorization")) {
				this.owners.set(source.sourceKey, `explicit:${hashValue(explicit.get("Authorization")!)}`);
			} else {
				guest = this.guest(source);
				lifetime = AbortSignal.any([lifetime, guest.signal]);
				const token = await guest.token();
				lifetime.throwIfAborted();
				headers.set("Authorization", `Bearer ${token}`);
				this.owners.set(source.sourceKey, `guest:${guest.owner}`);
			}
			const response = await send();
			if (response.status === 401) {
				await response.body?.cancel();
				lifetime.throwIfAborted();
				if (guest) { guest.reject(); await guest.token(); }
				throw new Error(signInHint("Authentication failed. Sign in again, or check the source's explicit credentials"));
			}
			return response;
		};
	}

	/** Login/source switches retire outstanding requests, not stored guests. */
	cancelPending(): void {
		this.lifetime.abort();
		this.lifetime = new AbortController();
		for (const guest of this.guests.values()) guest.cancelPending();
	}

	dispose(): void {
		this.lifetime.abort();
		for (const guest of this.guests.values()) guest.dispose();
	}
}
