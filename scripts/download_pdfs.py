import argparse
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Iterable, Optional, Tuple
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen


USER_AGENT = "Mozilla/5.0 (compatible; CVPR2026PDFDownloader/1.0)"


def safe_filename(value: str, max_length: int = 180) -> str:
    value = unquote(value)
    value = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", value)
    value = re.sub(r"\s+", "_", value).strip("._ ")
    return value[:max_length] or "paper.pdf"


def filename_from_url(url: str) -> str:
    name = Path(urlparse(url).path).name
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return safe_filename(name)


def iter_papers(connection: sqlite3.Connection, limit: Optional[int]) -> Iterable[Tuple[int, str, str]]:
    query = """
        SELECT id, title, pdf_url
        FROM papers
        WHERE pdf_url IS NOT NULL AND pdf_url <> ''
        ORDER BY id
    """
    if limit:
        query += f" LIMIT {int(limit)}"
    return connection.execute(query).fetchall()


def download_file(url: str, target: Path, chunk_size: int = 1024 * 256) -> None:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=120) as response, target.open("wb") as file:
        while True:
            chunk = response.read(chunk_size)
            if not chunk:
                break
            file.write(chunk)


def update_local_pdf_path(
    connection: sqlite3.Connection, paper_id: int, target: Path, retries: int = 5
) -> None:
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            connection.execute(
                "UPDATE papers SET local_pdf_path=? WHERE id=?",
                (str(target), paper_id),
            )
            connection.commit()
            return
        except sqlite3.OperationalError as exc:
            last_error = exc
            connection.rollback()
            time.sleep(min(2 * attempt, 10))
    raise RuntimeError(f"更新本地 PDF 路径失败：paper_id={paper_id}") from last_error


def main() -> None:
    parser = argparse.ArgumentParser(description="根据 SQLite 数据库批量下载 CVPR 2026 PDF。")
    parser.add_argument("--db", default="data/cvpr2026.sqlite", help="SQLite 数据库路径。")
    parser.add_argument("--out", default="pdfs", help="PDF 保存目录。")
    parser.add_argument("--limit", type=int, help="只下载前 N 篇，便于测试。")
    parser.add_argument("--delay", type=float, default=0.1, help="下载间隔秒数。")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在 PDF。")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(args.db, timeout=60) as connection:
        connection.execute("PRAGMA busy_timeout=60000")
        connection.execute("PRAGMA journal_mode=WAL")
        downloaded = 0
        skipped = 0
        failed = 0

        for paper_id, title, pdf_url in iter_papers(connection, args.limit):
            filename = f"{paper_id:05d}_{filename_from_url(pdf_url)}"
            target = out_dir / filename
            relative_path = os.path.relpath(target, Path(args.db).resolve().parent)

            if target.exists() and target.stat().st_size > 0 and not args.overwrite:
                skipped += 1
                update_local_pdf_path(connection, paper_id, target)
                print(f"跳过已存在：{target.name}")
                continue

            try:
                temp_target = target.with_suffix(target.suffix + ".part")
                print(f"下载 {paper_id}: {title}")
                download_file(pdf_url, temp_target)
                temp_target.replace(target)
                update_local_pdf_path(connection, paper_id, target)
                downloaded += 1
                if args.delay:
                    time.sleep(args.delay)
            except Exception as exc:
                failed += 1
                print(f"失败 {paper_id}: {pdf_url} -> {exc}")

        connection.commit()

    print(f"完成：下载 {downloaded}，跳过 {skipped}，失败 {failed}，目录 {out_dir.resolve()}")


if __name__ == "__main__":
    main()
