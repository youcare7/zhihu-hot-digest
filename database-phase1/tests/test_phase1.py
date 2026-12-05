import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backfill_archives
import migrate


class MigrationContractTests(unittest.TestCase):
    def test_three_ordered_migrations(self):
        files = migrate.migration_files()
        self.assertEqual([item["version"] for item in files], ["0001", "0002", "0003"])
        self.assertEqual(len({item["checksum"] for item in files}), 3)

    def test_schema_contains_nine_business_tables(self):
        sql = "\n".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / "migrations").glob("*.sql")))
        tables = re.findall(r"CREATE TABLE digest\.([a-z_]+)", sql)
        self.assertEqual(len(tables), 9)
        self.assertEqual(len(set(tables)), 9)
        for required in (
            "crawl_runs", "raw_hot_items", "pipeline_runs", "generation_candidates",
            "ai_tasks", "ai_task_attempts", "publish_snapshots", "publication_events",
            "mirror_verifications",
        ):
            self.assertIn(required, tables)
        self.assertNotIn("CREATE EXTENSION", sql.upper())
        self.assertNotIn("DROP TABLE", sql.upper())
        self.assertNotIn("TRUNCATE", sql.upper())

    def test_priority_observability_fields_exist(self):
        sql = "\n".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / "migrations").glob("*.sql")))
        for marker in (
            "old_coverage", "new_coverage", "old_hot_signature", "new_hot_signature",
            "skip_reason_code", "skip_reason_detail", "publication_events",
            "expected_md5", "actual_md5", "checked_files", "scheduled_for",
        ):
            self.assertIn(marker, sql)
        self.assertIn("publish_snapshots_one_current_uq", sql)
        self.assertIn("is_current = FALSE OR status = 'verified'", sql)
        self.assertIn("pipeline_runs_request_id_uq", sql)
        self.assertRegex(sql, r"snapshot_id\s+BIGINT REFERENCES digest\.publish_snapshots")
        self.assertNotRegex(sql, r"snapshot_id\s+BIGINT NOT NULL REFERENCES digest\.publish_snapshots")

    def test_sql_has_balanced_parentheses(self):
        for path in (ROOT / "migrations").glob("*.sql"):
            text = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
            text = re.sub(r"'(?:''|[^'])*'", "''", text)
            self.assertEqual(text.count("("), text.count(")"), path.name)

    def test_index_columns_are_declared_in_target_table(self):
        sql = "\n".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / "migrations").glob("*.sql")))
        tables = {
            match.group(1): set(re.findall(r"^\s{4}([a-z_]+)\s+[A-Z]", match.group(2), re.MULTILINE))
            for match in re.finditer(
                r"CREATE TABLE digest\.([a-z_]+) \((.*?)^\);", sql, re.MULTILINE | re.DOTALL,
            )
        }
        self.assertEqual(len(tables), 9)
        indexes = list(re.finditer(
            r"CREATE (?:UNIQUE )?INDEX\s+([a-z_]+)\s+ON digest\.([a-z_]+)\s*\(([^)]*)\)",
            sql,
        ))
        self.assertGreater(len(indexes), 0)
        for match in indexes:
            index_name, table_name, column_list = match.groups()
            for expression in column_list.split(","):
                column = re.fullmatch(r"\s*([a-z_]+)(?:\s+(?:ASC|DESC))?\s*", expression)
                self.assertIsNotNone(column, index_name)
                self.assertIn(column.group(1), tables[table_name], index_name)

    def test_file_checker_accepts_rollback_enum_label(self):
        sql = (ROOT / "migrations" / "V003__publication_and_mirror.sql").read_text(encoding="utf-8")
        self.assertIn("'rollback'", sql)
        self.assertEqual(migrate.check_files()["ok"], True)


class ArchivePlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = backfill_archives.build_plan(backfill_archives.DEFAULT_ARCHIVE)

    def test_plan_is_json_serializable_and_idempotent(self):
        json.dumps(self.plan, ensure_ascii=False)
        keys = [record["import_key"] for record in self.plan["records"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(self.plan["summary"]["mirror_verifications"], 0)

    def test_import_does_not_invent_generation_or_capture_time(self):
        for record in self.plan["records"]:
            self.assertIsNone(record["crawl_run"]["captured_at"])
            self.assertIsNone(record["candidate"]["generated_at"])
            self.assertEqual(record["candidate"]["generated_at_precision"], "unknown")
            self.assertEqual(record["pipeline_run"]["status"], "imported")
            if record["snapshot"]:
                self.assertEqual(record["snapshot"]["status"], "imported")
                self.assertFalse(record["snapshot"]["is_current"])
                self.assertFalse(record["snapshot"]["manifest"]["historical_mirror_verified"])

    def test_curated_archives_remain_but_are_not_live_eligible(self):
        curated = [record for record in self.plan["records"] if record["crawl_run"]["is_curated"]]
        self.assertGreaterEqual(len(curated), 1)
        for record in curated:
            self.assertFalse(record["snapshot"]["manifest"]["publication_eligible"])

    def test_question_id_and_missing_archive_fields(self):
        records = [record for record in self.plan["records"] if record["crawl_run"]["brief_date"] == "2026-12-04"]
        self.assertEqual(len(records), 1)
        first = records[0]["raw_items"][0]
        self.assertEqual(first["question_id"], "2107849582583600911")
        self.assertIn("punch", first["missing_fields"])
        self.assertIn("heat", first["missing_fields"])

    def test_default_operation_does_not_require_database_driver(self):
        self.assertIn("summary", self.plan)
        self.assertEqual(self.plan["mode"], "dry_run_plan")


if __name__ == "__main__":
    unittest.main()
