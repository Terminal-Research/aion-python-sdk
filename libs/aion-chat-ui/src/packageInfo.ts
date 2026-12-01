import packageJson from "../package.json" with { type: "json" };

export interface PackageInfo {
	name: string;
	version: string;
	repositoryUrl?: string;
	repositoryDirectory?: string;
}

export function getPackageInfo(): PackageInfo {
	const repository = packageJson.repository as
		| string
		| { url?: string; directory?: string }
		| undefined;
	const repositoryUrl =
		typeof repository === "string" ? repository : repository?.url;
	const repositoryDirectory =
		typeof repository === "string" ? undefined : repository?.directory;

	return {
		name: packageJson.name,
		version: packageJson.version,
		...(repositoryUrl ? { repositoryUrl } : {}),
		...(repositoryDirectory ? { repositoryDirectory } : {})
	};
}
