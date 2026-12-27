"""Inspect index, reachable Git blobs and local notebooks. Print locations only."""
import io
import json
import re
import subprocess
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "database password": rb"(?:postgres(?:ql)?://[^\s:/@]+:[^\s@<>{}]+@|npg_[a-zA-Z0-9]{10,})",
    "provider token": rb"(?:sk-(?:proj-|svcacct-)?[a-zA-Z0-9_-]{26,}|gh[pousr]_[a-zA-Z0-9]{28,}|github_pat_[a-zA-Z0-9_]{25,}|AKIA[A-Z0-9]{16}|vcp_[A-Za-z0-9_-]{24,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)",
    "literal API key": rb"""(?i)(?:servicekey|authkey|appkey|api[_-]?key|cron_secret|access[_-]?token)["']?\s*[:=]\s*["']?[a-z0-9%/+_=-]{20,}""",
    "Seoul API URL": rb"(?i)openapi\.seoul\.go\.kr(?::\d+)?/[A-Za-z0-9]{16,}/",
}
BANNED = re.compile(r"(?:^|/)(?:\.env(?:\.|$)|secrets(?:\.|/|$)|\.vercel/|models/|runtime_logs/|neon_cutover/)|\.(?:joblib|sqlite3?|dump|backup|pkl|pem|key|log)$",re.I)


def git(*args):
    return subprocess.check_output(["git","-c","core.quotepath=false",*args],cwd=ROOT)


def secret_values():
    path = ROOT/".streamlit/secrets.toml"
    if not path.exists():
        return []
    def strings(value):
        if isinstance(value,dict):
            for sub in value.values():
                yield from strings(sub)
        elif isinstance(value,str) and len(value.strip())>=12:
            yield value.strip().encode()
    return list(strings(tomllib.loads(path.read_text(encoding="utf-8-sig"))))


def main():
    known = secret_values()
    seen = {}
    def inspect(data):
        chunks = [data]
        if zipfile.is_zipfile(io.BytesIO(data)):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                chunks.extend(archive.read(n) for n in archive.namelist() if n.endswith((".xml",".rels",".json")))
                for name in archive.namelist():
                    if name.endswith(".parquet"):
                        import pandas as pd
                        frame = pd.read_parquet(io.BytesIO(archive.read(name)))
                        chunks.append(frame.to_json(force_ascii=False, date_format="iso").encode())
        if data.lstrip().startswith(b"{") and b'"cells"' in data:
            try:
                chunks.append(str(json.loads(data)["cells"]).encode())
            except (ValueError,KeyError):
                pass
        matches = {name for name,pattern in PATTERNS.items() if any(re.search(pattern,c) for c in chunks)}
        if any(key in c for key in known for c in chunks):
            matches.add("configured credential")
        return sorted(matches)

    def blob(oid):
        if oid not in seen:
            seen[oid] = inspect(git("cat-file","blob",oid))
        return seen[oid]

    blocked = 0
    for entry in git("ls-files","--stage","-z").split(b"\0"):
        if not entry:
            continue
        meta,path = entry.split(b"\t",1)
        path = path.decode()
        oid = meta.split()[1].decode()
        flags = list(blob(oid))
        if BANNED.search(path) or int(git("cat-file","-s",oid)) > 10*1024*1024:
            flags.append("excluded path or release size")
        if flags:
            print("INDEX",path,", ".join(flags))
            blocked += 1
    for line in git("rev-list","--objects","--all").decode().splitlines():
        oid,_,path = line.partition(" ")
        if not path or git("cat-file","-t",oid).strip()!=b"blob":
            continue
        if flags:=blob(oid):
            print("HISTORY",oid[:12],path,", ".join(flags))
    for path in ROOT.rglob("*.ipynb"):
        if any(p in {".venv","node_modules",".git"} for p in path.parts):
            continue
        if flags:=inspect(path.read_bytes()):
            print("NOTEBOOK",path.relative_to(ROOT),", ".join(flags))
    print(f"Index findings: {blocked}. Scanned unique Git blobs: {len(seen)}.")
    return int(bool(blocked))


if __name__=="__main__":
    raise SystemExit(main())
