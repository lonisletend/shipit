import ast
import configparser
import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import shipit


def make_tar_gz(files, top_dir=None):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel_path, content in files.items():
            arc_name = f"{top_dir}/{rel_path}" if top_dir else rel_path
            data = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=arc_name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


class MockServer:
    def __init__(self):
        self.routes = {}
        self.health_state = {"code": 200, "fail_count": 0, "calls": 0}
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    owner.health_state["calls"] += 1
                    if owner.health_state["fail_count"] > 0:
                        owner.health_state["fail_count"] -= 1
                        self.send_response(503)
                        self.end_headers()
                        return
                    self.send_response(owner.health_state["code"])
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                if self.path not in owner.routes:
                    self.send_response(404)
                    self.end_headers()
                    return
                body, content_type = owner.routes[self.path]
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def set_json(self, path, obj):
        self.routes[path] = (json.dumps(obj).encode("utf-8"), "application/json")

    def set_bytes(self, path, data, content_type="application/octet-stream"):
        self.routes[path] = (data, content_type)

    def rewrite_url(self, url):
        prefix = "https://github.com/"
        if url.startswith(prefix):
            return f"http://127.0.0.1:{self.port}/" + url[len(prefix):]
        return url


class ShipitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = shipit.Home(self.root / "shipit-home")
        self.home.ensure()
        self.mock_server = MockServer().start()
        self.orig_http_open = shipit.http_open

        local_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def patched_http_open(url, timeout=shipit.HTTP_TIMEOUT):
            rewritten = self.mock_server.rewrite_url(url)
            req = urllib.request.Request(rewritten, headers={"User-Agent": "shipit-test"})
            return local_opener.open(req, timeout=timeout)

        self.http_patch = mock.patch.object(shipit, "http_open", side_effect=patched_http_open)
        self.http_patch.start()

    def tearDown(self):
        self.http_patch.stop()
        self.mock_server.stop()
        self.tmp.cleanup()

    def write_project(self, name, data):
        shipit.write_config(self.home.projects / f"{name}.ini", data)

    def test_dir_deploy_preserve_prune_and_rollback(self):
        deploy_path = self.root / "www" / "html"
        deploy_path.mkdir(parents=True)
        (deploy_path / "index.html").write_text("legacy", encoding="utf-8")

        self.write_project("front", {
            "owner": "acme",
            "repo": "web",
            "deploy_path": str(deploy_path),
            "tag": "v{version}",
            "asset": "dist-v{version}.tar.gz",
            "keep": 2,
        })

        for ver in ("1.0.0", "1.1.0", "1.2.0"):
            tar_data = make_tar_gz({"index.html": f"ver-{ver}"}, top_dir=f"dist-{ver}")
            self.mock_server.set_json("/acme/web/releases/latest/download/latest.json", {
                "version": ver,
                "sha256": sha256_hex(tar_data),
            })
            self.mock_server.set_bytes(f"/acme/web/releases/download/v{ver}/dist-v{ver}.tar.gz", tar_data)
            self.assertTrue(shipit.run_project(self.home, "front"))
            self.assertTrue(deploy_path.is_symlink())
            self.assertEqual((deploy_path / "index.html").read_text(encoding="utf-8"), f"ver-{ver}")

        rdir = shipit.releases_dir(deploy_path)
        preserved = [p for p in rdir.iterdir() if p.name.startswith("pre-shipit-")]
        self.assertEqual(len(preserved), 1)
        self.assertEqual((preserved[0] / "index.html").read_text(encoding="utf-8"), "legacy")

        versions = [p.name for p in shipit.list_releases(deploy_path)]
        self.assertEqual(versions, ["1.1.0", "1.2.0"])

        args = type("Args", (), {"name": "front", "version": None})()
        self.assertEqual(shipit.cmd_rollback(self.home, args), 0)
        self.assertEqual((deploy_path / "index.html").read_text(encoding="utf-8"), "ver-1.1.0")
        self.assertEqual(self.home.load_state("front")["version"], "1.1.0")

    def test_file_deploy_preserve_mode_force_and_rollback(self):
        app_dir = self.root / "app"
        app_dir.mkdir(parents=True)
        jar_path = app_dir / "keylime.jar"
        jar_path.write_bytes(b"old-jar-bytes")
        hook_log = self.root / "hook.log"

        self.write_project("api", {
            "type": "file",
            "owner": "acme",
            "repo": "server",
            "deploy_path": str(jar_path),
            "tag": "v{version}",
            "asset": "keylime-v{version}.jar",
            "file_mode": "0644",
            "keep": 2,
            "post_deploy": f"echo '{{version}}:{{target}}' >> {hook_log}",
        })

        v1 = b"jar-content-1.0.0"
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {
            "version": "1.0.0",
            "sha256": sha256_hex(v1),
        })
        self.mock_server.set_bytes("/acme/server/releases/download/v1.0.0/keylime-v1.0.0.jar", v1)
        self.assertTrue(shipit.run_project(self.home, "api"))
        self.assertTrue(jar_path.is_symlink())
        self.assertEqual(jar_path.read_bytes(), v1)
        mode = stat.S_IMODE(jar_path.resolve().stat().st_mode)
        self.assertEqual(mode, 0o644)

        rdir = shipit.releases_dir(jar_path)
        preserved = [p for p in rdir.iterdir() if p.name.startswith("pre-shipit-")]
        self.assertEqual(len(preserved), 1)
        self.assertEqual((preserved[0] / "keylime.jar").read_bytes(), b"old-jar-bytes")

        # --force redeploy same version keeps active symlink intact
        v1_rebuilt = b"jar-content-1.0.0-rebuilt"
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {
            "version": "1.0.0",
            "sha256": sha256_hex(v1_rebuilt),
        })
        self.mock_server.set_bytes("/acme/server/releases/download/v1.0.0/keylime-v1.0.0.jar", v1_rebuilt)
        self.assertTrue(shipit.run_project(self.home, "api", force=True))
        self.assertEqual(jar_path.read_bytes(), v1_rebuilt)

        v2 = b"jar-content-1.1.0"
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {
            "version": "1.1.0",
            "sha256": sha256_hex(v2),
        })
        self.mock_server.set_bytes("/acme/server/releases/download/v1.1.0/keylime-v1.1.0.jar", v2)
        self.assertTrue(shipit.run_project(self.home, "api"))
        self.assertEqual(jar_path.read_bytes(), v2)

        # v3 prunes v1 but keeps active v3 and previous v2
        v3 = b"jar-content-1.2.0"
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {
            "version": "1.2.0",
            "sha256": sha256_hex(v3),
        })
        self.mock_server.set_bytes("/acme/server/releases/download/v1.2.0/keylime-v1.2.0.jar", v3)
        self.assertTrue(shipit.run_project(self.home, "api"))
        self.assertEqual([p.name for p in shipit.list_releases(jar_path)], ["1.1.0", "1.2.0"])

        # rollback runs post_deploy hook
        args = type("Args", (), {"name": "api", "version": None})()
        self.assertEqual(shipit.cmd_rollback(self.home, args), 0)
        self.assertEqual(jar_path.read_bytes(), v2)
        lines = hook_log.read_text(encoding="utf-8").strip().splitlines()
        self.assertTrue(lines[-1].startswith("1.1.0:"))

    def test_sha256_mismatch_aborts_before_switching(self):
        jar_path = self.root / "app" / "keylime.jar"
        jar_path.parent.mkdir(parents=True)
        self.write_project("api", {
            "type": "file",
            "owner": "acme",
            "repo": "server",
            "deploy_path": str(jar_path),
            "tag": "v{version}",
            "asset": "keylime-v{version}.jar",
        })
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {
            "version": "1.0.0",
            "sha256": "0" * 64,
        })
        self.mock_server.set_bytes("/acme/server/releases/download/v1.0.0/keylime-v1.0.0.jar", b"real-jar")

        with mock.patch.object(shipit, "log") as mock_log:
            self.assertFalse(shipit.run_project(self.home, "api"))
        messages = [call[0][0] for call in mock_log.call_args_list]
        self.assertTrue(any("SHA-256 校验失败" in m for m in messages), messages)
        self.assertFalse(jar_path.exists())
        self.assertEqual(self.home.load_state("api"), {})

    def test_post_deploy_failure_auto_rollbacks_and_skips_retry(self):
        jar_path = self.root / "app" / "keylime.jar"
        jar_path.parent.mkdir(parents=True)
        hook_log = self.root / "hook.log"
        # Fail only on version 2.0.0, succeed on 1.0.0, rollback, and 2.1.0
        post_cmd = (
            f"echo '{{version}}' >> {hook_log} && "
            f"test '{{version}}' != '2.0.0'"
        )
        self.write_project("api", {
            "type": "file",
            "owner": "acme",
            "repo": "server",
            "deploy_path": str(jar_path),
            "tag": "v{version}",
            "asset": "keylime-v{version}.jar",
            "post_deploy": post_cmd,
        })

        v1 = b"jar-1.0.0"
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {"version": "1.0.0"})
        self.mock_server.set_bytes("/acme/server/releases/download/v1.0.0/keylime-v1.0.0.jar", v1)
        self.assertTrue(shipit.run_project(self.home, "api"))

        v2 = b"jar-2.0.0-bad"
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {"version": "2.0.0"})
        self.mock_server.set_bytes("/acme/server/releases/download/v2.0.0/keylime-v2.0.0.jar", v2)
        self.assertFalse(shipit.run_project(self.home, "api"))

        # Automatically rolled back to v1 and recorded failed_version
        self.assertEqual(jar_path.read_bytes(), v1)
        state = self.home.load_state("api")
        self.assertEqual(state["version"], "1.0.0")
        self.assertEqual(state["failed_version"], "2.0.0")

        # Next cron run skips failed 2.0.0 without invoking post_deploy again
        calls_before = len(hook_log.read_text(encoding="utf-8").splitlines())
        self.assertTrue(shipit.run_project(self.home, "api"))
        calls_after = len(hook_log.read_text(encoding="utf-8").splitlines())
        self.assertEqual(calls_before, calls_after)

        # Higher version 2.1.0 proceeds and clears failed_version
        v21 = b"jar-2.1.0-good"
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {"version": "2.1.0"})
        self.mock_server.set_bytes("/acme/server/releases/download/v2.1.0/keylime-v2.1.0.jar", v21)
        self.assertTrue(shipit.run_project(self.home, "api"))
        self.assertEqual(jar_path.read_bytes(), v21)
        self.assertNotIn("failed_version", self.home.load_state("api"))

    def test_health_url_success_and_timeout_rollback(self):
        jar_path = self.root / "app" / "keylime.jar"
        jar_path.parent.mkdir(parents=True)
        self.write_project("api", {
            "type": "file",
            "owner": "acme",
            "repo": "server",
            "deploy_path": str(jar_path),
            "tag": "v{version}",
            "asset": "keylime-v{version}.jar",
            "health_url": f"http://127.0.0.1:{self.mock_server.port}/health",
            "health_timeout": 3,
        })

        # First deploy succeeds after 1 transient 503 response
        v1 = b"jar-1.0.0"
        self.mock_server.health_state = {"code": 200, "fail_count": 1, "calls": 0}
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {"version": "1.0.0"})
        self.mock_server.set_bytes("/acme/server/releases/download/v1.0.0/keylime-v1.0.0.jar", v1)
        self.assertTrue(shipit.run_project(self.home, "api"))
        self.assertGreaterEqual(self.mock_server.health_state["calls"], 2)

        # Second deploy times out on persistent 503 and rolls back to v1
        v2 = b"jar-2.0.0"
        self.mock_server.health_state = {"code": 503, "fail_count": 0, "calls": 0}
        self.mock_server.set_json("/acme/server/releases/latest/download/latest.json", {"version": "2.0.0"})
        self.mock_server.set_bytes("/acme/server/releases/download/v2.0.0/keylime-v2.0.0.jar", v2)
        self.assertFalse(shipit.run_project(self.home, "api"))
        self.assertEqual(jar_path.read_bytes(), v1)
        self.assertEqual(self.home.load_state("api")["failed_version"], "2.0.0")

    def test_init_frontend_flow_only_writes_frontend_fields(self):
        deploy_dir = self.root / "www" / "html"
        deploy_dir.parent.mkdir(parents=True)
        self.mock_server.set_json(
            "/lonisletend/keylime-client-next/releases/latest/download/latest.json",
            {"version": "0.3.2"},
        )
        answers = iter([
            "1",
            "keylime-web",
            "lonisletend/keylime-client-next",
            str(deploy_dir),
            "",  # tag default v{version}
            "",  # asset default dist-v{version}.tar.gz
            "",  # cron default
            "",  # keep default
            "n", # skip cron sync
        ])
        args = type("Args", (), {"name": None, "deploy_type": None, "overwrite": False})()
        buf = io.StringIO()
        with mock.patch("builtins.input", side_effect=lambda _: next(answers)), \
                mock.patch("sys.stdout", buf):
            self.assertEqual(shipit.cmd_init(self.home, args), 0)
        self.assertEqual(list(answers), [])

        ini_path = self.home.projects / "keylime-web.ini"
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(str(ini_path), encoding="utf-8")
        section = dict(parser[shipit.CONFIG_SECTION])
        self.assertEqual(section, {
            "type": "dir",
            "owner": "lonisletend",
            "repo": "keylime-client-next",
            "deploy_path": str(deploy_dir),
            "cron": "*/10 * * * *",
            "tag": "v{version}",
            "asset": "dist-v{version}.tar.gz",
            "keep": "5",
        })
        for forbidden in ("service", "post_deploy", "health_url", "health_timeout", "file_mode"):
            self.assertNotIn(forbidden, section)

    def test_init_backend_flow_infers_jar_asset_and_writes_service_fields(self):
        jar_path = self.root / "app" / "keylime.jar"
        jar_path.parent.mkdir(parents=True)
        self.mock_server.set_json(
            "/lonisletend/keylime-server/releases/latest/download/latest.json",
            {"version": "0.3.2"},
        )
        answers = iter([
            "2",
            "keylime-api",
            "lonisletend/keylime-server",
            str(jar_path),
            "",  # tag default v{version}
            "",  # asset inferred keylime-v{version}.jar
            "",  # file_mode inferred 0644
            "keylime",
            "http://127.0.0.1:8088/api/v1/auth/test",
            "",  # health_timeout default 60
            "",  # cron default
            "",  # keep default
            "n", # skip cron sync
        ])
        args = type("Args", (), {"name": None, "deploy_type": None, "overwrite": False})()
        buf = io.StringIO()
        with mock.patch("builtins.input", side_effect=lambda _: next(answers)), \
                mock.patch.object(shipit, "check_service_permission", return_value=([], [])) as mock_svc_check, \
                mock.patch("sys.stdout", buf):
            self.assertEqual(shipit.cmd_init(self.home, args), 0)
        self.assertEqual(list(answers), [])
        mock_svc_check.assert_called_once_with("keylime")

        ini_path = self.home.projects / "keylime-api.ini"
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(str(ini_path), encoding="utf-8")
        section = dict(parser[shipit.CONFIG_SECTION])
        self.assertEqual(section, {
            "type": "file",
            "owner": "lonisletend",
            "repo": "keylime-server",
            "deploy_path": str(jar_path),
            "cron": "*/10 * * * *",
            "tag": "v{version}",
            "asset": "keylime-v{version}.jar",
            "keep": "5",
            "file_mode": "0644",
            "service": "keylime",
            "health_url": "http://127.0.0.1:8088/api/v1/auth/test",
            "health_timeout": "60",
        })
        self.assertNotIn("post_deploy", section)

    def test_python36_compatibility_ast(self):
        source = Path(shipit.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            self.assertNotEqual(type(node).__name__, "NamedExpr", "walrus operator := requires Python 3.8+")
            self.assertNotEqual(type(node).__name__, "Match", "match statement requires Python 3.10+")
        for forbidden in ("capture_output=", "text=True", ".removeprefix(", ".removesuffix("):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
