"""Offline fixtures for the public storage sampler."""

import fcntl
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import board_storage as storage
import publish_pages as pages


T = 500000 * 3600 + 1200
VALUES = [[4096, 12288], [7, 10], [0, 512]]
PRIVATE = "/home/fixture/private"


def snapshot(t):
    return dict(t=t, values=VALUES, history=[[t, 66.667, 30.0, 100.0]])


class Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.path = self.state / "storage.json"
        clock = patch("time.time", return_value=T)
        ssh = patch.object(storage.board_feed, "ssh", return_value=json.dumps(dict(t=T, values=VALUES)))
        self.clock = clock.start()
        self.ssh = ssh.start()
        self.addCleanup(clock.stop)
        self.addCleanup(ssh.stop)

    def sample(self):
        return storage.sample_storage("fixture", self.state)

    def test_one_probe_per_call_even_with_fresh_cache(self):
        shared = SimpleNamespace(f_bavail=1, f_blocks=3, f_frsize=4096, f_favail=7, f_files=10)
        local = SimpleNamespace(f_bavail=0, f_blocks=1, f_frsize=512)
        output = io.StringIO()
        with patch("subprocess.check_output", side_effect=["gpfs\n"] + ["xfs\n"] * 4) as find, \
                patch("urllib.request.urlopen", side_effect=OSError(PRIVATE)), \
                patch("os.statvfs", side_effect=[shared] + [local] * 4) as stat, redirect_stdout(output):
            exec(storage.COLLECT, {})
        paths = ["/scratch/gpfs/TRIDAO", "/scratch", "/tmp", "/", "/var"]
        self.assertEqual(find.call_args_list, [call(["findmnt", "-no", "FSTYPE", "-T", p], text=True)
                                               for p in paths])
        self.assertEqual(stat.call_args_list, [call(p) for p in paths])
        self.ssh.return_value = output.getvalue()
        result = self.sample()
        # All six disks are published; the hourly history keeps the first three.
        self.assertEqual(json.loads(result), dict(snapshot(T), values=VALUES + [[0, 512]] * 3))
        self.assertEqual(self.path.read_text(), result)
        self.ssh.assert_called_once_with("fixture", "della-tridao-ts", "python3 -IB -",
                                         payload=storage.COLLECT, timeout=20)
        self.clock.return_value = T + 1
        self.ssh.return_value = json.dumps(dict(t=T + 1, values=VALUES))
        self.assertEqual(json.loads(self.sample()), snapshot(T + 1))
        self.assertEqual(self.ssh.call_count, 2)

    def test_wrong_mount_never_sampled(self):
        for kinds in (["xfs"], ["gpfs", "ext4"], ["gpfs", "xfs", "xfs", "ext4"]):
            with patch("subprocess.check_output", side_effect=kinds), patch("os.statvfs") as stat, \
                    patch("urllib.request.urlopen", side_effect=OSError(PRIVATE)), \
                    self.assertRaises(SystemExit):
                exec(storage.COLLECT, {})
            self.assertEqual(stat.call_count, len(kinds) - 1)

    def test_users_collected_kept_and_expired(self):
        metrics = {"gpfs_quota_block_usage_bytes": {"1001": 3 * 2 ** 40, "1002": 2 ** 20, "1003": 2 ** 31},
                   "gpfs_quota_files_usage": {"1001": 5000, "1003": 7}}
        # 1004 has a 7-day file count but no current one: its change is unknown, not a deletion.
        metrics["gpfs_quota_block_usage_bytes"]["1004"] = 2 ** 30
        week = {"gpfs_quota_block_usage_bytes": {"1001": 2 ** 40},
                "gpfs_quota_files_usage": {"1001": 4000, "1004": 100000}}

        def urlopen(url, timeout):
            expr = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0]
            data = (week if "offset 7d" in expr else metrics)[expr.split("{", 1)[0]]
            body = dict(data=dict(result=[dict(metric=dict(uid=u), value=[0, str(v)]) for u, v in data.items()]))
            return io.BytesIO(json.dumps(body).encode())

        names = {1001: "ab1234", 1003: "cd5678", 1004: "ef9012"}
        shared = SimpleNamespace(f_bavail=1, f_blocks=3, f_frsize=4096, f_favail=7, f_files=10)
        local = SimpleNamespace(f_bavail=0, f_blocks=1, f_frsize=512)
        output = io.StringIO()
        with patch("subprocess.check_output", side_effect=["gpfs\n"] + ["xfs\n"] * 4), \
                patch("urllib.request.urlopen", side_effect=urlopen), \
                patch("pwd.getpwuid", side_effect=lambda uid: SimpleNamespace(pw_name=names[uid])), \
                patch("os.statvfs", side_effect=[shared] + [local] * 4), redirect_stdout(output):
            exec(storage.COLLECT, {})
        reading = json.loads(output.getvalue())
        rows = [["ab1234", 3 * 2 ** 40, 5000, 2 * 2 ** 40, 1000], ["cd5678", 2 ** 31, 7, None, None],
                ["ef9012", 2 ** 30, 0, None, None]]
        self.assertEqual(reading["users"]["rows"], rows)
        reading["t"] = reading["users"]["t"] = T
        self.ssh.return_value = json.dumps(reading)
        self.assertEqual(json.loads(self.sample())["users"], dict(t=T, rows=rows))
        # A reading without users keeps the last table for a day, then drops it.
        self.clock.return_value = T + 600
        self.ssh.return_value = json.dumps(dict(t=T + 600, values=VALUES))
        self.assertEqual(json.loads(self.sample())["users"], dict(t=T, rows=rows))
        self.clock.return_value = T + 86401
        self.ssh.return_value = json.dumps(dict(t=T + 86401, values=VALUES))
        self.assertNotIn("users", json.loads(self.sample()))

    def test_invalid_users_rejected(self):
        old = snapshot(T - 600)
        self.path.write_text(json.dumps(old))
        good = ["ab1234", 1, 1, None]
        for users in (PRIVATE, dict(t=T, rows=[good], extra=1), dict(t=T + 1, rows=[good]),
                      *(dict(t=T, rows=[row]) for row in
                        (["AB1234", 1, 1, 0], [PRIVATE, 1, 1, 0], ["ab1234", -1, 1, 0], ["ab1234", 1, 1.5, 0],
                         ["ab1234", 1, 1, "x"], ["ab1234", 1, 1], ["ab1234", True, 1, 0], ["ab1234", 1, 1, 0, 1.5],
                         ["ab1234", 1, 1, 0, 0, 0]))):
            with self.subTest(users=users):
                self.ssh.return_value = json.dumps(dict(t=T, values=VALUES, users=users))
                self.assertEqual(json.loads(self.sample()), old)

    def test_rolling_year_latest_per_utc_hour(self):
        old = snapshot(T - 600)
        edge = [T - 365 * 86400, 1, 2, None]
        recent = [T - 3600, 3, 4, None]
        old["history"] += [recent, [T - 3700, 5, 6, 7], edge, [edge[0] - 1, 8, 9, None]]
        self.path.write_text(json.dumps(old))
        self.assertEqual(json.loads(self.sample())["history"], [edge, recent, *snapshot(T)["history"]])

    def test_timeout_and_write_failure_keep_stale(self):
        stale = self.sample()
        self.clock.return_value = T + 600
        self.ssh.side_effect = subprocess.TimeoutExpired(PRIVATE, 12)
        self.assertEqual(self.sample(), stale)
        self.clock.return_value += 15
        self.assertEqual(self.sample(), stale)
        self.assertEqual(self.ssh.call_count, 3)
        self.clock.return_value = T + 1200
        self.ssh.side_effect = None
        self.ssh.return_value = json.dumps(dict(t=T + 1200, values=VALUES))
        with patch.object(storage.board_feed, "atomic_write", side_effect=OSError(PRIVATE)) as write:
            self.assertEqual(self.sample(), stale)
            write.assert_called_once()
        self.assertEqual(self.path.read_text(), stale)

    def test_invalid_readings(self):
        old = snapshot(T - 600)
        self.path.write_text(json.dumps(old))
        for fields in (dict(t=T - 21), dict(t=T + 3), dict(t=True), dict(user=PRIVATE),
                       dict(values=[PRIVATE] * 3), dict(values=[{PRIVATE: 1}] * 3), dict(values=VALUES + [[0, 1]]),
                       dict(values=VALUES * 2 + [[2, 1]]), dict(values=VALUES * 2 + [[0, 2 ** 53]]),
                       *(dict(values=[pair] * 3) for pair in
                         ([0, 0], [3, 2], [-1, 1], [True, 1], [1.0, 2], [1, 2, PRIVATE]))):
            with self.subTest(fields=fields):
                self.ssh.return_value = json.dumps({**dict(t=T, values=VALUES), **fields})
                self.assertEqual(json.loads(self.sample()), old)
                self.assertEqual(json.loads(self.path.read_text()), old)

    def test_invalid_cache_never_published(self):
        self.ssh.side_effect = OSError(PRIVATE)
        self.assertEqual(self.sample(), "")
        latest = snapshot(T)["history"]
        for fields in (dict(t=PRIVATE), dict(path=PRIVATE), dict(values=[[PRIVATE, 1]] * 3),
                       dict(history=[]), dict(history=[[T, 66.667, 30, None]]),
                       *(dict(history=[row] + latest) for row in
                         ([T - 1, 1, 2, PRIVATE], [T - 1, 1, None, 2], [T - 1, False, 2, 3],
                          [T - 1, 101, 1, 2], [T - 1, float("nan"), 2, 3], [PRIVATE, 1, 2, 3]))):
            with self.subTest(fields=fields):
                self.path.write_text(json.dumps({**snapshot(T), **fields}))
                self.assertEqual(self.sample(), "")
        self.ssh.side_effect = None
        self.assertEqual(self.sample(), "")

    def test_cache_read_failure_preserves_history(self):
        self.path.write_text(json.dumps(snapshot(T-3600)))
        for error in (OSError(PRIVATE), AttributeError(PRIVATE), OverflowError(PRIVATE)):
            with patch.object(Path, "read_text", side_effect=error):
                self.assertEqual(self.sample(), "")
            self.assertEqual(json.loads(self.path.read_text()), snapshot(T-3600))
        self.ssh.assert_not_called()

    def test_storage_is_locked_and_published_during_gpu_failure(self):
        (self.state / "index.html").write_text(pages.FEED)
        args = ["publish_pages.py", "--state-dir", str(self.state), "--shell-dir", str(self.state)]
        def collect(config, state):
            with (state / "organization/lock").open("a") as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.sample()

        with patch.object(sys, "argv", args), patch.object(pages, "sample_storage", side_effect=collect), \
                patch.object(pages, "sample", side_effect=OSError()), patch.object(pages, "publish") as publish:
            pages.main()
        params = publish.call_args.args
        files = params[2]
        self.assertEqual(json.loads(files["storage.json"]), snapshot(T))
        self.assertNotIn("snapshot.json", files)
        def fake_git(repo, *args, data=None):
            if args[0] == "ls-remote":
                return "abc refs/heads/gh-pages"
            if args[0] == "ls-tree":
                return args[-1]
            if args[:2] == ("show", "FETCH_HEAD:snapshot.json"):
                return '{"t":123}'
            if args[:2] == ("show", "FETCH_HEAD:storage.json"):
                return '{"t":456}'
            return "abc"

        with patch.object(pages, "git", side_effect=fake_git):
            pages.publish(*params)
        self.assertEqual(files["snapshot.json"], '{"t":123}')
        del files["storage.json"]
        with patch.object(pages, "git", side_effect=fake_git):
            pages.publish(*params)
        self.assertEqual(files["storage.json"], '{"t":456}')


if __name__ == "__main__":
    unittest.main()
