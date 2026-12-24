#!/usr/bin/env python3
"""Local unit tests for load_branding.py (stdlib unittest only).

Run from the repository root:

    python .github/scripts/test_load_branding.py
"""

from __future__ import annotations

import base64
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import load_branding  # noqa: E402


def fake_png(width: int = 512, height: int = 512) -> bytes:
    """Only the first 24 bytes matter to the loader (signature + IHDR)."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )


def fake_ico(entries: int = 3) -> bytes:
    return b"\x00\x00\x01\x00" + struct.pack("<H", entries) + b"\x00" * (16 * entries)


VALID_KEY = "VXTNlDROpID+d1MJOsQh1Cxe8TNc/MKcN5gCi3E9ndc="


def make_fixture(root: Path, **overrides) -> Path:
    """Create a minimal valid branding repo under ``root``; overrides tweak it."""
    bdir = root / "branding"
    (bdir / "assets").mkdir(parents=True, exist_ok=True)
    (bdir / "keys").mkdir(parents=True, exist_ok=True)

    cfg = {
        "schema": 1,
        "appname": "NanoLink",
        "filename": "nanolink",
        "compname": "NanoLink Technologies Ltd",
        "server": "rd.example.com",
        "serverPort": 21116,
        "relayServer": "relay.example.com:21117",
        "apiServer": "rd.example.com:21114",
        "urlLink": "https://example.com",
        "downloadLink": "https://example.com/download",
        "updatePublicKey": "",
        "flags": {"delayFix": True, "xOffline": False, "removeNewVersionNotif": False},
        "theme": {"accent": "#0EA5A5", "surfaceLight": "", "surfaceDark": "", "meColor": ""},
        "custom": {
            "override-settings": {"hide-powered-by-me": "Y", "access-mode": "custom"},
            "default-settings": {"verification-method": "use-both-passwords"},
        },
    }
    for key, value in overrides.items():
        if key == "cfg":
            cfg.update(value)
        elif key == "drop":
            for path in value:
                cfg.pop(path, None)
    (bdir / "branding.json").write_text(json.dumps(cfg), encoding="utf-8")
    (bdir / "assets" / "icon.png").write_bytes(fake_png(512, 512))
    (bdir / "assets" / "icon.ico").write_bytes(fake_ico(10))
    (bdir / "assets" / "logo.png").write_bytes(fake_png(256, 256))
    (bdir / "keys" / "id_ed25519.pub").write_text(VALID_KEY + "\n", encoding="utf-8")
    return bdir


class LoadBrandingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def assert_error(self, bdir: Path, fragment: str) -> None:
        with self.assertRaises(load_branding.BrandingError) as ctx:
            load_branding.load_branding(bdir)
        self.assertIn(fragment, str(ctx.exception))

    # ---- happy path -------------------------------------------------------
    def test_exported_env_matches_upstream_contract(self) -> None:
        result = load_branding.load_branding(make_fixture(self.root))
        env = result["env"]
        self.assertEqual(env["appname"], "NanoLink")
        self.assertEqual(env["appname_display"], "NanoLink")
        self.assertEqual(env["filename"], "nanolink")
        self.assertEqual(env["server"], "rd.example.com")
        self.assertEqual(env["serverPort"], "21116")
        self.assertEqual(env["key"], VALID_KEY)
        self.assertEqual(env["apiServer"], "rd.example.com:21114")
        self.assertEqual(env["iconlink_url"], "branding")
        self.assertEqual(env["logolink_url"], "branding")
        self.assertEqual(env["privacylink_url"], "false")
        self.assertEqual(env["rdgen"], "false")
        self.assertEqual(env["branding_icon_ico"], "true")
        self.assertEqual(env["themeColor"], "#0EA5A5")
        self.assertEqual(env["delayFix"], "true")
        self.assertTrue(env["branding_assets_dir"].endswith("/branding/assets"))
        # every variable the upstream generator-windows.yml expects is present
        for name in (
            "appname", "filename", "compname", "server", "serverPort", "key", "apiServer", "custom",
            "urlLink", "downloadLink", "delayFix", "xOffline", "removeNewVersionNotif", "update_public_key",
            "themeColor", "themeSurfaceLight", "themeSurfaceDark", "themeMeColor", "iconlink_url",
            "iconlink_uuid", "iconlink_file", "logolink_url", "logolink_uuid", "logolink_file",
            "privacylink_url", "privacylink_uuid", "privacylink_file", "genurl", "rdgen", "androidappid",
        ):
            self.assertIn(name, env, name)

    def test_custom_txt_is_base64_json_with_injected_rules(self) -> None:
        env = load_branding.load_branding(make_fixture(self.root))["env"]
        decoded = json.loads(base64.b64decode(env["custom"]).decode("ascii"))
        self.assertEqual(decoded["app-name"], "NanoLink")
        self.assertEqual(decoded["override-settings"]["relay-server"], "relay.example.com:21117")
        self.assertEqual(decoded["override-settings"]["hide-powered-by-me"], "Y")
        self.assertEqual(decoded["override-settings"]["access-mode"], "custom")
        self.assertEqual(decoded["default-settings"]["verification-method"], "use-both-passwords")
        json.dumps(decoded, ensure_ascii=False).encode("ascii")  # must be pure ASCII

    def test_spaces_removed_from_appname_but_display_kept(self) -> None:
        env = load_branding.load_branding(make_fixture(self.root, cfg={"appname": "Nano Link"}))["env"]
        self.assertEqual(env["appname"], "NanoLink")
        self.assertEqual(env["appname_display"], "Nano Link")
        decoded = json.loads(base64.b64decode(env["custom"]))
        self.assertEqual(decoded["app-name"], "Nano Link")

    def test_key_from_branding_json_when_file_missing(self) -> None:
        bdir = make_fixture(self.root, cfg={"key": VALID_KEY})
        (bdir / "keys" / "id_ed25519.pub").unlink()
        result = load_branding.load_branding(bdir)
        self.assertEqual(result["env"]["key"], VALID_KEY)
        self.assertEqual(result["meta"]["key_source"], "branding.json:key")

    def test_key_file_overrides_json_key(self) -> None:
        bdir = make_fixture(self.root, cfg={"key": "A" * 43 + "="})
        result = load_branding.load_branding(bdir)
        self.assertEqual(result["env"]["key"], VALID_KEY)

    def test_without_icon_ico_loader_flags_generation(self) -> None:
        bdir = make_fixture(self.root)
        (bdir / "assets" / "icon.ico").unlink()
        result = load_branding.load_branding(bdir)
        self.assertEqual(result["env"]["branding_icon_ico"], "false")
        self.assertIsNone(result["meta"]["icon_ico"])

    def test_privacy_png_enables_privacy_customisation(self) -> None:
        bdir = make_fixture(self.root)
        (bdir / "assets" / "privacy.png").write_bytes(fake_png(1080, 1920))
        env = load_branding.load_branding(bdir)["env"]
        self.assertEqual(env["privacylink_url"], "branding")
        self.assertEqual(env["privacylink_file"], "assets/privacy.png")

    def test_defaults_when_optional_fields_absent(self) -> None:
        cfg = {
            "schema": 1, "appname": "Acme", "filename": "acme", "server": "192.168.1.10",
            "custom": {},
        }
        env = load_branding.load_branding(
            make_fixture(
                self.root,
                cfg=cfg,
                drop=["compname", "apiServer", "relayServer", "urlLink", "downloadLink"],
            )
        )["env"]
        self.assertEqual(env["serverPort"], "21116")
        self.assertEqual(env["apiServer"], "192.168.1.10:21114")
        self.assertEqual(env["compname"], "Purslane Ltd")
        self.assertEqual(env["urlLink"], "https://rustdesk.com")
        self.assertEqual(env["delayFix"], "true")
        self.assertEqual(env["xOffline"], "false")
        decoded = json.loads(base64.b64decode(env["custom"]))
        self.assertNotIn("relay-server", decoded["override-settings"])
        self.assertEqual(decoded["override-settings"]["hide-powered-by-me"], "Y")

    def test_update_public_key_disables_remove_new_version_notif(self) -> None:
        cfg = {"updatePublicKey": VALID_KEY, "flags": {"removeNewVersionNotif": True}}
        env = load_branding.load_branding(make_fixture(self.root, cfg=cfg))["env"]
        self.assertEqual(env["update_public_key"], VALID_KEY)
        self.assertEqual(env["removeNewVersionNotif"], "false")

    def test_compname_ampersand_is_escaped_for_sed(self) -> None:
        env = load_branding.load_branding(make_fixture(self.root, cfg={"compname": "A & B Ltd"}))["env"]
        self.assertEqual(env["compname"], "A \\& B Ltd")

    # ---- rejections -------------------------------------------------------
    def test_missing_branding_json(self) -> None:
        (self.root / "empty").mkdir()
        self.assert_error(self.root / "empty", "branding.json")

    def test_invalid_json(self) -> None:
        bdir = make_fixture(self.root)
        (bdir / "branding.json").write_text("{not json", encoding="utf-8")
        self.assert_error(bdir, "不是合法 JSON")

    def test_unsupported_schema(self) -> None:
        self.assert_error(make_fixture(self.root, cfg={"schema": 2}), "schema")

    def test_non_ascii_appname(self) -> None:
        self.assert_error(make_fixture(self.root, cfg={"appname": "远程助手"}), "ASCII")

    def test_bad_filename(self) -> None:
        self.assert_error(make_fixture(self.root, cfg={"filename": "../evil"}), "filename")

    def test_server_with_scheme_or_pipe(self) -> None:
        for bad in ("https://rd.example.com", "rd.example.com|id", "rd.example.com/x", "rd example.com", ""):
            with self.subTest(bad=bad):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                self.assert_error(make_fixture(self.root, cfg={"server": bad}), "server")

    def test_bad_ports(self) -> None:
        for bad in (0, 70000, "21116abc", True, 65533):
            with self.subTest(bad=bad):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                self.assert_error(make_fixture(self.root, cfg={"serverPort": bad}), "serverPort")

    def test_bad_relay(self) -> None:
        for bad in ("relay.example.com:99999", "relay.example.com:", "a:b:c", "relay|evil"):
            with self.subTest(bad=bad):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                self.assert_error(make_fixture(self.root, cfg={"relayServer": bad}), "relayServer")

    def test_missing_or_bad_key(self) -> None:
        bdir = make_fixture(self.root)
        (bdir / "keys" / "id_ed25519.pub").unlink()
        self.assert_error(bdir, "缺少服务端公钥")

        bad = make_fixture(Path(tempfile.mkdtemp(dir=self.root)), cfg={"key": "not-a-key"})
        (bad / "keys" / "id_ed25519.pub").unlink()
        self.assert_error(bad, "公钥格式")

        bad2 = make_fixture(Path(tempfile.mkdtemp(dir=self.root)))
        (bad2 / "keys" / "id_ed25519.pub").write_text("A" * 43 + "=\n", encoding="utf-8")
        # 43 'A' + '=' decodes to 32 zero bytes -> format is fine, content accepted as 32 bytes
        self.assertEqual(load_branding.load_branding(bad2)["env"]["key"], "A" * 43 + "=")

        bad3 = make_fixture(Path(tempfile.mkdtemp(dir=self.root)), cfg={"key": "AAAA"})
        (bad3 / "keys" / "id_ed25519.pub").unlink()
        self.assert_error(bad3, "公钥格式")

    def test_bad_custom_value_types(self) -> None:
        cfg = {"custom": {"override-settings": {"enable-audio": True}}}
        self.assert_error(make_fixture(self.root, cfg=cfg), "必须是字符串")
        cfg = {"custom": {"override-settings": {"enable-audio": 1}}}
        self.root = Path(tempfile.mkdtemp(dir=self.root))
        self.assert_error(make_fixture(self.root, cfg=cfg), "必须是字符串")

    def test_bad_urls(self) -> None:
        for bad in ("ftp://example.com", "https://example.com/a b", "https://example.com/&x", "javascript:alert(1)"):
            with self.subTest(bad=bad):
                self.root = Path(tempfile.mkdtemp(dir=self.root))
                self.assert_error(make_fixture(self.root, cfg={"urlLink": bad}), "urlLink")

    def test_bad_theme_color(self) -> None:
        self.assert_error(make_fixture(self.root, cfg={"theme": {"accent": "red"}}), "theme.accent")

    def test_non_square_icon(self) -> None:
        bdir = make_fixture(self.root)
        (bdir / "assets" / "icon.png").write_bytes(fake_png(512, 256))
        self.assert_error(bdir, "正方形")

    def test_icon_too_small(self) -> None:
        bdir = make_fixture(self.root)
        (bdir / "assets" / "icon.png").write_bytes(fake_png(64, 64))
        self.assert_error(bdir, "128-4096")

    def test_missing_or_corrupt_assets(self) -> None:
        bdir = make_fixture(self.root)
        (bdir / "assets" / "logo.png").unlink()
        self.assert_error(bdir, "assets/logo.png")
        bdir2 = make_fixture(Path(tempfile.mkdtemp(dir=self.root)))
        (bdir2 / "assets" / "logo.png").write_bytes(b"GIF89a")
        self.assert_error(bdir2, "PNG")
        bdir3 = make_fixture(Path(tempfile.mkdtemp(dir=self.root)))
        (bdir3 / "assets" / "icon.ico").write_bytes(b"not an ico")
        self.assert_error(bdir3, "ICO")


class CliTests(unittest.TestCase):
    def test_main_writes_env_output_summary_and_masks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_fixture(root)
            gh_env = root / "github_env"
            gh_out = root / "github_output"
            gh_sum = root / "github_summary"
            env = dict(os.environ)
            env.update(
                BRANDING_DIR=str(root / "branding"),
                GITHUB_ENV=str(gh_env),
                GITHUB_OUTPUT=str(gh_out),
                GITHUB_STEP_SUMMARY=str(gh_sum),
            )
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "load_branding.py")],
                env=env, capture_output=True, text=True, cwd=str(root),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout
            # masks are emitted, raw secrets never appear in stdout/summary
            self.assertIn(f"::add-mask::{VALID_KEY}", out)
            self.assertIn("::add-mask::rd.example.com", out)
            summary = gh_sum.read_text(encoding="utf-8")
            self.assertNotIn(VALID_KEY, summary)
            self.assertNotIn("rd.example.com", summary)
            self.assertIn("Branding loaded", summary)
            self.assertIn("NanoLink", summary)
            # GITHUB_ENV contains KEY=VALUE lines
            lines = gh_env.read_text(encoding="utf-8").splitlines()
            envmap = dict(line.split("=", 1) for line in lines)
            self.assertEqual(envmap["appname"], "NanoLink")
            self.assertEqual(envmap["key"], VALID_KEY)
            self.assertEqual(envmap["branding_icon_ico"], "true")
            outmap = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
            self.assertEqual(outmap["appname"], "NanoLink")
            self.assertEqual(outmap["filename"], "nanolink")

    def test_main_reports_error_for_bad_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_fixture(root, cfg={"server": "bad|server"})
            env = dict(os.environ, BRANDING_DIR=str(root / "branding"))
            env.pop("GITHUB_ENV", None)
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "load_branding.py")],
                env=env, capture_output=True, text=True, cwd=str(root),
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("::error::品牌配置校验失败", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
