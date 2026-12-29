"""Push only a validated public analysis bundle to the dedicated data branch."""
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile

import pandas as pd
from io import BytesIO

from scripts.audit_release import PATTERNS, secret_values
from scripts.export_public_demo import ROOT, export_snapshot
from utils.live_refresh import _worker_lock, read_publication

BRANCH = "public-live-data"
REMOTE = "https://github.com/DDylan05/GoruFleet.git"
WORKSPACE = ROOT / "outputs" / "public-live-data"


def git(*args, check=True):
    return subprocess.run(
        ["git", "-C", str(WORKSPACE), *args], check=check, capture_output=True,
        text=True, timeout=60, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
    )


def validate(path):
    if path.stat().st_size > 5 * 1024 * 1024:
        raise ValueError("공개 파일이 용량 제한을 초과했습니다.")
    known = secret_values()
    with ZipFile(path) as archive:
        for name in archive.namelist():
            data = archive.read(name)
            if name.endswith(".parquet"):
                data = pd.read_parquet(BytesIO(data)).to_json(force_ascii=False, date_format="iso").encode()
            elif name != "manifest.json":
                raise ValueError("공개 묶음에 허용되지 않은 파일이 있습니다.")
            if any(re.search(pattern, data) for pattern in PATTERNS.values()) or any(value in data for value in known):
                raise ValueError("공개 묶음에서 인증정보가 감지됐습니다.")


def publish():
    pub = read_publication()
    if pub is None or pub.published_at is None:
        return
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    with _worker_lock(WORKSPACE) as locked:
        if not locked:
            return
        uploaded = WORKSPACE / "uploaded.txt"
        stamp = pub.published_at.isoformat()
        if uploaded.is_file() and uploaded.read_text(encoding="utf-8") == stamp:
            return
        if not (WORKSPACE / ".git").is_dir():
            git("init", "-b", BRANCH)
        if git("remote", "get-url", "origin", check=False).returncode:
            git("remote", "add", "origin", REMOTE)
        if git("remote", "get-url", "origin").stdout.strip() != REMOTE:
            raise ValueError("공개 데이터 원격 저장소가 예상과 다릅니다.")
        if git("rev-parse", "--verify", "HEAD", check=False).returncode:
            remote = git("ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}")
            if remote.stdout.strip():
                git("fetch", "--depth=1", "origin", BRANCH)
                git("merge", "--ff-only", "FETCH_HEAD")
        bundle = WORKSPACE / "analysis.zip"
        if bundle.is_file():
            with ZipFile(bundle) as archive:
                previous = pd.Timestamp(json.loads(archive.read("manifest.json"))["prepared_at"])
            if previous > pd.Timestamp(pub.published_at):
                raise ValueError("원격 자료보다 오래된 발행본을 보낼 수 없습니다.")
        export_snapshot(pub, bundle)
        validate(bundle)
        git("add", "--", "analysis.zip")
        if git("diff", "--cached", "--quiet", check=False).returncode:
            if git("diff", "--cached", "--name-only").stdout.splitlines() != ["analysis.zip"]:
                raise ValueError("공개 데이터 이외의 파일이 커밋 대상으로 지정됐습니다.")
            print(git("-c", "user.name=GoruFleet", "-c", "user.email=GoruFleet@users.noreply.github.com",
                      "commit", "-m", f"Publish analysis {stamp}").stdout, end="")
        git("push", "origin", f"HEAD:refs/heads/{BRANCH}")
        uploaded.write_text(stamp, encoding="utf-8")
        print(f"공개 데이터 발행 완료: {stamp}", flush=True)


if __name__ == "__main__":
    publish()
