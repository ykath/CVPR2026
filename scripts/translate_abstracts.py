import argparse
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Dict, Iterable, Optional, Tuple
from urllib.request import Request, urlopen


DEFAULT_API_BASE = "http://10.10.70.124:8082"
USER_AGENT = "CVPR2026AbstractTranslator/1.0"


def post_json(url: str, payload: Dict, timeout: int) -> Dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def get_default_model(api_base: str, timeout: int) -> str:
    request = Request(f"{api_base.rstrip('/')}/v1/models", headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8", errors="replace"))
    models = data.get("data") or data.get("models") or []
    if not models:
        raise RuntimeError("翻译服务没有返回可用模型。")
    first = models[0]
    return first.get("id") or first.get("model") or first.get("name")


def init_db(connection: sqlite3.Connection) -> None:
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(papers)").fetchall()
    }
    if "abstract_zh" not in columns:
        connection.execute("ALTER TABLE papers ADD COLUMN abstract_zh TEXT")
    if "abstract_zh_updated_at" not in columns:
        connection.execute("ALTER TABLE papers ADD COLUMN abstract_zh_updated_at TEXT")
    connection.commit()


def iter_pending(
    connection: sqlite3.Connection, limit: Optional[int], overwrite: bool
) -> Iterable[sqlite3.Row]:
    where = "COALESCE(abstract, '') <> ''"
    if not overwrite:
        where += " AND COALESCE(abstract_zh, '') = ''"
    query = f"SELECT id, title, abstract FROM papers WHERE {where} ORDER BY id"
    if limit:
        query += f" LIMIT {int(limit)}"
    yield from connection.execute(query)


def translate_text(
    api_base: str, model: str, abstract: str, timeout: int, retries: int
) -> str:
    prompt = (
        "请将下面的 CVPR 论文英文摘要翻译成简体中文。"
        "要求：忠实准确，保留技术术语，保留英文缩写，不要添加解释，不要输出原文。\n\n"
        f"{abstract}"
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你是专业的计算机视觉论文摘要翻译助手。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
    }

    last_error = None
    for attempt in range(1, retries + 1):
        try:
            data = post_json(f"{api_base.rstrip('/')}/v1/chat/completions", payload, timeout)
            content = data["choices"][0]["message"]["content"].strip()
            if content:
                return content
        except Exception as exc:
            last_error = exc
            time.sleep(min(attempt * 2, 10))
    raise RuntimeError("翻译失败") from last_error


def translate_one(args: Tuple[sqlite3.Row, str, str, int, int]) -> Tuple[int, str]:
    row, api_base, model, timeout, retries = args
    translated = translate_text(api_base, model, row["abstract"], timeout, retries)
    return row["id"], translated


def update_translation(connection: sqlite3.Connection, paper_id: int, abstract_zh: str) -> None:
    connection.execute(
        """
        UPDATE papers
        SET abstract_zh=?, abstract_zh_updated_at=?
        WHERE id=?
        """,
        (abstract_zh, datetime.now(timezone.utc).isoformat(), paper_id),
    )
    connection.commit()


def main() -> None:
    parser = argparse.ArgumentParser(description="调用本地 API 翻译 CVPR 2026 英文摘要。")
    parser.add_argument("--db", default="data/cvpr2026.sqlite", help="SQLite 数据库路径。")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="OpenAI 兼容 API 根地址。")
    parser.add_argument("--model", help="模型名；默认自动取 /v1/models 第一个模型。")
    parser.add_argument("--limit", type=int, help="只翻译前 N 条，便于测试。")
    parser.add_argument("--workers", type=int, default=2, help="并发翻译线程数。")
    parser.add_argument("--timeout", type=int, default=180, help="单次请求超时秒数。")
    parser.add_argument("--retries", type=int, default=3, help="单条摘要失败重试次数。")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已有中文摘要。")
    args = parser.parse_args()

    api_base = args.api_base.rstrip("/")
    model = args.model or get_default_model(api_base, args.timeout)
    print(f"使用模型：{model}", flush=True)

    with sqlite3.connect(args.db, timeout=60) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=60000")
        connection.execute("PRAGMA journal_mode=WAL")
        init_db(connection)
        rows = list(iter_pending(connection, args.limit, args.overwrite))
        print(f"待翻译摘要：{len(rows)}", flush=True)

    if not rows:
        return

    completed = 0
    failed = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {
            executor.submit(
                translate_one, (row, api_base, model, args.timeout, args.retries)
            ): row
            for row in rows
        }
        with sqlite3.connect(args.db, timeout=60) as write_connection:
            write_connection.execute("PRAGMA busy_timeout=60000")
            write_connection.execute("PRAGMA journal_mode=WAL")
            for future in as_completed(futures):
                row = futures[future]
                try:
                    paper_id, abstract_zh = future.result()
                    update_translation(write_connection, paper_id, abstract_zh)
                    completed += 1
                    if completed % 20 == 0:
                        print(f"已翻译 {completed}/{len(rows)} 篇", flush=True)
                except Exception as exc:
                    failed += 1
                    print(f"翻译失败 {row['id']}: {row['title']} -> {exc}", flush=True)

    print(f"完成：成功 {completed}，失败 {failed}", flush=True)


if __name__ == "__main__":
    main()
