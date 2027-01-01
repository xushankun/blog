#!/usr/bin/env python3
"""Validate the fixed AI daily article format before publishing."""
from pathlib import Path
import re
import sys

path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if not path or not path.is_file():
    print("用法: validate-ai-daily.py <文章.md>")
    raise SystemExit(2)

text = path.read_text(encoding="utf-8")
errors = []
fm_match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
if not fm_match:
    errors.append("缺少合法的 YAML front matter")
else:
    fm = fm_match.group(1)
    expected_keys = ["title", "slug", "description", "date", "author", "draft", "tags", "categories"]
    keys = [m.group(1) for m in re.finditer(r"^([A-Za-z][A-Za-z0-9_]*):", fm, re.M)]
    if keys != expected_keys:
        errors.append(f"YAML 字段或顺序不符：当前 {keys}，应为 {expected_keys}")
    if not re.search(r'^title:\s*["\']?(AI日报 \| \d{4}年\d{1,2}月\d{1,2}日)["\']?\s*$', fm, re.M):
        errors.append("title 必须为 AI日报 | YYYY年M月D日（月份、日期不补零）")
    if not re.search(r'^slug:\s*["\']?ai-daily-\d{4}-\d{2}-\d{2}["\']?\s*$', fm, re.M):
        errors.append("slug 必须为 ai-daily-YYYY-MM-DD")
    if not re.search(r"^author:\s*Xu Shan Kun\s*$", fm, re.M):
        errors.append("author 必须为 Xu Shan Kun")
    if not re.search(r"^draft:\s*false\s*$", fm, re.M):
        errors.append("draft 必须为 false")
    if not re.search(r"^categories:\s*\[AI日报\]\s*$", fm, re.M):
        errors.append("categories 必须为 [AI日报]")

headings = re.findall(r"^### (\d+)\. (.+)$", text, re.M)
numbers = [int(n) for n, _ in headings]
count = len(numbers)
if not 12 <= count <= 15:
    errors.append(f"新闻条数为 {count}，必须为 12—15 条")
if numbers != list(range(1, count + 1)):
    errors.append(f"新闻编号不连续：当前 {numbers}")

summary_count = len(re.findall(r"^(?:<span class=\"ai-summary\">)?摘要：", text, re.M))
source_count = len(re.findall(r"^(?:<span class=\"ai-source\">)?来源：", text, re.M))
link_count = len(re.findall(r"^(?:<span class=\"ai-link\">)?链接：", text, re.M))
if summary_count != count:
    errors.append(f"摘要数量 {summary_count} 与新闻条数 {count} 不一致")
blocks = list(re.finditer(r"^### (\d+)\. .+$", text, re.M))
for i, match in enumerate(blocks, 1):
    end = blocks[i].start() if i < len(blocks) else len(text)
    block = text[match.start():end]
    # 摘要行必须独占一段：紧跟其后若无空行，Goldmark 会把下一行并入同一段落
    if not re.search(r"</span>\n(?:\s*\n|\Z)", block):
        errors.append(f"第 {i} 条摘要行后必须空一行")
    pattern = r"^### \d+\. .+\n(?:<span class=\"ai-source\">)?来源：.+ \| 日期：.+(?:</span>)?\n(?:<span class=\"ai-link\">)?链接：.+(?:</span>)?\n(?:<span class=\"ai-summary\">)?摘要：.+(?:</span>)?$"
    if not re.search(pattern, block, re.M) or "影响分析：" in block:
        errors.append(f"第 {i} 条必须依次为来源与日期、独立链接、独立摘要，且不得包含影响分析")
if source_count != count or link_count != count:
    errors.append(f"来源/链接数量 {source_count}/{link_count} 与新闻条数 {count} 不一致")
body_without_rule_comment = re.sub(r"<!--.*?-->", "", text, flags=re.S)
if "影响分析：" in body_without_rule_comment:
    errors.append("不得包含“影响分析：”；每条只保留摘要")
if "主编点评" in body_without_rule_comment:
    errors.append("不得包含“主编点评”")
for heading in ["## 🔥 今日头条", "## 🧠 模型与技术", "## 📱 产品与应用", "## 🌐 行业与观点"]:
    if not re.search(rf"^{re.escape(heading)}\s*$", text, re.M):
        errors.append(f"缺少“{heading}”栏目")
declared = re.search(r"本期共收录 (\d+) 条新闻。", text)
if not declared:
    errors.append("导语末句必须为“本期共收录 N 条新闻。”")
elif int(declared.group(1)) != count:
    errors.append(f"导语声明 {declared.group(1)} 条，但实际为 {count} 条")
link_lines = re.findall(r"^(?:<span class=\"ai-link\">)?链接：(.+?)(?:</span>)?$", text, re.M)
for i, line in enumerate(link_lines, 1):
    if re.search(r"\[(?:原文|来源|点击查看|链接)\]\(", line):
        errors.append(f"第 {i} 个链接行使用了模糊链接文字；必须显示完整 URL")
    markdown_links = re.findall(r"\[([^\]]+)\]\((https?://[^)]+)\)", line)
    if not markdown_links:
        errors.append(f"第 {i} 个链接行没有合法 Markdown 链接")
    for label, url in markdown_links:
        if label.strip().strip("<>") != url.strip():
            errors.append(f"第 {i} 个链接未显示完整 URL：显示文字为 {label}")
    urls = re.findall(r"https?://[^)\s<>]+", line)
    if len(urls) > 1 and not ("；" in line or ";" in line):
        errors.append(f"第 {i} 个链接行包含多个 URL，但没有使用分号分隔并标明来源")
if not re.search(r"^---\s*\n\s*\*\*往期回顾\*\*\s*\n", text, re.M):
    errors.append("结尾必须依次为 ---、**往期回顾**和两篇往期链接")
if not re.search(r"</span>\n+\s*\n+---\s*\n+\s*\*\*往期回顾\*\*", text):
    errors.append("最后一条摘要与 --- 之间必须空一行，否则 Hugo 会把摘要渲染进目录锚点")
prev_links = re.findall(r"^- \[\d{1,2}月\d{1,2}日 AI日报\]\(https://shankun\.top/\d{4}/\d{2}/\d{2}/ai-daily-\d{4}-\d{2}-\d{2}/\)$", text, re.M)
if len(prev_links) != 2:
    errors.append(f"往期回顾必须有 2 个标准链接，当前为 {len(prev_links)}")
if errors:
    print("AI 日报格式校验失败：")
    for error in errors:
        print(" -", error)
    raise SystemExit(1)
print(f"AI 日报格式校验通过：{count} 条新闻，来源、链接、摘要及往期回顾均符合固定模板。")
