# CVPR 2026 OpenAccess 本地镜像工具

本项目包含三个脚本：

- `scripts/scrape_cvpr2026.py`：抓取 CVPR 2026 OpenAccess 页面，生成 SQLite 数据库。
- `scripts/download_pdfs.py`：根据数据库中的 PDF 链接批量下载论文 PDF。
- `scripts/translate_abstracts.py`：调用本地 OpenAI 兼容翻译 API，将英文摘要翻译为中文。
- `scripts/web_server.py`：启动本地 Web 服务，采用 `web/index.html` 静态前端 + JSON API，支持浏览、检索、统计、查看论文详情和直接打开 PDF。
- `StartWeb.bat`：Windows 双击启动 Web 服务，默认自动打开浏览器。

## 快速开始

```powershell
python scripts/scrape_cvpr2026.py --db data/cvpr2026.sqlite
python scripts/download_pdfs.py --db data/cvpr2026.sqlite --out pdfs
python scripts/translate_abstracts.py --db data/cvpr2026.sqlite --api-base http://10.10.70.124:8082 --workers 2
python scripts/web_server.py --db data/cvpr2026.sqlite --pdf-dir pdfs --host 127.0.0.1 --port 8000
```

打开：`http://127.0.0.1:8000`

也可以直接双击：

```powershell
StartWeb.bat
```

## 说明

- 数据库表：`papers`，包含标题、作者、摘要、详情页、PDF、补充材料、arXiv、BibTeX、本地 PDF 路径等字段。
- 中文摘要字段：`abstract_zh`，由 `scripts/translate_abstracts.py` 写入；Web 页面会优先展示中文摘要。
- 搜索使用 SQLite FTS5；如果当前 Python/SQLite 不支持 FTS5，会自动退化为 `LIKE` 检索。
- 下载脚本支持断点跳过已存在文件，可用 `--limit` 先试跑少量论文。
- Web API：`/api/papers`、`/api/paper?id=1`、`/api/stats`；本地 PDF 通过 `/pdfs/...` 或 `/pdf/{id}` 访问。
