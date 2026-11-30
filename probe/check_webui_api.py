"""Offline API/SSE/process checks; stdlib unittest, no live mail or publication."""

from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from offline_config import write_config
import prelaunch
import webui_server as api
from werkzeug.security import generate_password_hash

PASSWORD = "offline-admin-fixture"
HASH = generate_password_hash(PASSWORD)


class APIChecks(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.flags = self.root / "flags"
        self.flags.mkdir()
        shutil.copyfile(ROOT / "config.example.py", self.root / "config.example.py")
        write_config(self.root)
        shutil.copytree(ROOT / "webui", self.root / "webui")
        for name, value in {"FLAGS_DIR": self.flags, "LOCK_FILE": self.flags / ".main.lock",
                            "RUNNING_FILE": self.flags / ".newsbot.running"}.items():
            self.stack.enter_context(patch.object(prelaunch, name, value))
        self.table = None
        self.real_service_state = api.cron.service_state
        self.service = self.stack.enter_context(patch.object(api.cron, "service_state", return_value="unknown"))
        def crontab(option, data=None):
            if option == "-l" and self.table is None:
                return subprocess.CompletedProcess([], 1, b"", b"no crontab for fixture\n")
            if option == "-":
                self.table = data
            return subprocess.CompletedProcess([], 0, self.table, b"")
        self.stack.enter_context(patch.object(api.cron, "run_crontab", side_effect=crontab))
        self.cfg = {"username": "админ", "password_hash": HASH, "session_key": "a" * 64,
                    "external_https": False, "trusted_proxies": [], "prefix": "", "session_hours": 1}
        self.app = api.create_app(self.cfg, root=self.root, start_reader=False)
        self.client = self.app.test_client()
        self.ext = self.app.extensions["newsbot"]
        self.token = self.client.get("/api/session").json["csrf_token"]

    def mutation(self, path, data=None, method="POST", token=None):
        return self.client.open(path, method=method, json={} if data is None else data,
            headers={"X-CSRF-Token": self.token if token is None else token})

    def login(self):
        response = self.mutation("/api/login", {"username": "админ", "password": PASSWORD})
        self.assertEqual(response.status_code, 200, response.data)
        self.token = response.json["csrf_token"]

    def test_auth_csrf_login_logout_and_static_boundary(self):
        self.assertEqual(self.client.get("/api/settings").status_code, 401)
        self.assertEqual(self.client.get("/api/events").status_code, 401)
        self.assertEqual(self.mutation("/api/login", {}, token="bad").status_code, 403)
        self.assertEqual(self.mutation("/api/login", {"username":"админ", "password":"bad"}).status_code, 401)
        self.assertEqual(self.client.get("/").location, "/login")
        with self.client.get("/login") as response:
            self.assertEqual(response.status_code, 200)
        self.login()
        for path in ("/config.py", "/flags/.main.lock", "/index_files/../config.py", "/index_files/AGENTS.md"):
            self.assertEqual(self.client.get(path).status_code, 404)
        with self.client.get("/") as response:
            self.assertEqual(response.status_code, 200)
        self.assertEqual(self.mutation("/api/run", token="bad").status_code, 403)
        self.assertEqual(self.mutation("/api/logout").status_code, 200)
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_public_preview_access_and_reader_errors(self):
        path = "/api/logs/preview"
        hub = self.ext["hub"]
        anon = self.app.test_client()
        self.assertEqual(anon.get(path).json, hub.snapshot())
        for method in ("HEAD", "OPTIONS", "POST"):
            self.assertEqual(anon.open(path, method=method).status_code, 401)
        self.assertEqual(anon.get("/api/logs/history").status_code, 401)
        hub.error = "offline fixture"
        response = anon.get(path)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["error"]["code"], "logs_unavailable")
        with anon.get("/index_files/SHeep_edit.webp") as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "image/webp")
        self.assertEqual(anon.get("/index_files/SHeep_edit.png").status_code, 404)

    def test_public_preview_uses_bounded_snapshot(self):
        hub = self.ext["hub"]
        hub.directory.mkdir()
        files = [f"{day:02d}112026_120000_abcdef.txt" for day in range(1, 12)]
        block = "2026-11-11 12:00:00 [ERROR] failure\n\tTraceback\n\t    detail\n\n"
        for name in files:
            (hub.directory / name).write_text(block, encoding="utf-8")
        hub.poll()
        self.login()
        anon = self.app.test_client()

        def check_snapshot():
            preview = anon.get("/api/logs/preview")
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.json, hub.snapshot())
            self.assertEqual(preview.json, self.client.get("/api/logs/history").json)
            return preview.json

        snapshot = check_snapshot()
        self.assertEqual(snapshot["files"], files[-10:])
        self.assertEqual([row["text"] for row in snapshot["lines"]], block.splitlines() * 10)
        for count, width in ((10001, 1), (5000, 1000)):
            with (hub.directory / files[-1]).open("a", encoding="utf-8") as stream:
                stream.write(("x" * width + "\n") * count)
            while hub.files[files[-1]]["offset"] < (hub.directory / files[-1]).stat().st_size:
                hub.poll()
            snapshot = check_snapshot()
            self.assertTrue(snapshot["truncated"])
            self.assertEqual(len(snapshot["lines"]), min(10000, 4 * 1024 * 1024 // width))

    def test_settings_preserve_comments_secrets_revision_and_failure(self):
        self.login()
        path = self.root / "config.py"
        path.write_bytes(path.read_bytes() + b'\nEXTRA = 42 # keep this\n')
        initial = self.client.get("/api/settings").json
        self.assertNotIn("IMAP_PASSWORD", initial["values"])
        self.assertNotIn("offline-wp-secret", json.dumps(initial))
        response = self.mutation("/api/settings", {"revision":initial["revision"],
            "values":{"IMAP_PORT":1993,"IMAP_PASSWORD":"","WP_APP_PASSWORD":"new-offline-value"}}, "PUT")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('IMAP_PASSWORD = "offline-mail-secret"', path.read_text(encoding="utf-8-sig"))
        self.assertIn('EXTRA = 42 # keep this', path.read_text(encoding="utf-8-sig"))
        self.assertNotIn('new-offline-value', response.get_data(as_text=True))
        self.assertEqual(self.mutation("/api/settings", {"revision":initial["revision"],"values":{}}, "PUT").status_code, 409)
        revision = response.json["revision"]
        before = path.read_bytes()
        with patch.object(api.os, "replace", side_effect=OSError("offline disk error")):
            self.assertEqual(self.mutation("/api/settings", {"revision":revision,"values":{"IMAP_PORT":2993}}, "PUT").status_code, 503)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.root.glob(".config.py*")))
        for values in ({"IMAP_PORT":True}, {"IMAP_PORT":0}, {"DEMO_INTERVAL":2},
                       {"WP_APP_PASSWORD":"***"}, {"IMAP_OUTPUT_DIR":"../other"}, {"POST_STATUS":"delete"}):
            self.assertEqual(self.mutation("/api/settings", {"revision":revision,"values":values}, "PUT").status_code, 400)
        self.assertEqual(path.read_bytes(), before)

    def test_settings_never_execute_python_and_reject_missing(self):
        self.login()
        path = self.root / "config.py"
        path.write_text("raise Exception('must not execute')\n", encoding="utf-8")
        self.assertEqual(self.client.get("/api/settings").status_code, 503)
        path.unlink()
        self.assertEqual(self.client.get("/api/settings").status_code, 503)

    def test_debug_preserves_lock_inode_removes_nested_and_does_not_follow_links(self):
        self.login()
        lock = prelaunch.acquire_process_lock()
        prelaunch.release_process_lock(lock)
        inode = prelaunch.LOCK_FILE.stat().st_ino
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        (self.flags / "link").symlink_to(outside, target_is_directory=True)
        (self.flags / "nested").mkdir()
        (self.flags / "nested" / "data").write_text("delete")
        for name in ("delayed.publish", ".newsbot.running", ".newsbot.disabled", ".custom"):
            (self.flags / name).write_text("0")
        response = self.mutation("/api/debug/reset-flags")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(self.flags.iterdir()), [prelaunch.LOCK_FILE])
        self.assertEqual(prelaunch.LOCK_FILE.stat().st_ino, inode)
        self.assertTrue((outside / "keep").is_file())
        lock = prelaunch.acquire_process_lock()
        self.assertIsNotNone(lock)
        prelaunch.release_process_lock(lock)

    def test_debug_contended_lock_unknown_and_partial_errors(self):
        self.login()
        flag = self.flags / "keep"
        flag.write_text("keep")
        lock = prelaunch.acquire_process_lock()
        try:
            self.assertEqual(self.mutation("/api/debug/reset-flags").status_code, 409)
            self.assertTrue(flag.exists())
        finally:
            prelaunch.release_process_lock(lock)
        with patch.object(prelaunch, "check_running", return_value="unknown"):
            self.assertEqual(self.mutation("/api/debug/reset-flags").status_code, 503)
            self.assertEqual(self.mutation("/api/run").status_code, 503)
        with patch.object(api.Path, "unlink", side_effect=PermissionError("offline access")):
            result = self.mutation("/api/debug/reset-flags")
        self.assertEqual(result.status_code, 500)
        self.assertFalse(result.json["reset"])
        self.assertIn("keep", result.json["errors"])

    def test_run_start_gap_single_child_and_cooldown(self):
        self.login()
        class Child:
            done = False
            def poll(self): return 0 if self.done else None
        child = Child()
        # This test owns the bot child only, not the Unix crontab subprocess.
        with patch.object(api.BotControl, "schedule", return_value={}), \
                patch.object(api.subprocess, "Popen", return_value=child) as popen, \
                patch.object(api.BotControl, "_watch"):
            first = self.mutation("/api/run")
            self.assertEqual(first.status_code, 202, first.data)
            self.assertEqual(self.client.get("/api/status").json["process_state"], "starting")
            self.assertEqual(self.mutation("/api/run").status_code, 409)
            self.assertEqual(self.mutation("/api/debug/reset-flags").status_code, 409)
            self.assertEqual(popen.call_count, 1)
            command = popen.call_args.args[0]
            self.assertEqual(command, [sys.executable, "-u", str(self.root / "prelaunch.py")])
            self.assertNotIn("shell", popen.call_args.kwargs)
            child.done = True
            state = self.client.get("/api/status").json
            self.assertEqual(state["process_state"], "idle")
            self.assertFalse(state["can_run"])
            self.ext["control"].cooldown = 0
            self.assertTrue(self.client.get("/api/status").json["can_run"])

    def test_schedule_windows_and_unknown_crontab(self):
        self.login()
        self.table = f"0 * * * * /bin/sh {self.root}/cron-newsbot.sh\n".encode()
        result = self.mutation("/api/schedule", {"enabled":False}, "PUT")
        self.assertEqual(result.status_code, 200)
        self.assertTrue((self.flags / ".newsbot.disabled").exists())
        self.service.return_value = "stopped"
        self.assertEqual(self.mutation("/api/schedule", {"enabled":True}, "PUT").status_code, 409)
        self.assertTrue((self.flags / ".newsbot.disabled").exists())
        self.assertTrue(self.client.get("/api/status").json["can_run"])
        self.assertFalse(self.client.get("/api/cron").json["editable"])
        self.service.return_value = "unknown"
        result = self.mutation("/api/schedule", {"enabled":True}, "PUT")
        self.assertEqual(result.status_code, 200)
        with patch.object(api.os, "name", "nt"):
            self.assertEqual(self.mutation("/api/schedule", {"enabled":True}, "PUT").status_code, 400)
        self.assertFalse((self.flags / ".newsbot.disabled").exists())

    def test_proxy_https_prefix_cookies_and_untrusted_headers(self):
        cfg = self.cfg | {"prefix":"/newsbot", "external_https":True,"trusted_proxies":["127.0.0.1"]}
        app = api.create_app(cfg, root=self.root, start_reader=False)
        client = app.test_client()
        self.assertEqual(client.get("/newsbot/api/session").status_code, 400)
        headers = {"X-Forwarded-Proto":"https","X-Forwarded-Host":"newsbot.example"}
        response = client.get("/newsbot/api/session", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.get("/newsbot", headers=headers).location, "/newsbot/")
        cookie = response.headers["Set-Cookie"]
        for value in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/newsbot/"):
            self.assertIn(value, cookie)
        self.assertEqual(client.get("/newsbot/", headers=headers).location, "/newsbot/login")
        self.assertEqual(client.get("/newsbot/api/session", headers=headers,
            environ_overrides={"REMOTE_ADDR":"192.0.2.1"}).status_code, 400)
        self.assertEqual(client.get("/api/session", headers=headers).status_code, 404)

    def test_sse_logout_and_expiry_release_subscription(self):
        self.login()
        hub = self.ext["hub"]
        response = self.client.get("/api/events?cursor=" + hub.cursor(), buffered=False)
        iterator = iter(response.response)
        self.assertIn(b"connected", next(iterator))
        self.assertEqual(len(hub.subscribers), 1)
        self.mutation("/api/logout")
        with self.assertRaises(StopIteration): next(iterator)
        response.close()
        self.assertFalse(hub.subscribers)
        self.token = self.client.get("/api/session").json["csrf_token"]
        self.login()
        response = self.client.get("/api/events?cursor=" + hub.cursor(), buffered=False)
        iterator = iter(response.response)
        next(iterator)
        for entry in self.ext["sessions"].values(): entry["expires"] = 0
        with self.assertRaises(StopIteration): next(iterator)
        response.close()
        self.assertEqual(self.client.get("/api/status").status_code, 401)

    def test_password_rotation_revokes_live_session(self):
        path = self.root / "webui_server.local.json"
        cfg = self.cfg | {"host":"127.0.0.1","port":8081,"threads":12}
        path.write_text(json.dumps(cfg), encoding="utf-8")
        app = api.create_app(cfg, root=self.root, config_path=path, start_reader=False)
        client = app.test_client()
        token = client.get("/api/session").json["csrf_token"]
        response = client.post("/api/login", json={"username":"админ","password":PASSWORD}, headers={"X-CSRF-Token":token})
        self.assertEqual(response.status_code, 200)
        cfg["session_key"] = "b" * 64
        path.write_text(json.dumps(cfg), encoding="utf-8")
        self.assertEqual(client.get("/api/status").status_code, 401)

    def test_local_admin_initialization_and_password_change_no_default(self):
        path = self.root / "webui_server.local.json"
        with patch("builtins.input", return_value="local-admin"), patch.object(api.getpass, "getpass", side_effect=[PASSWORD, PASSWORD]), patch("sys.stdout", io.StringIO()):
            api.admin_command(path)
        cfg = api.load_server_config(path)
        self.assertNotEqual(cfg["password_hash"], PASSWORD)
        self.assertNotIn(PASSWORD, path.read_text())
        previous = cfg["session_key"]
        with patch.object(api.getpass, "getpass", side_effect=[PASSWORD, PASSWORD]), patch("sys.stdout", io.StringIO()):
            api.admin_command(path, change=True)
        self.assertNotEqual(api.load_server_config(path)["session_key"], previous)
        with self.assertRaises(RuntimeError): api.admin_command(path)

    def test_cron_recovery_preserves_other_bytes_and_semantics(self):
        self.login()
        command = f"/bin/sh {self.root}/cron-newsbot.sh".encode()
        prefix = b"# admin\xff\nSHELL=/bin/sh\n0 0 * * * /opt/backup\n"
        between = b"MAILTO=operator\n# retained\n"
        original = prefix + b"0 * * * * " + command + b"\n" + between + b"5 7 * * * " + command + b"\n"
        for raw, state in ((None, "absent"), (prefix, "missing"), (original, "duplicates")):
            with self.subTest(state=state):
                self.table = raw
                schedule = self.client.get("/api/cron").json
                self.assertEqual(schedule["task_state"], state)
                self.assertTrue(schedule["editable"])
                self.assertEqual(self.table, raw)
                result = self.mutation("/api/cron", {"expression":"15 8-18 * * 1-5",
                    "revision":schedule["revision"]}, "PUT")
                self.assertEqual(result.status_code, 200, result.json)
                self.assertTrue(result.json["changed"])
                entry = b"15 8-18 * * 1-5 " + command + b"\n"
                self.assertEqual(self.table, prefix + entry + between if state == "duplicates" else entry + (raw or b""))
                self.assertEqual(result.json["schedule"]["task_state"], "present")
                self.assertFalse(self.mutation("/api/cron", {"expression":"15 8-18 * * 1-5",
                    "revision":result.json["schedule"]["revision"]}, "PUT").json["changed"])
        self.assertFalse((self.flags / ".newsbot.disabled").exists())

    def test_relative_launchers_block_creation_and_duplicate_cleanup(self):
        self.login()
        canonical = f"0 * * * * /bin/sh {self.root}/cron-newsbot.sh\n".encode()
        for job in (
            f"0 * * * * cd {self.root} && .venv/bin/python prelaunch.py",
            f'@daily cd "{self.root}/"; python3 -u "./main.py"',
            f"0 * * * * cd {self.root}/logs && python ../prelaunch.py",
            f'PROJECT="{self.root}"\n0 * * * * cd "$PROJECT" && python ./prelaunch.py',
            f"HOME={self.root}\n0 * * * * .venv/bin/python main.py",
        ):
            for existing in (b"", canonical * 2):
                with self.subTest(job=job, duplicates=bool(existing)):
                    before = existing + job.encode() + b"\n"
                    self.table = before
                    state = self.client.get("/api/cron").json
                    self.assertEqual(state["task_state"], "ambiguous")
                    self.assertFalse(state["editable"])
                    result = self.mutation("/api/cron", {"revision":state["revision"],
                                                         "expression":"0 */2 * * *"}, "PUT")
                    self.assertEqual(result.status_code, 503)
                    self.assertEqual(result.json["error"]["code"], "ambiguous")
                    self.assertEqual(self.table, before)

        unrelated = (f"# cd {self.root} && python prelaunch.py\n"
                     f"0 * * * * cd {self.root}-other && python main.py\n"
                     f"0 * * * * cd {self.root} && python maintenance.py\n"
                     f"PROJECT={self.root}\nPROJECT=/elsewhere\n"
                     '0 * * * * cd "$PROJECT" && python main.py\n').encode()
        self.table = unrelated
        state = self.client.get("/api/cron").json
        self.assertEqual(state["task_state"], "missing")
        result = self.mutation("/api/cron", {"revision":state["revision"], "expression":"0 * * * *"}, "PUT")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.table, canonical + unrelated)

    def test_documented_vixie_fields(self):
        self.login()
        revision = self.client.get("/api/cron").json["revision"]
        for expr in ("0 0 * jAn sUn", "59 0-23/3,22 1,15 1-12/2 0,2-4,7"):
            response = self.mutation("/api/cron", {"revision":revision, "expression":expr}, "PUT")
            self.assertEqual(response.status_code, 200, response.json)
            revision = response.json["schedule"]["revision"]
        before = self.table
        for expr in ("0 0 * JAN-MAR *", "0 0 * JAN,mar *", "0 0 * JAN-3 *",
                     "0 0 * * MON-FRI", "0 0 * * MON,WED,FRI", "0 0 * * 1,Fri",
                     "0 0 * * MON/2", "0 0-6 * * 1-FRI/2", "0 4~7 * * *",
                     "0 0 * * 5#2", "0 0 L * *", "0 * * janitor *", "0 *,1 * * *"):
            with self.subTest(expr=expr):
                response = self.mutation("/api/cron", {"revision":revision, "expression":expr}, "PUT")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json["error"]["code"], "syntax")
                self.assertEqual(self.table, before)

    def test_concurrent_edits_require_distinct_revisions(self):
        from concurrent.futures import ThreadPoolExecutor
        control = self.ext["control"]
        revision = control.schedule(refresh=True)["revision"]
        barrier = threading.Barrier(2)

        def edit(value):
            barrier.wait(timeout=3)
            try:
                return control.save_cron(value, revision)["schedule"]["expression"]
            except api.cron.CronError as error:
                return error.code

        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(edit, ["0 * * * *", "0 */2 * * *"]))
        actual = control.schedule(refresh=True)
        self.assertEqual(actual["task_state"], "present")
        self.assertCountEqual(results, ["conflict", actual["expression"]])

    def test_cron_errors_frequency_ownership_and_revisions(self):
        self.login()
        command = f"/bin/sh {self.root}/cron-newsbot.sh".encode()
        for raw, state, allowed in [
            (b"*/30 * * * * " + command, "frequency", True),
            (b"0 24 * * * " + command, "syntax", True),
            (b"0 8 * * MON-FRI " + command, "syntax", True),
            (b"@daily " + command, "ambiguous", False),
            (b"WRAPPER=" + command + b"\n0 * * * * $WRAPPER", "ambiguous", False),
            (f"0 * * * * python {self.root}/prelaunch.py".encode(), "ambiguous", False),
            (b"0 * * * * " + command + b" >>log", "ambiguous", False),
            (b"CRON_TZ=UTC\n0 * * * * " + command, "ambiguous", False),
        ]:
            self.table = raw + b"\n"
            snap = self.client.get("/api/cron").json
            self.assertEqual((snap["task_state"],snap["editable"]), (state,allowed))
            response = self.mutation("/api/cron", {"expression":"0 * * * *","revision":snap["revision"]}, "PUT")
            self.assertEqual(response.status_code, 200 if allowed else 503)
            if not allowed:
                self.assertEqual(self.table, raw + b"\n")
        revision = self.client.get("/api/cron").json["revision"]
        for value in ["* * * * *", "*/30 * * * *", "0,30 * * * *", "60 * * * *", "0 24 * * *",
                      "0 1 * JAN-FOO *", "30 * * * *\n", "FOO=bar", "0 * * * * command", "0 */0 * * *", "0 3/2 * * *"]:
            with self.subTest(value=value):
                self.assertEqual(self.mutation("/api/cron", {"expression":value, "revision":revision}, "PUT").status_code, 400)
        self.table = b"# new\n"
        data = {"expression":"0 * * * *","revision":revision}
        self.assertEqual(self.mutation("/api/cron", data, "PUT").status_code, 409)
        self.assertEqual(self.table, b"# new\n")
        data["revision"] = self.client.get("/api/cron").json["revision"]
        self.assertEqual(self.mutation("/api/cron", data, "PUT", token="bad").status_code, 403)
        self.assertEqual(self.mutation("/api/cron", data | {"command":"extra"}, "PUT").status_code, 400)
        with patch.object(api.cron, "read_table", side_effect=[self.table, b"# external edit\n", self.table]):
            self.assertEqual(self.mutation("/api/cron", data, "PUT").status_code, 409)
        with patch.object(api.cron, "run_crontab", return_value=subprocess.CompletedProcess([], 1)):
            with patch.object(api.cron, "read_table", return_value=self.table):
                self.assertEqual(self.mutation("/api/cron", data, "PUT").json["error"]["code"], "write_failed")
        self.assertEqual(self.table, b"# new\n")
        self.assertFalse(self.client.get("/api/cron").json["editable"])
        self.table += b"# administrator fixed table\n"
        data["revision"] = self.client.get("/api/cron").json["revision"]
        with patch.object(api.cron, "read_table", side_effect=[self.table, self.table, b"# changed after write\n", self.table]):
            self.assertEqual(self.mutation("/api/cron", data, "PUT").status_code, 409)
        for state in ("read_failed", "unavailable"):
            with patch.object(api.cron, "read_table", side_effect=api.cron.CronError(state)):
                self.assertEqual(self.client.get("/api/cron").json["task_state"], state)
                self.assertEqual(self.mutation("/api/cron", data, "PUT").status_code, 503)

    def test_service_and_read_diagnostics(self):
        for output, expected in [(b"LoadState=loaded\nActiveState=inactive\n","stopped"),
                                 (b"LoadState=loaded\nActiveState=failed\n","stopped"),
                                 (b"LoadState=not-found\nActiveState=inactive\n","unknown"),
                                 (b"LoadState=loaded\nActiveState=active\n","active")]:
            with patch.object(api.cron.subprocess, "run", return_value=subprocess.CompletedProcess([],0,output,b"")):
                self.assertEqual(self.real_service_state(), expected)
        with patch.object(api.cron.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(self.real_service_state(), "unknown")
        with patch.object(api.cron, "run_crontab", return_value=subprocess.CompletedProcess([],1,b"",b"no crontab for fixture\n")):
            self.assertIsNone(api.cron.read_table())
        with patch.object(api.cron, "run_crontab", return_value=subprocess.CompletedProcess([],1,b"",b"permission denied: no crontab access")):
            with self.assertRaises(api.cron.CronError):
                api.cron.read_table()

    def test_reset_is_scoped_and_clears_only_selected_secrets(self):
        self.login()
        settings = self.ext["settings"]
        previous = settings.get()
        defaults = api.Settings(self.root / "config.example.py").read()[1]
        for tab, secret in (("mail","IMAP_PASSWORD"),("wordpress","WP_APP_PASSWORD"),("vk","VK_ACCESS_TOKEN")):
            before = settings.read()[1]
            body = {"revision": previous["revision"], "tab":tab}
            self.assertEqual(self.mutation("/api/settings/reset", body, token="bad").status_code, 403)
            response = self.mutation("/api/settings/reset", body)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.json["configured_secrets"][secret])
            self.assertEqual(self.mutation("/api/settings/reset", body).status_code, 409)
            after = settings.read()[1]
            self.assertEqual(after, before | {name:defaults[name] for name in api.TAB_FIELDS[tab]})
            self.assertEqual(after[secret], "")
            previous = response.json
        result = self.mutation("/api/settings", {"revision": previous["revision"],
            "values":{"WP_URL":"https://offline.invalid","WP_APP_PASSWORD":"replacement"}}, "PUT")
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("replacement", result.get_data(as_text=True))
        self.assertEqual(self.mutation("/api/settings/reset", {"revision":result.json["revision"], "tab":"infra"}).status_code, 400)


class ReaderChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.hub = api.LogHub(self.root / "logs", lambda: {"process_state":"idle"})
        self.addCleanup(self.hub.close)

    def journal(self, number=0):
        self.hub.directory.mkdir(exist_ok=True)
        return self.hub.directory / f"23102026_120000_{number:06x}.txt"

    def test_journal_name_pattern_and_unrelated_files(self):
        self.assertIsNotNone(api.JOURNAL_NAME.fullmatch(self.journal().name))
        self.assertIsNone(api.JOURNAL_NAME.fullmatch("23102026_120000_abcdef.txt\n"))
        for name in ("notes.txt", "23102026_120000_abcdef0.txt",
                     "23102026_120000_ABCDE0.txt", "23102026_120000_abcdef.txt.bak"):
            with self.subTest(name=name):
                self.assertIsNone(api.JOURNAL_NAME.fullmatch(name))
                (self.hub.directory / name).write_text("keep\n", encoding="utf-8")
        self.hub.poll()
        self.assertEqual(self.hub.snapshot()["files"], [])

    def test_chronological_latest_ten_across_months_years_and_same_second(self):
        names = [
            "31012025_235959_ffffff.txt",
            "01022025_000000_000001.txt",
            "30112025_235959_ffffff.txt",
            "01122025_000000_000001.txt",
            "31122025_235959_ffffff.txt",
            "01012026_000000_000001.txt",
            "31012026_235959_ffffff.txt",
            "01022026_000000_000001.txt",
            "31122026_235959_ffffff.txt",
            "01012027_000000_000001.txt",
            "01012027_000000_abcdef.txt",
            "01012027_000001_000001.txt",
        ]
        self.hub.directory.mkdir()
        # Creation order and mtimes deliberately disagree with journal dates.
        for index, name in reversed(list(enumerate(names))):
            path = self.hub.directory / name
            path.write_text(f"2026-10-23 12:00:00 [INFO] {name}\n\tdetail\n", encoding="utf-8")
            os.utime(path, (100000 - index, 100000 - index))
        self.hub.poll()
        snapshot = self.hub.snapshot()
        expected = names[-10:]
        self.assertEqual(snapshot["files"], expected)
        self.assertEqual([line["file"] for line in snapshot["lines"]],
                         [name for name in expected for _ in range(2)])
        self.assertEqual([line["type"] for line in snapshot["lines"]],
                         [kind for _ in expected for kind in ("header", "detail")])
        self.hub.poll()
        self.assertEqual(self.hub.snapshot(), snapshot)

    def test_missing_directory_latest_ten_and_stable_identity_after_restart(self):
        self.hub.poll()
        self.assertEqual(self.hub.snapshot()["lines"], [])
        for i in range(12): self.journal(i).write_text(f"2026-10-23 12:00:00 [INFO] file {i}\n", encoding="utf-8")
        self.hub.poll()
        snapshot = self.hub.snapshot()
        self.assertEqual(len(snapshot["files"]), 10)
        self.assertEqual(snapshot["lines"][0]["text"], "2026-10-23 12:00:00 [INFO] file 2")
        other = api.LogHub(self.hub.directory, lambda: {})
        other.poll()
        self.assertEqual([l["identity"] for l in snapshot["lines"]], [l["identity"] for l in other.snapshot()["lines"]])
        subscriber = other.subscribe(snapshot["cursor"])
        self.assertEqual(subscriber.get_nowait()["kind"], "resync")
        other.unsubscribe(subscriber)

    def test_split_utf8_immediate_details_context_history_race_replay_and_delete(self):
        path = self.journal()
        path.write_bytes(b"2026-10-23 12:00:00 [WARNING] header\n")
        self.hub.poll()
        initial = self.hub.snapshot()
        raw = "\tПривет <script>safe</script>\n".encode()
        with path.open("ab") as stream: stream.write(raw[:3])
        self.hub.poll()
        self.assertEqual(len(self.hub.snapshot()["lines"]), 1)
        with path.open("ab") as stream: stream.write(raw[3:])
        self.hub.poll()
        subscriber = self.hub.subscribe(initial["cursor"])
        event = subscriber.get_nowait()
        self.assertEqual(event["kind"], "line")
        self.assertEqual(event["data"]["text"], raw.decode().rstrip("\n"))
        self.assertEqual(event["data"]["time"], "2026-10-23 12:00:00")
        self.assertEqual(event["data"]["level"], "WARNING")
        self.assertEqual(event["data"]["block"], initial["lines"][0]["block"])
        self.hub.unsubscribe(subscriber)
        cursor = self.hub.cursor()
        reconnect = self.hub.subscribe(cursor)
        self.assertTrue(reconnect.empty())
        path.unlink()
        self.hub.poll()
        self.assertEqual(reconnect.get_nowait()["kind"], "resync")
        self.hub.unsubscribe(reconnect)

    def test_missing_cached_journal_resync_and_continue(self):
        paths = [self.journal(i) for i in range(11)]
        for path in paths:
            path.write_text("2026-10-23 12:00:00 [INFO] header\n", encoding="utf-8")
        self.hub.poll()
        self.assertNotIn(paths[0].name, self.hub.snapshot()["files"])
        client = self.hub.subscribe(self.hub.cursor())
        paths[-1].unlink()
        # Simulate an unchanged directory mtime despite deletion.
        self.hub.directory_stamp = self.hub.directory.stat().st_mtime_ns
        with paths[-2].open("ab") as stream:
            stream.write(b"\tnew detail\n")
        self.hub.poll()
        snapshot = self.hub.snapshot()
        self.assertNotIn(paths[-1].name, snapshot["files"])
        self.assertFalse(any(line["file"] == paths[-1].name for line in snapshot["lines"]))
        self.assertTrue(any(line["text"] == "\tnew detail" for line in snapshot["lines"]))
        self.assertEqual(self.hub.bytes, sum(len(line["text"].encode("utf-8")) for line in snapshot["lines"]))
        events = []
        while not client.empty():
            events.append(client.get_nowait()["kind"])
        self.assertIn("resync", events)
        self.assertNotIn("diagnostic", events)
        self.hub.poll()
        self.assertEqual(self.hub.snapshot()["files"], [path.name for path in paths[:-1]])
        self.assertTrue(any(line["file"] == paths[0].name for line in self.hub.snapshot()["lines"]))
        self.hub.unsubscribe(client)

    def test_journal_disappears_during_discovery(self):
        gone, survivor = self.journal(1), self.journal(2)
        for path in (gone, survivor):
            path.write_text("2026-10-23 12:00:00 [INFO] header\n", encoding="utf-8")
        original_is_file = Path.is_file

        def is_file(path):
            result = original_is_file(path)
            if path == gone and result:
                path.unlink()
            return result

        with patch.object(Path, "is_file", is_file):
            self.hub.poll()
        self.assertEqual(self.hub.snapshot()["files"], [survivor.name])
        self.assertEqual(len(self.hub.snapshot()["lines"]), 1)

    def test_journal_disappears_before_open_but_access_errors_propagate(self):
        gone, survivor = self.journal(1), self.journal(2)
        for path in (gone, survivor):
            path.write_text("2026-10-23 12:00:00 [INFO] header\n", encoding="utf-8")
        self.hub.poll()
        for path in (gone, survivor):
            with path.open("ab") as stream:
                stream.write(b"\tnew detail\n")
        original_open = Path.open

        def open_after_deletion(path, *args, **kwargs):
            if path == gone:
                path.unlink()
            return original_open(path, *args, **kwargs)

        client = self.hub.subscribe(self.hub.cursor())
        with patch.object(Path, "open", open_after_deletion):
            self.hub.poll()
        snapshot = self.hub.snapshot()
        self.assertEqual(snapshot["files"], [survivor.name])
        self.assertEqual([line["text"] for line in snapshot["lines"]],
                         ["2026-10-23 12:00:00 [INFO] header", "\tnew detail"])
        self.assertEqual(client.get_nowait()["kind"], "resync")
        self.hub.unsubscribe(client)
        with survivor.open("ab") as stream:
            stream.write(b"\tmore\n")
        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                self.hub.poll()

    def test_slow_subscriber_is_bounded_and_does_not_block_others(self):
        slow = self.hub.subscribe(self.hub.cursor())
        for i in range(300): self.hub.emit("diagnostic", {"text":str(i)})
        self.assertTrue(slow.overflow)
        self.assertEqual(slow.qsize(), 1)
        self.assertEqual(slow.get_nowait()["kind"], "resync")
        fast = self.hub.subscribe(self.hub.cursor())
        self.hub.emit("diagnostic", {"text":"new"})
        self.assertEqual(fast.get_nowait()["data"]["text"], "new")
        self.hub.unsubscribe(slow)
        self.hub.unsubscribe(fast)
        self.assertFalse(self.hub.subscribers)

    def test_large_initial_history_reads_once_in_order_with_bounded_memory(self):
        first = self.journal(1)
        first.write_text("2026-10-23 12:00:00 [WARNING] old header\n" + "\tlong detail " + "x" * 500 + "\n", encoding="utf-8")
        with first.open("ab") as stream:
            for i in range(11000): stream.write(("\tolder " + str(i) + " " + "x"*500 + "\n").encode())
        second = self.journal(2)
        second.write_text("2026-10-23 12:00:01 [OK] newer\n", encoding="utf-8")
        self.hub.poll()
        snapshot = self.hub.snapshot()
        self.assertTrue(snapshot["truncated"])
        self.assertLessEqual(len(snapshot["lines"]), 10000)
        self.assertLessEqual(self.hub.bytes, 4*1024*1024)
        self.assertEqual(snapshot["lines"][-1]["text"], "2026-10-23 12:00:01 [OK] newer")
        self.assertEqual(snapshot["lines"][0]["level"], "WARNING")
        self.assertEqual(snapshot["lines"][0]["time"], "2026-10-23 12:00:00")
        cursor = self.hub.cursor()
        self.hub.poll()
        self.assertEqual(self.hub.cursor(), cursor)


class ProcessChecks(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Unix cron wrapper")
    def test_cron_wrapper_absolute_paths_disabled_and_manual_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copyfile(ROOT / "cron-newsbot.sh", root / "cron-newsbot.sh")
            (root / "prelaunch.py").write_text('from pathlib import Path\nPath(__file__).with_name("called").touch()\n')
            command = ["/bin/sh", str(root / "cron-newsbot.sh")]
            env = os.environ | {"NEWSBOT_PYTHON":sys.executable}
            result = subprocess.run(command, cwd="/", env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "called").exists())
            (root / "called").unlink()
            (root / "flags").mkdir()
            (root / "flags" / ".newsbot.disabled").touch()
            result = subprocess.run(command, cwd="/", env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((root / "called").exists())

    @unittest.skipIf(os.name == "nt", "Unix cron wrapper")
    def test_manual_and_cron_reject_blank_template_before_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("prelaunch.py", "log.py", "cron-newsbot.sh"):
                shutil.copyfile(ROOT / name, root / name)
            shutil.copyfile(ROOT / "config.example.py", root / "config.py")
            (root / "main.py").write_text('raise AssertionError("pipeline imported")')
            flags = root / "flags"
            flags.mkdir()
            (flags / "delayed.publish").touch()
            for command in ([sys.executable, str(root / "prelaunch.py")], ["/bin/sh", str(root / "cron-newsbot.sh")]):
                result = subprocess.run(command, env=os.environ | {"NEWSBOT_PYTHON":sys.executable},
                                        cwd=root, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, b"")
                self.assertEqual(sorted(p.name for p in flags.iterdir()), [".main.lock", "delayed.publish"])
            logs = list((root / "logs").glob("*.txt"))
            self.assertEqual(len(logs), 2)
            for path in logs:
                self.assertEqual(path.read_text(encoding="utf-8").count("[ERROR]"), 3)

    def prepare_fixture(self, root):
        for name in ("prelaunch.py", "log.py"):
            shutil.copyfile(ROOT / name, root / name)
        write_config(root)
        (root / "main.py").write_text('import log,time\nfrom pathlib import Path\n'
            'def main(**options):\n log.block("offline child")\n time.sleep(1)\n'
            ' Path(__file__).with_name("completed").touch()\n return False\n')

    def test_parent_exit_does_not_stop_child_and_new_controller_sees_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.prepare_fixture(root)
            script = root / "parent.py"
            script.write_text('import sys\nfrom pathlib import Path\n'
                f'sys.path.insert(0,{str(ROOT)!r})\nimport prelaunch,webui_server as api\n'
                'root=Path(__file__).parent\nprelaunch.FLAGS_DIR=root/"flags"\n'
                'prelaunch.LOCK_FILE=prelaunch.FLAGS_DIR/".main.lock"\n'
                'prelaunch.RUNNING_FILE=prelaunch.FLAGS_DIR/".newsbot.running"\n'
                'control=api.BotControl(root,api.Settings(root/"config.py"))\ncontrol.run()\n')
            result = subprocess.run([sys.executable, str(script)], cwd="/", capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            deadline = time.monotonic() + 5
            while not (root / "flags" / ".newsbot.running").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            status = subprocess.run([sys.executable, "-c", 'import prelaunch; assert prelaunch.check_running()=="running"'], cwd=root, capture_output=True)
            self.assertEqual(status.returncode, 0, status.stderr)
            while not (root / "completed").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((root / "completed").exists())
            while (root / "flags" / ".newsbot.running").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertFalse((root / "flags" / ".newsbot.running").exists())

    def test_shared_status_probe_cannot_make_owner_skip_start(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.prepare_fixture(root)
            flags = root / "flags"
            flags.mkdir()
            marker = flags / ".newsbot.running"
            marker.write_bytes(b"0")
            with marker.open("r+b") as reader:
                prelaunch._lock(reader, shared=True)
                child = subprocess.Popen([sys.executable, str(root / "prelaunch.py")], cwd="/", stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    deadline = time.monotonic() + 3
                    while not (flags / ".main.lock").exists() and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertIsNone(child.poll())
                finally:
                    reader.close()
                _, stderr = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0, stderr)
            self.assertTrue((root / "completed").exists())

    def test_configuration_load_bypasses_same_size_timestamp_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.py"
            with patch.object(prelaunch, "__file__", str(Path(temporary) / "prelaunch.py")):
                path.write_text("VALUE = 111\n")
                stamp = path.stat()
                self.assertEqual(prelaunch.load_configuration().VALUE, 111)
                path.write_text("VALUE = 222\n")
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertEqual(prelaunch.load_configuration().VALUE, 222)

    def test_real_process_lock_and_status_during_start(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shutil.copyfile(ROOT / "prelaunch.py", root / "prelaunch.py")
            script = root / "owner.py"
            script.write_text('import prelaunch, time\nlock=prelaunch.acquire_process_lock()\n'
                'assert lock is not None\nm=open(prelaunch.RUNNING_FILE,"a+b")\nm.write(b"0");m.flush()\n'
                'prelaunch._lock(m,blocking=True)\nprint("ready",flush=True)\ntime.sleep(30)\n')
            child = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True, cwd="/")
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                contender = subprocess.run([sys.executable, "-c", 'import prelaunch; assert prelaunch.acquire_process_lock() is None; assert prelaunch.check_running()=="running"'], cwd=root, capture_output=True, text=True)
                self.assertEqual(contender.returncode, 0, contender.stderr)
                duplicate = subprocess.run([sys.executable, str(root / "prelaunch.py")], cwd="/", capture_output=True)
                self.assertEqual(duplicate.returncode, 0)
                self.assertEqual(duplicate.stdout + duplicate.stderr, b"")
                self.assertFalse((root / "logs").exists())
            finally:
                child.kill(); child.wait(); child.stdout.close()
            stale = subprocess.run([sys.executable, "-c", 'import prelaunch; assert prelaunch.check_running()=="idle"; assert prelaunch.RUNNING_FILE.exists()'], cwd=root, capture_output=True)
            self.assertEqual(stale.returncode, 0, stale.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
