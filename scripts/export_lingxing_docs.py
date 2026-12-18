#!/usr/bin/env python3
"""Export Lingxing's Docsify API documentation into AI-friendly files."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


DEFAULT_BASE_URL = "https://apidoc.lingxing.com"
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "vendor" / "lingxing" / "docs"
USER_AGENT = "LingxingDocsExporter/1.0"
LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
CODE_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
HTML_TAG_RE = re.compile(r"<[^>]+>")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
TYPE_RE = re.compile(r"^\[?([A-Za-z][A-Za-z0-9_<>, |.-]*)\]?$")


@dataclass(frozen=True)
class SidebarEntry:
    title: str
    source_path: str
    breadcrumbs: tuple[str, ...]


def fetch_text(url: str, retries: int = 3, timeout: int = 30) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8-sig")
        except (urllib.error.URLError, TimeoutError, UnicodeDecodeError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(0.5 * (2**attempt))
    raise RuntimeError(f"download failed: {url}: {last_error}")


def normalize_source_path(value: str) -> str:
    path = value.strip().replace("\\", "/")
    path = path.split("#", 1)[0].split("?", 1)[0].lstrip("/")
    while "//" in path:
        path = path.replace("//", "/")
    if not path.lower().endswith((".md", ".html", ".htm")):
        path += ".md"
    return path


def source_url(base_url: str, source_path: str) -> str:
    quoted = urllib.parse.quote(source_path, safe="/:@-._~")
    return f"{base_url.rstrip('/')}/{quoted}"


def public_doc_url(base_url: str, source_path: str) -> str:
    route = source_path
    if route.lower().endswith(".md"):
        route = route[:-3]
    return f"{base_url.rstrip('/')}/#/{route}"


def parse_sidebar(markdown: str) -> list[SidebarEntry]:
    stack: list[tuple[int, str]] = []
    entries: list[SidebarEntry] = []

    for raw_line in markdown.splitlines():
        if not raw_line.strip().startswith("*"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        content = raw_line.strip()[1:].strip()
        link = LINK_RE.fullmatch(content)

        while stack and stack[-1][0] >= indent:
            stack.pop()

        if link:
            title, path = link.groups()
            entries.append(
                SidebarEntry(
                    title=clean_text(title),
                    source_path=normalize_source_path(path),
                    breadcrumbs=tuple(label for _, label in stack),
                )
            )
        elif content:
            stack.append((indent, clean_text(content)))

    deduplicated: dict[str, SidebarEntry] = {}
    for entry in entries:
        deduplicated.setdefault(entry.source_path, entry)
    return list(deduplicated.values())


def clean_text(value: str) -> str:
    value = value.replace("<br/>", "\n").replace("<br />", "\n").replace("<br>", "\n")
    value = MARKDOWN_LINK_RE.sub(r"\1", value)
    value = value.replace("`", "")
    value = HTML_TAG_RE.sub("", value)
    value = html.unescape(value)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\s*\n\s*", "\n", value)
    return value.strip()


def normalize_heading(value: str) -> str:
    value = clean_text(value)
    value = re.sub(r"[*_~#]+", "", value)
    value = value.strip(" \t:：-—")
    return re.sub(r"\s+", "", value).lower()


def split_sections(markdown: str) -> list[dict]:
    sections: list[dict] = []
    current = {"level": 0, "title": "概述", "content": []}

    for line in markdown.splitlines():
        match = HEADING_RE.match(line)
        if match:
            if current["content"] or current["title"] != "概述":
                current["content"] = "\n".join(current["content"]).strip()
                sections.append(current)
            current = {
                "level": len(match.group(1)),
                "title": clean_text(match.group(2)),
                "content": [],
            }
        else:
            current["content"].append(line)

    current["content"] = "\n".join(current["content"]).strip()
    if current["content"] or current["title"] != "概述":
        sections.append(current)
    return sections


def find_sections(
    sections: list[dict],
    names: Iterable[str],
    *,
    prefix: bool = False,
) -> list[dict]:
    normalized_names = {normalize_heading(name) for name in names}
    matches: list[dict] = []
    for section in sections:
        title = normalize_heading(section["title"])
        matched = title in normalized_names
        if prefix and not matched:
            matched = any(title.startswith(name) for name in normalized_names)
        if matched:
            matches.append(section)
    return matches


def find_section(
    sections: list[dict],
    names: Iterable[str],
    *,
    prefix: bool = False,
) -> dict | None:
    matches = find_sections(sections, names, prefix=prefix)
    return matches[0] if matches else None


def split_table_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    cells = re.split(r"(?<!\\)\|", line)
    return [clean_text(cell.replace(r"\|", "|")) for cell in cells]


def is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in cells)


def parse_first_table(text: str) -> list[dict]:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if "|" not in line:
            continue
        header = split_table_row(line)
        if index + 1 >= len(lines):
            continue
        separator = split_table_row(lines[index + 1])
        if len(header) < 2 or len(separator) != len(header) or not is_separator_row(separator):
            continue

        rows: list[dict] = []
        for row_line in lines[index + 2 :]:
            if "|" not in row_line:
                break
            cells = split_table_row(row_line)
            if len(cells) < len(header):
                cells.extend([""] * (len(header) - len(cells)))
            if len(cells) > len(header):
                cells = cells[: len(header) - 1] + [" | ".join(cells[len(header) - 1 :])]
            rows.append(dict(zip(header, cells)))
        return rows
    return []


def normalize_field_rows(rows: list[dict], section_title: str = "") -> list[dict]:
    result: list[dict] = []
    for row in rows:
        values = list(row.values())
        if not values or not values[0]:
            continue
        item = {
            "name": values[0] if len(values) > 0 else "",
            "description": values[1] if len(values) > 1 else "",
            "required": values[2] if len(values) > 2 else "",
            "type": values[3] if len(values) > 3 else "",
            "example": values[4] if len(values) > 4 else "",
        }
        type_match = TYPE_RE.match(item["type"].strip())
        if type_match:
            item["type"] = type_match.group(1)
        if section_title:
            item["section"] = section_title
        result.append(item)
    return result


def extract_code_blocks(section: dict | None) -> list[str]:
    if not section:
        return []
    return [block.strip() for block in CODE_BLOCK_RE.findall(section["content"]) if block.strip()]


def extract_description(sections: list[dict]) -> str:
    if not sections:
        return ""
    parts: list[str] = []
    for section in sections:
        if section["level"] >= 2:
            break
        content = CODE_BLOCK_RE.sub("", section["content"])
        content = re.sub(r"^\s*\|.*\|\s*$", "", content, flags=re.MULTILINE)
        content = clean_text(content)
        if content:
            parts.append(content)
    return "\n".join(parts).strip()


def extract_interface_info(sections: list[dict], markdown: str) -> dict:
    info_section = find_section(sections, ("接口信息", "接口说明", "接口地址"))
    result = {
        "api_path": "",
        "protocol": "",
        "method": "",
        "method_raw": "",
        "rate_limit": "",
    }

    candidate_sections = ([info_section] if info_section else []) + [
        section for section in sections if section is not info_section
    ]
    for section in candidate_sections:
        rows = parse_first_table(section["content"])
        if not rows:
            continue
        row = rows[0]
        normalized_headers = {re.sub(r"\s+", "", key).lower() for key in row}
        if not any("apipath" in header or header in {"请求地址", "接口地址", "url"} for header in normalized_headers):
            continue
        for key, value in row.items():
            normalized = re.sub(r"\s+", "", key).lower()
            if "apipath" in normalized or normalized in {"请求地址", "接口地址", "url"}:
                result["api_path"] = value
            elif "协议" in normalized:
                result["protocol"] = value
            elif "请求方式" in normalized or normalized in {"method", "请求方法"}:
                raw_method = value.upper().strip()
                result["method_raw"] = raw_method
                method_match = re.search(r"\b(GET|POST|PUT|DELETE|PATCH)\b", raw_method)
                result["method"] = method_match.group(1) if method_match else raw_method
            elif "令牌桶" in normalized or "限流" in normalized:
                result["rate_limit"] = value
        break

    if not result["api_path"]:
        candidates = re.findall(r"`(\/(?:api|erp|bd|pb|data|openapi)[^`\s]*)`", markdown)
        if candidates:
            result["api_path"] = candidates[0]
    if not result["method"]:
        method_match = re.search(
            r"\b(GET|POST|PUT|DELETE|PATCH)\b",
            info_section["content"] if info_section else "",
        )
        if method_match:
            result["method"] = method_match.group(1)
            result["method_raw"] = result["method"]
    return result


def parse_document(entry: SidebarEntry, markdown: str, base_url: str) -> dict:
    sections = split_sections(markdown)
    title_section = next((section for section in sections if section["level"] == 1), None)
    title = title_section["title"] if title_section else entry.title

    info = extract_interface_info(sections, markdown)
    request_sections = find_sections(
        sections,
        ("请求参数", "请求参数说明", "请求body参数", "body参数", "入参说明"),
        prefix=True,
    )
    response_sections = find_sections(
        sections,
        ("返回结果", "响应参数", "返回参数", "响应结果", "出参说明"),
        prefix=True,
    )
    request_example_section = find_section(
        sections,
        ("请求curl示例", "请求示例", "curl示例", "请求示例代码"),
        prefix=True,
    )
    response_example_section = find_section(
        sections,
        ("返回成功示例", "成功示例", "返回示例", "响应示例"),
        prefix=True,
    )

    request_examples = extract_code_blocks(request_example_section)
    response_examples = extract_code_blocks(response_example_section)
    request_parameters = [
        field
        for section in request_sections
        for field in normalize_field_rows(
            parse_first_table(section["content"]),
            section["title"],
        )
    ]
    response_fields = [
        field
        for section in response_sections
        for field in normalize_field_rows(
            parse_first_table(section["content"]),
            section["title"],
        )
    ]

    if not request_examples:
        request_examples = [
            block
            for block in CODE_BLOCK_RE.findall(markdown)
            if "curl " in block.lower()
        ][:1]

    document_id = hashlib.sha1(entry.source_path.encode("utf-8")).hexdigest()[:16]
    is_api = bool(info["api_path"] and info["method"])
    return {
        "id": document_id,
        "title": title,
        "sidebar_title": entry.title,
        "breadcrumbs": list(entry.breadcrumbs),
        "business_domain": entry.breadcrumbs[0] if entry.breadcrumbs else "其他",
        "is_api": is_api,
        **info,
        "description": extract_description(sections),
        "request_parameters": request_parameters,
        "response_fields": response_fields,
        "request_examples": request_examples,
        "response_examples": response_examples,
        "headings": [
            {"level": section["level"], "title": section["title"]}
            for section in sections
            if section["level"]
        ],
        "sections": sections,
        "source_path": entry.source_path,
        "source_url": public_doc_url(base_url, entry.source_path),
        "raw_markdown_path": f"raw/{entry.source_path}",
    }


def batched(items: list[dict], size: int) -> Iterable[list[dict]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def text_chunks(value: str, max_chars: int = 6000) -> Iterable[str]:
    value = value.strip()
    while value:
        if len(value) <= max_chars:
            yield value
            break
        split_at = value.rfind("\n", 0, max_chars)
        if split_at < max_chars // 2:
            split_at = max_chars
        yield value[:split_at].strip()
        value = value[split_at:].strip()


def build_chunks(document: dict) -> list[dict]:
    chunks: list[dict] = []
    common = {
        "document_id": document["id"],
        "title": document["title"],
        "business_domain": document["business_domain"],
        "breadcrumbs": document["breadcrumbs"],
        "api_path": document["api_path"],
        "method": document["method"],
        "source_url": document["source_url"],
    }

    overview_lines = [
        f"标题: {document['title']}",
        f"业务域: {' > '.join(document['breadcrumbs']) or document['business_domain']}",
    ]
    if document["is_api"]:
        overview_lines.extend(
            [
                f"接口: {document['method']} {document['api_path']}",
                f"协议: {document['protocol']}",
                f"令牌桶容量: {document['rate_limit']}",
            ]
        )
    if document["description"]:
        overview_lines.append(f"说明: {document['description']}")
    chunks.append({**common, "chunk_type": "overview", "chunk_index": 0, "text": "\n".join(overview_lines)})

    for kind, fields in (
        ("request_parameters", document["request_parameters"]),
        ("response_fields", document["response_fields"]),
    ):
        for index, batch in enumerate(batched(fields, 25)):
            lines = [f"{item['name']} | {item['type']} | 必填:{item['required']} | {item['description']} | 示例:{item['example']}" for item in batch]
            chunks.append({**common, "chunk_type": kind, "chunk_index": index, "text": "\n".join(lines)})

    for section in document["sections"]:
        if section["title"] in {
            "请求参数",
            "请求参数说明",
            "返回结果",
            "响应参数",
            "返回参数",
        }:
            continue
        for index, content in enumerate(text_chunks(section["content"])):
            if not clean_text(content):
                continue
            chunks.append(
                {
                    **common,
                    "chunk_type": "section",
                    "section_title": section["title"],
                    "chunk_index": index,
                    "text": f"{section['title']}\n{content}",
                }
            )
    return chunks


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_jsonl(path: Path, values: Iterable[dict]) -> None:
    with path.open("w", encoding="utf-8") as file:
        for value in values:
            file.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")


def write_catalog_markdown(path: Path, documents: list[dict]) -> None:
    api_documents = [document for document in documents if document["is_api"]]
    lines = [
        "# 领星 OpenAPI 接口目录",
        "",
        f"- 文档总数：{len(documents)}",
        f"- 已识别 API：{len(api_documents)}",
        "",
        "| 业务域 | 接口名称 | 方法 | API Path |",
        "| --- | --- | --- | --- |",
    ]
    for document in api_documents:
        lines.append(
            f"| {document['business_domain']} | {document['title']} | "
            f"{document['method']} | `{document['api_path']}` |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def download_one(
    entry: SidebarEntry,
    base_url: str,
    cache_dir: Path,
    refresh: bool,
) -> tuple[SidebarEntry, str, str | None]:
    cache_path = cache_dir / entry.source_path
    if cache_path.exists() and not refresh:
        return entry, cache_path.read_text(encoding="utf-8"), None

    try:
        markdown = fetch_text(source_url(base_url, entry.source_path))
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(markdown, encoding="utf-8")
        return entry, markdown, None
    except Exception as exc:
        return entry, "", str(exc)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--refresh", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir = args.output_dir.resolve()
    raw_dir = output_dir / "raw"
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    sidebar_path = output_dir / "_sidebar.md"
    if sidebar_path.exists() and not args.refresh:
        sidebar = sidebar_path.read_text(encoding="utf-8")
    else:
        sidebar = fetch_text(f"{args.base_url.rstrip('/')}/_sidebar.md")
    entries = parse_sidebar(sidebar)
    sidebar_path.write_text(sidebar, encoding="utf-8")
    print(f"Discovered {len(entries)} documentation pages.")

    results: list[tuple[SidebarEntry, str, str | None]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = [
            executor.submit(download_one, entry, args.base_url, raw_dir, args.refresh)
            for entry in entries
        ]
        for index, future in enumerate(concurrent.futures.as_completed(futures), 1):
            results.append(future.result())
            if index % 50 == 0 or index == len(futures):
                print(f"Downloaded {index}/{len(futures)} pages.")

    result_by_path = {entry.source_path: (entry, markdown, error) for entry, markdown, error in results}
    documents: list[dict] = []
    failures: list[dict] = []
    for entry in entries:
        _, markdown, error = result_by_path[entry.source_path]
        if error:
            failures.append(
                {
                    "title": entry.title,
                    "source_path": entry.source_path,
                    "source_url": source_url(args.base_url, entry.source_path),
                    "error": error,
                }
            )
            continue
        documents.append(parse_document(entry, markdown, args.base_url))

    api_documents = [document for document in documents if document["is_api"]]
    chunks = [chunk for document in documents for chunk in build_chunks(document)]
    generated_at = datetime.now(timezone.utc).isoformat()
    domains: dict[str, int] = {}
    for document in api_documents:
        domains[document["business_domain"]] = domains.get(document["business_domain"], 0) + 1

    catalog = {
        "schema_version": 1,
        "source": args.base_url,
        "generated_at": generated_at,
        "document_count": len(documents),
        "api_count": len(api_documents),
        "chunk_count": len(chunks),
        "failure_count": len(failures),
        "business_domains": dict(sorted(domains.items())),
        "files": {
            "all_documents": "documents.jsonl",
            "api_interfaces": "interfaces.jsonl",
            "rag_chunks": "chunks.jsonl",
            "failures": "failures.json",
            "human_index": "CATALOG.md",
            "raw_markdown": "raw/",
        },
    }

    write_json(output_dir / "catalog.json", catalog)
    write_jsonl(output_dir / "documents.jsonl", documents)
    write_jsonl(output_dir / "interfaces.jsonl", api_documents)
    write_jsonl(output_dir / "chunks.jsonl", chunks)
    write_json(output_dir / "failures.json", failures)
    write_catalog_markdown(output_dir / "CATALOG.md", documents)

    print(
        f"Exported {len(documents)} documents, {len(api_documents)} APIs, "
        f"{len(chunks)} chunks, {len(failures)} failures."
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
