#!/usr/bin/env python3
"""무중단 SQLite 온라인 핫백업 도구 — 운영 중 WAL DB를 잠금 없이 주기적으로 스냅샷·검증·보관.

일 1회 백업의 RPO(최대 24시간 유실 위험)를 줄이기 위해 15~30분 간격 크론/타이머로 실행한다.
sqlite3 온라인 backup API로 페이지 단위 복사(쓰기 트랜잭션 양보) → PRAGMA quick_check →
0600 권한 gzip + sha256 원자적 저장 → 최근 N개 보존(체크섬 불일치 시 삭제 중단).
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import tempfile

_ARCHIVE_RE = re.compile(r"^glhac_v3-\d{8}-\d{6}\.db\.gz$")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _verify_pair(gz_path: str) -> bool:
    sha_path = gz_path + ".sha256"
    if not os.path.isfile(sha_path):
        return False
    try:
        expected = open(sha_path, "r", encoding="utf-8").read().strip().split()[0]
    except (OSError, IndexError):
        return False
    return _sha256_file(gz_path) == expected


def _prune_old(out_dir: str, keep: int) -> int:
    """체크섬 검증을 통과한 아카이브만 기준으로 오래된 스냅샷을 정리한다."""
    archives = sorted(
        f for f in os.listdir(out_dir)
        if _ARCHIVE_RE.match(f) and os.path.isfile(os.path.join(out_dir, f))
    )
    if len(archives) <= keep:
        return 0
    for name in archives:
        if not _verify_pair(os.path.join(out_dir, name)):
            # 손상되거나 체크섬 파일이 없는 백업이 있으면 이력 삭제를 즉시 중단한다.
            return 0
    removed = 0
    for name in archives[: len(archives) - keep]:
        gz = os.path.join(out_dir, name)
        sha = gz + ".sha256"
        if os.path.exists(gz):
            os.remove(gz)
        if os.path.exists(sha):
            os.remove(sha)
        removed += 1
    return removed


def run_hot_backup(db_path: str, out_dir: str, keep: int = 48, pages: int = 250) -> dict:
    """온라인 백업 1회를 수행하고 생성된 아카이브 메타데이터를 반환한다."""
    if keep < 1:
        raise ValueError("keep must be >= 1")
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"DB 파일이 없습니다: {db_path}")
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    os.chmod(out_dir, 0o700)

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    base_name = f"glhac_v3-{stamp}.db.gz"
    final_gz = os.path.join(out_dir, base_name)
    final_sha = final_gz + ".sha256"
    if os.path.exists(final_gz):
        # 동일 초 재실행 시 기존 스냅샷을 덮어쓰지 않는다.
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        base_name = f"glhac_v3-{stamp}-{os.getpid()}.db.gz"
        final_gz = os.path.join(out_dir, base_name)
        final_sha = final_gz + ".sha256"

    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".hotbak-") as work:
        os.chmod(work, 0o700)
        snap_path = os.path.join(work, "snapshot.db")
        src_conn = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(snap_path)
        try:
            src_conn.backup(dst_conn, pages=pages, sleep=0.05)
        finally:
            dst_conn.close()
            src_conn.close()

        chk_conn = sqlite3.connect(snap_path)
        try:
            row = chk_conn.execute("PRAGMA quick_check;").fetchone()
            if not row or row[0] != "ok":
                raise RuntimeError(f"스냅샷 무결성 검증 실패: {row}")
        finally:
            chk_conn.close()

        tmp_gz = os.path.join(work, "archive.db.gz")
        with open(snap_path, "rb") as src_f, gzip.open(tmp_gz, "wb", compresslevel=6) as gz_f:
            shutil.copyfileobj(src_f, gz_f, length=1024 * 1024)
        os.chmod(tmp_gz, 0o600)

        digest = _sha256_file(tmp_gz)
        tmp_sha = os.path.join(work, "archive.sha256")
        with open(tmp_sha, "w", encoding="utf-8") as sf:
            sf.write(f"{digest}  {base_name}\n")
        os.chmod(tmp_sha, 0o600)

        os.replace(tmp_gz, final_gz)
        os.replace(tmp_sha, final_sha)

    removed = _prune_old(out_dir, keep)
    return {"archive": final_gz, "sha256": digest, "removed": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GL-HAC SQLite 무중단 온라인 핫백업")
    parser.add_argument("--db", default=os.environ.get("GLHAC_DB_PATH", "/var/lib/glhac/glhac_v3.db"))
    parser.add_argument("--out-dir", default="/var/backups/glhac/hourly")
    parser.add_argument("--keep", type=int, default=48)
    parser.add_argument("--pages", type=int, default=250)
    args = parser.parse_args(argv)
    res = run_hot_backup(args.db, args.out_dir, keep=args.keep, pages=args.pages)
    print(f"HOT_BACKUP_OK archive={res['archive']} sha256={res['sha256']} removed={res['removed']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
