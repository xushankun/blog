#!/usr/bin/env python3
"""确定性发布执行器：不生成内容、不调用模型、不覆盖已发布文章。"""
import argparse
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import re

ROOT = Path(os.environ.get("BLOG_WORKSPACE", Path(__file__).resolve().parents[2]))
REPO = ROOT / "blog"
SCRIPTS = ROOT / "scripts"
TZ = timezone(timedelta(hours=8))
KINDS = ("ai-daily", "ai-coding")
REMOTE = "git@github.com:xushankun/blog.git"
TERMINAL = {"verified", "validation_failed", "push_failed", "deploy_failed", "verification_failed"}

def now():
    return datetime.now(timezone.utc).isoformat()

def fingerprint(path):
    """Git 文本以末尾 LF 存储；统一规范，兼容 CRLF 与 Git 输出去 LF。"""
    if path.suffix == ".md":
        text = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
        return sha256((text.rstrip("\n") + "\n").encode()).hexdigest()
    return sha256(path.read_bytes()).hexdigest()

def slug_for(kind, day):
    return f"{kind}-{day.isoformat()}"

def article_path(slug):
    return REPO / "content/posts" / f"{slug}.md"

def paths(slug):
    return SCRIPTS / f"{slug}.md", SCRIPTS / f"{slug}.sources.json", SCRIPTS / f"{slug}.state.json"

def load_checker():
    spec = importlib.util.spec_from_file_location("blog_publish_check", REPO / "scripts/publish-check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def validator_result(argv, timeout=40):
    """保留强校验器的提示与结构化结果；严格校验退出码，不把文字提示当失败。"""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, {"status": "validation_failed", "error": str(exc)}
    output = p.stdout.strip()
    try:
        value = json.loads(output)
    except json.JSONDecodeError:
        # publish-check 会先打印强校验器的中文成功提示，再打印 JSON。
        # 只接受从行首开始、能完整解析为对象/数组的 JSON 后缀，不猜测或修造字段。
        starts = [m.start() for m in re.finditer(r"(?m)^[\[{]", output)]
        value = None
        for start in reversed(starts):
            try:
                candidate = json.loads(output[start:])
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, (dict, list)):
                value = candidate
                break
        if value is None:
            return (1 if p.returncode == 0 else p.returncode,
                    {"status": "validation_failed", "error": "校验器未返回合法 JSON" if p.returncode == 0
                     else (p.stdout + p.stderr).strip()[-4000:]})
    return (0, value) if p.returncode == 0 else (p.returncode, value)

def run_json(argv, timeout=40):
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    try:
        value = json.loads(p.stdout)
    except json.JSONDecodeError:
        value = {"error": (p.stdout + p.stderr)[-2000:]}
    return p.returncode, value

class Publisher:
    def __init__(self, kind, day, notify=False):
        self.kind = kind
        self.day = day
        self.slug = slug_for(kind, day)
        self.article = article_path(self.slug)
        self.marker, self.sources, self.state_path = paths(self.slug)
        self.check = load_checker()
        self.notify_enabled = notify
        self.notification_errors = []
        self.state = {"version": 1, "kind": kind, "date": day.isoformat(), "slug": self.slug,
                      "status": "generated", "article": str(self.article), "sources": str(self.sources),
                      "marker": str(self.marker), "updatedAt": now(), "attempts": []}
        if self.state_path.exists():
            old = json.loads(self.state_path.read_text())
            if old.get("version") == 1 and old.get("slug") == self.slug and old.get("kind") == kind:
                self.state.update(old)
                self.state["attempts"] = []
        self.existing_verified = self.state.get("status") == "verified"
        self.existing_error = self.state.get("error", "")
        if self.existing_verified:
            return
        self.state["status"] = "generated"

    def record(self, status, **facts):
        self.state.update(status=status, updatedAt=now(), **facts)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp, self.state_path)

    def fail(self, status, reason):
        # 不允许把未完成阶段伪装成部署成功；线上也必须独立验收。
        notify_error = False
        if self.notify_enabled:
            # 已有成功证明但当前核对失败，也必须通知，不能只修改日志。
            message = (f"博客发布保障发现异常：{self.slug}\n状态：{status}\n原因：{str(reason)[:1200]}\n"
                       + ("保留此前真实发布证明，本次恢复失败，不覆盖旧文。" if self.existing_verified else "未声称本次发布成功；保留本地文件以便有限恢复，不覆盖线上文章。"))
            try:
                p = subprocess.run(["/usr/local/bin/openclaw", "message", "send", "--channel", "qqbot",
                                    "--target", "qqbot:c2c:B1CB89AADF72B2E8636EF52FFE119672", "--message", message],
                                   capture_output=True, text=True, timeout=30)
                error = (p.stderr or p.stdout)[-1000:] if p.returncode else ""
                exit_code = p.returncode
            except (OSError, subprocess.TimeoutExpired) as exc:
                error, exit_code = str(exc)[:1000], None
            notification = {"exitCode": exit_code, "sentAt": now(), "error": error}
            if error:
                notify_error = True
                self.notification_errors.append(error)
        else:
            notification = None
        if self.existing_verified:
            self.record("verified", error=self.existing_error, lastRecoveryError=str(reason)[:2000],
                        recoveryFailure={"status": status, "error": str(reason)[:2000]}, **({"notification": notification} if notification else {}))
            return 1
        self.record(status, error=str(reason)[:2000], **({"notification": notification} if notification else {}))
        if notify_error:
            self.state["notificationFailed"] = True
            self.record(status)
        return 1

    def local_verified(self):
        if not self.marker.exists() or not self.state_path.exists():
            return False
        try:
            text = self.marker.read_text()
            state = json.loads(self.state_path.read_text())
            sha = state.get("sha", "")
            legacy = state.get("layout") == "legacy"
            return (state.get("status") == "verified" and re_status(text) == "verified"
                    and not state.get("recoveryFailure")
                    and state.get("articleSha256") == fingerprint(self.article)
                    and (state.get("sourcesSha256") == fingerprint(self.sources)
                         or (state.get("sourceEvidence") == "legacy_missing" and not self.sources.exists() and state.get("sourcesSha256") is None))
                    and sha in text and bool(re.fullmatch("[a-f0-9]{40}", sha))
                    and (legacy or self.sources.is_file())
                    and self.check.git_output(REPO, "show", f"{sha}:content/posts/{self.slug}.md").rstrip("\n")
                    == self.article.read_text().rstrip("\n"))
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
            return False

    def published_commit(self):
        p = subprocess.run(["git", "-C", str(REPO), "log", "--all", "--format=%H", "--",
                            str(self.article.relative_to(REPO))], capture_output=True, text=True, check=True)
        for sha in p.stdout.splitlines():
            try:
                published = self.check.git_output(REPO, "show", f"{sha}:content/posts/{self.slug}.md")
                live = self.check.fetch(self.check.article_info(self.article, self.kind)[3])
                return sha, published, live
            except (subprocess.CalledProcessError, OSError, ValueError):
                continue
        return None

    def verify_existing(self):
        """核对发布事实；历史原文按实际版式验收，不能伪造来源或模板合规。"""
        try:
            local_text = self.article.read_text()
            fingerprint_before = fingerprint(self.article)
            source_hash = fingerprint(self.sources) if self.sources.is_file() else None
            historical = (self.state.get("layout") == "legacy" or self.state.get("sourceEvidence") == "legacy_missing"
                          or (self.kind == "ai-coding" and "ai-coding-meta" not in local_text))
            if not historical and not self.sources.is_file():
                return self.fail("validation_failed", "缺少来源证据；历史验收仅允许已有明确 legacy_missing 证据，不补造来源")
            if historical and self.sources.is_file():
                return self.fail("validation_failed", "已有来源证据，不能降级为历史缺来源验收")
            self.check.article_info(self.article, self.kind)
            fingerprint_before = fingerprint(self.article)
            source_hash = fingerprint(self.sources) if self.sources.is_file() else None
            if not historical:
                rc, result = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "validate",
                                      str(self.article), "--kind", self.kind, "--repo", str(REPO)])
                if rc:
                    return self.fail("validation_failed", result)
                try:
                    evidence = json.loads(self.sources.read_text())
                except json.JSONDecodeError as exc:
                    return self.fail("validation_failed", f"来源 JSON 不合法：{exc}")
                errors = self.check.source_errors(evidence)
                if errors:
                    return self.fail("validation_failed", errors)
                if evidence.get("articleSlug") != self.slug:
                    return self.fail("validation_failed", "来源证据 articleSlug 与文章不符")
                links = self.check.article_info(self.article, self.kind)[5]
                if not set(links) <= {entry["url"] for entry in evidence["entries"]}:
                    return self.fail("validation_failed", "文章链接未被来源证据全部覆盖")
            remote = self.check.git_output(REPO, "config", "--get", "remote.origin.url")
            if remote != REMOTE:
                return self.fail("verification_failed", "远端不是规定 SSH 地址")
            subprocess.run(["git", "-C", str(REPO), "fetch", "origin"], check=True, capture_output=True, text=True, timeout=40)
            origin_sha = self.check.git_output(REPO, "ls-remote", "origin", "refs/heads/master").split()[0]
            p = subprocess.run(["git", "-C", str(REPO), "log", "--format=%H", origin_sha, "--",
                                str(self.article.relative_to(REPO))], capture_output=True, text=True, check=True)
            local_text = self.article.read_text()
            sha = next((s for s in p.stdout.splitlines()
                        if self.check.git_output(REPO, "show", f"{s}:content/posts/{self.slug}.md").rstrip("\n") == local_text.rstrip("\n")), None)
            if not sha:
                return self.fail("verification_failed", "远端不存在与本地原文一致的文章提交；不覆盖线上内容")
            contains = subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", sha, origin_sha], capture_output=True).returncode == 0
            if not contains:
                return self.fail("verification_failed", "远端未包含文章提交")
            rc, action = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "actions-check",
                                  "--repo", str(REPO), "--sha", sha])
            if rc or action.get("status") != "deployed":
                return self.fail("deploy_failed", action)
            rc, live = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "live-check",
                                str(self.article), "--kind", self.kind], 55)
            if rc or live.get("status") != "verified":
                return self.fail("verification_failed", live)
            current_hash = fingerprint(self.article)
            if current_hash != fingerprint_before or self.article.read_text() != local_text:
                return self.fail("verification_failed", "验收期间文章发生变化，保留原状态，不写成功证明")
            current_source_hash = fingerprint(self.sources) if self.sources.is_file() else None
            if current_source_hash != source_hash:
                return self.fail("verification_failed", "验收期间来源证据发生变化，保留原状态")
            facts = dict(sha=sha, remoteSha=origin_sha, layout="legacy" if historical else "fixed",
                         articleSha256=current_hash, localArticleSha256=current_hash,
                         sourcesSha256=current_source_hash, sourceEvidence="legacy_missing" if historical else "provided",
                         templateEvidence="legacy_visible_fields" if historical else "current_validated",
                         live=live, actions=action, error="", lastVerifiedAt=live["checkedAt"],
                         lastRecoveryError="", recoveryFailure=None, notificationFailed=False)
            if historical and self.state.get("matchedEvidence"):
                facts["matchedEvidence"] = self.state["matchedEvidence"]
            self.record("verified", **facts)
            # 只新增/替换机器事实文件，绝不改文章或虚构 sources.json。
            self.marker.write_text(
                f"# {self.slug} 发布事实\n\n- status: verified\n- layout: {'legacy' if historical else 'fixed'}\n- 日期：{self.day.isoformat()}（Asia/Shanghai）\n"
                f"- 文章：{self.article}\n- 来源证据：{self.sources if current_source_hash else 'legacy_missing（历史文章未保存，未补造）'}\n"
                f"- 提交 SHA：{sha}\n- 远端 SHA：{origin_sha}\n"
                f"- Actions run ID：{action['run']['id']}\n- Actions URL：{action['run']['url']}\n"
                f"- 验收时间：{live['checkedAt']}\n- 验收方式：{'历史线上版事实核对，未套用当前新模板' if historical else '当前强校验、远端提交、部署及线上正文样式验收'}，未重新生成、未覆盖文章\n"
                f"- HTTP：{live['httpStatus']}\n- 正文计数：{json.dumps(live['renderedCounts'], ensure_ascii=False)}\n"
                f"- CSS 验收：{json.dumps(live['stylesheets'], ensure_ascii=False)}\n"
                f"- 文章 SHA256：{self.state['articleSha256']}\n"
                + (f"- 来源 SHA256：{current_source_hash}\n" if current_source_hash else "")
                + ("- 限制：历史发布事实不代表通过当前新模板或新来源证据规范。\n" if historical else "")
                +
                f"- 最后验收结果：{json.dumps(live, ensure_ascii=False)}\n", encoding="utf-8")
            return 0
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            return self.fail("verification_failed", str(exc))

    def verify_legacy(self):
        """历史线上版验收：不生成、不覆盖，也不能作为新模板合规证明。"""
        try:
            if self.state.get("sourceEvidence") not in ("legacy_missing", None):
                return self.fail("validation_failed", "已有来源证据非历史缺失状态，不能降级为历史验收")
            _, slug, date, url, headings, _ = self.check.article_info(self.article, self.kind)
            if slug != self.slug or date != self.day.isoformat():
                return self.fail("validation_failed", "文章日期与请求不符")
            remote = self.check.git_output(REPO, "config", "--get", "remote.origin.url")
            if remote != REMOTE:
                return self.fail("verification_failed", "远端不是规定 SSH 地址")
            subprocess.run(["git", "-C", str(REPO), "fetch", "origin"], check=True, capture_output=True, text=True, timeout=40)
            origin_sha = self.check.git_output(REPO, "ls-remote", "origin", "refs/heads/master").split()[0]
            rc, live = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "live-check",
                                str(self.article), "--kind", self.kind], 55)
            if rc or live.get("status") != "verified":
                return self.fail("verification_failed", live)
            # 先从远端正文提取实际渲染的标题，不能只凭本地文件猜线上对应提交。
            page_status, _, html = self.check.fetch(url)
            if page_status != 200:
                return self.fail("verification_failed", "线上地址不是 HTTP 200")
            page = self.check.Page()
            page.feed(html)
            plain = " ".join(page.text)
            # 只有完整正文证据和部署成功时才能记录 verified。
            commits = self.check.git_output(REPO, "log", "--format=%H", origin_sha, "--",
                                            str(self.article.relative_to(REPO))).splitlines()
            evidence_matches = []
            for sha in commits:
                try:
                    remote_text = self.check.git_output(REPO, "show", f"{sha}:content/posts/{self.slug}.md")
                except subprocess.CalledProcessError:
                    continue
                remote_headings = re.findall(r"^### \d+\. (.+)$", remote_text, re.M)
                expected = len(remote_headings)
                if not remote_headings or page.tags.get("h3") != expected:
                    continue
                if not all(h in plain for h in remote_headings):
                    continue
                remote_links = [u.rstrip('"\'),;') for u in re.findall(r"https?://[^\s<>\[\]()]+", remote_text)]
                if not all(u in plain or u in html for u in remote_links):
                    continue
                evidence_matches.append({"sha": sha, "articleSha256": sha256(remote_text.encode()).hexdigest(),
                                         "headings": expected, "fullLinksVisible": len(remote_links)})
            if not evidence_matches:
                return self.fail("verification_failed", "无法证明线上正文来自远端某一提交")
            chosen = evidence_matches[0]
            sha = chosen["sha"]
            contains = subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", sha, origin_sha], capture_output=True).returncode == 0
            if not contains:
                return self.fail("verification_failed", "线上对应提交不属于远端 master")
            rc, action = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "actions-check",
                                  "--repo", str(REPO), "--sha", sha])
            if rc or action.get("status") != "deployed":
                return self.fail("deploy_failed", action)
            # Coding 改造前的格式必须用当时实际部署的原校验器证明，而非新模板伪造通过。
            if self.kind == "ai-coding":
                # 当前本地原校验器已是新规范，无法证明历史旧文曾通过；保留为警告，
                # 绝不能伪造模板校验成功。模板使用原文章实际标签和字段由 live-check 验收。
                local_matches_remote = self.article.read_text().rstrip("\n") == self.check.git_output(REPO, "show", f"{sha}:content/posts/{self.slug}.md")
                if not local_matches_remote:
                    return self.fail("verification_failed", "本地旧文与线上对应提交不一致；不覆盖，保留待人工核对")
            source_text = self.check.git_output(REPO, "show", f"{sha}:content/posts/{self.slug}.md")
            self.record("verified", sha=sha, remoteSha=origin_sha, layout="legacy",
                        articleSha256=fingerprint(self.article), localArticleSha256=fingerprint(self.article),
                        sourcesSha256=None, sourceEvidence="legacy_missing", templateEvidence="legacy_visible_fields", live=live, actions=action,
                        matchedEvidence=chosen, lastVerifiedAt=live["checkedAt"], lastRecoveryError="", recoveryFailure=None, error="")
            self.marker.write_text(
                f"# {self.slug} 历史发布事实\n\n- status: verified\n- layout: legacy\n- 日期：{self.day.isoformat()}（Asia/Shanghai）\n"
                f"- URL：{url}\n- 线上对应提交 SHA：{sha}\n- 远端 master SHA：{origin_sha}\n"
                f"- Actions run ID：{action['run']['id']}\n- Actions URL：{action['run']['url']}\n"
                f"- 验收时间：{live['checkedAt']}\n- 验收方式：历史线上正文完整链接与标题证据、部署 run、正文与 CSS 验收\n"
                f"- 正文计数：{json.dumps(live['renderedCounts'], ensure_ascii=False)}\n"
                f"- CSS 验收：{json.dumps(live['stylesheets'], ensure_ascii=False)}\n"
                f"- 线上提交文章 SHA256：{self.state['articleSha256']}\n"
                "- 来源证据：legacy_missing；历史未保存，未补造\n"
                "- 模板证据：legacy_visible_fields；原文章类型、核心亮点、适用场景等已实际显示；未宣称通过新模板强校验\n"
                "- 限制：此证明仅适用于历史线上版，不代表满足新 AI Coding 模板或新来源证据规范。\n"
                f"- 线上验收结果：{json.dumps(live, ensure_ascii=False)}\n", encoding="utf-8")
            return 0
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            return self.fail("verification_failed", str(exc))

    def write_marker(self, live, action):
        evidence = json.loads(self.sources.read_text())
        self.marker.write_text(
            f"# {self.slug} 发布事实\n\n"
            f"- status: verified\n- 日期：{self.day.isoformat()}（Asia/Shanghai）\n"
            f"- 类型：{self.kind}\n- 文章：{self.article}\n- 来源证据：{self.sources}\n"
            f"- 条目数：{len(evidence['entries'])}\n- URL：{live['url']}\n"
            f"- 提交 SHA：{self.state['sha']}\n- Actions run ID：{action['run']['id']}\n"
            f"- Actions URL：{action['run']['url']}\n- 验收时间：{live['checkedAt']}\n"
            f"- HTTP：{live['httpStatus']}\n- 正文计数：{json.dumps(live['renderedCounts'], ensure_ascii=False)}\n"
            f"- CSS 验收：{json.dumps(live['stylesheets'], ensure_ascii=False)}\n"
            f"- 文章 SHA256：{self.state['articleSha256']}\n- 来源 SHA256：{self.state['sourcesSha256']}\n"
            f"- 最后验收结果：{json.dumps(live, ensure_ascii=False)}\n", encoding="utf-8")

    def repair_allowed(self, old_sha, old_text, live, local_text):
        """允许一次渲染修复：已发布版与本地版仅差空行，且线上版式验收确实失败。"""
        if live[0] != 200:
            return False
        strip_blanks = lambda t: "\n".join(line for line in t.rstrip("\n").split("\n") if line.strip())
        if strip_blanks(old_text) != strip_blanks(local_text):
            return False
        try:
            rc, live_result = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "live-check",
                                        str(self.article), "--kind", self.kind], 55)
        except (OSError, ValueError):
            return False
        if rc == 0 and live_result.get("status") == "verified":
            return False
        self.state["repairFromSha"] = old_sha
        self.state["repairReason"] = "已发布版本线上版式验收失败，本次仅补齐空行"
        return True

    def execute(self):
        if not self.article.is_file():
            return self.fail("validation_failed", "缺少当天文章；执行器不生成或编造内容")
        if (not self.sources.is_file() and self.state.get("sourceEvidence") == "legacy_missing"
                or self.state.get("layout") == "legacy"
                or (self.kind == "ai-coding" and "ai-coding-meta" not in self.article.read_text())):
            if not self.sources.is_file():
                return self.verify_legacy()
        try:
            local_text = self.article.read_text()
            _, slug, date, url, headings, _ = self.check.article_info(self.article, self.kind)
            if slug != self.slug or date != self.day.isoformat():
                return self.fail("validation_failed", "文章 slug/日期与本次发布日期不一致")
            # 所有采集判断完成后固定内容身份，后续不得中途更换 HEAD 或文件。
            article_hash, source_hash = fingerprint(self.article), fingerprint(self.sources)
            if self.local_verified():
                try:
                    _, _, remote_sha = self.check.fetch(f"https://api.github.com/repos/xushankun/blog/commits/master")
                    remote_sha = json.loads(remote_sha)["sha"]
                    live_status, _, _ = self.check.fetch(url)
                    action_status, _, action_body = self.check.fetch(f"https://api.github.com/repos/xushankun/blog/actions/runs?branch=master&head_sha={self.state['sha']}&per_page=10")
                    actions = [r for r in json.loads(action_body).get("workflow_runs", []) if r.get("name") == "Deploy Hugo site to GitHub Pages" and r.get("status") == "completed" and r.get("conclusion") == "success"]
                    if remote_sha == self.state["sha"] and live_status == 200 and action_status == 200 and actions:
                        live_rc, live = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "live-check", str(self.article), "--kind", self.kind], 55)
                        if live_rc == 0 and live.get("status") == "verified" and fingerprint(self.article) == article_hash and fingerprint(self.sources) == source_hash:
                            self.state["lastVerifiedAt"] = live["checkedAt"]
                            self.record("verified", remoteSha=remote_sha)
                            return 0
                except (OSError, ValueError, KeyError, subprocess.SubprocessError, json.JSONDecodeError):
                    # 网络暂时不可用不能证明失败；继续一次有限验收，不重新生成。
                    pass
            rc, result = validator_result([sys.executable, str(REPO / "scripts/publish-check.py"), "source-check", str(self.sources)])
            if rc:
                return self.fail("validation_failed", result)
            evidence = json.loads(self.sources.read_text())
            urls = {e["url"] for e in evidence["entries"]}
            _, _, _, _, _, article_links = self.check.article_info(self.article, self.kind)
            if not set(article_links) <= urls:
                return self.fail("validation_failed", "文章链接未全部包含在本次来源证据中")
            rc, result = validator_result([sys.executable, str(REPO / "scripts/publish-check.py"), "validate", str(self.article), "--kind", self.kind, "--repo", str(REPO)])
            if rc:
                return self.fail("validation_failed", result)
            self.record("validated", articleSha256=article_hash, sourcesSha256=source_hash,
                        validation=result, entries=len(headings))
            remote = self.check.git_output(REPO, "config", "--get", "remote.origin.url")
            branch = self.check.git_output(REPO, "branch", "--show-current")
            if remote != REMOTE or branch != "master":
                return self.fail("push_failed", f"远端或分支不符：{remote} / {branch}")
            subprocess.run(["git", "-C", str(REPO), "fetch", "origin"], capture_output=True, text=True, timeout=40, check=True)
            old_commit = self.published_commit()
            if old_commit:
                old_sha, old_text, live = old_commit
                if old_text != local_text.rstrip("\n") or live[0] != 200:
                    if not self.repair_allowed(old_sha, old_text, live, local_text):
                        return self.fail("verification_failed", "当天线上文章或历史提交已存在且不同；停止覆盖，不生成、不推送")
                    # 仅限修复已发布版本的渲染缺陷：旧版本就无法通过线上版式验收。
                    changes = self.check.git_output(REPO, "status", "--porcelain")
                    allowed = {str(self.article.relative_to(REPO)), str(self.article)}
                    unrelated = [line for line in changes.splitlines() if line.strip() not in {f"M {x}" for x in allowed} and line[3:].strip().strip('"') not in allowed]
                    if unrelated:
                        return self.fail("push_failed", "仓库存在其他未提交变更，停止，避免误提交")
                    subprocess.run(["git", "-C", str(REPO), "add", "--", str(self.article.relative_to(REPO))], check=True, capture_output=True)
                    staged = self.check.git_output(REPO, "diff", "--cached", "--name-only")
                    if staged != str(self.article.relative_to(REPO)):
                        return self.fail("push_failed", "暂存区包含其他文件，停止")
                    title = f"fix: repair {self.slug} layout spacing (blank lines around summary/HR)"
                    subprocess.run(["git", "-C", str(REPO), "-c", "user.name=root", "-c", "user.email=root@localhost.localdomain", "commit", "-m", title], check=True, capture_output=True, text=True)
                    sha = self.check.git_output(REPO, "rev-parse", "HEAD")
                    if self.check.git_output(REPO, "show", f"{sha}:content/posts/{self.slug}.md") != local_text.rstrip("\n"):
                        return self.fail("push_failed", "当前 HEAD 不包含本次文章，停止推送")
                    self.record("pushed", sha=sha)
                    push = subprocess.run(["git", "-C", str(REPO), "push", "origin", "master"], capture_output=True, text=True, timeout=45)
                    if push.returncode:
                        return self.fail("push_failed", (push.stdout + push.stderr)[-2000:])
                else:
                    sha = old_sha
            else:
                # 工作树若有其他修改，绝不顺手提交；本命令只处理自己的文件。
                changes = self.check.git_output(REPO, "status", "--porcelain")
                allowed = {str(self.article.relative_to(REPO)), str(self.article)}
                unrelated = [line for line in changes.splitlines() if line.strip() not in {f"M {x}" for x in allowed} and line[3:].strip().strip('"') not in allowed]
                if unrelated:
                    return self.fail("push_failed", "仓库存在其他未提交变更，停止，避免误提交")
                subprocess.run(["git", "-C", str(REPO), "add", "--", str(self.article.relative_to(REPO))], check=True, capture_output=True)
                staged = self.check.git_output(REPO, "diff", "--cached", "--name-only")
                if staged not in ("", str(self.article.relative_to(REPO))):
                    return self.fail("push_failed", "暂存区包含其他文件，停止")
                if staged:
                    title = f"content: publish {'AI daily' if self.kind == 'ai-daily' else 'AI Coding'} {self.day.isoformat()}"
                    subprocess.run(["git", "-C", str(REPO), "-c", "user.name=root", "-c", "user.email=root@localhost.localdomain", "commit", "-m", title], check=True, capture_output=True, text=True)
                sha = self.check.git_output(REPO, "rev-parse", "HEAD")
                # 本地不能推送其他作者已经领先、但不含本次文章的 HEAD。
                if self.check.git_output(REPO, "show", f"{sha}:content/posts/{self.slug}.md") != local_text.rstrip("\n"):
                    return self.fail("push_failed", "当前 HEAD 不包含本次文章，停止推送")
                self.record("pushed", sha=sha)
                push = subprocess.run(["git", "-C", str(REPO), "push", "origin", "master"], capture_output=True, text=True, timeout=45)
                if push.returncode:
                    return self.fail("push_failed", (push.stdout + push.stderr)[-2000:])
            self.record("deploying", sha=sha)
            remote_out = self.check.git_output(REPO, "ls-remote", "origin", "refs/heads/master")
            remote_sha = remote_out.split()[0] if remote_out else ""
            # 远端前进合法；但必须是同一提交或其后代，不能只比较 HEAD。
            contains = subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", sha, remote_sha], capture_output=True).returncode == 0 if remote_sha else False
            if not contains:
                return self.fail("push_failed", "远端缺失本次文章提交")
            action, deploy_error = None, ""
            overall_deadline = time.monotonic() + 90
            for attempt in range(2):
                deadline = overall_deadline
                while time.monotonic() < deadline:
                    try:
                        rc, action = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "actions-check", "--repo", str(REPO), "--sha", sha])
                        if rc == 0 and action.get("status") == "deployed":
                            break
                        deploy_error = json.dumps(action, ensure_ascii=False)
                        run = action.get("run")
                        if run and run.get("status") == "completed" and run.get("conclusion") != "success":
                            break
                    except (subprocess.TimeoutExpired, OSError) as exc:
                        deploy_error = str(exc)
                    time.sleep(min(5, max(0, deadline - time.monotonic())))
                if action and action.get("status") == "deployed":
                    break
                self.state["attempts"].append({"phase": "deploy", "attempt": attempt + 1, "error": deploy_error})
                if attempt == 0 and time.monotonic() < overall_deadline:
                    time.sleep(min(2, max(0, overall_deadline - time.monotonic())))
            if not action or action.get("status") != "deployed":
                return self.fail("deploy_failed", deploy_error or "90 秒内未证明部署成功")
            live, verify_error = None, ""
            for attempt in range(2):
                try:
                    rc, live = run_json([sys.executable, str(REPO / "scripts/publish-check.py"), "live-check", str(self.article), "--kind", self.kind], 55)
                    if rc == 0 and live.get("status") == "verified":
                        break
                    verify_error = json.dumps(live, ensure_ascii=False)
                except (subprocess.TimeoutExpired, OSError) as exc:
                    verify_error = str(exc)
                self.state["attempts"].append({"phase": "live-check", "attempt": attempt + 1, "error": verify_error})
                if attempt == 0:
                    time.sleep(2)
            if not live or live.get("status") != "verified":
                return self.fail("verification_failed", verify_error or "线上正文/样式未通过")
            if not self.article.is_file() or not self.sources.is_file() or fingerprint(self.article) != article_hash or fingerprint(self.sources) != source_hash or self.article.read_text() != local_text:
                return self.fail("verification_failed", "验收期间文件发生变化，不写成功标记")
            self.record("verified", sha=sha, remoteSha=remote_sha, articleSha256=article_hash,
                        sourcesSha256=source_hash, sourceEvidence="provided", layout="fixed", templateEvidence="current_validated",
                        live=live, actions=action, lastVerifiedAt=live["checkedAt"], lastRecoveryError="", recoveryFailure=None, notificationFailed=False, error="")
            self.write_marker(live, action)
            return 0
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            return self.fail("verification_failed" if self.state.get("sha") else "push_failed", str(exc))


def re_status(text):
    match = re.search(r"^(?:- )?status:\s*([^\n]+)", text, re.M)
    return match.group(1).strip().strip("`") if match else ""

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["publish", "verify", "verify-legacy", "plan"])
    parser.add_argument("--kind", choices=KINDS, required=True)
    parser.add_argument("--date", help="YYYY-MM-DD，默认 Asia/Shanghai 当天")
    parser.add_argument("--notify", action="store_true", help="失败时通过已配置的 QQ 通道通知")
    args = parser.parse_args()
    day = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else datetime.now(TZ).date()
    p = Publisher(args.kind, day, args.notify)
    if args.command == "plan":
        result = {"kind": args.kind, "date": day.isoformat(), "required": day.weekday() in (0, 2, 4, 6) if args.kind == "ai-coding" else True,
                  "article": str(p.article), "sources": str(p.sources), "verified": p.local_verified(),
                  "modelCalls": 0, "executor": str(Path(__file__).resolve())}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    try:
        rc = p.verify_existing() if args.command == "verify" else p.verify_legacy() if args.command == "verify-legacy" else p.execute()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        rc = p.fail("verification_failed", str(exc))
    print(json.dumps({"status": p.state["status"], "slug": p.slug, "url": p.state.get("live", {}).get("url"),
                      "sha": p.state.get("sha"), "error": p.state.get("error"), "modelCalls": 0,
                      "state": str(p.state_path), "notification": p.state.get("notification")},
                     ensure_ascii=False))
    return rc

if __name__ == "__main__":
    raise SystemExit(main())
