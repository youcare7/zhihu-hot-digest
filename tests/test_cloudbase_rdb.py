import io
import json
import unittest
import urllib.error
import pathlib
import sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from backend.cloudbase_rdb import CloudBaseRdbError, CloudBaseRdbTransport, transaction_statements


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class CloudBaseRdbTests(unittest.TestCase):
    def test_transaction_split_preserves_semicolons_and_escaped_quotes(self):
        script = "BEGIN;INSERT INTO digest.topics (title,normalized_title) VALUES ('a;b','it''s;ok');UPDATE digest.topics SET summary='x' WHERE topic_key='t';COMMIT;"
        self.assertEqual(transaction_statements(script), [
            "INSERT INTO digest.topics (title,normalized_title) VALUES ('a;b','it''s;ok')",
            "UPDATE digest.topics SET summary='x' WHERE topic_key='t'",
        ])

    def test_rpc_authentication_payload_and_row_decoding(self):
        seen = []

        def opener(request, timeout):
            seen.append((request, timeout))
            if request.full_url.endswith("digest_service_query"):
                self.assertEqual(json.loads(request.data), {"sql": "SELECT id FROM digest.topics"})
                return Response(b'[{"id":1}]')
            return Response(b'{"ok":true,"statement_count":1}')

        transport = CloudBaseRdbTransport("test-env-123", "secret-value", opener=opener)
        self.assertEqual(transport.query("SELECT id FROM digest.topics"), [{"id": 1}])
        transport.execute_statements(["UPDATE digest.topics SET summary='ok'"])
        self.assertEqual(seen[0][0].headers["Authorization"], "Bearer secret-value")
        self.assertNotIn("secret-value", seen[1][0].data.decode())

    def test_errors_redact_key_and_invalid_ack_fails(self):
        transport = CloudBaseRdbTransport("test-env-123", "secret-value", opener=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("bad secret-value")))
        with self.assertRaises(CloudBaseRdbError) as caught:
            transport.query("SELECT id FROM digest.topics")
        self.assertNotIn("secret-value", str(caught.exception))
        transport = CloudBaseRdbTransport("test-env-123", "secret-value", opener=lambda *args, **kwargs: Response(b'[]'))
        with self.assertRaises(CloudBaseRdbError):
            transport.execute_statements(["UPDATE digest.topics SET summary='bad'"])

    def test_constructor_requires_real_configuration(self):
        with self.assertRaises(ValueError):
            CloudBaseRdbTransport("bad env", "secret")
        with self.assertRaises(ValueError):
            CloudBaseRdbTransport("test-env-123", " ")


if __name__ == "__main__":
    unittest.main(verbosity=2)
