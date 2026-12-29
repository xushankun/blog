#!/usr/bin/env python3
"""发布事实、重复检查与线上验收。用法见 --help。"""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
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
        self.article_tags = {}
        self.text = []
        self.links = []
        self.article_text = []
        self.article_links = []
        self.article_depth = 0
        self.article_active = False
        self.aside_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        key = ".".join([tag] + classes) if classes else tag
        self.tags[key] = self.tags.get(key, 0) + 1
        if self.article_active and not self.aside_depth:
            self.article_tags[key] = self.article_tags.get(key, 0) + 1
        if tag == "link" and "stylesheet" in attrs.get("rel", "").split() and attrs.get("href"):
            self.stylesheets.append(attrs["href"])
        if tag == "aside":
            self.aside_depth += 1
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
            if self.article_active and not self.aside_depth:
                self.article_links.append(attrs["href"])
        if tag == "article":
            self.article_active = True
            self.article_depth = 1
        elif self.article_active:
            self.article_depth += 1

    def handle_data(self, data):
        self.text.append(data)
        if self.article_active and not self.aside_depth:
            self.article_text.append(data)

    def handle_endtag(self, tag):
        if tag == "aside" and self.aside_depth:
            self.aside_depth -= 1
        if self.article_active:
            self.article_depth -= 1
            if self.article_depth <= 0:
                self.article_active = False


def fetch(url, timeout=25):
    requested_url = url
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 blog-publish-verifier/1.0"})
    try:
        with urlopen(req, timeout=timeout) as response:
            headers = dict(response.headers.items())
            cache = Path(os.environ.get("BLOG_WORKSPACE", Path(__file__).resolve().parents[2])) / ".cache/blog-publish-github-api.json"
            if urlparse(url).hostname == "api.github.com" and "/actions/runs?" in url:
                try:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    temporary = cache.with_suffix(f".{os.getpid()}.tmp")
                    cache_value = {"url": requested_url, "status": response.status, "body": response.read().decode("utf-8", "replace"), "remaining": headers.get("X-RateLimit-Remaining"), "resetAt": headers.get("X-RateLimit-Reset"), "checkedAt": datetime.now(timezone.utc).isoformat()}
                    temporary.write_text(json.dumps(cache_value), encoding="utf-8")
                    os.replace(temporary, cache)
                except OSError:
                    pass
            return response.status, response.geturl(), cache_value["body"] if 'cache_value' in locals() else response.read().decode("utf-8", "replace")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        if exc.code == 403 and urlparse(url).hostname == "api.github.com" and "/actions/runs?" in url and "rate limit" in body.lower():
            reset = exc.headers.get("X-RateLimit-Reset")
            try:
                cache = Path(os.environ.get("BLOG_WORKSPACE", Path(__file__).resolve().parents[2])) / ".cache/blog-publish-github-api.json"
                saved = json.loads(cache.read_text(encoding="utf-8"))
                if saved.get("url") == requested_url and saved.get("status") == 200 and saved.get("remaining") is not None and int(saved["remaining"]) > 0:
                    saved_reset = saved.get("resetAt")
                    if reset and saved_reset and int(saved_reset) == int(reset):
                        return 200, requested_url, saved["body"]
            except (OSError, ValueError, TypeError, KeyError):
                pass
        return exc.code, exc.geturl(), body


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
    article_links += [url.rstrip('"\'),;') for url in re.findall(r"https?://[^\s<>\[\]()]+", text)
                      if BASE not in url and not any(url in linked for _, linked in links)]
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


def actions_check(repo, expected_sha=None):
    remote = git_output(repo, "config", "--get", "remote.origin.url")
    match = re.fullmatch(r"git@github\.com:([^/]+/[^/]+?)(?:\.git)?", remote)
    if not match:
        raise ValueError(f"远端不是规定的 GitHub SSH 地址：{remote}")
    full_repo = match.group(1)
    sha = expected_sha or git_output(repo, "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("部署验收需要完整的 40 位提交 SHA")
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
    latest = max(runs, key=lambda r: (r.get("id", 0), r.get("run_attempt", 0))) if runs else None
    if latest and (latest.get("status") != "completed" or latest.get("conclusion") != "success"):
        failures.append(f"部署尚未成功：status={latest.get('status')} conclusion={latest.get('conclusion')}")
    result = {"status": "deployed" if not failures else "deploy_failed", "repo": full_repo,
              "branch": branch, "sha": sha, "httpStatus": status,
              "run": {"id": latest.get("id"), "status": latest.get("status"),
                      "conclusion": latest.get("conclusion"), "url": latest.get("html_url"),
                      "createdAt": latest.get("created_at"), "updatedAt": latest.get("updated_at")} if latest else None,
              "failures": failures}
    cache_root = Path(os.environ.get("BLOG_WORKSPACE", Path(__file__).resolve().parents[2]))
    cache_path = cache_root / ".cache/blog-publish-actions" / (sha + ".json")
    if status == 200 and latest and latest.get("status") == "completed" and latest.get("conclusion") == "success" and not failures:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_suffix(f".{os.getpid()}.tmp")
            temporary.write_text(json.dumps(dict(result, checkedAt=datetime.now(timezone.utc).isoformat()), ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, cache_path)
        except OSError:
            pass  # 缓存不能覆盖已经取得的真实部署证据。
    elif status == 403 and "rate limit" in body.lower():
        result["failures"] = ["GitHub Actions API 触发匿名 IP 限流（HTTP 403）；无法完成当前实时核验"]
        result["rateLimited"] = True
        result["rateLimitResetAt"] = None  # 标准错误正文不含 reset；不伪造恢复时点。
        try:
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            if (saved.get("status") == "deployed" and saved.get("sha") == sha
                    and saved.get("repo") == full_repo and saved.get("branch") == branch
                    and saved.get("run", {}).get("status") == "completed"
                    and saved.get("run", {}).get("conclusion") == "success"):
                result["cachedEvidence"] = saved
                result["failures"].append("保留同提交此前真实部署证据；当前限流期间不新增 API 请求，也不宣称本次实时 API 核验成功")
        except (OSError, ValueError, AttributeError, TypeError):
            pass
        try:
            observed = json.loads(body)
        except json.JSONDecodeError:
            observed = {}
        # GitHub 的错误正文没有 reset 字段时，不能编造恢复时点。
        if observed.get("documentation_url") and result.get("rateLimitResetAt") is None:
            result["rateLimitResetAt"] = None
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
    # 正文优先；若主题无 article 元素，退回全文，不能用其它文章的链接充当证据。
    plain_text = " ".join(page.article_text or page.text) + " " + " ".join(page.article_links if page.article_text else page.links)
    expected = len(headings)
    failures = []
    if status != 200 or final_url.rstrip("/") != url.rstrip("/"):
        failures.append(f"HTTP/最终地址不符：{status} {final_url}")
    new_coding_layout = kind == "ai-coding" and "ai-coding-meta" in text
    scoped_tags = page.article_tags if page.article_text else page.tags
    counts = {"h3": scoped_tags.get("h3", 0)}
    if counts["h3"] != expected:
        failures.append(f"h3 数量不符：预期 {expected}，实际 {counts['h3']}")
    if kind == "ai-daily":
        semantic = {"span.ai-source": expected, "span.ai-link": expected, "span.ai-summary": expected}
    elif new_coding_layout:
        semantic = {"span.ai-coding-meta": expected, "span.ai-link": expected, "span.ai-coding-summary": expected * 2}
    else:
        semantic = {}
        required_legacy = ["类型", "核心亮点", "适用场景"]
        if kind == "ai-coding" and "热度/推荐指数" in text:
            required_legacy.append("热度/推荐指数")
        if any(x not in plain_text for x in required_legacy):
            failures.append("旧版 AI Coding 正文缺少类型、核心亮点或适用场景")
    for key, expected_count in semantic.items():
        counts[key] = scoped_tags.get(key, 0)
        if counts[key] != expected_count:
            failures.append(f"{key} 数量不符：预期 {expected_count}，实际 {counts[key]}")
    for heading in headings:
        if heading not in plain_text:
            failures.append(f"线上缺少标题：{heading}")
    for link in links:
        if link not in plain_text and link not in html:
            failures.append(f"线上缺少完整链接：{link}")
    forbidden = []
    if "影响分析：" in plain_text and (kind == "ai-daily" or "影响分析：" in text):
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


URL_FIND_RX = re.compile(r"https?://[^\s<>()\[\]\"'，。；、]+")


def _norm_url_for_cache(value):
    try:
        p = urlparse(value.strip())
        host = (p.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = p.path.rstrip("/")
        query = "&".join(
            part for part in p.query.split("&")
            if part and not part.lower().startswith(("utm_", "spm=", "from=", "share=", "ref=", "source="))
        )
        return f"{host}{path}" + (f"?{query}" if query else "")
    except ValueError:
        return value.strip()


def cache_source_errors(evidence, entries):
    """核对来源证据与当天采集缓存：URL 必须出现在 digest/候选/正文缓存中，notes 提到的缓存文件必须存在。"""
    if not isinstance(evidence, dict):
        return []
    slug = evidence.get("articleSlug") or ""
    if not isinstance(slug, str) or not re.fullmatch(r"ai-(?:daily|coding)-\d{4}-\d{2}-\d{2}", slug):
        return []
    cache = Path(os.environ.get("BLOG_WORKSPACE", Path(__file__).resolve().parents[2])) / "scripts" / "cache" / slug
    if not (cache / "digest.md").is_file():
        return []  # 旧格式或缓存已按保留策略清理，跳过核对
    pool_parts = []
    for path in sorted(cache.iterdir()):
        if not path.is_file():
            continue
        if path.name == "digest.md" or path.name == "candidates.json" or re.fullmatch(r"c-.*\.txt", path.name):
            try:
                pool_parts.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
    pool = "\n".join(pool_parts)
    cached_urls = {_norm_url_for_cache(u) for u in URL_FIND_RX.findall(pool)}
    files = {path.name for path in cache.iterdir() if path.is_file()}
    errors = []
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            continue
        url = entry.get("url", "")
        if isinstance(url, str) and url:
            normalized = _norm_url_for_cache(url)
            probe = url.strip().rstrip("/")
            mentioned = normalized in cached_urls or probe in pool or probe.replace("http://", "https://") in pool
            if not mentioned:
                errors.append(f"第 {i} 条来源 URL 未出现在当天缓存 {cache.name} 中：{url}")
        notes = entry.get("notes", "")
        if isinstance(notes, str):
            for ref in re.findall(r"(c-[A-Za-z0-9_-]+\.txt)", notes):
                if ref not in files:
                    errors.append(f"第 {i} 条 notes 引用的缓存文件不存在：{ref}")
    return errors


def source_errors(evidence):
    errors = []
    if not isinstance(evidence, dict):
        return ["来源证据必须是 JSON 对象"]
    entries = evidence.get("entries")
    if not isinstance(entries, list) or not entries:
        errors.append("entries 必须是非空数组")
        entries = []
    seen = set()
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            errors.append(f"第 {i} 条来源必须是对象")
            continue
        for key in ("title", "source", "url", "publishedAt", "checkedAt", "claims"):
            if not entry.get(key):
                errors.append(f"第 {i} 条来源缺少 {key}")
        url = entry.get("url", "")
        parsed = urlparse(url) if isinstance(url, str) else None
        if not parsed or parsed.scheme not in ("http", "https") or not parsed.netloc:
            errors.append(f"第 {i} 条来源 URL 不合法：{url}")
        if url in seen:
            errors.append(f"第 {i} 条来源 URL 重复：{url}")
        seen.add(url)
        if not isinstance(entry.get("claims"), list) or not entry.get("claims") or not all(isinstance(c, str) and c.strip() for c in entry["claims"]):
            errors.append(f"第 {i} 条 claims 必须是非空文本数组")
        for key in ("publishedAt", "checkedAt"):
            try:
                value = entry.get(key, "")
                if not isinstance(value, str):
                    raise ValueError("不是字符串")
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                errors.append(f"第 {i} 条 {key} 不是有效日期时间")
        try:
            published = entry.get("publishedAt", "")
            checked = entry.get("checkedAt", "")
            if isinstance(published, str) and isinstance(checked, str) and published and checked and datetime.fromisoformat(published.replace("Z", "+00:00")) > datetime.fromisoformat(checked.replace("Z", "+00:00")):
                errors.append(f"第 {i} 条来源发布日期晚于核验时间")
        except (ValueError, TypeError):
            pass
    errors.extend(cache_source_errors(evidence, entries))
    return errors


def source_check(path):
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"来源证据不是合法 JSON：{exc}")
        return 2
    errors = source_errors(evidence)
    entries = evidence.get("entries", []) if isinstance(evidence, dict) else []
    if errors:
        print(json.dumps({"status": "source_validation_failed", "errors": errors}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"status": "source_validated", "entries": len(entries)}, ensure_ascii=False))
    return 0


def main():
    parser = argparse.ArgumentParser(description="博客文章强校验、重复检查、状态检查及线上验收")
    parser.add_argument("action", choices=["validate", "live-check", "state", "source-check", "actions-check", "verify-snapshot"])
    parser.add_argument("path", type=Path, nargs="?", default=Path("."))
    parser.add_argument("--kind", choices=["ai-daily", "ai-coding"])
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--allow-duplicate", action="store_true")
    parser.add_argument("--timeout", type=int, default=25)
    parser.add_argument("--sha", help="部署验收时固定查询此提交，而不是可变化的 HEAD")
    args = parser.parse_args()
    if args.action == "actions-check":
        raise SystemExit(actions_check(args.repo, args.sha))
    if args.path is None or not args.path.is_file():
        parser.error(f"文件不存在：{args.path}")
    if args.action == "source-check":
        raise SystemExit(source_check(args.path))
    if not args.kind:
        parser.error("该操作必须提供 --kind")
    if args.action == "validate":
        raise SystemExit(validate(args.path, args.kind, args.repo, args.allow_duplicate))
    if args.action == "verify-snapshot":
        return live_check(args.path, args.kind, args.repo, args.timeout)
    if args.action == "live-check":
        raise SystemExit(live_check(args.path, args.kind, args.repo, args.timeout))
    raise SystemExit(state_check(args.path, args.kind, args.repo))


if __name__ == "__main__":
    main()
