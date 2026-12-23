#!/usr/bin/env python3
"""发布事实、重复检查与线上验收。用法见 --help。"""
import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

BASE = "https://shankun.top"


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = {}
        self.stylesheets = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        key = ".".join([tag] + classes) if classes else tag
        self.tags[key] = self.tags.get(key, 0) + 1
        if tag == "link" and "stylesheet" in attrs.get("rel", "").split() and attrs.get("href"):
            self.stylesheets.append(attrs["href"])

    def handle_data(self, data):
        self.text.append(data)


def fetch(url, timeout=25):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 blog-publish-verifier/1.0"})
    try:
        with urlopen(req, timeout=timeout) as response:
            return response.status, response.geturl(), response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        return exc.code, exc.geturl(), exc.read().decode("utf-8", "replace")


def article_info(path, kind):
    text = path.read_text(encoding="utf-8")
    slug_match = re.search(r"^slug:\s*[\"']?([^\"'\n]+)", text, re.M)
    if not slug_match:
        raise ValueError("文章缺少 slug")
    slug = slug_match.group(1).strip()
    match = re.fullmatch(r"(ai-daily|ai-coding)-(\d{4}-\d{2}-\d{2})", slug)
    if not match or match.group(1) != kind:
        raise ValueError(f"slug {slug!r} 与类型 {kind!r} 不符")
    date = match.group(2)
    year, month, day = date.split("-")
    url = f"{BASE}/{year}/{month}/{day}/{slug}/"
    headings = re.findall(r"^### \d+\. (.+)$", text, re.M)
    links = re.findall(r"\[([^\]]+)\]\((https?://[^)]+)\)", text)
    article_links = [url for _, url in links if BASE not in url]
    return text, slug, date, url, headings, article_links


def normalize_title(value):
    return re.sub(r"[\W_]+", "", value, flags=re.UNICODE).lower()


def recent_duplicates(repo, current, headings, links):
    duplicates = []
    current_path = current.resolve()
    for old in sorted((repo / "content/posts").glob("*.md")):
        if old.resolve() == current_path:
            continue
        old_text = old.read_text(encoding="utf-8")
        old_titles = {normalize_title(x) for x in re.findall(r"^### \d+\. (.+)$", old_text, re.M)}
        for heading in headings:
            if normalize_title(heading) in old_titles:
                duplicates.append({"file": str(old), "reason": "title", "value": heading})
        for link in links:
            if link in old_text:
                duplicates.append({"file": str(old), "reason": "url", "value": link})
    return duplicates


def git_output(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def actions_check(repo):
    remote = git_output(repo, "config", "--get", "remote.origin.url")
    match = re.fullmatch(r"git@github\.com:([^/]+/[^/]+?)(?:\.git)?", remote)
    if not match:
        raise ValueError(f"远端不是规定的 GitHub SSH 地址：{remote}")
    full_repo = match.group(1)
    sha = git_output(repo, "rev-parse", "HEAD")
    branch = git_output(repo, "branch", "--show-current")
    api = f"https://api.github.com/repos/{full_repo}/actions/runs?branch={branch}&head_sha={sha}&per_page=10"
    status, _, body = fetch(api)
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        data = {}
    runs = [r for r in data.get("workflow_runs", []) if r.get("name") == "Deploy Hugo site to GitHub Pages"]
    failures = []
    if status != 200:
        failures.append(f"Actions API 返回 HTTP {status}")
    if not runs:
        failures.append("找不到本次 SHA 的 Pages 部署 run")
    latest = runs[0] if runs else None
    if latest and (latest.get("status") != "completed" or latest.get("conclusion") != "success"):
        failures.append(f"部署尚未成功：status={latest.get('status')} conclusion={latest.get('conclusion')}")
    result = {"status": "deployed" if not failures else "deploy_failed", "repo": full_repo,
              "branch": branch, "sha": sha, "httpStatus": status,
              "run": {"id": latest.get("id"), "status": latest.get("status"),
                      "conclusion": latest.get("conclusion"), "url": latest.get("html_url"),
                      "createdAt": latest.get("created_at"), "updatedAt": latest.get("updated_at")} if latest else None,
              "failures": failures}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not failures else 1


def validate(path, kind, repo, allow_duplicate=False):
    validator = repo / "scripts" / f"validate-{kind}.py"
    subprocess.run([sys.executable, str(validator), str(path)], check=True)
    text, slug, date, url, headings, links = article_info(path, kind)
    duplicates = recent_duplicates(repo, path, headings, links)
    if duplicates and not allow_duplicate:
        print(json.dumps({"status": "duplicate", "duplicates": duplicates}, ensure_ascii=False, indent=2))
        return 3
    result = {"status": "validated", "kind": kind, "slug": slug, "date": date, "url": url,
              "entries": len(headings), "sourceUrls": sorted(set(links)), "duplicates": duplicates,
              "duplicateOverride": allow_duplicate}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def live_check(path, kind, repo, timeout=25):
    text, slug, date, url, headings, links = article_info(path, kind)
    try:
        status, final_url, html = fetch(url, timeout)
    except (URLError, TimeoutError) as exc:
        print(json.dumps({"status": "verification_failed", "url": url, "error": str(exc)}, ensure_ascii=False))
        return 1
    page = Page()
    page.feed(html)
    plain_text = " ".join(page.text)
    expected = len(headings)
    failures = []
    if status != 200 or final_url.rstrip("/") != url.rstrip("/"):
        failures.append(f"HTTP/最终地址不符：{status} {final_url}")
    new_coding_layout = kind == "ai-coding" and "ai-coding-meta" in text
    counts = {"h3": page.tags.get("h3", 0)}
    if counts["h3"] != expected:
        failures.append(f"h3 数量不符：预期 {expected}，实际 {counts['h3']}")
    if kind == "ai-daily":
        semantic = {"span.ai-source": expected, "span.ai-link": expected, "span.ai-summary": expected}
    elif new_coding_layout:
        semantic = {"span.ai-coding-meta": expected, "span.ai-link": expected, "span.ai-coding-summary": expected * 2}
    else:
        semantic = {}
        if "类型" not in plain_text or "核心亮点" not in plain_text or "适用场景" not in plain_text:
            failures.append("旧版 AI Coding 正文缺少类型、核心亮点或适用场景")
    for key, expected_count in semantic.items():
        counts[key] = page.tags.get(key, 0)
        if counts[key] != expected_count:
            failures.append(f"{key} 数量不符：预期 {expected_count}，实际 {counts[key]}")
    for heading in headings:
        if heading not in plain_text:
            failures.append(f"线上缺少标题：{heading}")
    forbidden = []
    if "影响分析：" in plain_text:
        forbidden.append("影响分析：")
    if "主编点评" in plain_text:
        forbidden.append("主编点评")
    if forbidden:
        failures.append(f"线上出现禁止内容：{forbidden}")
    css_results = []
    required_css = None
    if kind == "ai-daily":
        required_css = "/css/ai-daily.css"
    elif new_coding_layout:
        required_css = "/css/ai-coding.css"
    css_hrefs = [x for x in page.stylesheets if required_css and required_css in x]
    if required_css and not css_hrefs:
        failures.append(f"页面未引用 {required_css}")
    for href in css_hrefs:
        try:
            css_status, _, css = fetch(urljoin(final_url, href), timeout)
        except (URLError, TimeoutError) as exc:
            css_status, css = 0, str(exc)
        css_ok = css_status == 200 and "overflow-wrap: anywhere" in css and "text-overflow: ellipsis" not in css and "white-space: nowrap" not in css
        css_results.append({"href": href, "httpStatus": css_status, "layoutRulesValid": css_ok})
        if not css_ok:
            failures.append(f"线上样式不合格：{href} HTTP {css_status}")
    result = {"status": "verified" if not failures else "verification_failed", "kind": kind,
              "slug": slug, "url": url, "httpStatus": status, "finalUrl": final_url,
              "expectedEntries": expected, "renderedCounts": counts, "stylesheets": css_results,
              "layout": "fixed" if kind == "ai-daily" or new_coding_layout else "legacy",
              "checkedAt": datetime.now(timezone.utc).isoformat(), "failures": failures}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not failures else 1


def state_check(path, kind, repo):
    text, slug, date, url, headings, links = article_info(path, kind)
    branch = git_output(repo, "branch", "--show-current")
    relative = str(path.resolve().relative_to(repo.resolve()))
    tracked = subprocess.run(["git", "-C", str(repo), "ls-files", "--error-unmatch", relative], capture_output=True).returncode == 0
    last_commit = git_output(repo, "log", "-1", "--format=%H", "--", relative) if tracked else ""
    head = git_output(repo, "rev-parse", "HEAD")
    origin = git_output(repo, "rev-parse", f"origin/{branch}")
    remote = git_output(repo, "config", "--get", "remote.origin.url")
    dirty = bool(git_output(repo, "status", "--porcelain", "--", relative))
    marker = Path(f"/root/.openclaw/workspace/scripts/{slug}.md")
    status = "untracked" if not tracked else "local_only" if dirty else "pushed" if head == origin else "pending_push"
    print(json.dumps({"status": status, "article": str(path), "slug": slug, "date": date, "url": url,
                      "tracked": tracked, "dirty": dirty, "lastArticleCommit": last_commit,
                      "head": head, "origin": origin, "branch": branch, "remote": remote,
                      "marker": str(marker), "markerExists": marker.exists()}, ensure_ascii=False, indent=2))
    return 0


def source_check(path):
    text = path.read_text(encoding="utf-8")
    try:
        evidence = json.loads(text)
    except json.JSONDecodeError as exc:
        print(f"来源证据不是合法 JSON：{exc}")
        return 2
    errors = []
    entries = evidence.get("entries")
    if not isinstance(entries, list) or not entries:
        errors.append("entries 必须是非空数组")
        entries = []
    seen = set()
    for i, entry in enumerate(entries, 1):
        for key in ("title", "source", "url", "publishedAt", "checkedAt", "claims"):
            if not entry.get(key):
                errors.append(f"第 {i} 条来源缺少 {key}")
        url = entry.get("url", "")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            errors.append(f"第 {i} 条来源 URL 不合法：{url}")
        if url in seen:
            errors.append(f"来源 URL 重复：{url}")
        seen.add(url)
        if not isinstance(entry.get("claims"), list) or not entry.get("claims"):
            errors.append(f"第 {i} 条 claims 必须是非空数组")
    if errors:
        print(json.dumps({"status": "source_validation_failed", "errors": errors}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"status": "source_validated", "entries": len(entries)}, ensure_ascii=False))
    return 0


def main():
    parser = argparse.ArgumentParser(description="博客文章强校验、重复检查、状态检查及线上验收")
    parser.add_argument("action", choices=["validate", "live-check", "state", "source-check", "actions-check"])
    parser.add_argument("path", type=Path, nargs="?", default=Path("."))
    parser.add_argument("--kind", choices=["ai-daily", "ai-coding"])
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--allow-duplicate", action="store_true")
    parser.add_argument("--timeout", type=int, default=25)
    args = parser.parse_args()
    if args.action == "actions-check":
        raise SystemExit(actions_check(args.repo))
    if args.path is None or not args.path.is_file():
        parser.error(f"文件不存在：{args.path}")
    if args.action == "source-check":
        raise SystemExit(source_check(args.path))
    if not args.kind:
        parser.error("该操作必须提供 --kind")
    if args.action == "validate":
        raise SystemExit(validate(args.path, args.kind, args.repo, args.allow_duplicate))
    if args.action == "live-check":
        raise SystemExit(live_check(args.path, args.kind, args.repo, args.timeout))
    raise SystemExit(state_check(args.path, args.kind, args.repo))


if __name__ == "__main__":
    main()
