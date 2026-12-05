"""Run both public CLI entry points against one authenticated catalog fixture."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[3]


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Catalog:
    def __init__(self, directory: Path, aio_launcher: Path):
        self.cwd = directory
        self.home = directory / "home"
        self.home.mkdir()
        self.aio_launcher = aio_launcher
        self.workspace, self.skill = str(uuid4()), str(uuid4())
        self.key_workspaces = {"local-fixture": self.workspace, "other-workspace-key": str(uuid4())}
        self.publisher = str(uuid4())
        self.skills, self.releases, self.requests = {}, {}, []
        self.withdrawn = set()
        self.corrupt = False
        self.reports, self.fail_report = [], False
        self.denied_reports = set()
        self.release = self.publish("first")
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def workspace(self):
                scheme, _, key = self.headers.get("Authorization", "").partition(" ")
                return owner.key_workspaces.get(key) if scheme == "Bearer" else None

            def do_GET(self):
                parts = urlsplit(self.path).path.strip("/").split("/")
                if self.workspace() is None:
                    return self.send_error(401)
                owner.requests.append(tuple(parts))
                if len(parts) != 5 or parts[::2] != ["skills", "releases", "archive"]:
                    return self.send_error(404)
                release = owner.releases.get(parts[3])
                if not release or release[0]["skillId"] != parts[1]:
                    return self.send_error(404)
                return self.reply(b"corrupt" if owner.corrupt else release[1])

            def do_POST(self):
                workspace = self.workspace()
                if workspace is None:
                    return self.send_error(401)
                if self.path != "/api/graphql":
                    return self.send_error(404)
                envelope = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                variables = envelope["variables"]
                document = envelope["query"]
                def error(code):
                    return self.reply({"errors": [{"message": code, "extensions": {"code": code}}]})

                if "query InstallableSkillMatches(" in document:
                    owner.requests.append(("graphql", "resolve"))
                    name = variables["name"].lower()
                    matches = [s for s in owner.skills.values()
                               if name in (s["canonicalName"].lower(), s["displayName"].lower())]
                    matches.sort(key=lambda skill: skill["organizationId"] != workspace)
                    offset, limit = variables["offset"], variables["limit"]
                    return self.reply({"data": {"installableSkillMatches": {
                        "items": matches[offset:offset + limit], "hasMore": offset + limit < len(matches)}}})
                skill = variables["skillId"]
                owner.requests.append(("graphql", skill))
                if "query InstallableSkill(" in document:
                    if skill not in owner.skills:
                        return error("NOT_FOUND")
                    return self.reply({"data": {"installableSkill": owner.skills[skill]}})
                release_id = variables["releaseId"]
                release = owner.releases.get(release_id)
                if not release or release[0]["skillId"] != skill:
                    return error("NOT_FOUND")
                if "query InstallableSkillRelease(" in document:
                    manifest = release[0]
                    members = [{"path": path, **pin} for path, pin in manifest["members"].items()]
                    return self.reply({"data": {"installableSkillRelease": {**manifest, "members": members}}})
                if "mutation ReportSkillInstallation(" in document:
                    event = {key: variables[key] for key in ("operationId", "occurredAt")}
                    owner.reports.append((workspace, skill, release_id, event))
                    if release_id in owner.denied_reports:
                        return error("NOT_FOUND")
                    if owner.fail_report:
                        return error("SERVICE_UNAVAILABLE")
                    return self.reply({"data": {"reportSkillInstallation": True}})
                return self.send_error(400)

            def reply(self, value):
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", "application/octet-stream" if isinstance(value, bytes) else "application/json")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.env = {**os.environ, "AION_USER_API_KEY": "local-fixture",
                    "HOME": str(self.home), "USERPROFILE": str(self.home),
                    "XDG_CONFIG_HOME": str(directory / "config"),
                    "XDG_STATE_HOME": str(directory / "state")}
        for name in ("AION_CODEX_SKILLS_DIR", "AION_CLAUDE_CODE_SKILLS_DIR", "AION_DEEPAGENTS_SKILLS_DIR",
                     "AION_ANTIGRAVITY_SKILLS_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            self.env.pop(name, None)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def publish(self, body, skill=None, *, canonical_name="example"):
        skill = skill or self.skill
        release = str(uuid4())
        root = f"---\nname: {canonical_name}\ndescription: Example skill\n---\n{body}\n".encode()
        files = {"SKILL.md": root, "scripts/example.sh": b"#!/bin/sh\nexit 0\n"}
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for key, value in files.items():
                archive.writestr(key, value)
        raw = out.getvalue()
        manifest = {"id": release, "skillId": skill, "name": canonical_name,
                    "archive": {"sha256": sha(raw), "byteSize": len(raw)},
                    "members": {p: {"sha256": sha(v), "byteSize": len(v),
                                    "executable": p.startswith("scripts/")} for p, v in files.items()}}
        self.releases[release] = (manifest, raw)
        self.skills[skill] = {"id": skill, "releaseId": release, "canonicalName": canonical_name,
                              "displayName": canonical_name.capitalize(), "publisherId": self.publisher,
                              "organizationId": self.workspace, "organizationName": "Fixture"}
        return release

    def run(self, client, *args, ok=True, env=None):
        if client == "aio":
            command = ["node", str(self.aio_launcher)]
        else:
            command = [sys.executable, "-m", "aion.cli.cli"]
        result = subprocess.run([*command, *args], env={**self.env, **(env or {})},
                                cwd=self.cwd, capture_output=True, text=True, timeout=45)
        assert (result.returncode == 0) == ok, result.stdout + result.stderr
        return result.stdout + result.stderr

    def skills_command(self, client, *args, **kwargs):
        return self.run(client, "skills", *args, **kwargs)

    @property
    def data(self):
        return json.loads((self.cwd / ".aion/skills/installations.json").read_text())


@pytest.fixture(scope="module")
def aio_launcher(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Stage the real npm launcher and the committed SDK bundle in the npm layout."""
    source = ROOT / "libs/aion-chat-ui"
    package = tmp_path_factory.mktemp("aio")
    manifest = source / "package.json"
    entry_point = json.loads(manifest.read_text())["bin"]["aio"]
    launcher = package / entry_point
    launcher.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(manifest, package / "package.json")
    shutil.copy(source / entry_point, launcher)
    (package / "dist").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "src/aion/cli/bin/cli.mjs", package / "dist/cli.mjs")
    return launcher


@pytest.fixture
def catalog(tmp_path, aio_launcher):
    fixture = Catalog(tmp_path, aio_launcher)
    try:
        fixture.run("aio", "env", "development", fixture.origin)
        yield fixture
    finally:
        fixture.close()


@pytest.mark.parametrize(("first", "other"), [("aion", "aio"), ("aio", "aion")])
def test_addressed_install_during_withdrawal(catalog, first, other):
    c = catalog
    c.withdrawn.add(c.skill)
    c.skills_command(first, "install", "Example", "-a", "codex", "-y")
    c.skills_command(other, "install", c.skill, "--release", c.release, "-a", "claude-code", "-y")
    assert {r["releaseId"] for r in c.data["locations"]} == {c.release}
    assert any(req[1] == "resolve" for req in c.requests)
    assert not any(req[1] == "search" for req in c.requests)
    assert c.reports[0][2] == c.release


@pytest.mark.parametrize(("first", "other"), [("aion", "aio"), ("aio", "aion")])
def test_uuid_selects_only_the_id_even_when_another_skill_has_that_name(catalog, first, other):
    c = catalog
    namesake_id = str(uuid4())
    namesake_release = c.publish("namesake", namesake_id, canonical_name=c.skill)
    c.skills_command(first, "install", f" {c.skill.upper()} ", "-a", "codex", "-y")
    assert c.requests[0] == ("graphql", c.skill)
    assert {req[1] for req in c.requests} == {c.skill}

    c.skills_command(other, "install", namesake_id, "--release", namesake_release.upper(),
                     "-a", "claude-code", "-y")
    updated_release = c.publish("updated original")
    c.requests.clear()
    c.skills_command(other, "update", c.skill)
    assert {req[1] for req in c.requests} == {c.skill}
    records = {r["skillId"]: r for r in c.data["locations"]}
    assert records[c.skill]["releaseId"] == updated_release
    assert records[namesake_id]["releaseId"] == records[namesake_id]["pin"] == namesake_release
    assert "updated original" in (c.cwd / ".agents/skills/example/SKILL.md").read_text()
    assert "namesake" in (c.cwd / ".claude/skills" / c.skill / "SKILL.md").read_text()

    c.requests.clear()
    c.skills_command(first, "update", "  EXAMPLE  ")
    assert {req[1] for req in c.requests} == {c.skill}

    missing_id = str(uuid4())
    c.skills[namesake_id]["displayName"] = missing_id
    c.requests.clear()
    c.skills_command(first, "install", missing_id, "-a", "codex", "-y", ok=False)
    assert c.requests == [("graphql", missing_id)]


@pytest.mark.parametrize("client", ["aio", "aion"])
def test_workspace_override_and_invalid_api_key_fail_before_catalog_access(catalog, client):
    for command in ("install", "update"):
        error = catalog.skills_command(client, command, catalog.skill, "--workspace", str(uuid4()), ok=False)
        assert "--workspace" in error
    error = catalog.skills_command(client, "install", catalog.skill, "-a", "codex",
                                   env={"AION_USER_API_KEY": "invalid-key"}, ok=False)
    assert "HTTP 401" in error
    assert not catalog.requests


def test_blank_selector_cannot_advance_pinned_installations(catalog):
    c = catalog
    c.skills_command("aio", "install", c.skill, "--release", c.release, "-a", "codex", "-y")
    newer = c.publish("new release")
    c.requests.clear()
    for client in ("aion", "aio"):
        for selector in ("", "  "):
            message = c.skills_command(client, "update", selector, "--force", ok=False)
            assert "cannot be blank" in message
    assert c.requests == []
    record = c.data["locations"][0]
    assert record["releaseId"] == record["pin"] == c.release

    c.skills_command("aion", "update", "--force")
    record = c.data["locations"][0]
    assert record["releaseId"] == record["pin"] == newer


@pytest.mark.parametrize(("first", "other"), [("aion", "aio"), ("aio", "aion")])
def test_pin_update_across_clients(catalog, first, other):
    c = catalog
    for client in (first, other):
        for command in ("install", "update"):
            help_text = c.run(client, "skills", command, "--help")
            assert "pin" in help_text and "--force" in help_text and "--release" in help_text
            assert "antigravity" in help_text
    c.skills_command(first, "install", "example", "-a", "codex", "-a", "deepagents", "-a", "claude-code", "-y")
    records = c.data["locations"]
    assert {r["archiveSha256"] for r in records} == {c.releases[c.release][0]["archive"]["sha256"]}
    assert len(records) == 2
    assert {frozenset(r["hosts"]) for r in records} == {frozenset(("codex", "deepagents")), frozenset(("claude-code",))}
    roots = [c.cwd / p / "skills/example" for p in (".agents", ".claude")]
    assert roots[0].resolve() == roots[1].resolve()
    assert os.stat(roots[1] / "scripts/example.sh").st_mode & 0o111
    assert "No matching installation" in c.skills_command(
        other, "update", c.skill, "-a", "antigravity", ok=False)
    c.skills_command(other, "install", c.skill, "-a", "*", "--release", c.release)
    shared = next(row for row in c.data["locations"] if "codex" in row["hosts"])
    assert set(shared["hosts"]) == {"codex", "deepagents", "antigravity"}
    assert {r["pin"] for r in c.data["locations"]} == {c.release}
    old = (roots[0] / "SKILL.md").read_bytes()
    newer = c.publish("second")
    c.env["AION_USER_API_KEY"] = "other-workspace-key"
    assert "Skipped" in c.skills_command(other, "update")
    assert (roots[0] / "SKILL.md").read_bytes() == old
    c.corrupt = True
    assert "integrity" in c.skills_command(other, "update", "--force", ok=False)
    assert (roots[0] / "SKILL.md").read_bytes() == old
    assert {r["pin"] for r in c.data["locations"]} == {c.release}
    c.corrupt = False
    (roots[1] / "SKILL.md").write_text("local edit")
    (roots[1] / "obsolete.txt").write_text("remove on update")
    c.skills_command(other, "update", "--force")
    assert not (roots[1] / "obsolete.txt").exists()
    assert all("second" in (r / "SKILL.md").read_text() for r in roots)
    assert {r["pin"] for r in c.data["locations"]} == {newer}
    before = sum(p[-1] == "archive" for p in c.requests)
    c.skills_command(first, "update", c.skill)
    assert sum(p[-1] == "archive" for p in c.requests) == before


@pytest.mark.parametrize(("global_scope", "host", "first", "other"), [
    (False, "deepagents", "aio", "aion"),
    (True, "deepagents", "aio", "aion"),
    (False, "antigravity", "aio", "aion"),
    (False, "antigravity", "aion", "aio"),
])
def test_adding_a_host_inherits_only_its_destinations_pin(catalog, global_scope, host, first, other):
    c = catalog
    scope = ["--global"] if global_scope else []
    shared = c.cwd / ("user-agents" if global_scope else ".agents/skills")
    independent = c.cwd / ("user-claude" if global_scope else ".claude/skills")
    registry_path = c.cwd / ("state/aion/skills/installations.json" if global_scope else ".aion/skills/installations.json")
    if global_scope:
        c.env.update(AION_CODEX_SKILLS_DIR=str(shared), AION_DEEPAGENTS_SKILLS_DIR=str(shared),
                     AION_CLAUDE_CODE_SKILLS_DIR=str(independent))

    def locations():
        return {Path(row["directory"]): row for row in json.loads(registry_path.read_text())["locations"]}

    c.skills_command(first, "install", c.skill, "-a", "codex", "--release", c.release, *scope)
    entry = locations()[shared]["entryId"]
    c.requests.clear()
    c.skills_command(other, "install", c.skill, "-a", host, *scope)
    attached = locations()[shared]
    assert attached.get("pin") == attached["releaseId"] == c.release
    assert set(attached["hosts"]) == {"codex", host}
    assert attached["entryId"] == entry and not any(req[-1] == "archive" for req in c.requests)
    assert [r[2] for r in c.reports] == [c.release]

    newer = c.publish("second")
    assert "Skipped" in c.skills_command(first, "update", c.skill, "-a", host, *scope)
    c.skills_command(other, "install", c.skill, "-a", host, "-a", "claude-code", *scope)
    assert locations()[shared]["releaseId"] == c.release
    assert locations()[independent]["releaseId"] == newer and "pin" not in locations()[independent]
    assert "first" in (shared / "example/SKILL.md").read_text()
    assert "second" in (independent / "example/SKILL.md").read_text()
    assert [r[2] for r in c.reports] == [c.release, newer]

    latest = c.publish("third")
    c.skills_command(other, "update", c.skill, "-a", host, "--force", *scope)
    assert locations()[shared]["releaseId"] == locations()[shared]["pin"] == latest
    assert locations()[independent]["releaseId"] == newer and "pin" not in locations()[independent]


def test_version_one_registry_preserves_a_shared_pin_and_pending_report(catalog):
    c = catalog
    c.fail_report = True
    c.skills_command("aio", "install", c.skill, "-a", "codex", "--release", c.release)
    registry = c.data
    original_report = registry["pending"][0]
    row = {k: v for k, v in registry["locations"][0].items() if k not in ("host", "hosts", "pin")}
    alias = c.cwd / "skills-alias"
    alias.symlink_to(row["directory"], target_is_directory=True)
    registry["version"] = 1
    registry["locations"] = [
        {**row, "host": "deepagents", "directory": str(alias)},
        {**row, "host": "codex", "pin": c.release},
    ]
    (c.cwd / ".aion/skills/installations.json").write_text(json.dumps(registry))
    c.publish("second")
    c.requests.clear()
    assert "Skipped" in c.skills_command("aion", "update", c.skill, "-a", "deepagents")
    migrated = c.data
    assert migrated["version"] == 2 and len(migrated["locations"]) == 1
    location = migrated["locations"][0]
    assert set(location["hosts"]) == {"codex", "deepagents"} and "host" not in location
    assert location["directory"] == row["directory"] and location["entryId"] == row["entryId"]
    assert location["releaseId"] == location["pin"] == c.release
    assert migrated["transaction"] == registry["transaction"] and migrated["pending"] == [original_report]
    assert not any(req[-1] == "archive" for req in c.requests)
    c.fail_report = False
    c.skills_command("aio", "update", c.skill)
    assert c.data["pending"] == [] and c.reports[-1][3]["operationId"] == original_report["operationId"]


def test_legacy_pin_without_an_entry_id_can_restore_a_missing_installation(catalog):
    c = catalog
    c.skills_command("aio", "install", c.skill, "-a", "codex", "--release", c.release)
    registry = c.data
    row = {k: v for k, v in registry["locations"][0].items() if k not in ("hosts", "entryId")}
    registry.update(version=1, locations=[{**row, "host": "codex"}])
    (c.cwd / ".aion/skills/installations.json").write_text(json.dumps(registry))
    c.publish("second")
    target = c.cwd / ".agents/skills/example"
    assert "--force" in c.skills_command("aion", "install", c.skill, "-a", "deepagents", ok=False)
    assert "first" in (target / "SKILL.md").read_text()
    target.unlink()
    c.skills_command("aio", "install", c.skill, "-a", "deepagents")
    restored = c.data["locations"][0]
    assert restored["entryId"] and restored["pin"] == restored["releaseId"] == c.release
    assert set(restored["hosts"]) == {"codex", "deepagents"}
    assert "first" in (target / "SKILL.md").read_text()


def test_reinstall_of_distinct_pins_commits_all_destinations_together(catalog):
    c = catalog
    c.skills_command("aio", "install", c.skill, "-a", "codex", "--release", c.release)
    second = c.publish("second")
    c.skills_command("aio", "install", c.skill, "-a", "claude-code", "--release", second)
    c.publish("third")
    before = c.data
    roots = [c.cwd / folder / "skills/example" for folder in (".agents", ".claude")]
    objects = [root.resolve() for root in roots]
    archive = c.releases[second][0]["archive"]
    digest = archive["sha256"]
    archive["sha256"] = "0" * 64
    options = ("-a", "deepagents", "-a", "claude-code", "--copy")
    assert "integrity" in c.skills_command("aion", "install", c.skill, *options, ok=False)
    assert c.data == before and [root.resolve() for root in roots] == objects
    archive["sha256"] = digest
    c.skills_command("aio", "install", c.skill, *options)
    assert all(not root.is_symlink() for root in roots)
    assert "first" in (roots[0] / "SKILL.md").read_text()
    assert "second" in (roots[1] / "SKILL.md").read_text()
    for row in c.data["locations"]:
        assert row["pin"] == row["releaseId"]
        assert row["archiveSha256"] == c.releases[row["releaseId"]][0]["archive"]["sha256"]
    assert [r[2] for r in c.reports] == [c.release, second]
    for root in roots:
        shutil.rmtree(root)
    c.skills_command("aion", "install", c.skill, *options)
    reports = c.reports[2:]
    assert {r[2] for r in reports} == {c.release, second}
    assert len({r[3]["operationId"] for r in reports}) == len(reports) == 2


def test_unmanaged_and_different_skills_require_force(catalog):
    c = catalog
    unmanaged = c.cwd / ".claude/skills/example"
    unmanaged.mkdir(parents=True)
    (unmanaged / "keep").write_text("custom")
    assert "--force" in c.skills_command("aio", "install", c.skill, "-a", "claude-code", "-y", ok=False)
    assert (unmanaged / "keep").read_text() == "custom"
    c.skills_command("aion", "install", c.skill, "-a", "claude-code", "-a", "codex", "--copy", "--force")
    assert not unmanaged.is_symlink()
    (unmanaged / "SKILL.md").write_text("different")
    assert "first" in (c.cwd / ".agents/skills/example/SKILL.md").read_text()
    other_id = str(uuid4())
    c.publish("other", other_id)
    c.skills[c.skill]["publisher"] = {"handle": "mira"}
    c.skills[other_id].update(publisherId=str(uuid4()), publisher={"name": "\x1b[1mSam\x1b[0m"},
                              organizationId=str(uuid4()), organizationName="Partner\nWorkspace",
                              sourcePath="team/example")
    for cli in ("aion", "aio"):
        error = c.skills_command(cli, "install", "example", "-a", "codex", "-y", ok=False)
        assert f"1. Example · @mira · Fixture · {c.skill}" in error
        assert f"2. Example · Sam · Partner Workspace · team/example · {other_id}" in error.splitlines()
    assert "--force" in c.skills_command("aio", "install", other_id, "-a", "codex", "-y", ok=False)
    c.skills_command("aio", "install", other_id, "-a", "codex", "--force")
    assert "other" in (c.cwd / ".agents/skills/example/SKILL.md").read_text()
    assert (unmanaged / "SKILL.md").read_text() == "different"


def test_unusable_antigravity_directory_leaves_other_global_hosts_available(catalog):
    c = catalog
    (c.home / ".gemini").write_text("occupied")
    (c.home / ".claude").mkdir()
    c.skills_command("aio", "install", c.skill, "--global", "--yes")
    assert "first" in (c.home / ".claude/skills/example/SKILL.md").read_text()
    assert (c.home / ".gemini").read_text() == "occupied"


def test_antigravity_detection_requires_a_host_specific_directory(catalog):
    c = catalog
    gemini = c.home / ".gemini"
    gemini.mkdir()
    (c.cwd / ".agents/skills").mkdir(parents=True)
    c.skills_command("aio", "install", c.skill, "--yes")
    assert set(c.data["locations"][0]["hosts"]) == {"codex", "deepagents"}

    (gemini / "antigravity-cli").mkdir()
    c.skills_command("aion", "install", c.skill, "--yes")
    assert set(c.data["locations"][0]["hosts"]) == {"codex", "deepagents", "antigravity"}
    assert len(c.reports) == 1


@pytest.mark.parametrize("scope", [[], ["--global"]], ids=["project", "global"])
def test_antigravity_detects_the_existing_override_and_protects_its_contents(catalog, scope):
    c = catalog
    custom = c.cwd / "custom-skills"
    c.env["AION_ANTIGRAVITY_SKILLS_DIR"] = str(custom)
    assert "No host detected" in c.skills_command("aio", "install", c.skill, "--yes", *scope, ok=False)
    skill_dir = custom / "example"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("my local skill")
    assert "--force" in c.skills_command("aio", "install", c.skill, "--yes", *scope, ok=False)
    assert (skill_dir / "SKILL.md").read_text() == "my local skill"
    c.skills_command("aion", "install", c.skill, "--yes", "--force", *scope)
    assert "first" in (skill_dir / "SKILL.md").read_text()


@pytest.mark.parametrize("mode", [[], ["--copy"]], ids=["link", "copy"])
def test_antigravity_global_update_preserves_other_destinations(catalog, mode):
    c = catalog
    c.skills_command("aio", "install", c.skill, "-a", "antigravity")
    c.skills_command("aion", "install", c.skill, "-g", "-a", "antigravity", "-a", "claude-code", *mode)
    target = c.home / ".gemini/config/skills/example"
    c.publish("new release")
    c.skills_command("aio", "update", "-g", "-a", "antigravity")

    assert (target.is_symlink() or target.is_junction()) == (not mode)
    assert "new release" in (target / "SKILL.md").read_text()
    assert (target / "scripts/example.sh").read_text() == "#!/bin/sh\nexit 0\n"
    assert "first" in (c.cwd / ".agents/skills/example/SKILL.md").read_text()
    assert "first" in (c.home / ".claude/skills/example/SKILL.md").read_text()


def test_global_scope_and_member_verification(catalog):
    c = catalog
    env = {"AION_CODEX_SKILLS_DIR": str(c.cwd / "user-host")}
    c.skills_command("aio", "install", c.skill, "-g", "-a", "codex", env=env)
    assert (c.cwd / "user-host/example/SKILL.md").exists()
    assert (c.cwd / "state/aion/skills/installations.json").exists()
    assert not (c.cwd / ".aion").exists()
    c.releases[c.release][0]["members"]["SKILL.md"]["sha256"] = "0" * 64
    assert "integrity" in c.skills_command("aion", "install", c.skill, "-a", "codex", ok=False)
    assert not (c.cwd / ".agents/skills/example").exists()


@pytest.mark.parametrize("another_project", [False, True], ids=["rollback", "shared-host-takeover"])
def test_interrupted_filesystem_swap_recovers_the_previous_release(catalog, another_project, monkeypatch):
    c = catalog
    c.skills_command("aio", "install", c.skill, "-a", "*", "--release", c.release)
    c.publish("new")
    hook = c.cwd / "interrupt.cjs"
    hook.write_text("""
const fs = require('node:fs').promises;
const rename = fs.rename.bind(fs);
let swaps = 0;
fs.rename = async (from, to) => {
 if (String(from).endsWith('.new') && ++swaps === 2) process.exit(97);
 return rename(from,to);
};
""")
    c.skills_command("aio", "update", "--force", env={"NODE_OPTIONS": "--require=" + str(hook)}, ok=False)
    assert (c.cwd / ".aion/skills/transaction.json").exists()
    shared = c.cwd / ".agents/skills"
    if another_project:
        second_project = c.cwd / "other-project"
        second_project.mkdir()
        with monkeypatch.context() as patch:
            patch.setattr(c, "cwd", second_project)
            c.skills_command("aio", "install", c.skill, "-a", "codex", "--copy", "--force",
                             env={"AION_CODEX_SKILLS_DIR": str(shared)})
        (shared / "example/notes.txt").write_text("keep this project's edit")
    c.skills_command("aion", "update")
    assert not (c.cwd / ".aion/skills/transaction.json").exists()
    assert "first" in (c.cwd / ".claude/skills/example/SKILL.md").read_text()
    if another_project:
        assert "new" in (shared / "example/SKILL.md").read_text()
        assert (shared / "example/notes.txt").read_text() == "keep this project's edit"
    else:
        assert "first" in (shared / "example/SKILL.md").read_text()
    assert {r["pin"] for r in c.data["locations"]} == {c.release}

def test_replacement_at_a_recorded_path_remains_unmanaged(catalog):
    c = catalog
    c.skills_command("aio", "install", c.skill, "-a", "codex")
    target = c.cwd / ".agents/skills/example"
    target.unlink()
    target.mkdir()
    (target / "custom").write_text("keep")
    c.publish("new")
    assert "--force" in c.skills_command("aion", "update", "-y", ok=False)
    assert (target / "custom").read_text() == "keep"
    c.skills_command("aion", "update", "--force")
    assert "new" in (target / "SKILL.md").read_text()

@pytest.mark.parametrize(("first", "other"), [("aio", "aion"), ("aion", "aio")])
def test_reports_follow_committed_installs_and_replay_across_clients(catalog, first, other):
    c = catalog
    c.fail_report = True
    assert "pending" in c.skills_command(first, "install", c.skill, "-a", "*")
    assert len(c.reports) == 1 and len(c.data["pending"]) == 1
    assert (c.cwd / ".agents/skills/example/SKILL.md").is_file()
    original = c.reports[0]
    assert original[0] == c.workspace
    registry = c.data
    assert "workspace" not in registry["pending"][0]
    if first == "aion":
        # Reports saved by older clients include the workspace UUID.
        registry["pending"][0]["workspace"] = c.workspace
        (c.cwd / ".aion/skills/installations.json").write_text(json.dumps(registry))
    c.fail_report = False
    c.skills_command(other, "update", env={"AION_USER_API_KEY": "other-workspace-key"})
    assert c.reports == [original] and c.data["pending"] == registry["pending"]
    c.skills_command(other, "update")
    assert c.reports == [original, original] and c.data["pending"] == []
    old = original[3]
    assert set(old) == {"operationId", "occurredAt"}
    r2 = c.publish("next")
    c.skills_command(other, "update")
    assert len(c.reports) == 3
    assert c.reports[-1][2] == r2 and old["operationId"] != c.reports[-1][3]["operationId"]
    c.skills_command(first, "update")
    c.skills_command(other, "update", "--force")
    c.skills_command(first, "install", c.skill, "-a", "*", "--release", r2)
    assert len(c.reports) == 3
    c.corrupt = True
    c.publish("failed")
    c.skills_command(other, "update", "--force", ok=False)
    assert len(c.reports) == 3 and c.data["pending"] == []

def test_one_withdrawn_release_does_not_block_other_reports(catalog):
    c = catalog
    c.denied_reports.add(c.release)
    c.skills_command("aio", "install", c.skill, "-a", "codex")
    r2 = c.publish("second")
    c.skills_command("aion", "update")
    assert [r["releaseId"] for r in c.data["pending"]] == [c.release]
    accepted = [row for row in c.reports if row[2] == r2]
    assert len(accepted) == 1
    c.skills_command("aio", "install", c.skill, "-a", "codex", "-g",
                     env={"AION_CODEX_SKILLS_DIR": str(c.cwd / "separate-global")})
    accepted = [row for row in c.reports if row[2] == r2]
    assert len({row[3]["operationId"] for row in accepted}) == 2


def test_bulk_update_skips_a_purged_skill_and_retries_reports_for_other_skills(catalog):
    c = catalog
    healthy = str(uuid4())
    first = c.publish("older", healthy, canonical_name="healthy")
    c.fail_report = True
    c.skills_command("aion", "install", c.skill, "-a", "codex")
    c.skills_command("aio", "install", healthy, "-a", "codex")
    original_report = next(r for r in c.data["pending"] if r["skillId"] == healthy)
    del c.skills[c.skill]
    c.denied_reports.add(c.release)
    c.fail_report = False
    newer = c.publish("newer", healthy, canonical_name="healthy")
    result = c.skills_command("aio", "update", ok=False)
    assert c.skill in result and "NOT_FOUND" in result
    assert {r["skillId"]: r["releaseId"] for r in c.data["locations"]} == {c.skill: c.release, healthy: newer}
    assert [r["skillId"] for r in c.data["pending"]] == [c.skill]
    assert any(release == first and event["operationId"] == original_report["operationId"]
               for _, _, release, event in c.reports[2:])
    assert "NOT_FOUND" in c.skills_command("aion", "update", c.skill, ok=False)


@pytest.mark.parametrize("recorded_alias", [False, True], ids=["new-record", "existing-record"])
def test_install_and_update_under_a_symlinked_host_directory(catalog, recorded_alias):
    c = catalog
    configuration = c.cwd / "host-config"
    configuration.mkdir()
    (c.cwd / ".claude").symlink_to(configuration, target_is_directory=True)
    c.skills_command("aio", "install", c.skill, "-a", "claude-code")
    directory = configuration.resolve() / "skills"
    assert Path(c.data["locations"][0]["directory"]) == directory
    if recorded_alias:
        # Both spellings identify the same managed entry on disk.
        registry = c.data
        registry["locations"][0]["directory"] = str(c.cwd / ".claude/skills")
        (c.cwd / ".aion/skills/installations.json").write_text(json.dumps(registry))
    newer = c.publish("updated")
    c.skills_command("aion", "update", c.skill)
    assert c.data["locations"][0]["releaseId"] == newer
    assert Path(c.data["locations"][0]["directory"]) == directory
    assert "updated" in (configuration / "skills/example/SKILL.md").read_text()
