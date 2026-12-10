import os as _os
import tempfile as _tempfile
# Never the real data folder (secrets, approvals): run_offline.py sets a throw-away one; a plain
# "unittest discover" run gets its own here.
_os.environ.setdefault("PERSONAL_MCP_DATA", _tempfile.mkdtemp(prefix="pmcp-test-"))
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from personal_mcp import cluster as cl

ROOT = "/project/group/user/ptycho_data"
CFG = cl.config()
GIT_BASH = Path(r"C:\Program Files\Git\bin\bash.exe")


class ReadOnlyRules(unittest.TestCase):
    def ok(self, cmd):
        self.assertEqual(cl.check_read_only(cmd, CFG, [ROOT], ROOT), cmd)

    def refused(self, cmd):
        with self.assertRaises(cl.ClusterRefused, msg=cmd):
            cl.check_read_only(cmd, CFG, [ROOT], ROOT)

    def test_allowed(self):
        for c in ["squeue --me", "ls -la", "ls data1/output", f"tail -n 50 {ROOT}/run1/slurm-123.out",
                  "du -sh data1", "sacct -j 123 --format=JobID,State,Elapsed", "scontrol show job 123",
                  "grep -n loss data1/log.txt | tail -n 5", "find data1 -name '*.hdf5'", "seff 123",
                  "cat 'my folder/job.sub'", "grep -i 'a/b' data1/log.txt"]:
            self.ok(c)

    def test_refused(self):
        for c in ["rm -rf data1", "squeue; rm x", "ls && rm x", "ls > out.txt", "cat x | sh", "echo $HOME",
                  "ls `whoami`", "ls ../", "cat /etc/passwd", "ls ~", f"ls {ROOT}/../other", "find . -delete",
                  "find . -exec rm {} ;", "scontrol update JobId=1 TimeLimit=1", "scontrol", "sort -o out x",
                  "uniq a b", "tail -f log", "python run.py", "sbatch job.sub", "ls\nrm x", "cat a | bash",
                  "mv a b", "chmod 777 x", "ls $(pwd)", "ls (x)"]:
            self.refused(c)


class PathRules(unittest.TestCase):
    def test_remote(self):
        self.assertEqual(cl.check_remote_path("a/b.txt", [ROOT], ROOT), ROOT + "/a/b.txt")
        self.assertEqual(cl.check_remote_path(ROOT, [ROOT], ROOT), ROOT)
        for p in ["/project/group/user/ptycho_data_other/x", "../x", "/tmp/x", "~/x", "a/../../x", ""]:
            with self.assertRaises(cl.ClusterRefused, msg=p):
                cl.check_remote_path(p, [ROOT], ROOT)

    def test_local(self):
        self.assertTrue(str(cl.check_local_path(r"D:\LabData\x\y.yaml", [r"D:\LabData"])).startswith("D:"))
        for p in [r"E:\code\keys.txt", r"C:\Users\YOUR_USER\.ssh\id_rsa", r"D:\LabData\..\code\keys.txt"]:
            with self.assertRaises(cl.ClusterRefused, msg=p):
                cl.check_local_path(p, [r"D:\LabData"])

    def test_cancel_ids(self):
        cl.cancel_script("12345")
        cl.cancel_script("12345_7")
        for j in ["-u someone", "12345; rm x", "", "all"]:
            with self.assertRaises(cl.ClusterRefused):
                cl.cancel_script(j)


class SavedReports(unittest.TestCase):
    def test_listed_with_defaults(self):
        r = cl.list_reports(CFG)
        self.assertIn("gpu_status", r)
        self.assertEqual(r["start_estimate"]["params"]["count"], "1")

    def test_params_quoted_and_checked(self):
        s = cl.report_script("start_estimate", {"partitions": "gpu_devel", "time": "1-02:00:00"}, CFG, [ROOT], ROOT)
        self.assertIn("partitions=gpu_devel\n", s)
        self.assertIn("time=1-02:00:00\n", s)
        self.assertIn(f"cd {ROOT}\n", s)
        s = cl.report_script("start_estimate_script", {"script": "data17_10Mx_+20nm/rerun_24nm/job a.sub"}, CFG, [ROOT], ROOT)
        self.assertIn(f"script='{ROOT}/data17_10Mx_+20nm/rerun_24nm/job a.sub'", s)
        for name, p in [("nope", {}), ("gpu_status", {"partitions": "gpu;rm -rf x"}), ("gpu_status", {"x": "1"}),
                        ("start_estimate", {"count": "9"}), ("start_estimate", {"time": "$(id)"}),
                        ("start_estimate_script", {}), ("start_estimate_script", {"script": "../x.sub"}),
                        ("start_estimate_script", {"script": "/etc/passwd"}), ("job_history", {"name": "a'b"})]:
            with self.assertRaises(cl.ClusterRefused, msg=(name, p)):
                cl.report_script(name, p, CFG, [ROOT], ROOT)


@unittest.skipUnless(GIT_BASH.exists(), "Git Bash not installed")
class SnippetsInBash(unittest.TestCase):
    """Run the real write snippets in a local bash against a temporary 'remote root'."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "root"
        (self.root / "sub").mkdir(parents=True)
        (self.tmp / "outside").mkdir()
        self.r = self.posix(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def posix(self, p: Path) -> str:
        out = subprocess.run([str(GIT_BASH), "-c", f"cygpath -u '{p}'"], capture_output=True, text=True)
        return out.stdout.strip()

    def bash(self, script: str) -> tuple[str, int]:
        p = subprocess.run([str(GIT_BASH), "-s"], input=f"(\n{script}\n) 2>&1", capture_output=True, text=True,
                           env={**os.environ, "MSYS_NO_PATHCONV": "1"})
        return p.stdout, p.returncode

    def test_upload_new_file(self):
        out, code = self.bash(cl.upload_script(f"{self.r}/sub/job.sub", b"#!/bin/bash\necho hi\n", [self.r]))
        self.assertEqual(code, 0, out)
        self.assertEqual((self.root / "sub" / "job.sub").read_bytes(), b"#!/bin/bash\necho hi\n")

    def test_upload_never_overwrites(self):
        (self.root / "sub" / "keep.txt").write_text("original")
        out, code = self.bash(cl.upload_script(f"{self.r}/sub/keep.txt", b"new", [self.r]))
        self.assertNotEqual(code, 0)
        self.assertIn("never overwritten", out)
        self.assertEqual((self.root / "sub" / "keep.txt").read_text(), "original")

    def test_upload_outside_refused(self):
        out, code = self.bash(cl.upload_script(f"{self.posix(self.tmp / 'outside')}/x.txt", b"x", [self.r]))
        self.assertEqual(code, 3, out)
        self.assertFalse((self.tmp / "outside" / "x.txt").exists())

    def test_symlink_escape_refused(self):
        try:
            os.symlink(self.tmp / "outside", self.root / "link", target_is_directory=True)
        except OSError:
            self.skipTest("no symlink permission")
        out, code = self.bash(cl.upload_script(f"{self.r}/link/x.txt", b"x", [self.r]))
        self.assertNotEqual(code, 0, out)
        self.assertFalse((self.tmp / "outside" / "x.txt").exists())

    def test_remove_only_logs_scripts(self):
        for n in ("a.txt", "b.yaml", "c.sub"):
            (self.root / "sub" / n).write_text("x")
        (self.root / "sub" / "data.raw").write_bytes(b"x")
        out, code = self.bash(cl.remove_script([f"{self.r}/sub/a.txt", f"{self.r}/sub/b.yaml", f"{self.r}/sub/c.sub"], [self.r]))
        self.assertEqual(code, 0, out)
        self.assertFalse(any((self.root / "sub" / n).exists() for n in ("a.txt", "b.yaml", "c.sub")))
        self.assertTrue((self.root / "sub" / "data.raw").exists())
        for bad in ([f"{self.r}/sub/data.raw"], [f"{self.r}/sub/model.hdf5"], [f"{self.r}/sub"], [f"{self.r}/hypertune.sqlite3"]):
            with self.assertRaises(cl.ClusterRefused, msg=bad):
                cl.remove_script(bad, [self.r])
        (self.root / "dir.txt").mkdir()   # a folder named like a log is still refused
        out, code = self.bash(cl.remove_script([f"{self.r}/dir.txt"], [self.r]))
        self.assertEqual(code, 4, out)
        self.assertTrue((self.root / "dir.txt").is_dir())
        (self.tmp / "outside" / "x.txt").write_text("keep")
        out, code = self.bash(cl.remove_script([f"{self.posix(self.tmp / 'outside')}/x.txt"], [self.r]))
        self.assertEqual(code, 3, out)
        self.assertTrue((self.tmp / "outside" / "x.txt").exists())

    def test_mkdir_and_download(self):
        out, code = self.bash(cl.mkdir_script(f"{self.r}/new/deeper", [self.r]))
        self.assertEqual(code, 0, out)
        self.assertTrue((self.root / "new" / "deeper").is_dir())
        (self.root / "sub" / "d.bin").write_bytes(bytes(range(256)) * 10)
        out, code = self.bash(cl.download_script(f"{self.r}/sub/d.bin", [self.r], 10_000))
        self.assertEqual(code, 0, out)
        import base64
        self.assertEqual(base64.b64decode(out.split("__PMCP_B64_START__", 1)[1]), bytes(range(256)) * 10)
        out, code = self.bash(cl.download_script(f"{self.r}/sub/d.bin", [self.r], 100))
        self.assertEqual(code, 6, out)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(GIT_BASH.exists(), "Git Bash not installed")
class BinaryFetch(unittest.TestCase):
    """Binary download through a session: fake sexec (replays a cluster login) hands input to a local bash."""

    def setUp(self):
        from personal_mcp import cluster_session as cs
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "root"
        self.root.mkdir()
        self.data = os.urandom(3_000_000) + b"\r\n\n\r\x00" * 1000      # binary incl. CR/LF/NUL bytes
        (self.root / "model.hdf5").write_bytes(self.data)
        self.r = SnippetsInBash.posix(None, self.root)
        os.environ["PMCP_FAKE_LOG"] = str(self.tmp / "fake.log")
        cs.FAKE_SEXEC = str(Path(__file__).with_name("fake_sexec.py"))

        class UI:
            def ask(s, tail, secret, cb): cb("1" if "option" in tail else "pass")
            def set_log(s, t): pass
            def connected(s): pass
            def failed(s, t): pass
            def closed(s, w): pass
        self.s = cs.Session("test", {"local_roots": [str(self.tmp)], "profile": "unused"}, UI())
        self.s.start()
        self.assertTrue(self.s.ready.wait(60), self.s.err_tail())

    def tearDown(self):
        self.s.close("test done")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fetch_exact_bytes_and_refusals(self):
        import hashlib
        out = self.tmp / "got.hdf5"
        r = self.s.fetch(cl.fetch_script(f"{self.r}/model.hdf5", [self.r], 10 ** 8), str(out), 10 ** 8, 120)
        self.assertEqual(r["bytes"], len(self.data))
        self.assertEqual(out.read_bytes(), self.data)
        self.assertEqual(r["sha256"], hashlib.sha256(self.data).hexdigest())
        # the shell still works afterwards (same session)
        txt, code = self.s.run("echo still-here", 30)
        self.assertEqual((txt.strip(), code), ("still-here", 0))
        # over the limit: refused before any byte, no file
        r = self.s.fetch(cl.fetch_script(f"{self.r}/model.hdf5", [self.r], 1000), str(self.tmp / "x"), 1000, 60)
        self.assertEqual((r["bytes"], r["exit"]), (0, 6))
        self.assertFalse((self.tmp / "x").exists())
        # never overwrites an existing local file
        with self.assertRaises(FileExistsError):
            self.s.fetch(cl.fetch_script(f"{self.r}/model.hdf5", [self.r], 10 ** 8), str(out), 10 ** 8, 120)
        self.assertEqual(out.read_bytes(), self.data)

    def test_slow_command_stopped_remotely_session_survives(self):
        # timeout 13 s -> stopped on the "cluster" after 3 s with exit 124; the session is NOT closed
        t0 = time.time()
        txt, code = self.s.run("echo started; sleep 60; echo never", 13)
        self.assertEqual(code, 124)
        self.assertIn("started", txt)
        self.assertNotIn("never", txt)
        self.assertIn("stopped on the cluster", txt)
        self.assertLess(time.time() - t0, 12)
        self.assertFalse(self.s.dead.is_set())
        txt, code = self.s.run("echo still-here; exit 3", 30)          # a guard's exit ends only the snippet
        self.assertEqual((txt.strip(), code), ("still-here", 3))
        txt, code = self.s.run("echo after-exit", 30)
        self.assertEqual((txt.strip(), code), ("after-exit", 0))
        # keepalive: only after a quiet period, does not count as use, session stays usable
        from personal_mcp import cluster_session as cs
        self.s.keepalive()                                             # just used: nothing sent
        self.s.last_use = self.s.last_traffic = time.time() - cs.KEEPALIVE_S - 5
        used = self.s.last_use
        self.s.keepalive()
        self.assertEqual(self.s.last_use, used)                        # idle timer not reset
        self.assertGreater(self.s.last_traffic, used + cs.KEEPALIVE_S)  # but traffic was sent
        self.assertFalse(self.s.dead.is_set())
        txt, code = self.s.run("echo after-keepalive", 30)
        self.assertEqual((txt.strip(), code), ("after-keepalive", 0))
        # a large snippet (like an upload) still goes through the here-document
        big = "x" * 3_000_000
        txt, code = self.s.run(f"v='{big}'; echo ${{#v}}", 60)
        self.assertEqual((txt.strip(), code), ("3000000", 0))


@unittest.skipUnless(GIT_BASH.exists(), "Git Bash not installed")
class RelayWrap(unittest.TestCase):
    """Snippets wrapped for the relay run through fake squeue/srun in a local bash: same result as direct."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "root"
        (self.root / "sub").mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.state = self.tmp / "relay_state"
        (self.bin / "squeue").write_text('#!/bin/bash\ncat "%s" 2>/dev/null\n' % SnippetsInBash.posix(None, self.state),
                                         newline="\n")
        # fake srun: drop its options, run the command (stdin passes through like srun's stdin forwarding)
        (self.bin / "srun").write_text('#!/bin/bash\nwhile [[ "$1" == --* ]]; do shift; done\nexec "$@"\n', newline="\n")
        self.r = SnippetsInBash.posix(None, self.root)
        self.path = SnippetsInBash.posix(None, self.bin)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def bash(self, script):
        p = subprocess.run([str(GIT_BASH), "-s"], input=f"export PATH={self.path}:$PATH\n(\n{script}\n) 2>&1 </dev/null",
                           capture_output=True, text=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
        return p.stdout, p.returncode

    def test_running_relay_runs_snippets(self):
        self.state.write_text("RUNNING\n")
        data = b"line1\n" + bytes(range(256)) * 4
        out, code = self.bash(cl.via_relay(cl.upload_script(f"{self.r}/sub/job.sub", data, [self.r]), "123"))
        self.assertEqual(code, 0, out)
        self.assertEqual((self.root / "sub" / "job.sub").read_bytes(), data)
        out, code = self.bash(cl.via_relay(cl.upload_script(f"{self.r}/sub/job.sub", b"new", [self.r]), "123"))
        self.assertEqual(code, 5, out)                                   # guards and exit codes pass through
        self.assertEqual((self.root / "sub" / "job.sub").read_bytes(), data)
        out, code = self.bash(cl.via_relay("cat; echo after-cat", "123"))   # a stdin reader gets /dev/null
        self.assertEqual((out.strip(), code), ("after-cat", 0))

    def test_relay_not_running_runs_nothing(self):
        for st in ("PENDING\n", ""):
            self.state.write_text(st)
            out, code = self.bash(cl.via_relay(cl.mkdir_script(f"{self.r}/new", [self.r]), "123"))
            self.assertEqual(code, cl.RELAY_EXIT, out)
            self.assertIn("RELAY:", out)
            self.assertFalse((self.root / "new").exists())


class RelayConfig(unittest.TestCase):
    def cfg(self, relay):
        from unittest import mock
        return mock.patch.object(cl, "cluster_cfg", return_value={"relay": relay} if relay else {})

    def test_valid_and_start_script(self):
        with self.cfg({"partition": "day", "cpus": 1, "mem": "2G", "time": "1-00:00:00"}):
            rc = cl.relay_cfg("x")
        s = cl.relay_start_script(rc)
        self.assertIn("--partition=day", s)
        self.assertIn("--chdir=/tmp", s)
        self.assertNotIn("/nfs", s)

    def test_refused(self):
        for bad in (None, {"partition": "day; rm -rf x", "cpus": 1, "mem": "2G", "time": "24:00:00"},
                    {"partition": "day", "cpus": 64, "mem": "2G", "time": "24:00:00"},
                    {"partition": "day", "cpus": 1, "mem": "2G", "time": "forever"}):
            with self.cfg(bad), self.assertRaises(cl.ClusterRefused, msg=str(bad)):
                cl.relay_cfg("x")
        with self.assertRaises(cl.ClusterRefused):
            cl.relay_status_script("1; rm x")

    def test_state_roundtrip(self):
        cl.set_relay_job("relaytest", "4567")
        self.addCleanup(lambda: cl.set_relay_job("relaytest", None))
        self.assertEqual(cl.relay_job("relaytest"), "4567")
        cl.set_relay_job("relaytest", None)
        self.assertIsNone(cl.relay_job("relaytest"))


class StaleSession(unittest.TestCase):
    """A session state file left by a session that died (e.g. a PC restart) must not block a new login."""

    def test_dead_port_state_is_dropped_live_one_kept(self):
        import json
        import socket
        f = cl.sub("state") / "cluster_staletest.json"
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()  # nothing listens here any more
        f.write_text(json.dumps({"port": port, "token": "t"}), encoding="utf-8")
        self.assertTrue(cl._drop_stale("staletest"))
        self.assertFalse(f.exists())
        live = socket.socket()
        live.bind(("127.0.0.1", 0))
        live.listen(1)
        self.addCleanup(live.close)
        f.write_text(json.dumps({"port": live.getsockname()[1], "token": "t"}), encoding="utf-8")
        self.addCleanup(lambda: f.unlink(missing_ok=True))
        self.assertFalse(cl._drop_stale("staletest"))
        self.assertTrue(f.exists())


class DefaultCluster(unittest.TestCase):
    def test_first_cluster_from_site(self):
        from unittest import mock
        with mock.patch.object(cl, "config", return_value={"clusters": {"hpc": {}, "other": {}}}):
            self.assertEqual(cl.default_id(""), "hpc")
            self.assertEqual(cl.default_id("other"), "other")
        with mock.patch.object(cl, "config", return_value={"clusters": {}}):
            with self.assertRaises(ValueError):
                cl.default_id("")
