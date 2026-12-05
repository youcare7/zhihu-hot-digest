import io
import json
import math
import unittest
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend.tokenhub_embedding import (
    EMBEDDING_DIMENSIONS, EmbeddingError, TokenHubEmbeddingClient,
)


class TokenHubTests(unittest.TestCase):
    def test_construction_and_missing_key_do_not_touch_network(self):
        calls = []
        client = TokenHubEmbeddingClient("", opener=lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(EmbeddingError, "TOKENHUB_API_KEY"):
            client.embed(["hello"])
        self.assertEqual(calls, [])

    def test_success_uses_v1_embeddings_and_restores_response_order(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["body"] = json.loads(request.data.decode("utf-8"))
            seen["authorization"] = request.headers.get("Authorization")
            body = {"data": [
                {"index": 1, "embedding": [2.0] * EMBEDDING_DIMENSIONS},
                {"index": 0, "embedding": [1.0] * EMBEDDING_DIMENSIONS},
            ]}
            return io.BytesIO(json.dumps(body).encode("utf-8"))

        vectors = TokenHubEmbeddingClient("secret-test-key", opener=opener).embed(["a", "b"])
        self.assertEqual(seen["url"], "https://tokenhub.tencentmaas.com/v1/embeddings")
        self.assertEqual(seen["body"]["model"], "kinfra-text-embedding-0.6b")
        self.assertEqual(seen["body"]["input"], ["a", "b"])
        self.assertEqual(seen["authorization"], "Bearer secret-test-key")
        self.assertEqual([vectors[0][0], vectors[1][0]], [1.0, 2.0])
        self.assertTrue(all(len(vector) == 1024 for vector in vectors))

    def test_batch_and_input_limits_are_checked_before_request(self):
        calls = []
        client = TokenHubEmbeddingClient("key", opener=lambda *a, **k: calls.append(a))
        for texts in ([], ["x"] * 129, [""], ["x" * 2001]):
            with self.subTest(size=len(texts)):
                with self.assertRaises(EmbeddingError):
                    client.embed(texts)
        self.assertEqual(calls, [])

    def test_embed_many_validates_all_batches_before_first_request(self):
        calls = []
        client = TokenHubEmbeddingClient("key", opener=lambda *a, **k: calls.append(a))
        with self.assertRaises(EmbeddingError):
            client.embed_many(["x"] * 128 + [""])
        self.assertEqual(calls, [])
        self.assertEqual(client.embed_many([]), [])

    def test_embed_many_splits_129_inputs_into_128_and_1(self):
        sizes = []

        def opener(request, timeout):
            body = json.loads(request.data.decode("utf-8"))
            sizes.append(len(body["input"]))
            return io.BytesIO(json.dumps({"data": [
                {"index": index, "embedding": [0.0] * 1024}
                for index, _ in enumerate(body["input"])
            ]}).encode("utf-8"))

        result = TokenHubEmbeddingClient("key", opener=opener).embed_many(["x"] * 129)
        self.assertEqual(sizes, [128, 1])
        self.assertEqual(len(result), 129)

    def test_bad_response_count_dimensions_indices_and_numbers_are_rejected(self):
        valid = {"index": 0, "embedding": [0.0] * 1024}
        bad_payloads = [
            {"data": []},
            {"data": [{"index": 0, "embedding": [0.0]}]},
            {"data": [{"index": 1, "embedding": [0.0] * 1024}]},
            {"data": [{"index": 0, "embedding": ["x"] + [0.0] * 1023}]},
            {"data": [{"index": 0, "embedding": [math.nan] + [0.0] * 1023}]},
            {"data": [valid, valid]},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=str(payload)[:100]):
                expected = 2 if len(payload["data"]) == 2 else 1
                with self.assertRaises(EmbeddingError):
                    TokenHubEmbeddingClient._parse_response(payload, expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
