"""browse-folder PowerShell 命令构造的纯单元测试。

只验证 `_build_windows_folder_dialog_command` 的命令参数构造：
不真正执行子进程，也不依赖 Windows 平台。
"""
from __future__ import annotations

import base64
import os

from api.workspace import _build_windows_folder_dialog_command


def _decode_encoded_command(cmd: list[str]) -> str:
    """Decode the payload passed via -EncodedCommand (utf-16-le base64)."""
    encoded = cmd[cmd.index("-EncodedCommand") + 1]
    return base64.b64decode(encoded).decode("utf-16-le")


def test_command_uses_encoded_command_flag():
    cmd = _build_windows_folder_dialog_command("C:\\Users\\demo\\projects")
    assert cmd[:4] == ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    assert len(cmd) == 5


def test_plaintext_initial_path_absent_from_argv():
    initial = "C:\\Users\\demo\\it's a 'quoted' path"
    cmd = _build_windows_folder_dialog_command(initial)
    for arg in cmd:
        assert initial not in arg
        assert os.path.abspath(initial) not in arg


def test_decoded_script_contains_escaped_initial_path():
    initial = "C:\\Users\\demo\\it's a 'quoted' path"
    cmd = _build_windows_folder_dialog_command(initial)
    decoded = _decode_encoded_command(cmd)
    escaped = os.path.abspath(initial).replace("'", "''")
    # 测试输入确实包含单引号，保证转义逻辑被实际覆盖
    assert "'" in initial and "''" in escaped
    assert f"$initial_path = '{escaped}'" in decoded


def test_none_initial_path_encodes_null_setter():
    cmd = _build_windows_folder_dialog_command(None)
    assert "-EncodedCommand" in cmd
    decoded = _decode_encoded_command(cmd)
    assert "$initial_path = $null" in decoded
