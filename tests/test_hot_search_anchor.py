import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app


class HotSearchAnchorTests(unittest.TestCase):
    def setUp(self):
        self.original = app.fetch_search
    def tearDown(self):
        app.fetch_search = self.original

    def test_real_fetcher_receives_question_anchor_and_clean_title(self):
        calls = []
        def fetch(title, rank, count=8, *, anchor_question_id=None, anchor_title=None):
            calls.append((title, rank, anchor_question_id, anchor_title))
            return [{"Title": "候选"}]
        app.fetch_search = fetch
        result = app._fetch_hot_search("热榜标题 - 知乎", 2, "https://www.zhihu.com/question/123/answer/456")
        self.assertEqual(result, [{"Title": "候选"}])
        self.assertEqual(calls, [("热榜标题 - 知乎", 2, "123", "热榜标题")])

    def test_legacy_two_argument_fetcher_still_works(self):
        calls = []
        app.fetch_search = lambda title, rank: calls.append((title, rank)) or []
        self.assertEqual(app._fetch_hot_search("标题", 1, "https://www.zhihu.com/question/123"), [])
        self.assertEqual(calls, [("标题", 1)])

    def test_internal_type_error_is_not_retried(self):
        calls = []
        def broken(title, rank, **kwargs):
            calls.append(kwargs)
            raise TypeError("inside fetcher")
        app.fetch_search = broken
        with self.assertRaisesRegex(TypeError, "inside fetcher"):
            app._fetch_hot_search("标题", 1, "https://www.zhihu.com/question/123")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
