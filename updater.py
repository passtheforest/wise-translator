import base64
import os
import platform
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

import requests


@dataclass
class UpdateInfo:
    latest_version: str
    release_notes: str
    asset_api_url: str
    asset_download_url: str
    html_url: str


def _parse_version(v: str) -> Tuple[int, ...]:
    cleaned = v.strip().lstrip("vV")
    parts = []
    for token in cleaned.split("."):
        num = "".join(ch for ch in token if ch.isdigit())
        parts.append(int(num) if num else 0)
    return tuple(parts)


def _auth_headers(token: str, accept: str = "application/vnd.github+json") -> dict:
    headers = {
        "Accept": accept,
        "User-Agent": "WiseTranslator-Updater",
    }
    if token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def check_for_updates(
    repo: str,
    current_version: str,
    token: str = "",
) -> Optional[UpdateInfo]:
    """
    GitHub Releases 최신 버전을 확인합니다 (Public 및 Private 저장소 모두 지원).
    새 버전이 있으면 UpdateInfo를 반환하고, 최신이면 None을 반환합니다.
    """
    repo = (repo or "").strip().strip("/")
    if not repo or "/" not in repo:
        return None

    url = f"https://api.github.com/repos/{repo}/releases/latest"
    resp = requests.get(url, headers=_auth_headers(token), timeout=8)
    if resp.status_code != 200:
        return None

    data = resp.json()
    tag = (data.get("tag_name") or "").strip()
    if not tag:
        return None

    if _parse_version(tag) <= _parse_version(current_version):
        return None

    system = platform.system()
    asset_api_url = ""
    asset_download_url = ""
    for asset in data.get("assets") or []:
        name = (asset.get("name") or "").lower()
        if system == "Windows" and name.endswith(".exe"):
            asset_api_url = asset.get("url") or ""
            asset_download_url = asset.get("browser_download_url") or ""
            break
        if system == "Darwin" and ("mac" in name or "darwin" in name) and name.endswith(".zip"):
            asset_api_url = asset.get("url") or ""
            asset_download_url = asset.get("browser_download_url") or ""
            break

    return UpdateInfo(
        latest_version=tag.lstrip("vV"),
        release_notes=(data.get("body") or "새 버전이 출시되었습니다.").strip(),
        asset_api_url=asset_api_url,
        asset_download_url=asset_download_url,
        html_url=data.get("html_url") or f"https://github.com/{repo}/releases/latest",
    )


def can_self_replace_windows_exe() -> bool:
    return platform.system() == "Windows" and bool(getattr(sys, "frozen", False))


def download_and_replace_windows_exe(info: UpdateInfo, token: str = "") -> None:
    """
    Windows 단일 .exe 실행 중일 때 새 .exe를 다운로드(Private 저장소 포함)하고
    임시 배치 스크립트로 기존 .exe를 교체한 뒤 자동 재실행합니다.
    """
    if not can_self_replace_windows_exe():
        raise RuntimeError("Windows 단독 실행 파일(.exe) 환경에서만 자동 교체가 가능합니다.")

    current_exe = Path(sys.executable).resolve()
    tmp_dir = Path(tempfile.mkdtemp(prefix="wise_update_"))
    new_exe = tmp_dir / current_exe.name

    # Private 저장소는 API asset URL + octet-stream 헤더, Public은 깔끔한 browser_download_url 사용
    if token.strip() and info.asset_api_url:
        dl_url = info.asset_api_url
        headers = _auth_headers(token, accept="application/octet-stream")
    else:
        dl_url = info.asset_download_url
        headers = {"User-Agent": "WiseTranslator-Updater"}

    with requests.get(dl_url, headers=headers, stream=True, timeout=120, allow_redirects=True) as r:
        r.raise_for_status()
        with open(new_exe, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 64):
                if chunk:
                    f.write(chunk)

    # PowerShell EncodedCommand(UTF-16LE)로 한글 경로/공백 및 PyInstaller 부모 프로세스 잠금 완벽 대응
    # 중요: PyInstaller --onefile 재실행 시 상속되는 _MEIPASS/_PYI 환경변수를 제거해야
    # "지정된 모듈을 찾을 수 없습니다" 오류 없이 새 버전이 정상 실행됨
    pid = os.getpid()
    src_ps = str(new_exe).replace("'", "''")
    dst_ps = str(current_exe).replace("'", "''")
    tmp_ps = str(tmp_dir).replace("'", "''")
    ps_script = (
        f"Get-ChildItem Env: | Where-Object {{ $_.Name -like '_MEI*' -or $_.Name -like '_PYI*' -or $_.Name -eq 'TCL_LIBRARY' -or $_.Name -eq 'TK_LIBRARY' }} | Remove-Item -ErrorAction SilentlyContinue; "
        f"$pidToWait = {pid}; "
        f"for ($i = 0; $i -lt 20; $i++) {{ "
        f"  if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) {{ break }} "
        f"  Start-Sleep -Milliseconds 500 "
        f"}}; "
        f"Start-Sleep -Milliseconds 800; "
        f"$copied = $false; "
        f"for ($j = 0; $j -lt 15; $j++) {{ "
        f"  try {{ Copy-Item -LiteralPath '{src_ps}' -Destination '{dst_ps}' -Force -ErrorAction Stop; $copied = $true; break }} "
        f"  catch {{ Start-Sleep -Milliseconds 700 }} "
        f"}}; "
        f"if ($copied) {{ Start-Process -FilePath '{dst_ps}' }}; "
        f"Remove-Item -LiteralPath '{tmp_ps}' -Recurse -Force -ErrorAction SilentlyContinue"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("_MEI", "_PYI")) and k not in ("TCL_LIBRARY", "TK_LIBRARY", "PYTHONHOME", "PYTHONPATH")
    }
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-WindowStyle",
            "Hidden",
            "-EncodedCommand",
            encoded,
        ],
        env=clean_env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
