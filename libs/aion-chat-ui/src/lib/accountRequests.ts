import { createHash } from "node:crypto";
import { hashValue } from "./agents/model.js";
import { loginInstruction } from "./credentialStore.js";
import { GraphQLRequestError } from "./graphql/client.js";

export type AccessTokenProvider = (request?: {
	forceRefresh?: boolean;
	rejectedAccessToken?: string;
}) => Promise<string | undefined>;

export class AccountSessionError extends Error {
	constructor(message = `Your Aion session has ended. ${loginInstruction()} to reconnect.`, options?: ErrorOptions) {
		super(message, options);
		this.name = "AccountSessionError";
	}
}

/** Identify a login across token renewals. The API verifies the actual bearer. */
export function registryTokenScopes(token: string, origin?: string): { owner: string; workspace: string } {
	let account = token;
	let workspace = token;
	try {
		const claims = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString());
		if (typeof claims.sub === "string") {
			account = `${claims.iss}:${claims.sub}`;
			workspace = JSON.stringify([claims.iss, claims.sub, claims.org_id]);
		}
	} catch { /* An opaque credential can only be matched to itself. */ }
	return {
		owner: "account:" + hashValue(origin ? `${origin}:${account}` : account),
		workspace: createHash("sha256").update(workspace).digest("hex")
	};
}

/** Retry a rejected request once, using credentials for its original account and workspace. */
export class AccountRequests {
	constructor(private token: string, private readonly refresh: (rejected: string) => Promise<string | undefined>) {}

	get accessToken(): string { return this.token; }

	async run<T>(send: (token: string) => Promise<T>): Promise<T> {
		for (let attempt = 0; ; attempt++) {
			const token = this.token;
			try {
				const result = await send(token);
				if (!(result instanceof Response) || result.status !== 401) return result;
				await result.body?.cancel();
			} catch (error) {
				if (!(error instanceof GraphQLRequestError && error.status === 401)) throw error;
			}
			if (attempt === 1) throw new AccountSessionError();
			const next = this.token === token ? await this.refresh(token) : this.token;
			if (!next) throw new AccountSessionError();
			if (registryTokenScopes(next).workspace !== registryTokenScopes(token).workspace) {
				throw new AccountSessionError("The active account or workspace changed. Run the command again in the intended workspace.");
			}
			this.token = next;
		}
	}
}

/** A supplied key is sent once. A saved login can renew and replay this operation. */
export type AccountCredential = string | AccountRequests;

export function withAccountToken<T>(credential: AccountCredential, send: (token: string) => Promise<T>): Promise<T> {
	return typeof credential === "string" ? send(credential) : credential.run(send);
}
