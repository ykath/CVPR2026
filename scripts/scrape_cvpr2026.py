import argparse
import html
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.error import URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


BASE_URL = "https://openaccess.thecvf.com"
INDEX_URL = "https://openaccess.thecvf.com/CVPR2026?day=all"
USER_AGENT = "Mozilla/5.0 (compatible; CVPR2026LocalIndexer/1.0)"


def fetch_text(url: str, retries: int = 3, sleep_seconds: float = 1.0) -> str:
    last_error: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT})
            with urlopen(request, timeout=60) as response:
                charset = response.headers.get_content_charset() or "utf-8"
                return response.read().decode(charset, errors="replace")
        except (URLError, TimeoutError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(sleep_seconds * attempt)
    raise RuntimeError(f"请求失败：{url}") from last_error


def clean_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def absolute_url(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return urljoin(BASE_URL, html.unescape(value))


def first_match(pattern: str, text: str, flags: int = re.I | re.S) -> Optional[str]:
    match = re.search(pattern, text, flags)
    return html.unescape(match.group(1)).strip() if match else None


def all_matches(pattern: str, text: str, flags: int = re.I | re.S) -> List[str]:
    return [html.unescape(match).strip() for match in re.findall(pattern, text, flags)]


def parse_index(index_html: str) -> List[Dict[str, Optional[str]]]:
    chunks = re.split(r'<dt\s+class="ptitle"\s*>', index_html, flags=re.I)
    papers: List[Dict[str, Optional[str]]] = []

    for chunk in chunks[1:]:
        title_link = re.search(r'<a\s+href="([^"]+)">(.+?)</a>', chunk, re.I | re.S)
        if not title_link:
            continue

        detail_url = absolute_url(title_link.group(1))
        title = clean_text(title_link.group(2))
        authors = all_matches(r'<input[^>]+name="query_author"[^>]+value="([^"]*)"', chunk)
        links = re.findall(r'\[<a\s+href="([^"]+)">([^<]+)</a>\]', chunk, re.I | re.S)
        link_map: Dict[str, str] = {}
        for href, label in links:
            label_key = clean_text(label).lower()
            link_map.setdefault(label_key, absolute_url(href) or "")

        bibtex = first_match(r'<div\s+class="bibref pre-white-space">(.*?)</div>', chunk)
        papers.append(
            {
                "title": title,
                "authors": ", ".join(authors),
                "detail_url": detail_url,
                "pdf_url": link_map.get("pdf"),
                "supp_url": link_map.get("supp"),
                "arxiv_url": link_map.get("arxiv"),
                "bibtex": clean_text(bibtex or ""),
            }
        )

    return papers


def parse_detail(detail_html: str) -> Dict[str, Optional[str]]:
    metadata = {
        name: value
        for name, value in re.findall(
            r'<meta\s+name="([^"]+)"\s+content="([^"]*)"', detail_html, re.I | re.S
        )
    }
    authors = all_matches(r'<meta\s+name="citation_author"\s+content="([^"]*)"', detail_html)
    abstract = first_match(r'<div\s+id="abstract"\s*>(.*?)</div>', detail_html)

    return {
        "title": html.unescape(metadata.get("citation_title", "")).strip() or None,
        "authors": ", ".join(authors) if authors else None,
        "abstract": clean_text(abstract or ""),
        "publication_date": metadata.get("citation_publication_date"),
        "conference": metadata.get("citation_conference_title"),
        "first_page": metadata.get("citation_firstpage"),
        "last_page": metadata.get("citation_lastpage"),
        "pdf_url": metadata.get("citation_pdf_url"),
    }


def init_db(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS papers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            authors TEXT,
            abstract TEXT,
            detail_url TEXT UNIQUE,
            pdf_url TEXT,
            supp_url TEXT,
            arxiv_url TEXT,
            bibtex TEXT,
            publication_date TEXT,
            conference TEXT,
            first_page TEXT,
            last_page TEXT,
            local_pdf_path TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_papers_title ON papers(title);
        CREATE INDEX IF NOT EXISTS idx_papers_pdf_url ON papers(pdf_url);
        """
    )
    try:
        connection.executescript(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts
            USING fts5(title, authors, abstract, content='papers', content_rowid='id');

            CREATE TRIGGER IF NOT EXISTS papers_ai AFTER INSERT ON papers BEGIN
              INSERT INTO papers_fts(rowid, title, authors, abstract)
              VALUES (new.id, new.title, new.authors, new.abstract);
            END;
            CREATE TRIGGER IF NOT EXISTS papers_ad AFTER DELETE ON papers BEGIN
              INSERT INTO papers_fts(papers_fts, rowid, title, authors, abstract)
              VALUES('delete', old.id, old.title, old.authors, old.abstract);
            END;
            CREATE TRIGGER IF NOT EXISTS papers_au AFTER UPDATE ON papers BEGIN
              INSERT INTO papers_fts(papers_fts, rowid, title, authors, abstract)
              VALUES('delete', old.id, old.title, old.authors, old.abstract);
              INSERT INTO papers_fts(rowid, title, authors, abstract)
              VALUES (new.id, new.title, new.authors, new.abstract);
            END;
            """
        )
    except sqlite3.OperationalError:
        pass


def completed_detail_urls(connection: sqlite3.Connection) -> set:
    rows = connection.execute(
        "SELECT detail_url FROM papers WHERE detail_url IS NOT NULL AND COALESCE(abstract, '') <> ''"
    ).fetchall()
    return {row[0] for row in rows}


def upsert_paper(connection: sqlite3.Connection, paper: Dict[str, Optional[str]]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    normalized = {
        "title": None,
        "authors": None,
        "abstract": "",
        "detail_url": None,
        "pdf_url": None,
        "supp_url": None,
        "arxiv_url": None,
        "bibtex": None,
        "publication_date": None,
        "conference": None,
        "first_page": None,
        "last_page": None,
        **paper,
        "created_at": now,
        "updated_at": now,
    }
    connection.execute(
        """
        INSERT INTO papers (
            title, authors, abstract, detail_url, pdf_url, supp_url, arxiv_url, bibtex,
            publication_date, conference, first_page, last_page, created_at, updated_at
        )
        VALUES (
            :title, :authors, :abstract, :detail_url, :pdf_url, :supp_url, :arxiv_url, :bibtex,
            :publication_date, :conference, :first_page, :last_page, :created_at, :updated_at
        )
        ON CONFLICT(detail_url) DO UPDATE SET
            title=excluded.title,
            authors=excluded.authors,
            abstract=COALESCE(NULLIF(excluded.abstract, ''), papers.abstract),
            pdf_url=COALESCE(excluded.pdf_url, papers.pdf_url),
            supp_url=excluded.supp_url,
            arxiv_url=excluded.arxiv_url,
            bibtex=COALESCE(NULLIF(excluded.bibtex, ''), papers.bibtex),
            publication_date=COALESCE(excluded.publication_date, papers.publication_date),
            conference=COALESCE(excluded.conference, papers.conference),
            first_page=COALESCE(excluded.first_page, papers.first_page),
            last_page=COALESCE(excluded.last_page, papers.last_page),
            updated_at=excluded.updated_at
        """,
        normalized,
    )


def enrich_one(index_and_paper: Tuple[int, Dict[str, Optional[str]]], delay: float):
    index, paper = index_and_paper
    detail_url = paper.get("detail_url")
    if detail_url:
        detail = parse_detail(fetch_text(detail_url))
        for key, value in detail.items():
            if value:
                paper[key] = value
        if delay:
            time.sleep(delay)
    return index, paper


def enrich_papers(
    papers: Iterable[Dict[str, Optional[str]]], delay: float, limit: Optional[int], workers: int
):
    selected = list(papers)
    if limit:
        selected = selected[:limit]

    if workers <= 1:
        for index, paper in enumerate(selected, start=1):
            yield enrich_one((index, paper), delay)
        return

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(enrich_one, (index, paper), delay): index
            for index, paper in enumerate(selected, start=1)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                yield future.result()
            except Exception as exc:
                failed_paper = selected[index - 1]
                print(f"详情页抓取失败 {index}: {failed_paper.get('detail_url')} -> {exc}")
                yield index, failed_paper


def main() -> None:
    parser = argparse.ArgumentParser(description="抓取 CVPR 2026 OpenAccess 论文信息到 SQLite。")
    parser.add_argument("--url", default=INDEX_URL, help="CVPR OpenAccess 列表页 URL。")
    parser.add_argument("--db", default="data/cvpr2026.sqlite", help="SQLite 数据库路径。")
    parser.add_argument("--delay", type=float, default=0.05, help="详情页请求间隔秒数。")
    parser.add_argument("--limit", type=int, help="只抓取前 N 篇，便于测试。")
    parser.add_argument("--workers", type=int, default=16, help="并发抓取详情页线程数。")
    parser.add_argument("--no-resume", action="store_true", help="不跳过数据库中已抓取摘要的论文。")
    parser.add_argument("--index-only", action="store_true", help="只写入列表页能拿到的元数据，不抓详情页摘要。")
    args = parser.parse_args()

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    index_html = fetch_text(args.url)
    papers = parse_index(index_html)
    print(f"列表页解析到 {len(papers)} 篇论文。")

    with sqlite3.connect(db_path, timeout=60) as connection:
        connection.execute("PRAGMA busy_timeout=60000")
        connection.execute("PRAGMA journal_mode=WAL")
        init_db(connection)
        for paper in papers:
            upsert_paper(connection, paper)
        connection.commit()
        print(f"已预写入列表页元数据 {len(papers)} 篇。")
        if args.index_only:
            print(f"完成：列表页元数据已写入 {db_path}")
            return

        if not args.no_resume:
            completed = completed_detail_urls(connection)
            if completed:
                before = len(papers)
                papers = [paper for paper in papers if paper.get("detail_url") not in completed]
                print(f"断点续跑：跳过已完成 {before - len(papers)} 篇，剩余 {len(papers)} 篇。")
        processed = 0
        for index, paper in enrich_papers(papers, args.delay, args.limit, args.workers):
            upsert_paper(connection, paper)
            processed += 1
            connection.commit()
            if processed % 50 == 0:
                print(f"已写入 {processed} 篇，最近完成序号 {index}...")

    print(f"完成：写入 {processed} 篇论文到 {db_path}")


if __name__ == "__main__":
    main()
