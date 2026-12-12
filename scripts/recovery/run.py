"""Offline, disposable recovery drill. Only accepts preloaded application images."""

import base64
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = "mg-recovery-" + secrets.token_hex(6)
APPS = ("hub", "crm")
ENV = {key: os.environ[key] for key in ("HOME", "PATH")}
ENV["COMPOSE_DISABLE_ENV_FILE"] = "1"
# Never inherit the operator's active Docker context (potentially remote).
ENV["DOCKER_HOST"] = "unix:///var/run/docker.sock"
for app in (*APPS, "backups"):
    prefix = app.upper()
    ENV[prefix + "_IMAGE"] = os.environ[prefix + "_IMAGE"]
    ENV[prefix + "_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()
    ENV[prefix + "_AUTH"] = secrets.token_hex(32)
    ENV[prefix + "_READER"] = secrets.token_hex(24)
ENV["AGENT_IMAGE"] = os.environ.get("AGENT_IMAGE", "ghcr.io/meldgrove/backup-agent:0.1")
for key in ["S3_SECRET", "OIDC_SECRET", "DB_PASSWORD"]:
    ENV[key] = secrets.token_hex(24)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def compose(*args, data=b"", extra=None, fail=False):
    result = subprocess.run(
        ["docker", "compose", "-p", PROJECT, "-f", "compose.yaml", *args],
        check=False,
        cwd=HERE,
        env={**ENV, **(extra or {})},
        input=data,
        capture_output=True,
        timeout=120,
    )
    if fail:
        require(result.returncode != 0, "Negative control unexpectedly succeeded")
        return result.stdout + result.stderr
    if result.returncode:
        # Never echo credentials, cookies, command bodies or response payloads.
        reason = " ".join(args[:7])
        safe = re.search(rb"Error: ([^\r\n]+) returned ([0-9]{3})", result.stderr)
        if safe:
            reason += " (HTTP " + safe[2].decode() + ")"
        raise RuntimeError(f"Failed {reason} (exit {result.returncode})")
    return result.stdout


def up(*services):
    compose("up", "--pull", "never", "--wait", "--wait-timeout", "65", *services)


def once(service, *args, **kwargs):
    return compose("run", "--rm", "--pull", "never", "--no-deps", "-T", service, *args, **kwargs)


def execute(service, *args, variables=None, **kwargs):
    keys = [v for k in variables or {} for v in ("-e", k)]
    return compose("exec", "-T", *keys, service, *args, extra=variables, **kwargs)


def sql(db, query):
    return (
        execute(db, "psql", "-XqAt", "-U", "app", "-v", "ON_ERROR_STOP=1", data=query.encode())
        .decode()
        .strip()
    )


def cli(*command, body=None):
    data = b"" if body is None else json.dumps(body).encode()
    return execute("backups", "node", "apps/server/dist/cli.mjs", *command, data=data).decode()


def probe(app, proof=None, phase="verify"):
    return json.loads(
        execute(
            "probe",
            "node",
            "/probe.mjs",
            app,
            phase if proof else "seed",
            data=json.dumps(proof or {}).encode(),
        )
    )


def prepare():
    print(f"Starting isolated project {PROJECT}", file=sys.stderr, flush=True)
    up("hub-db", "crm-db", "catalog", "s3", "probe", "reader")
    # Exercise an optional extension as well as the default CRM extensions.
    sql("hub-db", "CREATE EXTENSION IF NOT EXISTS vector")
    once("create-bucket")
    for app in ("backups", *APPS):
        once(app, "migrate")
    up("backups", *APPS)
    cli(
        "settings",
        "apply",
        "target",
        body={
            "endpoint": "http://s3:9000",
            "region": "us-east-1",
            "bucket": "recovery",
            "accessKeyId": "storage",
            "secretAccessKey": ENV["S3_SECRET"],
        },
    )
    cli("target", "initialize")
    fixtures = {}
    for app in APPS:
        print(f"Testing source sign-in and private records on {app}", file=sys.stderr, flush=True)
        proof = probe(app)
        password = ENV[app.upper() + "_READER"]
        # Graphile Worker's private queues use row-level security. In this
        # disposable, single-app cluster the reader must see them for pg_dump.
        schemas = "public, drizzle" + (", graphile_worker" if app == "crm" else "")
        access = "BYPASSRLS" if app == "crm" else ""
        sql(
            app + "-db",
            f"""
          CREATE ROLE agent LOGIN {access} PASSWORD '{password}';
          GRANT USAGE ON SCHEMA {schemas} TO agent;
          GRANT SELECT ON ALL TABLES IN SCHEMA {schemas} TO agent;
          GRANT SELECT ON ALL SEQUENCES IN SCHEMA {schemas} TO agent;
          ALTER ROLE agent SET default_transaction_read_only = on;
        """,
        )
        require(
            sql(app + "-db", "SELECT has_table_privilege('agent','users','UPDATE')") == "f",
            "The agent can change users",
        )
        settings = cli(
            "settings",
            "apply",
            "sources",
            body={
                "kind": "app",
                "name": app,
                "schedule": {"type": "daily", "time": "02:00"},
                "retention": {"daily": 7, "weekly": 1, "monthly": 0, "yearly": 0},
            },
        )
        ENV[app.upper() + "_TOKEN"] = dict(line.split("=", 1) for line in settings.splitlines())[
            "BACKUP_TOKEN"
        ]
        sources = json.loads(cli("settings", "show", "sources"))["items"]
        source = next(s for s in sources if s["name"] == app)
        fixtures[app] = {"proof": proof, "source": source["id"]}
    kit = kit_values(cli("target", "recovery-kit"))
    require(
        kit["AWS_SECRET_ACCESS_KEY"] == ENV["S3_SECRET"], "Recovery kit missing bucket credentials"
    )
    cli("target", "confirm-recovery-kit")
    return fixtures, kit


def state(app, db):
    # A digest covers complete rows, including owner IDs and encrypted fields.
    tables = ["users", "settings"]
    tables += (
        [
            "handbook_spaces",
            "handbook_pages",
            "handbook_files",
            "connections",
            "oauth_grants",
            "knowledge_queue",
        ]
        if app == "hub"
        else ["contacts", "outbound_messages", "webhook_deliveries", "hub_grants"]
    )
    checks = [
        f"SELECT '{table}',count(*),encode(sha256(convert_to(coalesce(string_agg(row_to_json(t)::text,'' "
        f"ORDER BY row_to_json(t)::text),''),'UTF8')),'hex') FROM {table} t"
        for table in tables
    ]
    rows = sql(db, ";".join(checks)).splitlines()
    counts = {table: int(count) for table, count, _ in (r.split("|") for r in rows)}
    require(counts["users"] == 2, "Unexpected number of staff accounts")
    if app == "hub":
        require(counts["handbook_files"] == counts["handbook_pages"] == 1, "Missing upload or page")
        require(counts["connections"] == 0, "Unexpected external account")
    else:
        require(counts["contacts"] == 1, "Missing CRM import")
        require(
            counts["outbound_messages"] == counts["webhook_deliveries"] == 0, "Unexpected delivery"
        )
    require(
        counts["oauth_grants" if app == "hub" else "hub_grants"] == 0, "Unexpected delegated access"
    )
    extensions = sql(
        db, "SELECT extname||'='||extversion FROM pg_extension ORDER BY extname"
    ).splitlines()
    return {
        "counts": counts,
        "extensions": extensions,
        "postgres": sql(db, "SHOW server_version"),
        "rows": rows,
    }


def backup(app, fixture):
    agent = app + "-agent"
    denied = once(
        agent,
        "check",
        extra={app.upper() + "_TOKEN": "mgb_" + secrets.token_urlsafe(32)},
        fail=True,
    )
    require(b"HTTP 401" in denied, "Unknown token did not produce the expected refusal")
    report = once(agent, "check")
    require(f'as the source "{app}"'.encode() in report, "Agent is bound to the wrong source")
    require(b"warning" not in report, "Agent skipped files")
    job = json.loads(cli("sources", "run", fixture["source"]))
    up(agent)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        status, snap = sql(
            "catalog", "SELECT status, snapshot_id FROM runs WHERE id = '" + job["id"] + "'"
        ).split("|")
        if status not in ("queued", "running"):
            require(status == "succeeded" and snap, f"{app} backup ended with {status}")
            compose("stop", "-t", "3", agent)
            return snap
        time.sleep(1)
    raise RuntimeError(f"No completed {app} snapshot within 90 seconds")


def restic(kit, *args, **kwargs):
    return execute("reader", "restic", "--no-cache", *args, variables=kit, **kwargs)


def unpack(app, archive, proof):
    # Synthetic fixtures only. Do not unpack arbitrary backup paths onto the host.
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar:
            if member.isdir():
                continue
            require(member.isfile() and member.name not in files, "Unexpected archive member")
            files[member.name] = tar.extractfile(member).read()
    manifest = json.loads(files.pop("manifest.json"))
    dump = files.pop("db.dump")
    require(manifest["format"] == 1 and manifest["database"]["included"], "Missing database dump")
    require(
        manifest["app"]["name"] == app and manifest["app"]["image"] == ENV[app.upper() + "_IMAGE"],
        "Snapshot came from a different installation",
    )
    require(
        {"AUTH_SECRET", "ENCRYPTION_KEY"} <= set(manifest["app"]["secrets"]),
        "Missing key inventory",
    )
    for key in ("AUTH_SECRET", "ENCRYPTION_KEY"):
        name = app.upper() + ("_AUTH" if key == "AUTH_SECRET" else "_KEY")
        require(ENV[name].encode() not in archive, f"Found {key} in backup")
    for secret in [
        ENV["OIDC_SECRET"],
        ENV[app.upper() + "_TOKEN"],
        ENV[app.upper() + "_READER"],
        proof["credential"],
    ]:
        require(secret.encode() not in archive, "Unencrypted credential in backup")
    if app == "hub":
        require(manifest["volumes"] == ["files"] and len(files) == 1, "Unexpected Hub volumes")
        path, data = next(iter(files.items()))
        require(
            re.fullmatch(r"volumes/files/[0-9a-f]{2}/[0-9a-f-]{36}", path), "Unexpected upload path"
        )
        require(hashlib.sha256(data).hexdigest() == proof["sha256"], "Snapshot file hash differs")
        # Only the validated, relative storage key and its bytes enter the new volume.
        once(
            "hub-new",
            "node",
            "-e",
            """
          const fs=require('node:fs'),path=require('node:path');
          const file=path.join('/data/files', process.argv[1]);
          fs.mkdirSync(path.dirname(file),{recursive:true});
          fs.writeFileSync(file,fs.readFileSync(0),{flag:'wx'});
        """,
            path.removeprefix("volumes/files/"),
            data=data,
        )
    else:
        require(manifest["volumes"] == [] and not files, "Unexpected CRM volumes")
    return dump, manifest


def restore(app, fixture, kit):
    start = time.monotonic()
    target, db = app + "-new", app + "-new-db"
    up(db)
    require(
        sql(db, "SELECT count(*) FROM pg_tables WHERE schemaname='public'") == "0",
        "Destination already has tables",
    )
    snapshots = json.loads(
        restic(kit, "snapshots", "--json", "--tag", "source:" + fixture["source"])
    )
    require(
        len(snapshots) == 1 and snapshots[0]["id"].startswith(fixture["snapshot"]),
        "Wrong snapshot for source",
    )
    archive = restic(kit, "dump", snapshots[0]["id"], "/backup.tar")
    dump, manifest = unpack(app, archive, fixture["proof"])
    execute(
        db,
        "pg_restore",
        "--exit-on-error",
        "--no-owner",
        "--no-privileges",
        "-U",
        "app",
        "-d",
        "app",
        data=dump,
    )
    restored = state(app, db)
    require(restored == fixture["state"], f"Restored {app} differs from source")
    # A clean app without the separately stored encryption key must fail to start.
    error = compose(
        "run",
        "--rm",
        "--pull",
        "never",
        "--no-deps",
        "-T",
        "-e",
        "ENCRYPTION_KEY=",
        target,
        "web",
        fail=True,
    )
    # CRM deliberately redacts configuration details from startup logs.
    require(
        b"ENCRYPTION_KEY" in error or (app == "crm" and b"startup failed" in error),
        "No visible startup failure for a missing key",
    )
    up(target)
    require(probe(app, fixture["proof"], "signature")["verified"], "Signing key check failed")
    # Simulate the operator reconciling logouts since the snapshot. Only the
    # new, isolated database is changed. Old sessions must no longer work.
    sql(db, "DELETE FROM sessions")
    require(probe(app, fixture["proof"])["verified"], "Restored application checks failed")
    state(app, db)
    age = datetime.now(UTC) - datetime.fromisoformat(manifest["createdAt"])
    return {
        "image": manifest["app"]["image"],
        "agent": manifest["agent"]["version"],
        "database": restored["postgres"],
        "extensions": restored["extensions"],
        "counts": restored["counts"],
        "volumes": manifest["volumes"],
        "snapshot": snapshots[0]["short_id"],
        "snapshotCreatedAt": manifest["createdAt"],
        "archiveSha256": hashlib.sha256(archive).hexdigest(),
        "databaseSha256": hashlib.sha256(dump).hexdigest(),
        "fileSha256": fixture["proof"].get("sha256"),
        "restoreSeconds": round(time.monotonic() - start, 2),
        "dataAgeSeconds": round(age.total_seconds(), 2),
        "verified": [
            "unknown agent token refused",
            "old signing key",
            "fresh OIDC",
            "owner",
            "outsider refused",
            "missing key refused",
            "credential decrypted",
            "matching data",
            "session revocation",
            "no external deliveries",
        ],
    }


def kit_values(text):
    return dict(re.findall(r"^  ((?:RESTIC|AWS)_[A-Z_]+)=(.+)$", text, re.MULTILINE))


def prove_catalog(kit):
    # The catalogue has its own encryption key. Read a protected copy without
    # either application, the original Backups server or its database running.
    up("catalog-new")
    dump = restic(kit, "dump", "--tag", "source:self", "latest", "/backups.dump")
    execute(
        "catalog-new",
        "pg_restore",
        "--exit-on-error",
        "--no-owner",
        "--no-privileges",
        "-U",
        "app",
        "-d",
        "app",
        data=dump,
    )
    variables = {
        "APP_URL": "http://backups:3000",
        "OIDC_ISSUER": "http://probe:8080",
        "OIDC_CLIENT_ID": "recovery",
        "OIDC_CLIENT_SECRET": ENV["OIDC_SECRET"],
        "AUTH_SECRET": ENV["BACKUPS_AUTH"],
        "ENCRYPTION_KEY": ENV["BACKUPS_KEY"],
        "DATABASE_URL": "postgres://app:" + ENV["DB_PASSWORD"] + "@catalog-new:5432/app",
    }
    output = execute(
        "reader", "node", "apps/server/dist/cli.mjs", "target", "recovery-kit", variables=variables
    )
    require(kit_values(output.decode()) == kit, "Restored catalogue cannot open its repository")
    require(
        sql("catalog-new", "SELECT count(*) FROM runs WHERE status='succeeded'") == "2",
        "The restored catalogue does not contain both application snapshots",
    )


def main():
    fixtures, kit = prepare()
    # Quiesce both installations. The read-only agents and Backups remain online.
    compose("stop", "-t", "5", *APPS)
    for app, fixture in fixtures.items():
        print(f"Backing up {app} through its agent", file=sys.stderr, flush=True)
        fixture["state"] = state(app, app + "-db")
        fixture["snapshot"] = backup(app, fixture)
    compose("stop", "-t", "5", "backups")
    catalog = execute("catalog", "pg_dump", "--format=custom", "--compress=0", "-U", "app", "app")
    for key in ["BACKUPS_AUTH", "BACKUPS_KEY", "S3_SECRET"]:
        require(ENV[key].encode() not in catalog, "Plaintext secret in catalogue")
    require(kit["RESTIC_PASSWORD"].encode() not in catalog, "Unencrypted repository password")
    restic(
        kit,
        "backup",
        "--stdin",
        "--stdin-filename",
        "backups.dump",
        "--tag",
        "source:self",
        data=catalog,
    )
    compose("stop", "-t", "5", "catalog")
    # Neither the source apps nor the Backups catalogue are needed from here.
    restic(kit, "check", "--read-data")
    print("Recovering encrypted catalogue settings independently", file=sys.stderr, flush=True)
    prove_catalog(kit)
    evidence = {
        "backups": ENV["BACKUPS_IMAGE"],
        "catalogue": "restored",
        "restic": restic(kit, "version").decode().strip(),
    }
    for app in APPS:
        print(f"Restoring {app} into a clean database", file=sys.stderr, flush=True)
        evidence[app] = restore(app, fixtures[app], kit)
        for source in APPS:
            require(
                state(source, source + "-db") == fixtures[source]["state"],
                "Original installation changed",
            )
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    require(Path("/var/run/docker.sock").is_socket(), "A local Docker Engine is required")
    try:
        main()
    finally:
        compose("down", "--volumes", "--timeout", "3")
