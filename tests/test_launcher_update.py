import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import launcherUpdate as lu


class _Env(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.root = root
        self.patches = [
            mock.patch.object(lu, "UPDATES_DIR", str(root)),
            mock.patch.object(lu, "STATE_FILE", str(root / "state.json")),
            mock.patch.object(lu, "BOOT_ACK_FILE", str(root / "ack.json")),
            mock.patch.object(lu, "LOG_FILE", str(root / "log.txt")),
            mock.patch.object(lu, "LEGACY_VERSION_FILE", str(root / "launcherVersion.txt")),
            mock.patch.object(lu, "LEGACY_PENDING_FILE", str(root / "launcherVersion.pending")),
            mock.patch.object(lu, "LAUNCHER_VERSION", "5.4.0"),
            mock.patch.dict(lu.startup_info, {"updated_from": "", "updated_to": "",
                                              "failed_target": "", "note": ""}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()


class VersionTests(unittest.TestCase):
    def test_parse_version_is_tolerant(self):
        self.assertEqual(lu.parse_version("v5.4.0"), (5, 4, 0))
        self.assertEqual(lu.parse_version("5.4"), (5, 4, 0))
        self.assertEqual(lu.parse_version("5.4.0-beta1"), (5, 4, 0, 1))
        self.assertEqual(lu.parse_version(""), (0, 0, 0))
        self.assertTrue(lu.parse_version("5.10.0") > lu.parse_version("5.9.9"))


class StartupTests(_Env):
    def test_successful_update_is_confirmed_and_state_cleared(self):
        lu._save_state({"target": "5.4.0", "from": "5.3.6", "attempts": 1, "ts": 0})
        (self.root / "launcherVersion.txt").write_text("5.3.6")
        lu.finalize_startup([])
        self.assertEqual(lu.startup_info["updated_to"], "5.4.0")
        self.assertEqual(lu.startup_info["updated_from"], "5.3.6")
        self.assertFalse((self.root / "state.json").exists())
        # El .txt se borra: copias viejas del launcher se reconocerán como viejas.
        self.assertFalse((self.root / "launcherVersion.txt").exists())

    def test_failed_swap_is_detected(self):
        lu._save_state({"target": "5.5.0", "from": "5.4.0", "attempts": 1, "ts": 0})
        lu.finalize_startup([])
        self.assertEqual(lu.startup_info["failed_target"], "5.5.0")
        self.assertEqual(lu._load_state()["target"], "5.5.0")

    def test_legacy_pending_file_from_536(self):
        (self.root / "launcherVersion.pending").write_text("5.4.0")
        lu.finalize_startup([])
        self.assertEqual(lu.startup_info["updated_to"], "5.4.0")
        self.assertFalse((self.root / "launcherVersion.pending").exists())

    def test_attempt_guard_stops_endless_downloads(self):
        for _ in range(lu.MAX_ATTEMPTS):
            lu._register_attempt("5.5.0")
        self.assertTrue(lu._attempts_exhausted("5.5.0"))
        self.assertFalse(lu._attempts_exhausted("5.6.0"))

    def test_boot_ack_contains_token_and_version(self):
        lu.write_boot_ack("abc123")
        data = json.loads((self.root / "ack.json").read_text(encoding="utf-8"))
        self.assertEqual(data["token"], "abc123")
        self.assertEqual(data["version"], "5.4.0")


class _FakeResp:
    def __init__(self, payload, status=200, headers=None):
        self._payload = payload
        self.status_code = status
        self.headers = headers or {"content-length": str(len(payload)) if isinstance(payload, bytes) else "0"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self._payload

    def iter_content(self, _n):
        yield self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ReleaseTests(_Env):
    def test_release_from_api_reads_digest(self):
        payload = {"tag_name": "v5.5.0", "html_url": "https://x", "assets": [
            {"name": "CFL-Launcher.exe", "browser_download_url": "bridge", "size": 1},
            {"name": "CFL-Launcher-real.exe", "browser_download_url": "real", "size": 99,
             "digest": "sha256:ABCDEF"},
        ]}
        with mock.patch.object(lu.requests, "get", return_value=_FakeResp(payload)):
            rel = lu.get_remote_release()
        self.assertEqual(rel["version"], "5.5.0")
        self.assertEqual(rel["url"], "real")
        self.assertEqual(rel["sha256"], "abcdef")

    def test_rate_limited_api_falls_back_to_redirect(self):
        head = _FakeResp(b"", headers={"Location": "https://github.com/a/b/releases/tag/5.6.0"})
        with mock.patch.object(lu.requests, "get", return_value=_FakeResp({}, status=403)), \
                mock.patch.object(lu.requests, "head", return_value=head):
            rel = lu.get_remote_release()
        self.assertEqual(rel["version"], "5.6.0")
        self.assertTrue(rel["url"].endswith("/5.6.0/CFL-Launcher-real.exe"))

    def test_same_version_is_not_an_update(self):
        rel = {"version": "5.4.0", "url": "u", "size": 0, "sha256": "", "page": ""}
        with mock.patch.object(lu, "get_remote_release", return_value=rel):
            self.assertEqual(lu.check_launcher_update()[0], False)


class DownloadTests(_Env):
    def _release(self, payload, sha=None, size=None):
        return {"version": "5.5.0", "url": "u", "page": "",
                "size": len(payload) if size is None else size,
                "sha256": hashlib.sha256(payload).hexdigest() if sha is None else sha}

    def test_hash_mismatch_is_rejected(self):
        payload = b"MZ" + b"\0" * (lu.MIN_EXE_BYTES + 10)
        with mock.patch.object(lu.requests, "get", return_value=_FakeResp(payload)), \
                mock.patch.object(lu, "verify_exe") as verify:
            with self.assertRaises(RuntimeError):
                lu.download_new_exe(self._release(payload, sha="00" * 32))
        verify.assert_not_called()
        self.assertFalse(any(p.suffix in (".part", ".exe") for p in self.root.iterdir()))

    def test_good_download_is_verified(self):
        payload = b"MZ" + b"\0" * (lu.MIN_EXE_BYTES + 10)
        with mock.patch.object(lu.requests, "get", return_value=_FakeResp(payload)), \
                mock.patch.object(lu, "verify_exe", return_value="5.5.0") as verify:
            path = lu.download_new_exe(self._release(payload))
        self.assertTrue(os.path.isfile(path))
        verify.assert_called_once()

    def test_verify_exe_detects_wrong_version_in_release(self):
        def fake_run(args, **_kw):
            report = args[args.index("--report") + 1]
            Path(report).write_text(json.dumps({"version": "5.4.0"}), encoding="utf-8")
            return mock.Mock(returncode=0)
        with mock.patch.object(lu.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as ctx:
                lu.verify_exe("x.exe", "5.5.0")
        self.assertIn("equivocado", str(ctx.exception))

    def test_verify_exe_requires_a_report(self):
        with mock.patch.object(lu.subprocess, "run", return_value=mock.Mock(returncode=0)),                 mock.patch.object(lu.time, "sleep"):
            with self.assertRaises(RuntimeError):
                lu.verify_exe("x.exe", "5.5.0")

    def test_verify_exe_retries_a_transient_crash(self):
        calls = []

        def fake_run(args, **_kw):
            calls.append(1)
            if len(calls) == 1:
                return mock.Mock(returncode=-1073740791)      # 0xC0000409 pasajero
            report = args[args.index("--report") + 1]
            Path(report).write_text(json.dumps({"version": "5.5.0"}), encoding="utf-8")
            return mock.Mock(returncode=0)
        with mock.patch.object(lu.subprocess, "run", side_effect=fake_run),                 mock.patch.object(lu.time, "sleep"):
            self.assertEqual(lu.verify_exe("x.exe", "5.5.0"), "5.5.0")
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
