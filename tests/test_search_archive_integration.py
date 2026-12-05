import unittest
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import app
from tests._app_state import AppStateTestCase


class SearchArchiveIntegrationTests(AppStateTestCase):
    def test_existing_search_contract_is_unchanged_when_archive_succeeds(self):
        calls = []

        class Archive:
            def capture(self, payload, *, query, count, anchor_question_id=None):
                calls.append((payload, query, count, anchor_question_id))

        app._SEARCH_ARCHIVE = Archive()
        app.zhihu_get = lambda path, params=None: {"Items": [{"Title": "候选"}, "bad"]}
        self.assertEqual(app.api_search("关键词", 3), [{"Title": "候选"}])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1:3], ("关键词", 3))
        self.assertIsNone(calls[0][3])

    def test_archive_failure_does_not_break_search(self):
        class Archive:
            def capture(self, payload, *, query, count, anchor_question_id=None):
                raise RuntimeError("synthetic database outage")

        logs = []
        app._SEARCH_ARCHIVE = Archive()
        app._log = logs.append
        app.zhihu_get = lambda path, params=None: {"Items": [{"Title": "候选"}]}
        self.assertEqual(app.api_search("关键词"), [{"Title": "候选"}])
        self.assertIn("不影响现有生成链路", logs[0])

    def test_env_factory_is_disabled_by_default(self):
        from backend.search_integration import install_from_env

        app._SEARCH_ARCHIVE = object()
        self.assertIsNone(install_from_env(app, environ={}))
        self.assertIsNone(app._SEARCH_ARCHIVE)

    def test_env_factory_accepts_explicit_transport_without_driver_import(self):
        from backend.search_integration import install_from_env
        from backend.topic_archive import ZhihuTopicArchive

        transport = object()
        archive = install_from_env(
            app,
            environ={"DIGEST_SEARCH_ARCHIVE_ENABLED": "1"},
            transport=transport,
        )
        self.assertIsInstance(archive, ZhihuTopicArchive)
        self.assertIs(archive.transport, transport)
        self.assertIsNone(archive.embedder)
        self.assertIs(app._SEARCH_ARCHIVE, archive)

    def test_enabled_archive_requires_server_database_url(self):
        from backend.search_integration import install_from_env

        with self.assertRaisesRegex(ValueError, "DIGEST_DATABASE_URL"):
            install_from_env(app, environ={"DIGEST_SEARCH_ARCHIVE_ENABLED": "1"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
