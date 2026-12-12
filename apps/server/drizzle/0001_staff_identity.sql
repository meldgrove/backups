CREATE TABLE "staff_revisions" (
	"id" uuid PRIMARY KEY DEFAULT gen_random_uuid() NOT NULL,
	"previous_id" uuid,
	"active" boolean DEFAULT true NOT NULL,
	"policy" jsonb NOT NULL,
	"links" jsonb NOT NULL,
	"created_at" timestamp with time zone DEFAULT now() NOT NULL
);
--> statement-breakpoint
ALTER TABLE "sessions" ADD COLUMN "staff_revision" uuid;--> statement-breakpoint
CREATE UNIQUE INDEX "staff_active" ON "staff_revisions" USING btree ("active") WHERE "staff_revisions"."active" = true;