from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from mclauncher.core.download import DownloadTask
from mclauncher.core.loaders import (
    LoaderError,
    LoaderVersion,
    _expand_placeholders,
    _expand_processor_arg,
    _normalize_expected_sha,
    _quick_plan_profile_libraries,
    _read_jar_main_class,
    _resolve_installer_data,
    _safe_version_id,
    list_loader_versions,
    select_loader_version,
)
from mclauncher.core.mirror import Mirror

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TMP_BASE = PROJECT_ROOT / "tmp" / "unittest"
TMP_BASE.mkdir(parents=True, exist_ok=True)


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(dir=str(TMP_BASE))
        self.tmp = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()


class LoaderVersionTests(unittest.TestCase):
    def test_select_latest_stable(self) -> None:
        versions = [
            LoaderVersion("fabric", "1.21.8", "0.16.14", True),
            LoaderVersion("fabric", "1.21.8", "0.20.1", True),
            LoaderVersion("fabric", "1.21.8", "0.99.0", False),
        ]
        self.assertEqual(select_loader_version(versions).version, "0.20.1")
        self.assertEqual(select_loader_version(versions, "0.16.14").version, "0.16.14")
        with self.assertRaises(LoaderError):
            select_loader_version(versions, "9.9.9")

    def test_select_when_no_stable(self) -> None:
        versions = [LoaderVersion("neoforge", "26.4", "26.4.0.0-beta", False)]
        self.assertEqual(select_loader_version(versions).version, "26.4.0.0-beta")

    def test_safe_version_id(self) -> None:
        self.assertEqual(_safe_version_id("fabric-loader-0.20.1-1.21.8", "fallback"), "fabric-loader-0.20.1-1.21.8")
        self.assertEqual(_safe_version_id("bad/id", "fallback"), "fallback")
        self.assertEqual(_safe_version_id("", "fallback"), "fallback")


class LoaderListingTests(unittest.TestCase):
    def test_forge_listing(self) -> None:
        payload = [
            {
                "version": "47.4.29",
                "mcversion": "1.20.1",
                "files": [{"category": "installer", "format": "jar", "hash": "a" * 40}],
            },
            {"version": "47.4.28", "mcversion": "1.20.1", "files": []},
            {"version": "99.0.0", "mcversion": "1.20.1", "files": []},
        ]
        with mock.patch("mclauncher.core.loaders._fetch_bmclapi_json", return_value=payload):
            versions = list_loader_versions("forge", "1.20.1", Mirror("bmclapi"))
        self.assertEqual([item.version for item in versions], ["99.0.0", "47.4.29", "47.4.28"])
        latest = versions[0]
        self.assertEqual(
            latest.official_installer_url,
            "https://maven.minecraftforge.net/net/minecraftforge/forge/1.20.1-99.0.0/"
            "forge-1.20.1-99.0.0-installer.jar",
        )
        item = next(version for version in versions if version.version == "47.4.29")
        self.assertEqual(item.installer_sha1, "a" * 40)

    def test_neoforge_listing_skips_entries_without_installer(self) -> None:
        payload = [
            {"version": "47.1.5", "installerPath": None},
            {
                "version": "21.1.268",
                "installerPath": "/maven/net/neoforged/neoforge/21.1.268/neoforge-21.1.268-installer.jar",
            },
        ]
        with mock.patch("mclauncher.core.loaders._fetch_bmclapi_json", return_value=payload):
            versions = list_loader_versions("neoforge", "1.21.1", Mirror("bmclapi"))
        self.assertEqual([item.version for item in versions], ["21.1.268"])
        self.assertEqual(
            versions[0].official_installer_url,
            "https://maven.neoforged.net/releases/net/neoforged/neoforge/21.1.268/neoforge-21.1.268-installer.jar",
        )


class ProfilePlanTests(_TempDirTestCase):
    def test_fabric_library_plan_uses_top_level_hashes(self) -> None:
        game_dir = self.tmp / "game"
        libraries = [
            {
                "name": "org.ow2.asm:asm:9.10.1",
                "url": "https://maven.fabricmc.net/",
                "sha1": "b" * 40,
                "size": 123,
            }
        ]
        tasks, extractions = _quick_plan_profile_libraries(libraries, game_dir, "fabric-test", Mirror("official"))
        self.assertEqual(extractions, [])
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task.dest, game_dir / "libraries/org/ow2/asm/asm/9.10.1/asm-9.10.1.jar")
        self.assertEqual(task.sha1, "b" * 40)
        self.assertEqual(task.size, 123)
        self.assertEqual(task.urls, ("https://maven.fabricmc.net/org/ow2/asm/asm/9.10.1/asm-9.10.1.jar",))


class InstallerHelperTests(_TempDirTestCase):
    def test_placeholder_and_library_expansion(self) -> None:
        variables = {"ROOT": r"F:\game", "SIDE": "client"}
        expanded, missing = _expand_placeholders("{ROOT}/libraries/{MISSING}", variables)
        self.assertEqual(expanded, r"F:\game/libraries/{MISSING}")
        self.assertEqual(missing, {"MISSING"})
        game_dir = self.tmp / "game"
        value = _expand_processor_arg("[net.minecraftforge:forge:1.20.1-47.4.29:client]", variables, game_dir)
        self.assertEqual(
            value,
            str(game_dir / "libraries/net/minecraftforge/forge/1.20.1-47.4.29/forge-1.20.1-47.4.29-client.jar"),
        )
        with self.assertRaises(LoaderError):
            _expand_processor_arg("{MISSING}", variables, game_dir)

    def test_expected_sha(self) -> None:
        self.assertEqual(_normalize_expected_sha("'ABCDEF0123456789abcdef0123456789abcdef01'"), "abcdef0123456789abcdef0123456789abcdef01")
        self.assertIsNone(_normalize_expected_sha("not a hash"))

    def test_read_main_class_with_manifest_continuation(self) -> None:
        jar = self.tmp / "processor.jar"
        with zipfile.ZipFile(jar, "w") as archive:
            archive.writestr(
                "META-INF/MANIFEST.MF",
                "Manifest-Version: 1.0\nMain-Class: com.example.\n LongMain\n",
            )
        self.assertEqual(_read_jar_main_class(jar), "com.example.LongMain")

    def test_resolve_installer_data(self) -> None:
        game_dir = self.tmp / "game"
        work_dir = self.tmp / "work"
        work_dir.mkdir(parents=True)
        installer = self.tmp / "installer.jar"
        with zipfile.ZipFile(installer, "w") as archive:
            archive.writestr("data/client.lzma", b"patch data")
            data = {
                "MAPPINGS": {
                    "client": "[de.oceanlabs.mcp:mcp_config:1.20.1-20230612.114412:mappings@txt]"
                },
                "BINPATCH": {"client": "/data/client.lzma"},
                "MCP_VERSION": {"client": "'20230612.114412'"},
                "MC_SLIM": {"client": "[net.minecraft:client:1.20.1-20230612.114412:slim]"},
                "ROOTED": {"client": "{ROOT}/out/file.txt"},
                "MAPPINGS_SHA": {"client": "'abcdef0123456789abcdef0123456789abcdef01'"},
            }
            base = {
                "SIDE": "client",
                "ROOT": str(game_dir),
                "INSTALLER": str(installer),
                "MINECRAFT_JAR": str(game_dir / "versions/1.20.1/1.20.1.jar"),
            }
            variables = _resolve_installer_data(
                data,
                base,
                game_dir=game_dir,
                archive=archive,
                work_dir=work_dir,
            )
        self.assertEqual(
            variables["MAPPINGS"],
            str(game_dir / "libraries/de/oceanlabs/mcp/mcp_config/1.20.1-20230612.114412/mcp_config-1.20.1-20230612.114412-mappings.txt"),
        )
        self.assertEqual(variables["MCP_VERSION"], "20230612.114412")
        self.assertEqual(variables["MAPPINGS_SHA"], "abcdef0123456789abcdef0123456789abcdef01")
        self.assertTrue(Path(variables["BINPATCH"]).is_file())
        self.assertEqual(Path(variables["BINPATCH"]).read_bytes(), b"patch data")
        self.assertEqual(
            variables["MC_SLIM"],
            str(game_dir / "libraries/net/minecraft/client/1.20.1-20230612.114412/client-1.20.1-20230612.114412-slim.jar"),
        )
        self.assertTrue((game_dir / "out").is_dir())


if __name__ == "__main__":
    unittest.main()
