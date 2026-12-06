import base64
import os
import platform
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple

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
    try:
        resp = requests.get(url, headers=_auth_headers(token), timeout=10)
    except requests.RequestException as exc:
        raise RuntimeError(f"인터넷 연결을 확인해 주세요. ({exc.__class__.__name__})") from exc
    if resp.status_code == 404:
        raise RuntimeError(f"GitHub 저장소({repo})의 배포 버전을 찾지 못했습니다. 저장소 이름을 확인해 주세요.")
    if resp.status_code == 403:
        raise RuntimeError("GitHub 확인 횟수 제한에 걸렸습니다. 한 시간쯤 뒤에 다시 눌러 주세요.")
    if resp.status_code != 200:
        raise RuntimeError(f"GitHub 응답 오류 ({resp.status_code})")

    data = resp.json()
    tag = (data.get("tag_name") or "").strip()
    if not tag:
        return None

    if _parse_version(tag) <= _parse_version(current_version):
        return None

    system = platform.system()
    asset_api_url = ""
    asset_download_url = ""

    def _score(name: str) -> int:
        # 정확한 이름(WiseTranslator-Windows.exe 등)을 먼저, 없으면 확장자로 고름
        if system == "Windows":
            if name == "wisetranslator-windows.exe":
                return 2
            return 1 if name.endswith(".exe") else 0
        if system == "Darwin":
            if name == "wisetranslator-macos.zip":
                return 2
            return 1 if name.endswith(".zip") and ("mac" in name or "darwin" in name) else 0
        return 0

    best = 0
    for asset in data.get("assets") or []:
        sc = _score((asset.get("name") or "").lower())
        if sc > best:
            best = sc
            asset_api_url = asset.get("url") or ""
            asset_download_url = asset.get("browser_download_url") or ""

    return UpdateInfo(
        latest_version=tag.lstrip("vV"),
        release_notes=(data.get("body") or "새 버전이 출시되었습니다.").strip(),
        asset_api_url=asset_api_url,
        asset_download_url=asset_download_url,
        html_url=data.get("html_url") or f"https://github.com/{repo}/releases/latest",
    )


def can_self_replace_windows_exe() -> bool:
    return platform.system() == "Windows" and bool(getattr(sys, "frozen", False))


def download_and_replace_windows_exe(
    info: UpdateInfo,
    token: str = "",
    on_progress: Optional[Callable[[int], None]] = None,
) -> None:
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

    try:
        with requests.get(dl_url, headers=headers, stream=True, timeout=(15, 60), allow_redirects=True) as r:
            if r.status_code == 404:
                raise RuntimeError("새 버전 파일을 찾지 못했습니다 (404).")
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            last_pct = -1
            with open(new_exe, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        f.write(chunk)
                        got += len(chunk)
                        if total and on_progress:
                            pct = got * 100 // total
                            if pct != last_pct and pct % 5 == 0:
                                last_pct = pct
                                on_progress(pct)
    except requests.RequestException as exc:
        raise RuntimeError(f"내려받기 실패: 인터넷 연결을 확인해 주세요. ({exc.__class__.__name__})") from exc

    # 받은 파일이 정상적인 실행 파일인지 확인 (끊긴 다운로드·오류 페이지로 덮어쓰는 사고 방지)
    size = new_exe.stat().st_size
    with open(new_exe, "rb") as f:
        magic = f.read(2)
    if magic != b"MZ" or size < 5 * 1024 * 1024 or (total and size != total):
        raise RuntimeError(f"내려받은 파일이 온전하지 않습니다 ({size:,} 바이트). 다시 시도해 주세요.")

    # 실행 파일이 쓰기 금지 폴더(Program Files 등)에 있으면 교체할 수 없음 → 미리 알림
    try:
        probe = current_exe.parent / ".wise_update_probe"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        raise RuntimeError(
            f"이 폴더에는 파일을 바꿀 권한이 없습니다:\n{current_exe.parent}\n"
            "exe 파일을 바탕화면이나 문서 폴더로 옮긴 뒤 다시 실행해 주세요."
        ) from exc

    # PowerShell EncodedCommand(UTF-16LE)로 한글 경로/공백 및 PyInstaller 부모 프로세스 잠금 완벽 대응
    # 중요: PyInstaller --onefile 재실행 시 상속되는 _MEIPASS/_PYI 환경변수를 제거해야
    # "지정된 모듈을 찾을 수 없습니다" 오류 없이 새 버전이 정상 실행됨
    pids = ",".join(str(p) for p in {os.getpid(), os.getppid()} if p > 0)
    src_ps = str(new_exe).replace("'", "''")
    dst_ps = str(current_exe).replace("'", "''")
    tmp_ps = str(tmp_dir).replace("'", "''")
    ps_script = (
        f"Get-ChildItem Env: | Where-Object {{ $_.Name -like '_MEI*' -or $_.Name -like '_PYI*' -or $_.Name -eq 'TCL_LIBRARY' -or $_.Name -eq 'TK_LIBRARY' }} | Remove-Item -ErrorAction SilentlyContinue; "
        # PyInstaller 한 파일 exe는 부모(압축 풀기)·자식(파이썬) 두 프로세스라 둘 다 끝나길 기다림
        f"$pidsToWait = @({pids}); "
        f"for ($i = 0; $i -lt 40; $i++) {{ "
        f"  $alive = $pidsToWait | Where-Object {{ Get-Process -Id $_ -ErrorAction SilentlyContinue }}; "
        f"  if (-not $alive) {{ break }} "
        f"  Start-Sleep -Milliseconds 500 "
        f"}}; "
        f"Start-Sleep -Milliseconds 800; "
        f"$copied = $false; "
        f"for ($j = 0; $j -lt 30; $j++) {{ "
        f"  try {{ Copy-Item -LiteralPath '{src_ps}' -Destination '{dst_ps}' -Force -ErrorAction Stop; $copied = $true; break }} "
        f"  catch {{ Start-Sleep -Milliseconds 700 }} "
        f"}}; "
        f"if ($copied) {{ Start-Process -FilePath '{dst_ps}' -WorkingDirectory (Split-Path -LiteralPath '{dst_ps}') "
        f"  ; Remove-Item -LiteralPath '{tmp_ps}' -Recurse -Force -ErrorAction SilentlyContinue }} "
        # 교체에 실패하면 새 파일을 지우지 않고 그 폴더를 열어 줌 (사용자가 직접 바꿀 수 있게)
        f"else {{ Start-Process explorer.exe '{tmp_ps}' }}"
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
