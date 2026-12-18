from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mclauncher.core.config import Config
from mclauncher.core.download import (
    DownloadError,
    DownloadManager,
    DownloadTask,
    task_is_satisfied,
)
from mclauncher.core.installer import (
    InstallPlan,
    NativeExtractionTask,
    build_install_plan,
    extract_natives,
)
from mclauncher.core.java import java_major_from_version, probe_java_home
from mclauncher.core.mirror import Mirror
from mclauncher.core.paths import AppPaths
from mclauncher.core.rules import collect_arguments, rules_allow
from mclauncher.core.version import (
    VersionError,
    maven_path,
    merge_version_data,
    resolve_version_chain,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TMP_BASE = PROJECT_ROOT / "tmp" / "unittest"
TMP_BASE.mkdir(parents=True, exist_ok=True)


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(dir=str(TMP_BASE))
        self.tmp = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()


class MirrorTests(unittest.TestCase):
    def test_rewrite_known_hosts(self) -> None:
        mirror = Mirror("bmclapi")
        base = mirror.base
        self.assertEqual(
            mirror.rewrite("https://piston-data.mojang.com/v1/objects/abc/client.jar"),
            base + "/v1/objects/abc/client.jar",
        )
        self.assertEqual(
            mirror.rewrite("https://resources.download.minecraft.net/ab/abcdef"),
            base + "/assets/ab/abcdef",
        )
        self.assertEqual(
            mirror.rewrite("https://libraries.minecraft.net/com/example/lib/1.0/lib-1.0.jar"),
            base + "/maven/com/example/lib/1.0/lib-1.0.jar",
        )
        self.assertEqual(
            mirror.rewrite("https://maven.fabricmc.net/net/fabricmc/fabric-loader/1.0/x.jar"),
            base + "/maven/net/fabricmc/fabric-loader/1.0/x.jar",
        )
        self.assertEqual(
            mirror.rewrite("https://repo1.maven.org/maven2/org/example/x.jar"),
            base + "/maven/org/example/x.jar",
        )
        self.assertEqual(
            mirror.rewrite("https://maven.neoforged.net/releases/net/neoforged/x.jar"),
            base + "/maven/net/neoforged/x.jar",
        )
        self.assertIsNone(mirror.rewrite("https://example.com/file.jar"))

    def test_url_order_and_sources(self) -> None:
        mirror = Mirror("bmclapi", fallback_official=True)
        urls = mirror.urls("https://libraries.minecraft.net/a/b.jar")
        self.assertEqual(urls[0], mirror.base + "/maven/a/b.jar")
        self.assertEqual(urls[1], "https://libraries.minecraft.net/a/b.jar")
        only_official = Mirror("official")
        self.assertEqual(
            only_official.urls("https://libraries.minecraft.net/a/b.jar"),
            ["https://libraries.minecraft.net/a/b.jar"],
        )
        no_fallback = Mirror("bmclapi", fallback_official=False)
        self.assertEqual(no_fallback.urls("https://libraries.minecraft.net/a/b.jar"), [mirror.base + "/maven/a/b.jar"])

    def test_version_json_urls(self) -> None:
        mirror = Mirror("bmclapi")
        official = "https://piston-meta.mojang.com/v1/packages/aa/1.21.8.json"
        urls = mirror.version_json_urls("1.21.8", official)
        self.assertEqual(urls[0], mirror.base + "/version/1.21.8/json")
        self.assertIn(official, urls)


class RulesTests(unittest.TestCase):
    def test_platform_rules(self) -> None:
        self.assertTrue(rules_allow(None))
        allow_windows = [{"action": "allow", "os": {"name": "windows"}}]
        self.assertTrue(rules_allow(allow_windows, os_name="windows"))
        self.assertFalse(rules_allow(allow_windows, os_name="linux"))
        allow_linux = [{"action": "allow", "os": {"name": "linux", "arch": "x64"}}]
        self.assertTrue(rules_allow(allow_linux, os_name="linux", os_arch="x64"))
        self.assertFalse(rules_allow(allow_linux, os_name="linux", os_arch="x86"))

    def test_last_matching_rule_wins(self) -> None:
        rules = [
            {"action": "allow", "os": {"name": "windows"}},
            {"action": "disallow", "os": {"name": "windows", "version": r"^10\."}},
        ]
        self.assertFalse(rules_allow(rules, os_name="windows", os_version="10.0.22631"))
        self.assertTrue(rules_allow(rules, os_name="windows", os_version="6.1.7601"))

    def test_features(self) -> None:
        rule = {"action": "allow", "features": {"is_demo_user": True}}
        self.assertFalse(rules_allow([rule], features={}))
        self.assertTrue(rules_allow([rule], features={"is_demo_user": True}))
        self.assertFalse(rules_allow([rule], features={"is_demo_user": False}))

    def test_collect_arguments(self) -> None:
        entries = [
            "--first",
            {"rules": [{"action": "allow", "os": {"name": "windows"}}], "value": ["--win", "--flag"]},
            {"rules": [{"action": "allow", "os": {"name": "linux"}}], "value": "--linux"},
            {"value": "--always"},
        ]
        args = collect_arguments(entries, os_name="windows")
        self.assertEqual(args, ["--first", "--win", "--flag", "--always"])


class VersionTests(_TempDirTestCase):
    def test_maven_path(self) -> None:
        self.assertEqual(
            maven_path("com.example:demo:1.2.3"),
            "com/example/demo/1.2.3/demo-1.2.3.jar",
        )
        self.assertEqual(
            maven_path("com.example:demo:1.2.3:natives-windows"),
            "com/example/demo/1.2.3/demo-1.2.3-natives-windows.jar",
        )
        self.assertEqual(
            maven_path("com.example:demo:1.2.3@zip"),
            "com/example/demo/1.2.3/demo-1.2.3.zip",
        )
        with self.assertRaises(VersionError):
            maven_path("bad-coordinate")

    def test_merge_inheritance(self) -> None:
        base = {
            "id": "1.20.1",
            "mainClass": "base.Main",
            "libraries": [{"name": "base:lib:1"}],
            "arguments": {"game": ["--base-game"], "jvm": ["-Xbase"]},
            "downloads": {"client": {"url": "https://example.invalid/client.jar"}},
            "assetIndex": {"id": "x"},
            "javaVersion": {"majorVersion": 17},
        }
        child = {
            "id": "fabric-test",
            "inheritsFrom": "1.20.1",
            "mainClass": "child.Main",
            "libraries": [{"name": "fabric:loader:1"}],
            "arguments": {"game": ["--child-game"], "jvm": ["-Xchild"]},
        }
        merged = merge_version_data(base, child)
        self.assertEqual(merged["id"], "fabric-test")
        self.assertEqual(merged["mainClass"], "child.Main")
        self.assertNotIn("inheritsFrom", merged)
        self.assertEqual([lib["name"] for lib in merged["libraries"]], ["base:lib:1", "fabric:loader:1"])
        self.assertEqual(merged["arguments"]["game"], ["--base-game", "--child-game"])
        self.assertEqual(merged["arguments"]["jvm"], ["-Xbase", "-Xchild"])
        self.assertEqual(merged["javaVersion"]["majorVersion"], 17)
        self.assertIn("client", merged["downloads"])

    def test_resolve_chain(self) -> None:
        data = {
            "base": {"id": "base", "libraries": [{"name": "a:a:1"}], "mainClass": "Base"},
            "child": {
                "id": "child",
                "inheritsFrom": "base",
                "libraries": [{"name": "b:b:1"}],
                "mainClass": "Child",
            },
        }
        resolved = resolve_version_chain("child", lambda version_id: dict(data[version_id]))
        self.assertEqual(resolved["mainClass"], "Child")
        self.assertEqual(len(resolved["libraries"]), 2)

    def test_config_creation(self) -> None:
        paths = AppPaths(self.tmp)
        config = Config.load(paths)
        self.assertTrue(paths.config_file.is_file())
        self.assertEqual(Path(config.game_dir), paths.game_dir.resolve())
        expected = str((self.tmp / "another-game").resolve())
        config.game_dir = expected
        config.save(paths)
        reloaded = Config.load(paths)
        self.assertEqual(reloaded.game_dir, expected)

    @unittest.skipUnless(os.name == "nt", "installer plan test targets Windows")
    def test_install_plan(self) -> None:
        game_dir = self.tmp / "game"
        index_dir = game_dir / "assets" / "indexes"
        index_dir.mkdir(parents=True)
        asset_a = b"first asset"
        asset_b = b"second asset"
        hash_a = hashlib.sha1(asset_a).hexdigest()
        hash_b = hashlib.sha1(asset_b).hexdigest()
        index_data = {
            "objects": {
                "a.png": {"hash": hash_a, "size": len(asset_a)},
                "duplicate.png": {"hash": hash_a, "size": len(asset_a)},
                "b.png": {"hash": hash_b, "size": len(asset_b)},
            }
        }
        index_bytes = json.dumps(index_data).encode("utf-8")
        (index_dir / "test-index.json").write_bytes(index_bytes)
        version_data = {
            "id": "test-version",
            "type": "release",
            "mainClass": "net.minecraft.client.main.Main",
            "downloads": {
                "client": {
                    "url": "https://piston-data.mojang.com/v1/objects/aa/client.jar",
                    "sha1": "aa" * 20,
                    "size": 6,
                }
            },
            "libraries": [
                {
                    "name": "example:alpha:1.0",
                    "downloads": {
                        "artifact": {
                            "path": "example/alpha/1.0/alpha-1.0.jar",
                            "url": "https://libraries.minecraft.net/example/alpha/1.0/alpha-1.0.jar",
                            "sha1": "bb" * 20,
                            "size": 4,
                        }
                    },
                },
                {
                    "name": "example:native:1.0",
                    "natives": {"windows": "natives-windows"},
                    "extract": {"exclude": ["META-INF/"]},
                    "downloads": {
                        "classifiers": {
                            "natives-windows": {
                                "path": "example/native/1.0/native-1.0-natives-windows.jar",
                                "url": "https://libraries.minecraft.net/example/native/1.0/native-1.0-natives-windows.jar",
                                "sha1": "cc" * 20,
                                "size": 5,
                            }
                        }
                    },
                },
                {
                    "name": "example:osxonly:1.0",
                    "rules": [{"action": "allow", "os": {"name": "osx"}}],
                    "downloads": {
                        "artifact": {
                            "path": "example/osxonly/1.0/osxonly-1.0.jar",
                            "url": "https://libraries.minecraft.net/example/osxonly/1.0/osxonly-1.0.jar",
                            "sha1": "dd" * 20,
                            "size": 3,
                        }
                    },
                },
            ],
            "logging": {
                "client": {
                    "file": {
                        "id": "test-log.xml",
                        "url": "https://piston-data.mojang.com/v1/objects/ee/test-log.xml",
                        "sha1": "ee" * 20,
                        "size": 7,
                    }
                }
            },
            "assetIndex": {
                "id": "test-index",
                "url": "https://piston-meta.mojang.com/v1/packages/ff/test-index.json",
                "sha1": hashlib.sha1(index_bytes).hexdigest(),
                "size": len(index_bytes),
            },
            "javaVersion": {"majorVersion": 21, "component": "java-runtime-delta"},
        }
        raw = json.dumps(version_data).encode("utf-8")
        plan = build_install_plan(
            "test-version",
            version_data,
            game_dir,
            Mirror("official"),
            raw_version_json=raw,
            fetch_missing_asset_index=True,
        )
        self.assertEqual(plan.version_json_path, game_dir / "versions" / "test-version" / "test-version.json")
        self.assertIsNone(plan.asset_index_bytes)
        self.assertEqual(plan.version_json_bytes, raw)
        labels = [task.label for task in plan.tasks]
        self.assertIn("test-version.jar", labels)
        self.assertIn("libraries/example/alpha/1.0/alpha-1.0.jar", labels)
        self.assertIn("libraries/example/native/1.0/native-1.0-natives-windows.jar", labels)
        self.assertIn("test-log.xml", labels)
        self.assertNotIn("libraries/example/osxonly/1.0/osxonly-1.0.jar", labels)
        asset_tasks = [task for task in plan.tasks if task.label and task.label.startswith("assets/objects/")]
        self.assertEqual(len(asset_tasks), 2)
        self.assertEqual(len(plan.extractions), 1)
        self.assertEqual(plan.extractions[0].dest_dir, game_dir / "versions" / "test-version" / "natives")
        self.assertEqual(plan.extractions[0].excludes, ("META-INF/",))
        client_task = plan.tasks[0]
        self.assertEqual(client_task.urls, (version_data["downloads"]["client"]["url"],))
        self.assertTrue(task_is_satisfied(DownloadTask(dest=self.tmp / "missing", urls=("file:///missing",))) is False)

    def test_extract_natives(self) -> None:
        jar = self.tmp / "native.jar"
        with zipfile.ZipFile(jar, "w") as archive:
            archive.writestr("natives/foo.dll", b"binary")
            archive.writestr("META-INF/MANIFEST.MF", b"manifest")
            archive.writestr("extra.txt", b"extra")
        dest = self.tmp / "natives"
        plan = InstallPlan(
            version_id="x",
            version_data={},
            game_dir=self.tmp,
            tasks=[],
            extractions=[NativeExtractionTask(jar_path=jar, dest_dir=dest, excludes=("META-INF/",))],
        )
        extract_natives(plan)
        self.assertEqual((dest / "natives" / "foo.dll").read_bytes(), b"binary")
        self.assertTrue((dest / "extra.txt").is_file())
        self.assertFalse((dest / "META-INF" / "MANIFEST.MF").exists())


class JavaTests(_TempDirTestCase):
    def test_major_parsing(self) -> None:
        self.assertEqual(java_major_from_version("1.8.0_513"), 8)
        self.assertEqual(java_major_from_version("21.0.12"), 21)
        self.assertEqual(java_major_from_version("25"), 25)
        self.assertEqual(java_major_from_version("17.0.9+9"), 17)
        with self.assertRaises(ValueError):
            java_major_from_version("unknown")

    def test_probe_from_release_file(self) -> None:
        home = self.tmp / "jdk-21"
        bin_dir = home / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / ("java.exe" if os.name == "nt" else "java")).write_bytes(b"")
        (home / "release").write_text(
            'JAVA_VERSION="21.0.12"\nIMPLEMENTOR="Example Vendor"\nOS_ARCH="amd64"\n',
            encoding="utf-8",
        )
        info = probe_java_home(home, source="local")
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.major, 21)
        self.assertEqual(info.version, "21.0.12")
        self.assertEqual(info.vendor, "Example Vendor")
        self.assertFalse(info.is_managed)


class _HttpHandler(BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, bytes]] = {}

    def do_GET(self) -> None:  # noqa: N802
        found = self.routes.get(self.path)
        if found is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status, body = found
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


class DownloaderTests(_TempDirTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _HttpHandler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self) -> None:
        super().setUp()
        _HttpHandler.routes = {}

    def test_download_and_skip(self) -> None:
        content = b"hello download"
        _HttpHandler.routes = {"/good": (200, content)}
        destination = self.tmp / "nested" / "file.bin"
        task = DownloadTask(
            dest=destination,
            urls=(self.base_url + "/good",),
            sha1=hashlib.sha1(content).hexdigest(),
            size=len(content),
        )
        progress_values = []
        manager = DownloadManager(workers=2, timeout=5, attempts_per_url=1, progress_interval=0.0)
        summary = manager.download([task], progress=progress_values.append)
        self.assertEqual(summary.completed_files, 1)
        self.assertEqual(summary.skipped_files, 0)
        self.assertEqual(destination.read_bytes(), content)
        self.assertTrue(progress_values)
        second = manager.download([task])
        self.assertEqual(second.completed_files, 0)
        self.assertEqual(second.skipped_files, 1)

    def test_fallback_to_next_url(self) -> None:
        content = b"fallback content"
        _HttpHandler.routes = {"/bad": (404, b""), "/good": (200, content)}
        destination = self.tmp / "fallback.bin"
        task = DownloadTask(
            dest=destination,
            urls=(self.base_url + "/bad", self.base_url + "/good"),
            sha1=hashlib.sha1(content).hexdigest(),
            size=len(content),
        )
        manager = DownloadManager(workers=2, timeout=5, attempts_per_url=1)
        summary = manager.download([task])
        self.assertEqual(summary.completed_files, 1)
        self.assertEqual(destination.read_bytes(), content)

    def test_hash_mismatch_fails(self) -> None:
        _HttpHandler.routes = {"/wrong": (200, b"wrong content")}
        destination = self.tmp / "wrong.bin"
        task = DownloadTask(
            dest=destination,
            urls=(self.base_url + "/wrong",),
            sha1=hashlib.sha1(b"expected content").hexdigest(),
            size=len(b"expected content"),
        )
        manager = DownloadManager(workers=2, timeout=5, attempts_per_url=1)
        with self.assertRaises(DownloadError):
            manager.download([task])
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
