import argparse
import json
import mimetypes
import sqlite3
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse


ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"


def connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def rows_to_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    return [dict(row) for row in cursor.fetchall()]


def has_column(connection: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in connection.execute(f"PRAGMA table_info({table})"))


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def get_stats(connection: sqlite3.Connection) -> dict[str, int]:
    has_abstract_zh = has_column(connection, "papers", "abstract_zh")
    translated_sql = (
        "SUM(CASE WHEN COALESCE(abstract_zh, '') <> '' THEN 1 ELSE 0 END)"
        if has_abstract_zh
        else "0"
    )
    row = connection.execute(
        f"""
        SELECT
          COUNT(*) AS papers,
          SUM(CASE WHEN COALESCE(pdf_url, '') <> '' THEN 1 ELSE 0 END) AS pdf_urls,
          SUM(CASE WHEN COALESCE(local_pdf_path, '') <> '' THEN 1 ELSE 0 END) AS downloaded,
          SUM(CASE WHEN COALESCE(abstract, '') <> '' THEN 1 ELSE 0 END) AS abstracts,
          SUM(CASE WHEN COALESCE(supp_url, '') <> '' THEN 1 ELSE 0 END) AS supplemental,
          {translated_sql} AS translated
        FROM papers
        """
    ).fetchone()
    return {key: int(row[key] or 0) for key in row.keys()}


class Handler(BaseHTTPRequestHandler):
    db_path: Path
    pdf_dir: Path

    def send_json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, inline: bool = False) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(path.stat().st_size))
        if inline:
            self.send_header("Content-Disposition", f'inline; filename="{path.name}"')
        self.end_headers()
        with path.open("rb") as file:
            while chunk := file.read(1024 * 256):
                self.wfile.write(chunk)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            self.handle_api(parsed.path, parse_qs(parsed.query))
            return
        if parsed.path.startswith("/pdfs/"):
            self.serve_static_pdf(parsed.path)
            return
        if parsed.path.startswith("/pdf/"):
            self.serve_pdf_by_id(parsed.path)
            return

        target = WEB_DIR / ("index.html" if parsed.path in ("/", "/index.html") else parsed.path.lstrip("/"))
        try:
            resolved = target.resolve()
            if WEB_DIR.resolve() != resolved and WEB_DIR.resolve() not in resolved.parents:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_file(resolved)

    def handle_api(self, path: str, query: dict[str, list[str]]) -> None:
        if not self.db_path.exists():
            self.send_json({"error": f"Database not found: {self.db_path}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        with connect(self.db_path) as connection:
            if path == "/api/papers":
                self.api_papers(connection, query)
                return
            if path == "/api/paper":
                self.api_paper(connection, query)
                return
            if path == "/api/stats":
                self.api_stats(connection)
                return
        self.send_json({"error": "unknown endpoint"}, HTTPStatus.NOT_FOUND)

    def api_papers(self, connection: sqlite3.Connection, query: dict[str, list[str]]) -> None:
        q = query.get("q", [""])[0].strip()
        keywords = list(dict.fromkeys(q.split()))
        local_only = query.get("local", [""])[0].strip() == "1"
        limit = min(max(int(query.get("limit", ["30"])[0] or 30), 1), 200)
        offset = max(int(query.get("offset", ["0"])[0] or 0), 0)
        has_abstract_zh = has_column(connection, "papers", "abstract_zh")

        clauses: list[str] = []
        params: list[Any] = []
        for keyword in keywords:
            like = f"%{keyword}%"
            zh_clause = " OR abstract_zh LIKE ?" if has_abstract_zh else ""
            clauses.append(f"(title LIKE ? OR authors LIKE ? OR abstract LIKE ?{zh_clause})")
            params.extend([like, like, like])
            if has_abstract_zh:
                params.append(like)
        if local_only:
            clauses.append("COALESCE(local_pdf_path, '') <> ''")
        where = "WHERE " + " AND ".join(clauses) if clauses else ""

        total = connection.execute(f"SELECT COUNT(*) FROM papers {where}", params).fetchone()[0]
        rows = rows_to_dicts(
            connection.execute(
                f"""
                SELECT
                  id, title, authors, abstract,
                  {"abstract_zh," if has_abstract_zh else "'' AS abstract_zh,"}
                  pdf_url, detail_url, supp_url, arxiv_url, local_pdf_path,
                  publication_date, conference, first_page, last_page
                FROM papers {where}
                ORDER BY id
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            )
        )
        self.send_json({"total": total, "rows": rows, "stats": get_stats(connection)})

    def api_paper(self, connection: sqlite3.Connection, query: dict[str, list[str]]) -> None:
        paper_id = query.get("id", [""])[0]
        if not paper_id.isdigit():
            self.send_json({"error": "invalid id"}, HTTPStatus.BAD_REQUEST)
            return
        row = connection.execute("SELECT * FROM papers WHERE id=?", (int(paper_id),)).fetchone()
        self.send_json(row_to_dict(row) if row else {"error": "not found"}, HTTPStatus.OK if row else HTTPStatus.NOT_FOUND)

    def api_stats(self, connection: sqlite3.Connection) -> None:
        top_words = rows_to_dicts(
            connection.execute(
                """
                WITH RECURSIVE words(word, rest) AS (
                  SELECT '', lower(group_concat(title, ' ')) || ' ' FROM papers
                  UNION ALL
                  SELECT substr(rest, 0, instr(rest, ' ')), substr(rest, instr(rest, ' ') + 1)
                  FROM words WHERE rest <> ''
                )
                SELECT trim(word, '.,:;!?()[]{}"''') AS word, COUNT(*) AS count
                FROM words
                WHERE length(trim(word, '.,:;!?()[]{}"''')) > 4
                  AND word NOT IN ('using','based','model','models','image','images','learning','framework','vision','language')
                GROUP BY trim(word, '.,:;!?()[]{}"''')
                ORDER BY count DESC
                LIMIT 40
                """
            )
        )
        self.send_json({"totals": get_stats(connection), "topWords": top_words})

    def serve_static_pdf(self, request_path: str) -> None:
        local = (ROOT / unquote(request_path.lstrip("/"))).resolve()
        pdf_root = self.pdf_dir.resolve()
        if pdf_root != local and pdf_root not in local.parents:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        self.send_file(local, inline=True)

    def serve_pdf_by_id(self, request_path: str) -> None:
        paper_id = request_path.rstrip("/").split("/")[-1]
        if not paper_id.isdigit():
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        with connect(self.db_path) as connection:
            row = connection.execute("SELECT local_pdf_path FROM papers WHERE id=?", (int(paper_id),)).fetchone()
        if not row or not row["local_pdf_path"]:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        path = Path(row["local_pdf_path"])
        if not path.is_absolute():
            path = ROOT / path
        self.send_file(path.resolve(), inline=True)

    def log_message(self, format: str, *args: Any) -> None:
        print(f"{self.address_string()} - {format % args}")


def main() -> None:
    parser = argparse.ArgumentParser(description="启动 CVPR 2026 SQLite 本地检索 Web 服务。")
    parser.add_argument("--db", default="data/cvpr2026.sqlite", help="SQLite 数据库路径。")
    parser.add_argument("--pdf-dir", default="pdfs", help="PDF 保存目录。")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址。")
    parser.add_argument("--port", default=8000, type=int, help="监听端口。")
    parser.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器。")
    args = parser.parse_args()

    Handler.db_path = Path(args.db).resolve()
    Handler.pdf_dir = Path(args.pdf_dir).resolve()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"CVPR 2026 browser running at {url}")
    print(f"Database: {Handler.db_path}")
    print(f"PDF directory: {Handler.pdf_dir}")
    if not args.no_open:
        webbrowser.open(url)
    server.serve_forever()


if __name__ == "__main__":
    main()
