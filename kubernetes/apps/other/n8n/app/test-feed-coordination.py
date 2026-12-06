import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


HERE = Path(__file__).parent
SCRIPT = (HERE / "feed-coordination.lua").read_text()


class Valkey:
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX)
        try:
            self.socket.connect(path)
        except OSError:
            self.socket.close()
            raise
        self.stream = self.socket.makefile("rb")

    def command(self, *parts):
        parts = [str(part).encode() for part in parts]
        request = b"*%d\r\n" % len(parts)
        request += b"".join(b"$%d\r\n" % len(part) + part + b"\r\n" for part in parts)
        self.socket.sendall(request)
        line = self.stream.readline()
        if line.startswith(b"-"):
            raise RuntimeError(line.decode().strip())
        if line.startswith(b":"):
            return int(line[1:])
        if line.startswith(b"+"):
            return line[1:-2].decode()
        if line.startswith(b"$"):
            length = int(line[1:])
            if length == -1:
                return None
            result = self.stream.read(length)
            self.stream.read(2)
            return result.decode()
        raise RuntimeError("Unexpected Valkey response")

    def close(self):
        self.stream.close()
        self.socket.close()


class CoordinationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.temp.name, "valkey.sock")
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            cls.port = available.getsockname()[1]
        cls.server = subprocess.Popen(
            [os.environ.get("VALKEY_SERVER", "valkey-server"), "--bind", "127.0.0.1", "--port", str(cls.port),
             "--requirepass", "isolated-test-password", "--unixsocket", cls.path,
             "--save", "", "--appendonly", "no", "--dir", cls.temp.name],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        for _ in range(100):
            if os.path.exists(cls.path):
                try:
                    cls.db = Valkey(cls.path)
                    cls.db.command("AUTH", "isolated-test-password")
                    return
                except ConnectionRefusedError:
                    pass
            if cls.server.poll() is not None:
                raise RuntimeError(cls.server.stderr.read().decode())
            time.sleep(0.02)
        cls.server.terminate()
        cls.server.wait(timeout=5)
        cls.server.stderr.close()
        cls.temp.cleanup()
        raise RuntimeError("Valkey did not become ready")

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        cls.server.terminate()
        cls.server.wait(timeout=5)
        cls.server.stderr.close()
        cls.temp.cleanup()

    def setUp(self):
        self.db.command("FLUSHDB")
        self.keys = ["lock", "generation", "pointer", "progress:data", "progress:lease", "items"]

    def call(self, operation, owner, *args):
        if operation in ("progress_init", "progress_item", "progress_finish", "progress_abort", "publish"):
            args = (*args, "2026-01-01T00:00:00.000Z")
        response = self.db.command("EVAL", SCRIPT, len(self.keys), *self.keys, operation, owner, *args)
        return json.loads(response)

    def test_owner_fencing_and_expiry(self):
        self.assertTrue(self.call("acquire", "a", 100)["acquired"])
        self.assertFalse(self.call("acquire", "b", 100)["acquired"])
        self.assertFalse(self.call("renew", "b", 100)["renewed"])
        self.assertFalse(self.call("release", "b")["released"])
        time.sleep(0.15)
        self.assertTrue(self.call("acquire", "b", 1000)["acquired"])
        self.assertFalse(self.call("release", "a")["released"])
        self.assertTrue(self.call("renew", "b", 1000)["renewed"])
        self.assertTrue(self.call("release", "b")["released"])

    def test_simultaneous_acquisitions_have_one_winner(self):
        def acquire(index):
            client = Valkey(self.path)
            try:
                client.command("AUTH", "isolated-test-password")
                return json.loads(client.command("EVAL", SCRIPT, len(self.keys), *self.keys,
                                                 "acquire", f"owner{index}", 5000))["acquired"]
            finally:
                client.close()
        with ThreadPoolExecutor(max_workers=12) as executor:
            self.assertEqual(sum(executor.map(acquire, range(12))), 1)

    def test_candidate_fencing_and_generation_changes(self):
        self.db.command("SET", "generation", "5")
        self.call("acquire", "a", 1000)
        self.assertEqual(self.call("publish", "b", 5, "old", 1000, 1, 1, 0)["reason"], "lease_lost")
        self.assertEqual(self.call("publish", "a", 4, "old", 1000, 1, 1, 0)["reason"], "generation_changed")
        self.assertEqual(self.call("publish", "a", 5, "old", 1000, 1, 0, 0)["reason"], "incomplete")
        self.call("progress_init", "a", "feed", "run", 1)
        self.assertTrue(self.call("publish", "a", 5, "candidate", 1000, 1, 1, 0)["published"])
        self.assertEqual(self.call("read", "", 0)["candidateId"], "candidate")
        progress = json.loads(self.db.command("GET", "progress:data"))
        self.assertEqual((progress["status"], progress["articlesCompleted"]), ("completed", 1))
        self.db.command("INCR", "generation")
        self.assertFalse(self.call("read", "", 0)["found"])

    def test_progress_deduplicates_and_terminal_wins(self):
        self.call("acquire", "a", 1000)
        self.assertTrue(self.call("progress_init", "a", "feed", "run", 2)["updated"])
        self.assertFalse(self.call("progress_init", "a", "feed", "run", 2)["updated"])
        self.call("progress_item", "a", "second", "failed")
        self.assertEqual(self.call("progress_item", "a", "second", "failed")["reason"], "duplicate")
        progress = self.call("progress_item", "a", "first", "success")["progress"]
        self.assertEqual((progress["articlesCompleted"], progress["articlesFailed"]), (2, 1))
        self.assertEqual(self.call("progress_item", "a", "third", "success")["reason"], "total_exceeded")
        self.call("progress_finish", "a", "failed", 2, 2, 1)
        self.assertEqual(self.call("progress_item", "a", "late", "success")["reason"], "terminal")
        self.assertGreaterEqual(self.db.command("TTL", "progress:lease"), 21599)

    def test_failed_progress_reconciles_pending_updates(self):
        self.call("acquire", "a", 1000)
        self.call("progress_init", "a", "feed", "run", 3)
        self.call("progress_item", "a", "first", "success")
        result = self.call("progress_finish", "a", "failed", 3, 3, 1)
        self.assertEqual((result["progress"]["articlesCompleted"], result["progress"]["articlesFailed"]), (3, 1))
        self.assertEqual(self.call("progress_item", "a", "late", "failed")["reason"], "terminal")

    def test_abort_after_lease_loss_only_changes_own_progress(self):
        self.db.command("SET", "generation", "3")
        self.call("acquire", "a", 1000)
        self.call("progress_init", "a", "feed", "run", 2)
        self.call("progress_item", "a", "first", "success")
        self.call("release", "a")
        self.call("acquire", "b", 1000)
        self.assertEqual(self.call("progress_abort", "b", "lease_lost", "", "", "")["reason"], "owner_mismatch")
        result = self.call("progress_abort", "a", "lease_lost", "", "", "")
        self.assertTrue(result["updated"])
        self.assertEqual((result["progress"]["status"], result["progress"]["error"],
                          result["progress"]["articlesCompleted"], result["progress"]["countsPartial"]),
                         ("failed", "lease_lost", 1, True))
        self.assertEqual(self.db.command("GET", "lock"), "b")
        self.assertIsNone(self.db.command("GET", "pointer"))
        self.assertGreaterEqual(self.db.command("TTL", "progress:lease"), 21599)
        self.assertEqual(self.call("progress_abort", "a", "lease_lost", "", "", "")["reason"], "terminal")
        self.assertFalse(self.call("release", "a")["released"])
        self.assertTrue(self.call("publish", "b", 3, "new", 1000, 1, 1, 0)["published"])

    def test_abort_reconciles_verified_counts(self):
        self.call("acquire", "a", 1000)
        self.call("progress_init", "a", "feed", "run", 3)
        self.assertEqual(self.call("progress_abort", "a", "article_failed", 2, 2, 1)["reason"],
                         "invalid_counts")
        progress = self.call("progress_abort", "a", "article_failed", 3, 3, 1)["progress"]
        self.assertEqual((progress["articlesCompleted"], progress["articlesFailed"],
                          progress["countsPartial"]), (3, 1, False))

    def test_missing_progress_does_not_block_publication(self):
        self.db.command("SET", "generation", "3")
        self.call("acquire", "a", 1000)
        self.assertTrue(self.call("publish", "a", 3, "candidate", 1000, 2, 2, 0)["published"])
        self.assertIsNone(self.db.command("GET", "progress:data"))

    def test_publication_extends_expiring_generation_past_pointer(self):
        self.db.command("SET", "generation", "1", "PX", 100)
        self.call("acquire", "a", 2000)
        self.assertTrue(self.call("publish", "a", 1, "candidate", 1000, 1, 1, 0)["published"])
        self.assertGreater(self.db.command("PTTL", "generation"), self.db.command("PTTL", "pointer"))
        time.sleep(0.15)
        self.assertEqual(self.call("read", "", 0)["candidateId"], "candidate")
        self.db.command("INCR", "generation")
        self.assertFalse(self.call("read", "", 0)["found"])

    def test_publication_keeps_persistent_generation_persistent(self):
        self.db.command("SET", "generation", "1")
        self.call("acquire", "a", 1000)
        self.assertTrue(self.call("publish", "a", 1, "candidate", 1000, 1, 1, 0)["published"])
        self.assertEqual(self.db.command("PTTL", "generation"), -1)

    def test_malformed_progress_does_not_block_publication(self):
        self.db.command("SET", "generation", "3")
        self.call("acquire", "a", 1000)
        for value in ("not json", "null", "[]"):
            self.db.command("SET", "progress:data", value)
            self.assertTrue(self.call("publish", "a", 3, "candidate", 1000, 1, 1, 0)["published"])
            self.assertEqual(self.call("read", "", 0)["candidateId"], "candidate")
        self.db.command("DEL", "progress:data")
        self.db.command("LPUSH", "progress:data", "wrong type")
        self.assertTrue(self.call("publish", "a", 3, "candidate", 1000, 1, 1, 0)["published"])

    def test_http_helper(self):
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        environment = dict(os.environ, VALKEY_HOST="127.0.0.1", VALKEY_PORT=str(self.port),
                           VALKEY_PASSWORD="isolated-test-password",
                           FEED_COORDINATION_PORT=str(port))
        helper = subprocess.Popen(
            ["node", str(HERE / "feed-coordination-helper.js")],
            env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        url = f"http://127.0.0.1:{port}/v1/coordinate"
        def request(data):
            payload = json.dumps(data).encode()
            req = urllib.request.Request(url, data=payload)
            with urllib.request.urlopen(req, timeout=2) as result:
                return json.load(result)
        try:
            for _ in range(100):
                try:
                    request({})
                except urllib.error.HTTPError as error:
                    self.assertEqual(error.code, 400)
                    error.close()
                    break
                except urllib.error.URLError:
                    time.sleep(0.02)
            else:
                self.fail("helper did not become ready")
            base = {"workflowKey": "feed", "runId": "run", "owner": "0123456789abcdef"}
            self.db.command("SET", "feed-render-generation:feed", 9)
            self.assertTrue(request(dict(base, operation="acquire", ttlMs=5000))["acquired"])
            with self.assertRaises(urllib.error.HTTPError) as error:
                request(dict(base, operation="acquire", ttlMs=-1))
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            self.assertTrue(request(dict(base, operation="progress_init", total=1))["updated"])
            request(dict(base, operation="progress_item", itemId="item", result="success"))
            with self.assertRaises(urllib.error.HTTPError) as error:
                request(dict(base, operation="progress_abort", reason="raw error"))
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as error:
                request(dict(base, operation="progress_finish", status="failed", total=1, completed=0, failed=1))
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            self.assertTrue(request(dict(base, operation="publish", generation=9,
                                         candidateId="candidate", ttlMs=129600000,
                                         total=1, completed=1, failed=0))["published"])
            self.assertEqual(request(dict(base, operation="read"))["candidateId"], "candidate")
            second = dict(base, runId="second")
            self.assertTrue(request(dict(second, operation="progress_init", total=2))["updated"])
            with self.assertRaises(urllib.error.HTTPError) as error:
                request(dict(second, operation="progress_abort", reason="lease_lost", total=2))
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            self.assertTrue(request(dict(base, operation="release"))["released"])
            successor = dict(base, runId="third", owner="successor-owner-123")
            self.assertTrue(request(dict(successor, operation="acquire", ttlMs=5000))["acquired"])
            result = request(dict(second, operation="progress_abort", reason="lease_lost"))
            self.assertTrue(result["updated"])
            self.assertTrue(result["progress"]["countsPartial"])
            self.assertEqual(self.db.command("GET", "feed-refresh-lock:feed"), successor["owner"])
            self.assertEqual(request(dict(base, operation="read"))["candidateId"], "candidate")
        finally:
            helper.terminate()
            helper.wait(timeout=5)
            helper.stderr.close()


if __name__ == "__main__":
    unittest.main()
