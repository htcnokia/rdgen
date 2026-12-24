#!/usr/bin/env python3
"""Validate the private branding repository and export rdgen build variables.

Invoked by the composite action ``.github/actions/load-branding``.  It is the
repo-driven replacement for upstream rdgen's ``decrypt-secrets`` action: instead
of downloading an encrypted ``secrets.json`` from an rdgen web server, the build
reads ``branding.json`` + assets from the private ``htcnokia/rdgen-branding``
checkout and writes the exact same environment variable names the rest of the
workflow already expects (appname, server, serverPort, key, apiServer, custom,
iconlink_url, logolink_url, ...).

Only the Python standard library is used so it runs on windows-2022, ubuntu and
macOS GitHub-hosted runners without installing anything.

Security notes
--------------
* Values that end up in shell ``sed`` commands or in public Actions logs
  (server, relayServer, apiServer, key, custom, updatePublicKey) are registered
  with ``::add-mask::`` before anything else is printed and are never echoed.
* Host names, ports, keys, URLs and colours are validated against strict
  allow-lists so a typo (or a hostile commit in the branding repo) cannot inject
  shell/sed syntax into the build steps.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import struct
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

# hostname / IPv4: labels of [A-Za-z0-9-], no leading/trailing hyphen, dots between
_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
# RustDesk server public key: base64 of a raw 32-byte ed25519 key -> 44 chars, one '='
_KEY_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")
# http(s) URL without characters that are special to sed / double-quoted shell
_URL_RE = re.compile(r"^https?://[A-Za-z0-9._~:/?#@!()*+,;=%-]+$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_ANDROID_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+$")
_UPDATE_KEY_RE = re.compile(r"^[A-Za-z0-9+/=_-]{32,200}$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class BrandingError(Exception):
    """Raised when the branding repository is missing or malformed."""


# --------------------------------------------------------------------------- #
# low level validators
# --------------------------------------------------------------------------- #
def _sha256_short(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def _png_size(path: Path, field: str) -> tuple[int, int]:
    if not path.is_file():
        raise BrandingError(f"缺少资源文件 {field}")
    with path.open("rb") as fh:
        head = fh.read(24)
    if len(head) < 24 or head[:8] != PNG_SIGNATURE or head[12:16] != b"IHDR":
        raise BrandingError(f"{field} 不是有效的 PNG 文件")
    width, height = struct.unpack(">II", head[16:24])
    return width, height


def _ico_count(path: Path, field: str) -> int:
    if not path.is_file():
        raise BrandingError(f"缺少资源文件 {field}")
    data = path.read_bytes()
    if len(data) < 6 or data[:4] != b"\x00\x00\x01\x00":
        raise BrandingError(f"{field} 不是有效的 ICO 文件（文件头应为 00 00 01 00）")
    count = struct.unpack("<H", data[4:6])[0]
    if count < 1 or len(data) < 6 + 16 * count:
        raise BrandingError(f"{field} ICO 目录项数量异常")
    return count


def _validate_host(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise BrandingError(f"{field} 不能为空")
    if len(value) > 253 or not _HOST_RE.match(value):
        raise BrandingError(
            f"{field} 不是合法的主机名/IPv4（仅允许字母、数字、点和连字符，不允许协议头、路径、端口或空白）"
        )
    return value


def _validate_host_port(value: Any, field: str) -> str:
    """Accept ``host`` or ``host:port`` (IPv6 literals are intentionally rejected)."""
    if not isinstance(value, str) or not value:
        raise BrandingError(f"{field} 不能为空")
    host, sep, port = value.rpartition(":")
    if sep:
        if not host or ":" in host:
            raise BrandingError(f"{field} 只支持 host 或 host:port 形式")
        if not port.isdigit() or not (1 <= int(port) <= 65535):
            raise BrandingError(f"{field} 的端口必须是 1-65535 的数字")
        _validate_host(host, field)
        return value
    return _validate_host(value, field)


def _validate_url(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _URL_RE.match(value) or len(value) > 512:
        raise BrandingError(f"{field} 必须是 http(s) URL，且不能包含空白、引号、$、&、|、反斜杠等字符")
    return value


def _norm_hex_color(value: Any, field: str) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not _HEX_COLOR_RE.match(value.strip()):
        raise BrandingError(f"{field} 必须是 #RRGGBB 形式的十六进制颜色，或留空")
    return "#" + value.strip().lstrip("#").upper()


def _bool_flag(flags: dict, name: str, default: bool) -> bool:
    value = flags.get(name, default)
    if not isinstance(value, bool):
        raise BrandingError(f"flags.{name} 必须是 true 或 false")
    return value


def _check_custom_map(obj: Any, path: str) -> None:
    if not isinstance(obj, dict):
        raise BrandingError(f"{path} 必须是 JSON 对象")
    for key, value in obj.items():
        if not isinstance(key, str) or not key:
            raise BrandingError(f"{path} 包含非法键名")
        if any(ch in key for ch in "\r\n"):
            raise BrandingError(f"{path} 的键名不能包含换行")
        if isinstance(value, dict):
            _check_custom_map(value, f"{path}.{key}")
        elif isinstance(value, bool) or not isinstance(value, str):
            raise BrandingError(f"{path}.{key} 必须是字符串（RustDesk 以字符串读写选项）")
        elif any(ch in value for ch in "\r\n"):
            raise BrandingError(f"{path}.{key} 的值不能包含换行")


# --------------------------------------------------------------------------- #
# main loader
# --------------------------------------------------------------------------- #
def load_branding(branding_dir: Path) -> dict:
    """Validate ``branding_dir`` and return the env-var mapping plus metadata."""
    cfg_path = branding_dir / "branding.json"
    if not cfg_path.is_file():
        raise BrandingError(
            f"未找到 {cfg_path}：请确认已检出私有品牌仓库（htcnokia/rdgen-branding）且路径正确"
        )
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BrandingError(f"branding.json 不是合法 JSON：第 {exc.lineno} 行第 {exc.colno} 列 {exc.msg}") from exc
    if not isinstance(raw, dict):
        raise BrandingError("branding.json 顶层必须是 JSON 对象")

    schema = raw.get("schema", SCHEMA_VERSION)
    if schema != SCHEMA_VERSION:
        raise BrandingError(f"不支持的 branding.json schema={schema!r}（当前仅支持 {SCHEMA_VERSION}）")

    # ---- app identity -----------------------------------------------------
    appname_display = raw.get("appname")
    if not isinstance(appname_display, str) or not appname_display.strip():
        raise BrandingError("appname 不能为空")
    appname_display = appname_display.strip()
    if not appname_display.isascii():
        raise BrandingError("appname 仅支持 ASCII 字符（产物文件名与安装包标识依赖 ASCII）")
    if any(ch in appname_display for ch in "\r\n\t\"'`\\"):
        raise BrandingError("appname 不能包含引号、反斜杠、制表符或换行")
    appname = re.sub(r"[:|\\/]", "", appname_display).replace(" ", "")
    if appname.lower() == "rustdesk":
        appname = "rustdesk"
    if not appname:
        raise BrandingError("appname 清理非法字符后为空")

    filename_raw = raw.get("filename")
    if not isinstance(filename_raw, str) or not filename_raw.strip():
        raise BrandingError("filename 不能为空")
    filename = filename_raw.strip()
    if not _FILENAME_RE.match(filename):
        raise BrandingError("filename 只能包含 ASCII 字母、数字、点、下划线和连字符，且不能以符号开头")

    compname_raw = raw.get("compname") or "Purslane Ltd"
    if not isinstance(compname_raw, str) or not compname_raw.strip():
        raise BrandingError("compname 必须是字符串")
    compname = compname_raw.strip()
    if any(ch in compname for ch in "|\r\n\\"):
        raise BrandingError("compname 不能包含 |、反斜杠或换行")
    compname = compname.replace("&", "\\&")  # escaped for sed replacement, same as upstream views.py

    # ---- server / relay / api --------------------------------------------
    server = _validate_host(raw.get("server"), "server")

    port_raw = raw.get("serverPort", 21116)
    if isinstance(port_raw, bool) or port_raw in (None, ""):
        raise BrandingError("serverPort 必须是 1-65535 的整数")
    try:
        server_port = int(port_raw)
    except (TypeError, ValueError) as exc:
        raise BrandingError("serverPort 必须是 1-65535 的整数") from exc
    if not (1 <= server_port <= 65535):
        raise BrandingError("serverPort 必须是 1-65535 的整数")
    if server_port + 3 > 65535:
        raise BrandingError("serverPort 过大：中继/WS 端口按 +1/+2/+3 推导，不能超过 65535")

    relay_server = raw.get("relayServer") or ""
    if relay_server:
        relay_server = _validate_host_port(relay_server, "relayServer")

    api_raw = raw.get("apiServer") or f"{server}:21114"
    api_server = _validate_host_port(api_raw, "apiServer")

    # ---- server public key ------------------------------------------------
    key_file = branding_dir / "keys" / "id_ed25519.pub"
    if key_file.is_file():
        tokens = key_file.read_text(encoding="utf-8", errors="strict").split()
        key = tokens[0] if tokens else ""
        key_source = "keys/id_ed25519.pub"
    else:
        key = str(raw.get("key") or "").strip()
        key_source = "branding.json:key"
    if not key:
        raise BrandingError("缺少服务端公钥：请提供 keys/id_ed25519.pub，或在 branding.json 中填写 key")
    if not _KEY_RE.match(key):
        raise BrandingError(f"{key_source} 不是 RustDesk 公钥格式（应为 44 字符 base64，对 32 字节 ed25519 公钥编码）")
    try:
        if len(base64.b64decode(key, validate=True)) != 32:
            raise BrandingError(f"{key_source} 解码后不是 32 字节 ed25519 公钥")
    except (binascii.Error, ValueError) as exc:
        raise BrandingError(f"{key_source} 不是合法的 base64") from exc

    # ---- links / update key / misc ---------------------------------------
    url_link = _validate_url(raw.get("urlLink") or "https://rustdesk.com", "urlLink")
    download_link = _validate_url(raw.get("downloadLink") or "https://rustdesk.com/download", "downloadLink")

    update_public_key = str(raw.get("updatePublicKey") or "").strip()
    if update_public_key and not _UPDATE_KEY_RE.match(update_public_key):
        raise BrandingError("updatePublicKey 格式非法（应为 ed25519 公钥的 base64/hex 字符串）")

    android_app_id = str(raw.get("androidappid") or "com.carriez.flutter_hbb").strip()
    if not _ANDROID_ID_RE.match(android_app_id):
        raise BrandingError("androidappid 必须是合法的 Android applicationId，例如 com.example.app")

    flags = raw.get("flags") or {}
    if not isinstance(flags, dict):
        raise BrandingError("flags 必须是 JSON 对象")
    delay_fix = _bool_flag(flags, "delayFix", True)
    x_offline = _bool_flag(flags, "xOffline", False)
    remove_new_version_notif = _bool_flag(flags, "removeNewVersionNotif", False)
    if update_public_key:
        # same rule as upstream views.py: self-hosted updater needs the update check enabled
        remove_new_version_notif = False

    theme = raw.get("theme") or {}
    if not isinstance(theme, dict):
        raise BrandingError("theme 必须是 JSON 对象")
    theme_color = _norm_hex_color(theme.get("accent", ""), "theme.accent")
    theme_surface_light = _norm_hex_color(theme.get("surfaceLight", ""), "theme.surfaceLight")
    theme_surface_dark = _norm_hex_color(theme.get("surfaceDark", ""), "theme.surfaceDark")
    theme_me_color = _norm_hex_color(theme.get("meColor", ""), "theme.meColor")

    # ---- custom_.txt ------------------------------------------------------
    custom_raw = raw.get("custom")
    if custom_raw is None:
        custom_raw = {}
    if not isinstance(custom_raw, dict):
        raise BrandingError("custom 必须是 JSON 对象")
    custom: dict = json.loads(json.dumps(custom_raw))  # deep copy
    _check_custom_map(custom, "custom")
    override = custom.setdefault("override-settings", {})
    default = custom.setdefault("default-settings", {})
    if not isinstance(override, dict) or not isinstance(default, dict):
        raise BrandingError("custom.override-settings / custom.default-settings 必须是 JSON 对象")
    override.setdefault("hide-powered-by-me", "Y")
    if relay_server:
        override["relay-server"] = relay_server
    if appname.lower() != "rustdesk":
        custom["app-name"] = appname_display
    custom_json = json.dumps(custom, separators=(",", ":"), sort_keys=True, ensure_ascii=True)
    custom_b64 = base64.b64encode(custom_json.encode("ascii")).decode("ascii")

    # ---- brand assets -----------------------------------------------------
    assets_dir = (branding_dir / "assets").resolve()

    icon_png = branding_dir / "assets" / "icon.png"
    icon_w, icon_h = _png_size(icon_png, "assets/icon.png")
    if icon_w != icon_h:
        raise BrandingError(f"assets/icon.png 必须是正方形（当前 {icon_w}x{icon_h}）")
    if not (128 <= icon_w <= 4096):
        raise BrandingError(f"assets/icon.png 边长需在 128-4096 像素之间（当前 {icon_w}）")

    icon_ico = branding_dir / "assets" / "icon.ico"
    has_icon_ico = icon_ico.is_file()
    ico_entries = _ico_count(icon_ico, "assets/icon.ico") if has_icon_ico else 0

    logo_png = branding_dir / "assets" / "logo.png"
    logo_w, logo_h = _png_size(logo_png, "assets/logo.png")
    if not (64 <= logo_w <= 4096 and 64 <= logo_h <= 4096):
        raise BrandingError(f"assets/logo.png 尺寸需在 64-4096 像素之间（当前 {logo_w}x{logo_h}）")

    privacy_png = branding_dir / "assets" / "privacy.png"
    has_privacy = privacy_png.is_file()
    if has_privacy:
        _png_size(privacy_png, "assets/privacy.png")

    def _flag(value: bool) -> str:
        return "true" if value else "false"

    env = {
        # --- values consumed by the existing rdgen build steps (same names) ---
        "appname": appname,
        "appname_display": appname_display,
        "filename": filename,
        "compname": compname,
        "server": server,
        "serverPort": str(server_port),
        "key": key,
        "apiServer": api_server,
        "custom": custom_b64,
        "urlLink": url_link,
        "downloadLink": download_link,
        "delayFix": _flag(delay_fix),
        "xOffline": _flag(x_offline),
        "removeNewVersionNotif": _flag(remove_new_version_notif),
        "update_public_key": update_public_key,
        "themeColor": theme_color,
        "themeSurfaceLight": theme_surface_light,
        "themeSurfaceDark": theme_surface_dark,
        "themeMeColor": theme_me_color,
        "androidappid": android_app_id,
        # --- rdgen server is not involved in repo-driven builds ---
        "rdgen": "false",
        "genurl": "",
        # --- asset gates: "false" keeps the upstream skip logic working ---
        "iconlink_url": "branding",
        "iconlink_uuid": "local",
        "iconlink_file": "assets/icon.png",
        "logolink_url": "branding",
        "logolink_uuid": "local",
        "logolink_file": "assets/logo.png",
        "privacylink_url": "branding" if has_privacy else "false",
        "privacylink_uuid": "local" if has_privacy else "false",
        "privacylink_file": "assets/privacy.png" if has_privacy else "false",
        # --- repo-driven helpers ---
        "branding_assets_dir": str(assets_dir).replace("\\", "/"),
        "branding_icon_ico": _flag(has_icon_ico),
    }
    for name, value in env.items():
        if any(ch in value for ch in "\r\n"):
            raise BrandingError(f"内部错误：变量 {name} 含有换行，无法写入 GITHUB_ENV")

    secrets_to_mask = [
        ("key", key),
        ("server", server),
        ("relayServer", relay_server),
        ("apiServer", api_server),
        ("custom", custom_b64),
        ("updatePublicKey", update_public_key),
    ]
    meta = {
        "schema": schema,
        "appname": appname,
        "appname_display": appname_display,
        "filename": filename,
        "compname": compname_raw.strip(),
        "relay_server": relay_server,
        "server_port": server_port,
        "key_source": key_source,
        "override_keys": len(override),
        "default_keys": len(default),
        "icon": {"file": "assets/icon.png", "size": f"{icon_w}x{icon_h}", "bytes": icon_png.stat().st_size, "sha256": _sha256_short(icon_png)},
        "icon_ico": (
            {"file": "assets/icon.ico", "entries": ico_entries, "bytes": icon_ico.stat().st_size, "sha256": _sha256_short(icon_ico)}
            if has_icon_ico
            else None
        ),
        "logo": {"file": "assets/logo.png", "size": f"{logo_w}x{logo_h}", "bytes": logo_png.stat().st_size, "sha256": _sha256_short(logo_png)},
        "privacy": (
            {"file": "assets/privacy.png", "bytes": privacy_png.stat().st_size, "sha256": _sha256_short(privacy_png)}
            if has_privacy
            else None
        ),
        "branding_json_sha256": _sha256_short(cfg_path),
        "secrets": [(name, value) for name, value in secrets_to_mask if value],
    }
    return {"env": env, "meta": meta}


# --------------------------------------------------------------------------- #
# GitHub Actions plumbing
# --------------------------------------------------------------------------- #
def _append(path: str, text: str) -> None:
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def emit(result: dict) -> None:
    env: dict = result["env"]
    meta: dict = result["meta"]

    # Mask before any output is produced. Masking applies to the rest of the job.
    for _name, value in meta["secrets"]:
        print(f"::add-mask::{value}")

    github_env = os.environ.get("GITHUB_ENV")
    if github_env:
        _append(github_env, "".join(f"{k}={v}\n" for k, v in env.items()))

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        _append(
            github_output,
            f"appname={env['appname']}\nfilename={env['filename']}\n"
            f"icon_ico={env['branding_icon_ico']}\nassets_dir={env['branding_assets_dir']}\n",
        )

    lines = [
        "### Branding loaded",
        "",
        "| item | value |",
        "| --- | --- |",
        f"| app | `{meta['appname_display']}` → `{meta['appname']}` / `{meta['filename']}` |",
        f"| publisher | {meta['compname']} |",
        "| server / relayServer / apiServer | masked（不写入日志） |",
        f"| server port | {meta['server_port']} |",
        f"| public key source | `{meta['key_source']}` (masked) |",
        f"| custom_.txt | {meta['override_keys']} override / {meta['default_keys']} default settings |",
        f"| icon.png | {meta['icon']['size']}, {meta['icon']['bytes']} bytes, sha256:{meta['icon']['sha256']} |",
    ]
    if meta["icon_ico"]:
        lines.append(
            f"| icon.ico | {meta['icon_ico']['entries']} sizes, {meta['icon_ico']['bytes']} bytes, "
            f"sha256:{meta['icon_ico']['sha256']} (used as-is) |"
        )
    else:
        lines.append("| icon.ico | not provided → generated from icon.png by ImageMagick |")
    lines.append(
        f"| logo.png | {meta['logo']['size']}, {meta['logo']['bytes']} bytes, sha256:{meta['logo']['sha256']} |"
    )
    lines.append(
        "| privacy.png | "
        + (f"{meta['privacy']['bytes']} bytes, sha256:{meta['privacy']['sha256']} |" if meta["privacy"] else "not provided → stock privacy screen |")
    )
    lines.append(f"| branding.json | sha256:{meta['branding_json_sha256']} |")
    summary = "\n".join(lines) + "\n"
    print(summary)

    github_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if github_summary:
        _append(github_summary, summary + "\n")


def main(argv: list[str]) -> int:
    branding_dir = Path(os.environ.get("BRANDING_DIR") or (argv[1] if len(argv) > 1 else "branding"))
    if not branding_dir.is_absolute():
        branding_dir = Path.cwd() / branding_dir
    if not branding_dir.is_dir():
        print(
            f"::error::品牌资源目录不存在: {branding_dir}。请确认私有仓库 checkout 步骤成功执行（检查 BRANDING_REPO_DEPLOY_KEY）",
            file=sys.stderr,
        )
        return 1
    try:
        result = load_branding(branding_dir)
    except BrandingError as exc:
        print(f"::error::品牌配置校验失败: {exc}", file=sys.stderr)
        return 1
    emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
