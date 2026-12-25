#!/usr/bin/env python3
"""AI Coding 固定模板的可移植格式校验器。"""
from pathlib import Path
import re
import sys

path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if not path or not path.is_file():
    print("用法: validate-ai-coding.py <文章.md>")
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
    if not re.search(r'^title:\s*["\']?(AI Coding 精选 \| \d{4}年\d{1,2}月\d{1,2}日)["\']?\s*$', fm, re.M):
        errors.append("title 必须为 AI Coding 精选 | YYYY年M月D日（月份、日期不补零）")
    if not re.search(r'^slug:\s*["\']?ai-coding-\d{4}-\d{2}-\d{2}["\']?\s*$', fm, re.M):
        errors.append("slug 必须为 ai-coding-YYYY-MM-DD")
    if not re.search(r"^author:\s*Xu Shan Kun\s*$", fm, re.M):
        errors.append("author 必须为 Xu Shan Kun")
    if not re.search(r"^draft:\s*false\s*$", fm, re.M):
        errors.append("draft 必须为 false")
    if not re.search(r"^categories:\s*\[AI Coding\]\s*$", fm, re.M):
        errors.append("categories 必须为 [AI Coding]")

headings = re.findall(r"^### (\d+)\. (.+)$", text, re.M)
numbers = [int(n) for n, _ in headings]
count = len(numbers)
if not 8 <= count <= 10:
    errors.append(f"精选条数为 {count}，必须为 8—10 条")
if numbers != list(range(1, count + 1)):
    errors.append(f"精选编号不连续：当前 {numbers}")
declared = re.search(r"本期共收录 (\d+) 条精选。", text)
if not declared:
    errors.append("导语末句必须为“本期共收录 N 条精选。”")
elif int(declared.group(1)) != count:
    errors.append(f"导语声明 {declared.group(1)} 条，但实际为 {count} 条")

blocks = list(re.finditer(r"^### (\d+)\. .+$", text, re.M))
for i, match in enumerate(blocks, 1):
    end = blocks[i].start() if i < len(blocks) else len(text)
    block = text[match.start():end]
    patterns = {
        "类型、来源与日期": r"^(?:<span class=\"ai-coding-meta\">)?类型：.+ \| 来源：.+ \| 日期：.+(?:</span>)?$",
        "完整链接": r"^(?:<span class=\"ai-link\">)?链接：.+https?://.+(?:</span>)?$",
        "核心亮点": r"^(?:<span class=\"ai-coding-summary\">)?核心亮点：.+(?:</span>)?$",
        "适用场景": r"^(?:<span class=\"ai-coding-summary\">)?适用场景：.+(?:</span>)?$",
    }
    for label, pattern in patterns.items():
        if not re.search(pattern, block, re.M):
            errors.append(f"第 {i} 条缺少或格式不正确：{label}")

# The fixed rules live in an HTML comment and may name forbidden headings.
body_without_rule_comment = re.sub(r"<!--.*?-->", "", text, flags=re.S)
if "影响分析：" in body_without_rule_comment:
    errors.append("不得包含“影响分析：”")
if "主编点评" in body_without_rule_comment:
    errors.append("不得包含“主编点评”")
if not re.search(r"^## .*趋势观察\s*$", text, re.M):
    errors.append("缺少“趋势观察”栏目")
if not re.search(r"^## .*Prompt 技巧", text, re.M):
    errors.append("缺少“Prompt 技巧”栏目")
if not re.search(r"^---\s*\n\s*\*\*往期回顾\*\*\s*\n", text, re.M):
    errors.append("结尾必须依次为 ---、**往期回顾**和两篇往期链接")
prev_links = re.findall(r"^- \[AI Coding 精选 \| \d{4}年\d{1,2}月\d{1,2}日\]\(https://shankun\.top/\d{4}/\d{2}/\d{2}/ai-coding-\d{4}-\d{2}-\d{2}/\)$", text, re.M)
if len(prev_links) != 2:
    errors.append(f"往期回顾必须有 2 个标准链接，当前为 {len(prev_links)}")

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

if errors:
    print("AI Coding 格式校验失败：")
    for error in errors:
        print(" -", error)
    raise SystemExit(1)
print(f"AI Coding 格式校验通过：{count} 条精选，字段、栏目、完整链接及往期回顾均符合固定模板。")
