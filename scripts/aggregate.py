#!/usr/bin/env python3
"""Aggregate Qwen-Image-3.5 prompts from curated GitHub repositories.

Zero third-party dependencies (Python 3.9+ standard library only).
Reads sources.json, mirrors source files into collected/, normalizes prompt
entries into data/prompts.json, and regenerates README.md + catalog/*.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "sources.json"
COLLECTED_DIR = ROOT / "collected"
DATA_DIR = ROOT / "data"
CATALOG_DIR = ROOT / "catalog"

TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
API_BASE = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"
SHA_FILE = DATA_DIR / "source-sha.json"
README_INLINE_LIMIT = 450 * 1024  # keep rendered README below GitHub's 500 KiB cutoff

MAX_WORKERS = 3
TIMEOUT = 20
RETRIES = 3

ARGS = argparse.Namespace(offline_cache=False)
SHA_CACHE: dict[str, dict[str, str]] = {}
TREE_CACHE: dict[str, dict[str, str]] = {}


def log(msg: str) -> None:
    print(f"[aggregate] {msg}", flush=True)


def http_get(url: str, *, api: bool = False):
    headers = {
        "User-Agent": "awesome-qwen-image-3.5-prompts-aggregator/1.0",
        "Accept": "application/vnd.github+json" if api else "*/*",
    }
    if api and TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    last_err = None
    for attempt in range(1, RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (403, 429) and api:
                log(f"API rate limited on {url}; retry {attempt}/{RETRIES}")
                time.sleep(2 * attempt)
                continue
            if exc.code == 404:
                raise
            log(f"HTTP {exc.code} on {url}; retry {attempt}/{RETRIES}")
            time.sleep(1.5 * attempt)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            log(f"Request failed ({exc}) on {url}; retry {attempt}/{RETRIES}")
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"Failed to fetch {url}: {last_err}")


def gh_api(path: str):
    return json.loads(http_get(API_BASE + path, api=True))


def write_if_changed(rel_path: str, content: str) -> Path:
    target = COLLECTED_DIR / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.read_text(encoding="utf-8", errors="replace") == content:
        return target
    target.write_text(content, encoding="utf-8")
    return target


def raw_url(src: dict, file_path: str) -> str:
    return f"{RAW_BASE}/{src['owner']}/{src['repo']}/{src['branch']}/{file_path}"


def blob_url(src: dict, file_path: str) -> str:
    return f"https://github.com/{src['owner']}/{src['repo']}/blob/{src['branch']}/{urllib.parse.quote(file_path)}"


def source_home(src: dict) -> str:
    return f"https://github.com/{src['owner']}/{src['repo']}"


def raw_asset_url(src: dict, rel_path: str) -> str:
    rel_path = (rel_path or "").strip()
    if not rel_path:
        return ""
    if rel_path.startswith(("http://", "https://", "data:")):
        return rel_path
    return f"{RAW_BASE}/{src['owner']}/{src['repo']}/{src['branch']}/{rel_path.lstrip('/')}"


def tree_sha_map(src: dict) -> dict[str, str]:
    key = f"{src['owner']}/{src['repo']}@{src['branch']}"
    if key in TREE_CACHE:
        return TREE_CACHE[key]
    try:
        tree = gh_api(
            f"/repos/{src['owner']}/{src['repo']}/git/trees/"
            f"{urllib.parse.quote(src['branch'])}?recursive=1"
        )
        result = {item["path"]: item.get("sha", "") for item in tree.get("tree", []) if item.get("type") == "blob"}
    except Exception as exc:  # noqa: BLE001
        log(f" tree SHA API failed for {key}: {exc}")
        result = {}
    TREE_CACHE[key] = result
    return result


def list_files(src: dict) -> list[tuple[str, str]]:
    prefix = src["path"].rstrip("/")
    suffix = src.get("suffix", "")
    max_files = int(src.get("max_files", 300))
    sha_map = tree_sha_map(src)

    if src.get("recursive", False):
        candidates = [
            p for p, sha in sha_map.items()
            if p.startswith(prefix + "/") and p.endswith(suffix)
        ]
        if not candidates:
            log(f" tree API unavailable for {src['id']}, falling back to contents API")
            contents = gh_api(
                f"/repos/{src['owner']}/{src['repo']}/contents/"
                f"{urllib.parse.quote(prefix)}?ref={urllib.parse.quote(src['branch'])}"
            )
            candidates = [
                item["path"] for item in contents
                if item.get("type") == "file" and item["path"].endswith(suffix)
            ]
    else:
        candidates = [prefix]

    candidates = sorted(candidates)
    if len(candidates) > max_files:
        log(f" {src['id']}: {len(candidates)} files found, capping at {max_files}")
        candidates = candidates[:max_files]
    return [(p, sha_map.get(p, "")) for p in candidates]


def normalize_prompt(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def prompt_hash(text: str) -> str:
    return hashlib.sha256(normalize_prompt(text).encode("utf-8")).hexdigest()[:16]


def make_entry(src: dict, *, title: str, prompt: str, category: str = "",
               language: str = "", author: str = "", original_url: str = "",
               file_path: str = "", image: str = "", extra_tags: list | None = None) -> dict | None:
    prompt = (prompt or "").strip()
    if len(prompt) < 20:
        return None
    title = (title or "").strip() or Path(file_path).stem.replace("-", " ").replace("_", " ").title()
    return {
        "id": f"{src['id']}:{prompt_hash(prompt)}",
        "model": src["model"],
        "kind": src.get("kind", "prompt"),
        "source_id": src["id"],
        "source_repo": f"{src['owner']}/{src['repo']}",
        "source_url": blob_url(src, file_path) if file_path else source_home(src),
        "original_url": original_url or "",
        "title": title,
        "category": (category or "uncategorized").strip(),
        "language": language or "",
        "author": author or "",
        "image": image or "",
        "tags": extra_tags or [],
        "prompt": prompt,
        "prompt_hash": prompt_hash(prompt),
        "also_in": [],
    }


def parse_json_entries(src: dict, text: str, file_path: str) -> list[dict]:
    data = json.loads(text)
    if src["format"] == "api_payload_json":
        payload = data.get("input", data) if isinstance(data, dict) else {}
        images = payload.get("image_urls") or []
        image = images[0] if isinstance(images, list) and images else ""
        entry = make_entry(
            src,
            title=Path(file_path).stem.replace("-", " ").replace("_", " ").title(),
            prompt=payload.get("prompt", ""),
            category="api-example",
            language="en",
            file_path=file_path,
            image=image,
        )
        return [entry] if entry else []
    items = data if isinstance(data, list) else data.get("prompts", [])
    entries = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entries.append(make_entry(
            src,
            title=item.get("title", ""),
            prompt=item.get("prompt", ""),
            category=item.get("category", ""),
            language=item.get("language", ""),
            author=item.get("creator", ""),
            original_url=item.get("post_url", ""),
            file_path=file_path,
            image=raw_asset_url(src, item.get("preview", "")),
            extra_tags=[t for t in (item.get("mode"), item.get("aspect_ratio")) if t],
        ))
    return [e for e in entries if e]


def parse_markdown_entries(src: dict, text: str, file_path: str) -> list[dict]:
    if src["format"] == "quoted_prompts_md":
        entries = []
        image = raw_asset_url(src, "preview.gif")
        for sec in re.split(r"(?=^##\s+)", text, flags=re.M):
            m = re.search(r"^##\s+(.+)$", sec, re.M)
            if not m or "中文" in m.group(1):
                continue
            prompt = "\n".join(re.findall(r"^>\s?(.*)$", sec, re.M)).strip()
            entry = make_entry(
                src,
                title=m.group(1).strip(),
                prompt=prompt,
                category="porcelain-edit",
                language="en",
                file_path=file_path,
                image=image,
            )
            if entry:
                entries.append(entry)
        idx = text.find("## 中文实验")
        if idx >= 0:
            cn_count = 0
            for line in text[idx:].splitlines():
                m = re.match(r"^\d+\.\s+(.+)$", line.strip())
                if m and len(m.group(1).strip()) >= 20 and cn_count < 2:
                    entry = make_entry(
                        src,
                        title=f"中文实验 {cn_count + 1}",
                        prompt=m.group(1).strip(),
                        category="porcelain-edit",
                        language="zh",
                        file_path=file_path,
                        image=image,
                    )
                    if entry:
                        entries.append(entry)
                        cn_count += 1
        return entries
    title = ""
    for line in text.splitlines():
        m = re.match(r"^#\s+(.+?)\s*$", line)
        if m:
            title = m.group(1).strip()
            break

    category = ""
    m = re.search(r"^([^\n#\[\]]+?)\s+·\s+", text, re.M)
    if m:
        category = m.group(1).strip()

    original_url = ""
    author = ""
    m = re.search(r"\[Source post by @?([^\]]+)\]\((https?://[^)]+)\)", text)
    if m:
        author = "@" + m.group(1).strip()
        original_url = m.group(2).strip()

    image = ""
    m = re.search(r'<img\s+[^>]*src=["\']([^"\']+)["\']', text)
    if m:
        img_src = m.group(1)
        # Case markdown lives in cases/ and references ../assets/...
        img_src = re.sub(r"^\.\./", "", img_src)
        image = raw_asset_url(src, img_src)

    prompt = ""
    m = re.search(r"^##\s*Reusable Prompt Template[^\n]*\n+(.+?)(?=\n\[Back to the gallery|\n##\s|\Z)", text, re.S | re.M)
    if m:
        prompt = m.group(1).strip()
    if not prompt:
        blocks = re.findall(r"```[^\n]*\n(.*?)\n```", text, re.S)
        if blocks:
            prompt = blocks[0].strip()

    entry = make_entry(
        src,
        title=title,
        prompt=prompt,
        category=category or "case",
        language="en" if re.search(r"[A-Za-z]{4}", prompt[:200]) else "zh",
        author=author,
        original_url=original_url,
        file_path=file_path,
        image=image,
    )
    return [entry] if entry else []


def fetch_source_files(src: dict) -> list[tuple[str, str]]:
    items = list_files(src)
    rel_root = f"{src['owner']}__{src['repo']}"
    src_shas = SHA_CACHE.setdefault(src["id"], {})
    tasks = []

    def work(item: tuple[str, str]):
        file_path, sha = item
        rel_path = f"{rel_root}/{file_path}"
        cached = COLLECTED_DIR / rel_path
        unchanged = bool(sha) and sha == src_shas.get(file_path) and cached.is_file()
        if unchanged or (ARGS.offline_cache and cached.is_file()):
            return file_path, cached.read_text(encoding="utf-8", errors="replace")
        content = http_get(raw_url(src, file_path))
        write_if_changed(rel_path, content)
        return file_path, content

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(work, item): item[0] for item in items}
        for fut in as_completed(futures):
            p = futures[fut]
            try:
                file_path, content = fut.result()
                tasks.append((file_path, content))
                if items and dict(items).get(p):
                    src_shas[p] = dict(items)[p]
            except Exception as exc:  # noqa: BLE001
                log(f" SKIP {src['id']}:{p} ({exc})")
    tasks.sort(key=lambda x: x[0])
    return tasks


def esc(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ").strip()


def render_showcase(prompts: list[dict], max_bytes: int) -> tuple[list[str], int, int]:
    """Render illustrated prompts inline while staying under GitHub's 500 KiB cutoff."""
    lines = []
    illustrated = 0
    shown = 0
    # Illustrated first, then plain entries, preserving source round-robin diversity.
    ordered = sorted(prompts, key=lambda e: (0 if e.get("image") else 1, e["category"], e["title"].lower()))
    for e in ordered:
        block = [f"#### {shown + 1}. {esc(e['title'])}", ""]
        if e.get("image"):
            block += [f"![{esc(e['title'])}]({e['image']})", ""]
            illustrated += 1
        block += ["````text", e["prompt"], "````", ""]
        proposed = "\n".join(lines + block)
        if shown > 0 and len(proposed.encode("utf-8")) > max_bytes:
            break
        lines.extend(block)
        shown += 1
    return lines, shown, illustrated


def render_readme(meta: dict, sources_status: list[dict], prompts: list[dict]) -> str:
    by_model = meta["by_model"]
    by_category = meta["by_category"]
    with_image = sum(1 for e in prompts if e.get("image"))
    lines = [
        "# Awesome Qwen-Image-3.5 Prompts",
        '<p align="center"><a href="https://linux.do" alt="LINUX DO"><img src="https://img.shields.io/badge/LINUX-DO-FFB003.svg?logo=data:image/svg%2bxml;base64,DQo8c3ZnIHhtbG5zPSJodHRwOi8vd3d3LnczLm9yZy8yMDAwL3N2ZyIgd2lkdGg9IjEwMCIgaGVpZ2h0PSIxMDAiPjxwYXRoIGQ9Ik00Ni44Mi0uMDU1aDYuMjVxMjMuOTY5IDIuMDYyIDM4IDIxLjQyNmM1LjI1OCA3LjY3NiA4LjIxNSAxNi4xNTYgOC44NzUgMjUuNDV2Ni4yNXEtMi4wNjQgMjMuOTY4LTIxLjQzIDM4LTExLjUxMiA3Ljg4NS0yNS40NDUgOC44NzRoLTYuMjVxLTIzLjk3LTIuMDY0LTM4LjAwNC0yMS40M1EuOTcxIDY3LjA1Ni0uMDU0IDUzLjE4di02LjQ3M0MxLjM2MiAzMC43ODEgOC41MDMgMTguMTQ4IDIxLjM3IDguODE3IDI5LjA0NyAzLjU2MiAzNy41MjcuNjA0IDQ2LjgyMS0uMDU2IiBzdHlsZT0ic3Ryb2tlOm5vbmU7ZmlsbC1ydWxlOmV2ZW5vZGQ7ZmlsbDojZWNlY2VjO2ZpbGwtb3BhY2l0eToxIi8+PHBhdGggZD0iTTQ3LjI2NiAyLjk1N3EyMi41My0uNjUgMzcuNzc3IDE1LjczOGE0OS43IDQ5LjcgMCAwIDEgNi44NjcgMTAuMTU3cS00MS45NjQuMjIyLTgzLjkzIDAgOS43NS0xOC42MTYgMzAuMDI0LTI0LjM4N2E2MSA2MSAwIDAgMSA5LjI2Mi0xLjUwOCIgc3R5bGU9InN0cm9rZTpub25lO2ZpbGwtcnVsZTpldmVub2RkO2ZpbGw6IzE5MTkxOTtmaWxsLW9wYWNpdHk6MSIvPjxwYXRoIGQ9Ik03Ljk4IDcwLjkyNmMyNy45NzctLjAzNSA1NS45NTQgMCA4My45My4xMTNRODMuNDI2IDg3LjQ3MyA2Ni4xMyA5NC4wODZxLTE4LjgxIDYuNTQ0LTM2LjgzMi0xLjg5OC0xNC4yMDMtNy4wOS0yMS4zMTctMjEuMjYyIiBzdHlsZT0ic3Ryb2tlOm5vbmU7ZmlsbC1ydWxlOmV2ZW5vZGQ7ZmlsbDojZjlhZjAwO2ZpbGwtb3BhY2l0eToxIi8+PC9zdmc+" alt="LINUX DO Community" height="22" /></a></p>',
        "",
        "",
        "> 自动聚合 GitHub 上精选的 **Qwen-Image-3.5** 提示词与可视化案例，每日同步更新、统一格式、去重索引。",
        "",
        "🔗 **相关站点：** [https://norcanvas.com/](https://norcanvas.com/)",
        "",
        f"🕒 **最近更新：** `{meta['generated_at']}` (UTC) · ⏱️ 每日自动更新（北京时间 06:15）",
        "",
        "## 📊 统计",
        "",
        "| 指标 | 数量 |",
        "| --- | ---: |",
        f"| 提示词总数（去重后） | **{meta['total']}** |",
        f"| 含预览图 | {with_image} |",
        f"| 合并重复条目 | {meta['duplicates_merged']} |",
        f"| 聚合源数量 | {len(sources_status)} |",
        "",
        "## 📚 快速浏览",
        "",
        "- [全量提示词目录（含图片与提示词）](catalog/Qwen-Image-3.5.md)",
        "- [结构化数据 data/prompts.json](data/prompts.json)（便于程序调用）",
        "",
        "## 🖼️ 精选案例：图片 + 提示词",
        "",
    ]
    showcase, shown, illustrated = render_showcase(prompts, README_INLINE_LIMIT)
    lines.append(f"> 下方直显 {shown} 条（其中 {illustrated} 条含预览图）；完整 {meta['total']} 条请进入上方目录。")
    lines.append("")
    lines.extend(showcase)
    lines += [
        "## 🏷️ 热门分类",
        "",
        "| 分类 | 数量 |",
        "| --- | ---: |",
    ]
    for cat, count in Counter(by_category).most_common(20):
        lines.append(f"| `{esc(cat)}` | {count} |")
    lines += [
        "",
        "## ⚙️ 更新机制",
        "",
        "`.github/workflows/daily-update.yml` 每天定时执行 `scripts/aggregate.py`：",
        "1. 按 `sources.json` 拉取上游提示词与案例文件，镜像保存到 `collected/`；",
        "2. 解析为统一结构（标题 / 分类 / 来源 / 作者 / 预览图 / 提示词正文）；",
        "3. 按提示词内容哈希去重，保留优先级更高的来源；",
        "4. 重新生成 `data/*.json`、`catalog/*.md` 与本 `README.md`，有变更则自动提交。",
        "",
        "也可以手动在 Actions 页面点击 **Run workflow** 立即同步。",
        "",
        "## 友链",
        "",
        '- [LINUX DO](https://linux.do/) —— 感谢社区佬友对开源分享的支持与讨论氛围。',
        "- [Nor Canvas 提示词库](https://norcanvas.com/prompts) —— 在线浏览与试用。",
        "",
        "## 📄 版权与署名",
        "",
        "本仓库仅做**索引与整理**，不主张任何提示词的所有权。所有提示词与图片版权归原作者及原仓库所有，",
        "每条记录的源仓库链接与原帖链接完整保留在 `catalog/Qwen-Image-3.5.md` 与 `data/*.json` 中；",
        "请遵守各上游仓库的 License 与署名要求。",
        "本仓库自身的聚合脚本与文档采用 MIT License。",
        "",
    ]
    return "\n".join(lines)


def render_catalog(model: str, entries: list[dict]) -> str:
    groups = defaultdict(list)
    for e in entries:
        groups[e["category"]].append(e)
    with_image = sum(1 for e in entries if e.get("image"))
    lines = [
        f"# {model} 提示词目录",
        "",
        f"> 共 **{len(entries)}** 条（去重后，其中 **{with_image}** 条含预览图）· 按分类排列 · 点击「展开提示词」复制全文",
        "",
    ]
    for cat in sorted(groups, key=lambda c: (-len(groups[c]), c)):
        lines += [f"## {cat} ({len(groups[cat])})", ""]
        for e in sorted(groups[cat], key=lambda x: x["title"].lower()):
            meta = [f"来源：[{e['source_repo']}]({e['source_url']})"]
            if e.get("original_url"):
                meta.append(f"[原帖]({e['original_url']})")
            if e.get("author"):
                meta.append(f"作者：{esc(e['author'])}")
            if e.get("language"):
                meta.append(f"语言：{e['language']}")
            if e.get("also_in"):
                meta.append("另见于：" + ", ".join(e["also_in"]))
            lines += [f"### {e['title']}", ""]
            if e.get("image"):
                alt = esc(e["title"]).replace('"', "&quot;")
                lines += [f'<img src="{e["image"]}" alt="{alt}" width="360" />', ""]
            lines += [
                " · ".join(meta),
                "",
                "<details>",
                "<summary>展开提示词</summary>",
                "",
                "```text",
                e["prompt"],
                "```",
                "",
                "</details>",
                "",
            ]
    return "\n".join(lines)


def main() -> int:
    global ARGS
    parser = argparse.ArgumentParser(description="Aggregate Qwen-Image-3.5 prompts")
    parser.add_argument("--offline-cache", action="store_true",
                        help="Reuse already mirrored files without re-downloading (local debugging only)")
    ARGS = parser.parse_args()

    if SHA_FILE.is_file():
        try:
            SHA_CACHE.update(json.loads(SHA_FILE.read_text(encoding="utf-8")))
        except Exception as exc:  # noqa: BLE001
            log(f"Could not read SHA cache: {exc}")

    config = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    sources = sorted(config["sources"], key=lambda s: (s.get("priority", 99), s["id"]))
    for d in (COLLECTED_DIR, DATA_DIR, CATALOG_DIR):
        d.mkdir(parents=True, exist_ok=True)

    all_entries: list[dict] = []
    sources_status: list[dict] = []

    for src in sources:
        log(f"Fetching {src['id']} ({src['owner']}/{src['repo']}:{src['path']}) ...")
        try:
            files = fetch_source_files(src)
        except Exception as exc:  # noqa: BLE001
            log(f" FAILED to fetch {src['id']}: {exc}")
            sources_status.append({**src, "url": source_home(src), "files": 0, "entries": 0, "status": f"error: {exc}"})
            continue

        entries: list[dict] = []
        for file_path, content in files:
            try:
                if src["format"] in ("freebeatfit_qwen35", "api_payload_json"):
                    entries.extend(parse_json_entries(src, content, file_path))
                elif src["format"] in ("beatapi_qwen35_cases", "quoted_prompts_md"):
                    entries.extend(parse_markdown_entries(src, content, file_path))
            except Exception as exc:  # noqa: BLE001
                log(f" PARSE ERROR {src['id']}:{file_path}: {exc}")
        log(f" -> {len(files)} files, {len(entries)} entries")
        all_entries.extend(entries)
        sources_status.append({
            "id": src["id"], "owner": src["owner"], "repo": src["repo"],
            "model": src["model"], "label": src["label"], "license": src.get("license", ""),
            "url": source_home(src), "files": len(files), "entries": len(entries), "status": "ok",
        })

    unique: dict[str, dict] = {}
    duplicates_merged = 0
    for entry in all_entries:
        key = entry["prompt_hash"]
        if key not in unique:
            unique[key] = entry
        else:
            duplicates_merged += 1
            also = unique[key]["also_in"]
            label = f"{entry['source_repo']} ({entry['source_id']})"
            if label not in also and label != unique[key]["source_repo"]:
                also.append(label)

    prompts = sorted(unique.values(), key=lambda e: (e["category"], e["title"].lower()))
    by_model = Counter(e["model"] for e in prompts)
    by_source = Counter(e["source_id"] for e in prompts)
    by_category = Counter(e["category"] for e in prompts)

    meta = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "total": len(prompts),
        "raw_total": len(all_entries),
        "duplicates_merged": duplicates_merged,
        "by_model": dict(by_model),
        "by_source": dict(by_source),
        "by_category": dict(by_category.most_common()),
        "sources": sources_status,
    }
    (DATA_DIR / "prompts.json").write_text(
        json.dumps({**meta, "prompts": prompts}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (DATA_DIR / "qwen-image-3.5.json").write_text(
        json.dumps({"model": "Qwen-Image-3.5", "generated_at": meta["generated_at"], "total": len(prompts), "prompts": prompts},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (DATA_DIR / "sources-status.json").write_text(
        json.dumps({"generated_at": meta["generated_at"], "sources": sources_status}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if not ARGS.offline_cache:
        SHA_FILE.write_text(json.dumps(SHA_CACHE, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (ROOT / "README.md").write_text(render_readme(meta, sources_status, prompts), encoding="utf-8")
    (CATALOG_DIR / "Qwen-Image-3.5.md").write_text(render_catalog("Qwen-Image-3.5", prompts), encoding="utf-8")

    log(f"DONE: {len(prompts)} unique prompts ({duplicates_merged} duplicates merged)")
    log(f"  with image: {sum(1 for e in prompts if e.get('image'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
