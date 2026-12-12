// Runs on stdin in the disposable Hub image, against an empty database.
// Apply its own migrations up to the last release with Projects. The regular
// migrate command will then retire the work and upgrade staff identities.
import { cpSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { drizzle } from "drizzle-orm/node-postgres";
import { migrate } from "drizzle-orm/node-postgres/migrator";

const folder = mkdtempSync(join(tmpdir(), "legacy-hub-"));
cpSync("apps/server/drizzle", folder, { recursive: true });
const journal = join(folder, "meta/_journal.json");
const history = JSON.parse(readFileSync(journal, "utf8"));
const retirement = history.entries.findIndex((entry) => entry.tag === "0025_retire_projects");
if (retirement < 1) throw Error("Missing Hub upgrade history");
history.entries = history.entries.slice(0, retirement);
writeFileSync(journal, JSON.stringify(history));

const db = drizzle(process.env.DATABASE_URL);
try {
  await migrate(db, { migrationsFolder: folder });
  await db.$client.query(`
    INSERT INTO users (name, email, directory_id, role, role_source, role_checked_at)
    VALUES ('Alex', 'alex@example.org', 'old-alex', 'admin', 'sign_in', now()),
           ('Pat', 'pat@example.org', 'pat', NULL, NULL, now());
    INSERT INTO project_tasks (title, status, priority, assignee_id, created_by)
      SELECT 'Private proof', 'todo', 'normal', id, id FROM users WHERE directory_id = 'pat';
  `);
} finally {
  await db.$client.end();
}
