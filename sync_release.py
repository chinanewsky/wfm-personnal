#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Release -> Gitee Release 同步器（Python 标准库，零第三方依赖）。

既能被 GitHub Actions 调用，也能在本机 / FNOS 服务器上用 crontab 定时轮询。
幂等：已存在的 Release 不重复创建，同名同大小的附件不重复上传。

用法示例：
  export GITEE_TOKEN=xxxxxxxx
  python sync_release.py --github owner/repo --gitee owner/repo --dry-run
  python sync_release.py --github owner/repo --gitee owner/repo --tag v1.2.0
  python sync_release.py --github owner/repo --gitee owner/repo --include-prerelease --split-large-mb 95
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

GH_API = "https://api.github.com"
GT_API = "https://gitee.com/api/v5"
CHUNK = 1024 * 1024
GITEE_MAX_ATTACH_MB = 100  # Gitee 普通仓库单附件上限（GVP 200MB）


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"[!] {msg}", file=sys.stderr, flush=True)


class HttpError(RuntimeError):
    def __init__(self, code: int, detail: str, url: str) -> None:
        super().__init__(f"HTTP {code} ({url}): {detail[:400]}")
        self.code = code


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """跨主机重定向时剥离 Authorization，防止把令牌带给 CDN。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old_host = urllib.parse.urlparse(req.full_url).netloc
            new_host = urllib.parse.urlparse(newurl).netloc
            if old_host != new_host:
                new.headers.pop("Authorization", None)
        return new


OPENER = urllib.request.build_opener(SafeRedirectHandler())


def _urlopen(method: str, url: str, *, data=None, headers=None, timeout=120):
    safe_url = url.split("?")[0]  # 日志/异常里绝不回显 access_token
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        return OPENER.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise HttpError(e.code, detail, safe_url) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"网络请求失败 ({safe_url}): {e.reason}") from e


def _json_response(resp) -> dict | list:
    raw = resp.read()
    if not raw.strip():
        return {}
    return json.loads(raw.decode("utf-8"))


def download_stream(url: str, dest: Path, *, headers=None, timeout=300) -> tuple[int, str]:
    """流式下载并计算 sha256，返回 (size, sha256)。"""
    with _urlopen("GET", url, headers=headers, timeout=timeout) as resp, dest.open("wb") as out:
        sha = hashlib.sha256()
        total = 0
        while True:
            block = resp.read(CHUNK)
            if not block:
                break
            out.write(block)
            sha.update(block)
            total += len(block)
    return total, sha.hexdigest()


class GitHubClient:
    def __init__(self, token: str | None, owner: str, repo: str) -> None:
        self.token = token
        self.owner = owner
        self.repo = repo
        self.base = f"{GH_API}/repos/{owner}/{repo}"

    def _headers(self, accept="application/vnd.github+json") -> dict:
        h = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "gitee-release-sync"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def list_releases(self) -> list[dict]:
        items: list[dict] = []
        for page in range(1, 21):
            url = f"{self.base}/releases?per_page=100&page={page}"
            with _urlopen("GET", url, headers=self._headers()) as resp:
                batch = _json_response(resp)
            if not isinstance(batch, list) or not batch:
                break
            items.extend(batch)
            if len(batch) < 100:
                break
        return items

    def download_asset(self, asset: dict, dest: Path) -> tuple[int, str]:
        url = asset.get("browser_download_url")
        if not url:
            raise RuntimeError(f"GitHub 附件缺少下载地址: {asset.get('name')}")
        try:
            return download_stream(url, dest)
        except HttpError as e:
            # 私有仓库的 browser_download_url 可能 404，退回 assets API
            if e.code in (401, 403, 404) and self.token:
                api_url = f"{self.base}/releases/assets/{asset['id']}"
                return download_stream(api_url, dest, headers=self._headers("application/octet-stream"))
            raise


class GiteeClient:
    def __init__(self, token: str, owner: str, repo: str) -> None:
        if not token:
            raise RuntimeError("缺少 GITEE_TOKEN（Gitee 设置 -> 私人令牌，需 projects / releases 权限）")
        self.token = token
        self.base = f"{GT_API}/repos/{owner}/{repo}"

    def _url(self, path: str, params: dict | None = None) -> str:
        query = dict(params or {})
        query["access_token"] = self.token
        return f"{self.base}/{path.lstrip('/')}?{urllib.parse.urlencode(query)}"

    def _json(self, method: str, path: str, *, params=None, payload=None, allow_empty=False):
        headers = {"Accept": "application/json", "User-Agent": "gitee-release-sync"}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        with _urlopen(method, self._url(path, params), data=data, headers=headers) as resp:
            raw = resp.read()
        if not raw.strip():
            return {} if allow_empty else None
        return json.loads(raw.decode("utf-8"))

    def list_releases(self) -> list[dict]:
        items: list[dict] = []
        for page in range(1, 21):
            batch = self._json("GET", "releases", params={"per_page": 100, "page": page})
            if not isinstance(batch, list) or not batch:
                break
            items.extend(batch)
            if len(batch) < 100:
                break
        return items

    def get_tag_commit(self, tag: str) -> str | None:
        """Gitee 上已有同名 tag 时取其指向的 commit，避免创建 Release 时移动 tag。"""
        for page in range(1, 6):
            batch = self._json("GET", "tags", params={"per_page": 100, "page": page})
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                if item.get("name") == tag:
                    return (item.get("commit") or {}).get("sha")
            if len(batch) < 100:
                break
        return None

    def create_release(self, tag: str, name: str, body: str, target: str, prerelease: bool) -> dict:
        return self._json("POST", "releases", payload={
            "tag_name": tag,
            "name": name,
            "body": body,
            "target_commitish": target,
            "prerelease": prerelease,
        })

    def update_release(self, rid: int, tag: str, name: str, body: str, target: str, prerelease: bool) -> dict:
        # Gitee 的 PATCH 是整体更新，tag_name / name / target_commitish 必须一并带上
        return self._json("PATCH", f"releases/{rid}", payload={
            "tag_name": tag,
            "name": name,
            "body": body,
            "target_commitish": target,
            "prerelease": prerelease,
        })

    def delete_release(self, rid: int) -> None:
        self._json("DELETE", f"releases/{rid}", allow_empty=True)

    def list_attachments(self, rid: int) -> list[dict]:
        items: list[dict] = []
        for page in range(1, 21):
            batch = self._json("GET", f"releases/{rid}/attach_files", params={"per_page": 100, "page": page})
            if not isinstance(batch, list) or not batch:
                break
            items.extend(batch)
            if len(batch) < 100:
                break
        return items

    def delete_attachment(self, rid: int, aid: int) -> None:
        self._json("DELETE", f"releases/{rid}/attach_files/{aid}", allow_empty=True)

    def upload_attachment(self, rid: int, file_path: Path, display_name: str | None = None, timeout=600) -> dict:
        """multipart 上传，临时文件拼装避免大附件吃内存；不做重试以免重复附件。"""
        name = display_name or file_path.name
        boundary = uuid.uuid4().hex
        fd, tmp_name = tempfile.mkstemp(prefix="gitee_mp_")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n'
                    f'{self.token}\r\n'.encode("utf-8")
                )
                out.write(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                    f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode("utf-8")
                )
                with file_path.open("rb") as src:
                    while True:
                        block = src.read(CHUNK)
                        if not block:
                            break
                        out.write(block)
                out.write(f"\r\n--{boundary}--\r\n".encode("utf-8"))

            headers = {
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Content-Length": str(os.path.getsize(tmp_name)),
                "Accept": "application/json",
            }
            with open(tmp_name, "rb") as fp:
                with _urlopen("POST", self._url(f"releases/{rid}/attach_files"),
                              data=fp, headers=headers, timeout=timeout) as resp:
                    raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw.strip() else {}
        finally:
            os.unlink(tmp_name)


def asset_name(asset: dict) -> str:
    return str(asset.get("name") or asset.get("filename") or "")


def asset_size(asset: dict) -> int:
    try:
        return int(asset.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def split_file(local: Path, original_name: str, split_mb: int) -> list[tuple[Path, str]]:
    """把大文件按 split_mb 切片，并生成 SHA256SUMS.txt 与 GITEE_DOWNLOAD.md。"""
    limit = int(split_mb * 1024 * 1024)
    size = local.stat().st_size
    items: list[tuple[Path, str]] = []
    sums = []
    with local.open("rb") as src:
        idx = 1
        while True:
            remaining = limit
            part_name = f"{original_name}.{idx:03d}"
            part_path = local.parent / part_name
            sha = hashlib.sha256()
            written = 0
            with part_path.open("wb") as out:
                while remaining > 0:
                    block = src.read(min(CHUNK, remaining))
                    if not block:
                        break
                    out.write(block)
                    sha.update(block)
                    written += len(block)
                    remaining -= len(block)
            if written == 0:
                part_path.unlink(missing_ok=True)
                break
            sums.append(f"{sha.hexdigest()}  {part_name}")
            items.append((part_path, part_name))
            idx += 1

    full_sha = hashlib.sha256()
    with local.open("rb") as src:
        for block in iter(lambda: src.read(CHUNK), b""):
            full_sha.update(block)
    sums.insert(0, f"{full_sha.hexdigest()}  {original_name}")

    sums_path = local.parent / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums) + "\n", encoding="utf-8")
    items.append((sums_path, "SHA256SUMS.txt"))

    guide = (
        f"# 分卷合并说明\n\n"
        f"原文件 `{original_name}`（{size} 字节，SHA256 `{full_sha.hexdigest()}`）"
        f"超过 Gitee 单附件 {GITEE_MAX_ATTACH_MB}MB 上限，已拆分为 {len(items) - 2} 个分卷。\n\n"
        f"Windows 合并：\n\n"
        f"```cmd\ncopy /b {original_name}.001 + {original_name}.002 + ... {original_name}\n```\n\n"
        f"Linux / macOS 合并：\n\n"
        f"```bash\ncat {original_name}.0* > {original_name}\n```\n\n"
        f"合并后用 `SHA256SUMS.txt` 校验。\n"
    )
    guide_path = local.parent / "GITEE_DOWNLOAD.md"
    guide_path.write_text(guide, encoding="utf-8")
    items.append((guide_path, "GITEE_DOWNLOAD.md"))
    return items


def gitee_asset_matches(asset: dict, expect_size: int, expect_sha: str | None, verify_sha: bool) -> bool:
    if asset_size(asset) != expect_size:
        return False
    if not verify_sha:
        return True
    url = asset.get("browser_download_url") or asset.get("download_url")
    if not url:
        return False
    try:
        with tempfile.TemporaryDirectory() as td:
            _, sha = download_stream(url, Path(td) / "check")
        return sha == expect_sha
    except Exception as e:
        warn(f"远端附件校验失败（将重新上传）: {asset_name(asset)} - {e}")
        return False


def sync(args) -> int:
    gh_owner, gh_repo = args.github.split("/", 1)
    gt_owner, gt_repo = args.gitee.split("/", 1)
    gh = GitHubClient(args.github_token, gh_owner, gh_repo)
    gt = GiteeClient(args.gitee_token, gt_owner, gt_repo)

    log(f"源: github.com/{gh_owner}/{gh_repo}  ->  目标: gitee.com/{gt_owner}/{gt_repo}")
    gh_releases = [r for r in gh.list_releases() if not r.get("draft")]
    if not args.include_prerelease:
        gh_releases = [r for r in gh_releases if not r.get("prerelease")]
    if args.tag:
        gh_releases = [r for r in gh_releases if r.get("tag_name") == args.tag]
    if args.limit:
        gh_releases = gh_releases[: args.limit]
    gh_releases.sort(key=lambda r: r.get("created_at") or "")
    log(f"GitHub 待同步 Release: {len(gh_releases)} 个"
        + ("" if args.include_prerelease else "（已跳过预发布，Gitee 的 /releases/latest 不跳过预发布）"))

    gt_by_tag = {r["tag_name"]: r for r in gt.list_releases() if r.get("tag_name")}
    stats = {"created": 0, "updated": 0, "uploaded": 0, "skipped_asset": 0, "skipped_large": 0}

    for rel in gh_releases:
        tag = rel["tag_name"]
        name = rel.get("name") or tag
        body = rel.get("body") or ""
        prerelease = bool(rel.get("prerelease"))
        if args.append_source and rel.get("html_url"):
            body = f"{body}\n\n---\n同步自 GitHub: {rel['html_url']}".strip()

        existing = gt_by_tag.get(tag)
        created_now = False
        if existing is None:
            target = gt.get_tag_commit(tag) or rel.get("target_commitish") or args.default_branch
            log(f"[+] 创建 Release {tag} (target={target})")
            if not args.dry_run:
                try:
                    existing = gt.create_release(tag, name, body, target, prerelease)
                except HttpError as e:
                    raise RuntimeError(
                        f"创建 Gitee Release {tag} 失败：请确认该 tag 与 commit 已推送到 Gitee"
                        f"（git push gitee --tags），且 target_commitish={target} 有效。原始错误：{e}"
                    ) from e
                created_now = True
                stats["created"] += 1
                gt_by_tag[tag] = existing
        else:
            rid = existing["id"]
            target = rel.get("target_commitish") or existing.get("target_commitish") or args.default_branch
            changed = (
                existing.get("name") != name
                or (existing.get("body") or "") != body
                or bool(existing.get("prerelease")) != prerelease
            )
            if args.update_existing and changed:
                log(f"[~] 更新 Release {tag}")
                if not args.dry_run:
                    gt.update_release(int(rid), tag, name, body, target, prerelease)
                    stats["updated"] += 1
            else:
                log(f"[=] Release 已存在 {tag}")

        if args.no_assets or existing is None:
            continue

        rid = int(existing["id"])
        gt_assets = gt.list_attachments(rid)
        try:
            for asset in rel.get("assets") or []:
                aname = asset.get("name") or ""
                asize = int(asset.get("size") or 0)
                digest = asset.get("digest") or ""
                expect_sha = digest.split(":", 1)[1] if digest.startswith("sha256:") else None
                same = [a for a in gt_assets if asset_name(a) == aname and asset_size(a) == asize]
                if same and any(gitee_asset_matches(a, asize, expect_sha, args.verify_sha256) for a in same):
                    log(f"    [=] 附件已存在 {aname}")
                    stats["skipped_asset"] += 1
                    continue

                limit_mb = args.split_large_mb or GITEE_MAX_ATTACH_MB
                if asize > limit_mb * 1024 * 1024:
                    warn(f"跳过超限附件 {tag}/{aname}（{asize / 1048576:.1f} MB）"
                         f"；使用 --split-large-mb 95 可自动分卷")
                    stats["skipped_large"] += 1
                    continue

                if args.dry_run:
                    log(f"    [dry-run] 将上传 {aname} ({asize / 1048576:.1f} MB)")
                    continue

                with tempfile.TemporaryDirectory(prefix="ghsync_") as td:
                    local = Path(td) / aname
                    dl_size, dl_sha = gh.download_asset(asset, local)
                    if dl_size != asize:
                        raise RuntimeError(f"下载大小不符 {aname}: 预期 {asize}, 实际 {dl_size}")
                    if expect_sha and expect_sha != dl_sha:
                        raise RuntimeError(f"下载校验失败 {aname}: sha256 不匹配")

                    if args.split_large_mb and dl_size > args.split_large_mb * 1024 * 1024:
                        items = split_file(local, aname, args.split_large_mb)
                        log(f"    [~] {aname} 超出 {args.split_large_mb}MB，拆为 {len(items) - 2} 卷")
                    else:
                        items = [(local, aname)]

                    for path, disp in items:
                        dup = [a for a in gt_assets if asset_name(a) == disp
                               and asset_size(a) == path.stat().st_size]
                        if dup:
                            log(f"    [=] 附件已存在 {disp}")
                            continue
                        log(f"    [+] 上传 {disp} ({path.stat().st_size / 1048576:.1f} MB)")
                        gt.upload_attachment(rid, path, disp)
                        stats["uploaded"] += 1
                        gt_assets = gt.list_attachments(rid)
        except Exception:
            if args.atomic and created_now:
                warn(f"附件同步失败，回滚刚创建的空壳 Release {tag}")
                try:
                    gt.delete_release(rid)
                except Exception as cleanup_err:
                    warn(f"回滚失败，请手动删除 Gitee Release {tag}: {cleanup_err}")
            raise

    log(f"完成: 新建 {stats['created']} / 更新 {stats['updated']} / 上传附件 {stats['uploaded']} "
        f"/ 已有附件跳过 {stats['skipped_asset']} / 超限跳过 {stats['skipped_large']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="GitHub Release 自动同步到 Gitee")
    p.add_argument("--github", default=os.environ.get("GITHUB_REPOSITORY", ""),
                   help="GitHub 仓库 owner/repo（默认取 GITHUB_REPOSITORY）")
    p.add_argument("--gitee", default=(
        f"{os.environ.get('GITEE_OWNER', '')}/{os.environ.get('GITEE_REPO', '')}"
        if os.environ.get("GITEE_OWNER") and os.environ.get("GITEE_REPO") else ""),
        help="Gitee 仓库 owner/repo（或环境变量 GITEE_OWNER / GITEE_REPO）")
    p.add_argument("--token", default=os.environ.get("GITEE_TOKEN", ""), help="Gitee 私人令牌")
    p.add_argument("--github-token", default=os.environ.get("GITHUB_TOKEN", ""),
                   help="GitHub token（可选，用于私有仓库和提额）")
    p.add_argument("--tag", help="只同步指定 tag")
    p.add_argument("--limit", type=int, help="只同步最近 N 个 Release")
    p.add_argument("--include-prerelease", action="store_true", help="同步预发布版本（默认跳过）")
    p.add_argument("--no-assets", action="store_true", help="不同步附件，仅同步标题和说明")
    p.add_argument("--update-existing", action="store_true", help="已有 Release 的标题/说明变化时更新")
    p.add_argument("--verify-sha256", action="store_true", help="比对同名同大小远端附件的内容哈希")
    p.add_argument("--split-large-mb", type=int, default=0,
                   help="超过该 MB 的附件自动分卷（推荐 95）；默认 0 表示超限跳过")
    p.add_argument("--default-branch", default="master", help="target_commitish 缺失时的兜底分支")
    p.add_argument("--append-source", action="store_true", help="在正文末尾追加 GitHub 源链接")
    p.add_argument("--atomic", action="store_true", help="新建 Release 后附件失败则删除该空壳")
    p.add_argument("--dry-run", action="store_true", help="只打印计划，不执行写操作")
    return p


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args()
    if not args.github or "/" not in args.github:
        log("错误: 请用 --github 或 GITHUB_REPOSITORY 指定 owner/repo")
        return 2
    if not args.gitee or "/" not in args.gitee:
        log("错误: 请用 --gitee 或 GITEE_OWNER / GITEE_REPO 指定 owner/repo")
        return 2
    args.gitee_token = args.token
    try:
        return sync(args)
    except Exception as e:
        warn(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
