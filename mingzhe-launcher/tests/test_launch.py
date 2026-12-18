from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from mclauncher.core.config import Config
from mclauncher.core.java import JavaInfo
from mclauncher.core.launch import LaunchError, build_launch_plan
from mclauncher.core.microsoft import MinecraftProfile, MicrosoftAccountSession

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TMP_BASE = PROJECT_ROOT / "tmp" / "unittest"
TMP_BASE.mkdir(parents=True, exist_ok=True)


@unittest.skipUnless(os.name == "nt", "启动器目前以 Windows 为目标平台")
class LaunchPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(dir=str(TMP_BASE))
        self.tmp = Path(self._temp.name)
        self.game_dir = self.tmp / "game"
        version_id = "1.21.8-test"
        self.version_dir = self.game_dir / "versions" / version_id
        self.version_dir.mkdir(parents=True)
        (self.version_dir / f"{version_id}.jar").write_bytes(b"client")
        self.alpha = self.game_dir / "libraries" / "example" / "alpha" / "1.0" / "alpha-1.0.jar"
        self.alpha.parent.mkdir(parents=True)
        self.alpha.write_bytes(b"alpha")
        self.excluded = self.game_dir / "libraries" / "example" / "excluded" / "1.0" / "excluded-1.0.jar"
        self.excluded.parent.mkdir(parents=True)
        self.excluded.write_bytes(b"excluded")
        self.log_config = self.game_dir / "assets" / "log_configs" / "test-log.xml"
        self.log_config.parent.mkdir(parents=True)
        self.log_config.write_bytes(b"<xml/>")
        self.version_data = {
            "id": version_id,
            "type": "release",
            "mainClass": "net.minecraft.client.main.Main",
            "assetIndex": {"id": "26"},
            "javaVersion": {"majorVersion": 21, "component": "java-runtime-delta"},
            "arguments": {
                "game": [
                    "--username",
                    "${auth_player_name}",
                    "--version",
                    "${version_name}",
                    "--uuid",
                    "${auth_uuid}",
                    "--accessToken",
                    "${auth_access_token}",
                    "--userType",
                    "${user_type}",
                    "--versionType",
                    "${version_type}",
                    {"rules": [{"action": "allow", "features": {"is_demo_user": True}}], "value": "--demo"},
                    {
                        "rules": [{"action": "allow", "features": {"has_custom_resolution": True}}],
                        "value": ["--width", "${resolution_width}", "--height", "${resolution_height}"],
                    },
                ],
                "jvm": [
                    "-Djava.library.path=${natives_directory}",
                    {"rules": [{"action": "allow", "os": {"arch": "x86"}}], "value": "-Xss1M"},
                    "-cp",
                    "${classpath}",
                    "-Dminecraft.launcher.brand=${launcher_name}",
                ],
            },
            "libraries": [
                {
                    "name": "example:alpha:1.0",
                    "downloads": {
                        "artifact": {
                            "path": "example/alpha/1.0/alpha-1.0.jar",
                            "url": "https://libraries.minecraft.net/example/alpha/1.0/alpha-1.0.jar",
                            "sha1": "aa" * 20,
                            "size": 5,
                        }
                    },
                },
                {
                    "name": "example:excluded:1.0",
                    "rules": [{"action": "allow", "os": {"name": "linux"}}],
                    "downloads": {
                        "artifact": {
                            "path": "example/excluded/1.0/excluded-1.0.jar",
                            "url": "https://libraries.minecraft.net/example/excluded/1.0/excluded-1.0.jar",
                            "sha1": "bb" * 20,
                            "size": 8,
                        }
                    },
                },
                {
                    "name": "example:nativeonly:1.0",
                    "natives": {"windows": "natives-windows"},
                    "downloads": {
                        "classifiers": {
                            "natives-windows": {
                                "path": "example/nativeonly/1.0/nativeonly-1.0-natives-windows.jar",
                                "url": "https://libraries.minecraft.net/example/nativeonly/1.0/nativeonly-1.0-natives-windows.jar",
                            }
                        }
                    },
                },
            ],
            "logging": {
                "client": {
                    "argument": "-Dlog4j.configurationFile=${path}",
                    "file": {"id": "test-log.xml"},
                }
            },
        }
        self.java = JavaInfo(
            home=Path("C:/fake-jdk"),
            executable=Path("C:/fake-jdk/bin/java.exe"),
            version="21.0.12",
            major=21,
            vendor="Test",
            arch="amd64",
            source="local",
        )
        self.session = MicrosoftAccountSession(
            profile=MinecraftProfile(uuid="0123456789abcdef0123456789abcdef", name="TestPlayer"),
            minecraft_access_token="secret-access-token",
            microsoft_refresh_token="secret-refresh-token",
            expires_in=86400,
            xuid="123456789",
            client_id="client-id",
        )
        self.config = Config(
            game_dir=str(self.game_dir),
            memory_mb=4096,
            width=1280,
            height=720,
            extra_jvm_args=["-Dextra=1"],
        )

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_modern_command_substitution(self) -> None:
        plan = build_launch_plan(
            version_id="1.21.8-test",
            version_data=self.version_data,
            chain_ids=["1.21.8-test"],
            game_dir=self.game_dir,
            java=self.java,
            session=self.session,
            config=self.config,
        )
        cmd = plan.command
        self.assertEqual(cmd[0], str(self.java.executable))
        self.assertIn("-Xmx4096M", cmd)
        self.assertIn("-Dlog4j.configurationFile=" + str(self.log_config), cmd)
        self.assertIn("-Djava.library.path=" + str(plan.natives_dir), cmd)
        self.assertIn("-Dminecraft.launcher.brand=MingZheLauncher", cmd)
        self.assertIn("-Dextra=1", cmd)
        self.assertEqual(cmd[cmd.index("--username") + 1], "TestPlayer")
        self.assertEqual(cmd[cmd.index("--uuid") + 1], "0123456789abcdef0123456789abcdef")
        self.assertEqual(cmd[cmd.index("--accessToken") + 1], "secret-access-token")
        self.assertEqual(cmd[cmd.index("--userType") + 1], "msa")
        self.assertEqual(cmd[cmd.index("--versionType") + 1], "release")
        self.assertIn("--width", cmd)
        self.assertEqual(cmd[cmd.index("--width") + 1], "1280")
        self.assertEqual(cmd[cmd.index("--height") + 1], "720")
        self.assertNotIn("--demo", cmd)
        self.assertNotIn("-Xss1M", cmd)
        classpath = cmd[cmd.index("-cp") + 1]
        self.assertIn(str(self.alpha), classpath)
        self.assertIn(str(self.version_dir / "1.21.8-test.jar"), classpath)
        self.assertNotIn(str(self.excluded), classpath)
        self.assertNotIn("${", " ".join(cmd))
        self.assertEqual(cmd.index("net.minecraft.client.main.Main"), len(cmd) - 17)

    def test_legacy_minecraft_arguments(self) -> None:
        legacy = {
            "id": "legacy-test",
            "type": "release",
            "mainClass": "net.minecraft.client.main.Main",
            "assetIndex": {"id": "legacy"},
            "minecraftArguments": "--username ${auth_player_name} --gameDir ${game_directory} --version ${version_name} --userType ${user_type} --userProperties ${user_properties}",
            "libraries": [],
        }
        legacy_version_id = "legacy-test"
        legacy_dir = self.game_dir / "versions" / legacy_version_id
        legacy_dir.mkdir(parents=True)
        (legacy_dir / f"{legacy_version_id}.jar").write_bytes(b"client")
        plan = build_launch_plan(
            version_id=legacy_version_id,
            version_data=legacy,
            chain_ids=[legacy_version_id],
            game_dir=self.game_dir,
            java=self.java,
            session=self.session,
            config=self.config,
        )
        cmd = plan.command
        self.assertIn("-Xmx4096M", cmd)
        self.assertIn("-cp", cmd)
        self.assertIn("--username", cmd)
        self.assertEqual(cmd[cmd.index("--username") + 1], "TestPlayer")
        self.assertEqual(cmd[cmd.index("--userType") + 1], "msa")
        self.assertEqual(cmd[cmd.index("--userProperties") + 1], "{}")

    def test_missing_library_file_raises(self) -> None:
        self.alpha.unlink()
        with self.assertRaises(LaunchError):
            build_launch_plan(
                version_id="1.21.8-test",
                version_data=self.version_data,
                chain_ids=["1.21.8-test"],
                game_dir=self.game_dir,
                java=self.java,
                session=self.session,
                config=self.config,
            )

    def test_chain_uses_base_jar(self) -> None:
        child_id = "child-test"
        child_dir = self.game_dir / "versions" / child_id
        child_dir.mkdir(parents=True)
        (child_dir / f"{child_id}.json").write_text("{}", encoding="utf-8")
        data = dict(self.version_data)
        data["id"] = child_id
        plan = build_launch_plan(
            version_id=child_id,
            version_data=data,
            chain_ids=[child_id, "1.21.8-test"],
            game_dir=self.game_dir,
            java=self.java,
            session=self.session,
            config=self.config,
        )
        self.assertIn(self.version_dir / "1.21.8-test.jar", plan.classpath)


if __name__ == "__main__":
    unittest.main()
