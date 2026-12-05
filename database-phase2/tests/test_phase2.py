import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "database-phase2" / "migrations" / "V001__search_and_timeline.sql"
TARGET = ROOT / "cloudbase" / "migrations" / "20261205000201_phase_two_search_and_timeline.sql"


class PhaseTwoSchemaTests(unittest.TestCase):
    def test_cloudbase_and_source_migrations_are_byte_identical(self):
        self.assertEqual(SOURCE.read_bytes(), TARGET.read_bytes())

    def test_eight_tables_and_vector_contract(self):
        sql = SOURCE.read_text(encoding="utf-8")
        tables = re.findall(r"CREATE TABLE digest\.([a-z_]+)", sql)
        self.assertEqual(len(tables), 8)
        self.assertEqual(len(set(tables)), 8)
        self.assertEqual(sql.count("vector(1024)"), 2)
        self.assertIn("CREATE EXTENSION IF NOT EXISTS vector", sql)
        self.assertIn("vector_cosine_ops", sql)
        self.assertNotIn("DROP TABLE", sql.upper())
        self.assertNotIn("TRUNCATE", sql.upper())

    def test_raw_payload_identity_time_and_review_guards_exist(self):
        sql = SOURCE.read_text(encoding="utf-8")
        for marker in (
            "raw_payload", "raw_payload_sha256", "ingest_key", "acceptance_only",
            "occurred_precision", "source_time_precision", "topic_candidate_links",
            "'proposed'", "'accepted'", "embedding_input_sha256", "viewpoint_sources",
        ):
            self.assertIn(marker, sql)
        self.assertIn("status = 'proposed' OR decided_at IS NOT NULL", sql)
        self.assertIn("method <> 'embedding' OR similarity_score IS NOT NULL", sql)

    def test_balanced_parentheses(self):
        text = re.sub(r"--[^\n]*", "", SOURCE.read_text(encoding="utf-8"))
        text = re.sub(r"'(?:''|[^'])*'", "''", text)
        self.assertEqual(text.count("("), text.count(")"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
