#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
影视仓 / TVBox 配置自动更新脚本
=================================
功能：
  1. 读取 config/sources.json 中的配置源列表
  2. 对每个源依次尝试"主线 + 备用"多个地址，自动做中文域名 punycode 转换
  3. 校验返回内容是否为合法的 TVBox/影视仓 单仓配置（包含 sites/spiders/lives 等字段）
     或 多仓订阅（顶层含 urls 数组）
  4. 将每个源的最新配置保存到 output/<id>.json
  5. 生成多仓订阅文件 output/多仓订阅.json（可直接填进影视仓的"订阅"或"多仓"）
  6. 生成聚合单仓 output/单仓聚合.json（所有源 sites/lives/parses 合并去重）
  7. 生成 shields 徽章 output/shield.json，并把各源状态写回 README
兼容：本脚本同时兼容 GitHub Actions 自动运行 与 本地手动运行。
在 GitHub Actions 中，环境变量 GITHUB_REPOSITORY 会被自动注入（格式 owner/repo），
用于拼出多仓订阅里指向本仓库 raw 文件的完整 URL。
用法：
  python scripts/update.py
"""
import base64
import datetime
import json
import os
import re
import shutil
import sys
import time
import urllib.parse

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(ROOT, "config", "sources.json")
OUTPUT_DIR = os.path.join(ROOT, "output")

DEFAULT_REPO = "jovian-zhibai/tvbox-sync-config"  # 本地运行时的默认仓库名，GitHub Actions 会用 GITHUB_REPOSITORY 覆盖

# 注意：部分接口的反爬会针对"完整 Chrome UA"下发挑战页，反而用简洁 UA 能正常返回 JSON
USER_AGENT = "Mozilla/5.0"

TIMEOUT = 15  # 单个地址超时（秒）
MAX_RETRIES = 2  # 单个地址最大尝试次数（仅对超时/连接类瞬态错误重试）
RETRY_BACKOFF = 2  # 重试基础等待秒数
URL_INTERVAL = 1.0  # 每个地址之间的小间隔秒数（降低被限流概率）
SOURCE_INTERVAL = 2  # 每个源之间的间隔秒数（降低被限流概率）

# 判定"像 TVBox 单仓配置"的顶层字段
TVBOX_KEYS = ("sites", "spiders", "lives", "store", "exts", "parses", "flags")
# 多仓订阅格式：顶层为 urls 数组
MULTI_KEYS = ("urls", "订阅")


def _strip_js_comments(text: str) -> str:
    """剔除 JSON 中内嵌的 // 行注释（部分接口会在字段后追加免责注释）。"""
    lines = text.split("\n")
    cleaned = [ln for ln in lines if not ln.lstrip().startswith("//")]
    return "\n".join(cleaned)


def _unwrap_image_payload(content: bytes):
    """解开"伪装成图片"的配置。

    有些接口（如饭太硬 www.饭太硬.net/tv）返回的不是 JSON，而是一张真
    JPEG 图片，图片数据之后用 "**" 分隔，再跟一段 base64 编码的 JSON：

        <JPEG 二进制>**<base64 的 JSON>

    这样做的目的是绕过某些网络环境对 .json 的拦截。直接当 JSON 解析必然
    失败，会被误判成"源已失效"，而实际上源一直好好活着。

    仅当内容确实以 JPEG 魔数 FFD8 开头、且含 "**" 时才解包，
    其余情况返回 None，交回常规的 JSON 解析路径。
    """
    if not content.startswith(b"\xff\xd8") or b"**" not in content:
        return None
    tail = content.split(b"**", 1)[1]
    try:
        return base64.b64decode(tail).decode("utf-8", "replace")
    except Exception:
        return None


def parse_json_lenient(text: str):
    """宽容解析：去 BOM/空白、剔 // 注释后优先整体 json.loads；
    若接口返回了拼接的多段 JSON，取第一段有效对象。"""
    text = text.lstrip("\ufeff").strip()
    text = _strip_js_comments(text)
    try:
        # strict=False 允许字符串中出现未转义的控制字符（部分接口的 JSON 不规范）
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        # 兼容"返回了多个 JSON 拼接在一起"的接口
        decoder = json.JSONDecoder(strict=False)
        try:
            obj, _ = decoder.raw_decode(text)
            return obj
        except Exception:
            raise


def idn_encode(url: str) -> str:
    """将 URL 中的中文（国际化）域名转成 punycode，避免 DNS 解析失败。
    例如：http://www.饭太硬.com/tv -> http://www.xn--sss604efuw.com/tv
    """
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    try:
        encoded_host = host.encode("idna").decode("ascii")
    except Exception:
        encoded_host = host  # 已是 ascii 或转换失败，原样使用
    netloc = encoded_host
    if parsed.port:
        netloc = f"{encoded_host}:{parsed.port}"
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
    )


def absolutize_spider(data: dict, source_url: str) -> dict:
    """把相对的 spider 路径改成绝对地址。

    很多配置写 spider: "./jar/pg.jar"，这是相对于**配置文件所在目录**的。
    我们只搬运 JSON、不搬运 jar，TVBox 会以我们仓库的 output/ 为基准去取
    output/jar/pg.jar —— 那是 404，于是站点能显示但一播放就失败。

    这里把相对路径还原到源站的真实地址，例如
      raw.liucn.cc/box/m.json + ./fty.jar  ->  raw.liucn.cc/box/fty.jar
    """
    if not isinstance(data, dict):
        return data
    spider = data.get("spider")
    if not spider or not isinstance(spider, str):
        return data
    # spider 可能带 ";md5;xxx" 后缀，拆出来单独处理
    path, _, suffix = spider.partition(";")

    # 代理前缀经常先于目标站失效，且有两种写法：
    #   gh-proxy.com/https://raw.githubusercontent.com/...   （带协议）
    #   gh-proxy.com/raw.githubusercontent.com/...           （不带协议）
    # 两种都要还原成直连，否则代理挂了 spider 会连带取不到。
    m = re.match(
        r"^https?://(?:gh-proxy\.com|ghproxy\.net|ghproxy\.com|ghp\.ci)/"
        r"(?:(https?)://)?([^/\s]+)(/.*)?$",
        path,
    )
    if m:
        scheme = m.group(1) or "https"
        host = m.group(2)
        rest = m.group(3) or ""
        # 直接还原，不做网络探测。
        # 之前用 HEAD/GET 先探一次直连，但这类探测本身会受网络抖动影响：
        # 同一地址前一次 200、后一次超时，就会退回代理；等代理真正挂掉时
        # spider 已经不可用了。代理只是额外的一跳，目标站才是权威，
        # 所以无条件去掉代理前缀更稳。
        path = f"{scheme}://{host}{rest}"

    if not path.startswith(("./", "../", "/")) and not path.startswith("."):
        base = path  # 已经是绝对地址，直接用
    else:
        base = urllib.parse.urljoin(source_url, path)

    data = dict(data)
    data["spider"] = base + (";" + suffix if suffix else "")
    return data


# 2026-12-02 实测（直连，无代理）：
#   ✅ gh-proxy.com / ghproxy.net / gh-proxy.org / down.nigx.cn
#   ❌ git.yylx.win / ghps.cc / github.moeyy.xyz / gh.jasonzeng.dev / ghproxy.cn
#   ❌ 裸 raw.githubusercontent.com（国内基本打不开）
LIVE_GH_MIRRORS = ("gh-proxy.com", "ghproxy.net", "gh-proxy.org", "down.nigx.cn")
LIVE_GH_MIRROR = "https://gh-proxy.com/"
GH_HOST = "raw.githubusercontent.com"


def normalize_asset_mirror(url):
    """把站点 api/ext/jar、parses 里的 GitHub 资源统一换到实测可用的镜像。

    用户侧是播放器现拉这些地址：镜像挂了或直连 hits 不到，对应站点就播不了。
    所以这里用白名单——只有实测 200 的镜像前缀才保留，其余一律重写成 gh-proxy.com。
    spider 不走这里，见 absolutize_spider 的说明（那里刻意还原成直连）。
    """
    if not isinstance(url, str) or GH_HOST not in url:
        return url
    head, _, tail = url.partition(GH_HOST)
    if any(ok in head for ok in LIVE_GH_MIRRORS):
        return url
    rest = tail.lstrip("/")
    return LIVE_GH_MIRROR + "https://" + GH_HOST + "/" + rest


def audit_mirrors(data) -> list:
    """返回仍指向非白名单 GitHub 镜像的地址，用于收盘前自检。"""
    bad = []

    def walk(o, path=""):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, f"{path}.{k}")
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, f"{path}[{i}]")
        elif isinstance(o, str) and GH_HOST in o:
            head = o.partition(GH_HOST)[0]
            if not any(ok in head for ok in LIVE_GH_MIRRORS):
                bad.append((path, o[:80]))

    walk(data)
    return bad


def normalize_config_assets(data):
    """对单个源配置里的站点/解析地址做镜像归一化（就地修改并返回）。"""
    if not isinstance(data, dict):
        return data
    for s in data.get("sites") or []:
        if isinstance(s, dict):
            for f in ("api", "ext", "jar"):
                if f in s:
                    s[f] = normalize_asset_mirror(s[f])
    for p in data.get("parses") or []:
        if isinstance(p, dict) and "url" in p:
            p["url"] = normalize_asset_mirror(p["url"])
    for lv in data.get("lives") or []:
        if isinstance(lv, dict) and "url" in lv:
            lv["url"] = normalize_asset_mirror(lv["url"])
    # 多仓订阅格式：{"urls":[{"name":..,"url":..}]}，子仓地址同样要过一遍
    for u in data.get("urls") or []:
        if isinstance(u, dict) and "url" in u:
            u["url"] = normalize_asset_mirror(u["url"])
    return data


def is_valid_tvbox_config(data) -> bool:
    """粗略校验：返回内容是否像 TVBox/影视仓 配置（单仓或多仓订阅）。"""
    if not isinstance(data, dict):
        return False
    if any(key in data for key in TVBOX_KEYS):
        return True
    # 多仓订阅格式：{"urls": [{"name":..., "url":...}, ...]}
    if "urls" in data and isinstance(data.get("urls"), list) and data["urls"]:
        return True
    return False


def _should_retry(err: Exception, resp_text_len: int = -1) -> bool:
    """判断失败是否值得重试：
    - 超时/连接类瞬态错误：重试
    - 空响应 / JSON 解析失败（疑似服务端反爬冷却）：重试（加长等待）
    - 4xx/5xx、返回了内容但结构不对（确定性失败）：不重试
    """
    if isinstance(err, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    if isinstance(err, requests.exceptions.HTTPError):
        return False  # 4xx/5xx 为确定性失败
    if isinstance(err, json.JSONDecodeError):
        return True  # 空响应或非 JSON，可能是反爬/冷却，给一次机会
    if resp_text_len <= 0:
        return True  # 没有拿到任何内容
    return False


def fetch_config(url: str, ua: str | None = None) -> dict:
    """抓取单个地址并解析为 JSON dict；失败时抛出异常。

    ua: 可选的自定义 User-Agent。少数源会按 UA 区分返回内容，
        例如饭太硬只在 okhttp UA 下才返回真配置，其他 UA 拿到的是
        HTML 引导页 —— 表面 200 成功，实际全是废数据。
    """
    target = idn_encode(url)
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(
                target,
                headers={
                    "User-Agent": ua or USER_AGENT,
                    "Accept": "application/json,text/plain,*/*",
                },
                timeout=TIMEOUT,
                allow_redirects=True,
            )
            resp.raise_for_status()
            # 少数接口把配置伪装成 JPEG：图片后跟 "**" + base64(JSON)
            unwrapped = _unwrap_image_payload(resp.content)
            data = parse_json_lenient(unwrapped if unwrapped else resp.text)
            if not is_valid_tvbox_config(data):
                raise ValueError("返回内容不是 TVBox 配置（缺少 sites/spiders/lives 或 urls 字段）")
            return data
        except Exception as e:  # noqa: BLE001
            last_err = e
            text_len = len(getattr(resp, "text", "") or "") if "resp" in locals() else -1
            if _should_retry(e, text_len) and attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF * attempt * 2
                print(f"      (第 {attempt} 次失败：{e}，{wait}s 后重试)")
                time.sleep(wait)
            else:
                break
    raise last_err


def _merge_list(fetched, field):
    """合并各源中的列表字段（lives/parses/doh 等），按 name/url 去重。"""
    seen = set()
    out = []
    for _sid, _name, data in fetched:
        for item in data.get(field, []) or []:
            if isinstance(item, dict):
                ident = item.get("name") or item.get("url") or json.dumps(
                    item, ensure_ascii=False, sort_keys=True
                )
            else:
                ident = str(item)
            if ident in seen:
                continue
            seen.add(ident)
            out.append(item)
    return out


def absolutize_site_assets(data: dict, source_url: str) -> dict:
    """把 sites[].api / ext / jar 里的相对路径按**源站**还原成绝对地址。

    为什么必须做：源站配置里常写 ``"jar": "./libs/jar/HCCX.jar"``，这是相对于
    该配置所在目录的。我们把 JSON 搬到自己的 output/ 下之后，TVBox 会以
    tvbox.souljian.cn/output/ 为基准去取 output/libs/jar/HCCX.jar —— 那是 404，
    表现就是「站点能显示，一播放就失败」。

    实测（2026-12-10）：源站 raw.liucn.cc/box/libs/jar/HCCX.jar 返回 200，
    我们站上同路径 404；聚合后 762 个站点条目的 jar/js 引用全部是这种断链。

    只处理真正指向文件的相对路径：
    - ``csp_XBPQ``、``csp_Bili`` 这类是 TVBox 内置类名，不是路径，不能动
    - ``./fty.jar;md5;xxx`` 要保留分号后的 md5 后缀
    """
    sites = data.get("sites")
    if not isinstance(sites, list):
        return data
    for s in sites:
        if not isinstance(s, dict):
            continue
        for field in ("api", "ext", "jar"):
            value = s.get(field)
            if not isinstance(value, str) or not value:
                continue
            path, _, suffix = value.partition(";")
            path = path.strip()
            if not path or path.startswith(("http://", "https://")):
                continue
            # 只认「像文件」的相对路径，避免把 csp_ 类名当路径拼
            looks_like_file = path.startswith(("./", "../")) or (
                "/" in path and path.lower().endswith((".jar", ".js", ".json", ".py", ".txt"))
            )
            if not looks_like_file:
                continue
            resolved = urllib.parse.urljoin(source_url, path)
            if resolved.startswith(("http://", "https://")):
                s[field] = resolved + (";" + suffix if suffix else "")
    return data


def merge_configs(fetched):
    """把多个单仓配置合并成一个聚合单仓：
    - 以第一个成功源为基底（保留 spider/logo/wallpaper 等）
    - sites 按 key 去重，重复 key 加源 id 前缀
    - lives/parses/doh/rules/flags/exts 等列表合并去重
    fetched: [(sid, name, data_dict), ...]
    """
    if not fetched:
        return None
    _base_sid, base_name, base = fetched[0]
    merged = {}
    skip = {"sites", "lives", "parses", "doh", "rules", "flags", "exts", "ads"}
    for k, v in base.items():
        if k not in skip:
            merged[k] = v
    merged["warningText"] = (
        f"本配置由 {len(fetched)} 个公开源自动聚合（含{base_name}等），仅供学习交流，请勿商用"
    )

    seen_keys = set()
    sites = []
    for sid, _name, data in fetched:
        for s in data.get("sites", []) or []:
            if not isinstance(s, dict):
                continue
            key = s.get("key")
            if key is None:
                key = json.dumps(s, ensure_ascii=False, sort_keys=True)
            new_key = key
            if key in seen_keys:
                new_key = f"{sid}_{key}"
            if new_key in seen_keys:
                continue
            seen_keys.add(new_key)
            s = dict(s)
            if new_key != key:
                s["key"] = new_key
            for _f in ("api", "ext", "jar"):
                if _f in s:
                    s[_f] = normalize_asset_mirror(s[_f])
            sites.append(s)
    merged["sites"] = sites

    for field in ("lives", "parses", "doh", "rules", "flags", "exts"):
        merged[field] = _merge_list(fetched, field)
    for p in merged.get("parses") or []:
        if isinstance(p, dict) and "url" in p:
            p["url"] = normalize_asset_mirror(p["url"])

    return merged


README_PATH = os.path.join(ROOT, "README.md")
STATUS_START = "<!-- STATUS_START -->"
STATUS_END = "<!-- STATUS_END -->"


def update_readme(status, ok_count, total):
    """把各源更新状态以表格形式写回 README（在 STATUS_START/END 标记之间）。"""
    if not os.path.exists(README_PATH):
        return
    with open(README_PATH, "r", encoding="utf-8") as f:
        readme = f.read()
    if STATUS_START not in readme or STATUS_END not in readme:
        return  # 未放置标记则不改动

    lines = []
    lines.append(f"> 🔄 最近更新：{status['updated_at']}（北京时间） · 成功 **{ok_count}/{total}** 个源")
    lines.append("")
    lines.append("| 配置源 | 状态 | 使用地址 |")
    lines.append("| --- | --- | --- |")
    for s in status["sources"]:
        if s.get("disabled"):
            lines.append(f"| {s['name']} | ⏸️ 已停用 | 连续失败已下线，等待恢复后自动上线 |")
        elif s.get("cached"):
            lines.append(f"| {s['name']} | 📦 缓存 | 上次成功配置（本次更新未抓到，沿用缓存） |")
        elif s["ok"]:
            lines.append(f"| {s['name']} | ✅ 成功 | `{s['used_url']}` |")
        else:
            err = (s.get("error") or "").replace("|", "/")
            if len(err) > 60:
                err = err[:57] + "..."
            lines.append(f"| {s['name']} | ❌ 失败 | {err} |")
    block = "\n".join(lines)

    prefix = readme.split(STATUS_START, 1)[0]
    suffix = readme.split(STATUS_END, 1)[1]
    new_readme = f"{prefix}{STATUS_START}\n{block}\n{STATUS_END}{suffix}"
    with open(README_PATH, "w", encoding="utf-8") as f:
        f.write(new_readme)


def write_badge(ok_count, total):
    """生成 shields.io endpoint 徽章 JSON。"""
    if total == 0 or ok_count == 0:
        color = "red"
    elif ok_count < total:
        color = "orange"
    else:
        color = "green"
    badge = {
        "schemaVersion": 1,
        "label": "TVBox 配置",
        "message": f"{ok_count}/{total} 可用",
        "color": color,
    }
    with open(os.path.join(OUTPUT_DIR, "shield.json"), "w", encoding="utf-8") as f:
        json.dump(badge, f, ensure_ascii=False, indent=2)


def main() -> int:
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # 东八区时间，便于阅读
    tz = datetime.timezone(datetime.timedelta(hours=8))
    now_str = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")

    # GitHub Actions 中自动注入 GITHUB_REPOSITORY=owner/repo
    repo = (
        os.environ.get("GITHUB_REPOSITORY")
        or os.environ.get("REPO")
        or DEFAULT_REPO
    )
    raw_base = f"https://gh-proxy.org/https://raw.githubusercontent.com/{repo}/main/output"

    status = {"updated_at": now_str, "repo": repo, "sources": []}
    subscriptions = []
    fetched = []  # [(sid, name, data_dict), ...] 用于聚合单仓

    ok_count = 0
    for src in cfg.get("sources", []):
        name = src.get("name", "未知")
        sid = src.get("id", name)
        urls = src.get("urls", [])

        # health.py 会把连续失败的源标记为 enabled=false；跳过它们，
        # 但保留在配置文件里，恢复后可以直接改回来。
        if src.get("enabled", True) is False:
            print(f"[SKIP] {name}  已被健康检查下线")
            status["sources"].append(
                {"id": sid, "name": name, "ok": False, "used_url": None,
                 "error": "已停用（健康检查连续失败）", "disabled": True}
            )
            continue

        entry = {"id": sid, "name": name, "ok": False, "used_url": None, "error": None}
        saved = False
        src_ua = src.get("ua")

        for url in urls:
            try:
                data = fetch_config(url, ua=src_ua)
                data = absolutize_spider(data, url)
                data = absolutize_site_assets(data, url)
                out_path = os.path.join(OUTPUT_DIR, f"{sid}.json")
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump(normalize_config_assets(data), f, ensure_ascii=False, indent=2)
                entry["ok"] = True
                entry["used_url"] = url
                entry["error"] = None
                subscriptions.append(
                    {"name": name, "url": f"{raw_base}/{sid}.json"}
                )
                fetched.append((sid, name, data))
                ok_count += 1
                saved = True
                print(f"[OK]   {name} <- {url}")
                break
            except Exception as e:  # noqa: BLE001
                print(f"[FAIL] {name}  {url}  ->  {e}")
                entry["error"] = str(e)

            # 地址之间稍作间隔，避免被限流
            time.sleep(URL_INTERVAL)

        if not saved:
            # 所有地址都失败：尝试使用上一次成功抓取的缓存文件
            cache_path = os.path.join(OUTPUT_DIR, f"{sid}.json")
            if os.path.exists(cache_path):
                try:
                    with open(cache_path, "r", encoding="utf-8") as f:
                        cached = json.load(f)
                    if is_valid_tvbox_config(cached):
                        subscriptions.append(
                            {"name": name, "url": f"{raw_base}/{sid}.json"}
                        )
                        fetched.append((sid, name, cached))
                        entry["ok"] = True
                        entry["cached"] = True
                        entry["used_url"] = "(缓存)"
                        ok_count += 1
                        saved = True
                        print(f"[CACHE] {name}  使用上次缓存配置")
                except Exception:
                    pass
            if not saved:
                entry["error"] = entry["error"] or "所有地址均失败"
                print(f"[FAIL] {name}  全部地址失败")
        status["sources"].append(entry)

        # 源之间稍作间隔，避免集中请求被限流
        time.sleep(SOURCE_INTERVAL)

    # 清理已从配置里删掉的源留下的过期产物，
    # 否则那些订阅地址依然返回 200，用户会一直拿到早已下线的旧数据。
    keep_files = {f"{src.get('id', src.get('name'))}.json" for src in cfg.get("sources", [])}
    keep_files |= {"多仓订阅.json", "单仓聚合.json", "multi.json", "all.json", "status.json", "shield.json"}
    for fname in os.listdir(OUTPUT_DIR):
        if not fname.endswith(".json") or fname in keep_files:
            continue
        stale = os.path.join(OUTPUT_DIR, fname)
        try:
            os.remove(stale)
            print(f"[CLEAN] 删除过期产物 {fname}")
        except OSError as e:
            print(f"[WARN] 无法删除 {fname}: {e}", file=sys.stderr)

    # 生成多仓订阅文件（影视仓"订阅/多仓"格式）
    sub_path = os.path.join(OUTPUT_DIR, "多仓订阅.json")
    with open(sub_path, "w", encoding="utf-8") as f:
        json.dump({"urls": subscriptions}, f, ensure_ascii=False, indent=2)
    # ASCII 别名：用户手输地址时中文名要 URL 编码才能打开，短路径才是分发入口
    shutil.copyfile(sub_path, os.path.join(OUTPUT_DIR, "multi.json"))

    # 生成聚合单仓文件（把所有成功源的 sites/lives/parses 合并成一个单仓）
    merged = merge_configs(fetched)
    merged_path = os.path.join(OUTPUT_DIR, "单仓聚合.json")
    if merged is not None:
        with open(merged_path, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        shutil.copyfile(merged_path, os.path.join(OUTPUT_DIR, "all.json"))
        print(f"聚合单仓：{merged_path}（共 {len(merged.get('sites', []))} 个站点）")
        # 回归防护：sites 里的 ./ 相对路径会以本站为基准解析，必然 404，
        # 表现为「站点能显示、一播放就失败」。数量不为零说明上游格式变了，
        # absolutize_site_assets 需要跟着改。
        leftover = [
            s.get(f)
            for s in (merged.get("sites") or [])
            if isinstance(s, dict)
            for f in ("api", "ext", "jar")
            if isinstance(s.get(f), str) and s[f].startswith("./")
        ]
        if leftover:
            print(f"[WARN] 聚合后仍有 {len(leftover)} 个 ./ 相对资产引用，会让播放失败")
            print(f"       样例：{leftover[:3]}")

    # 生成更新状态文件（时间取全部抓取完成之后）
    # 停用/让位的源留给 README 与健康检查，站点状态里不展示，避免把备用源显示成离线。
    status["updated_at"] = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    public_status = dict(status)
    public_status["sources"] = [s for s in status["sources"] if not s.get("disabled")]
    with open(os.path.join(OUTPUT_DIR, "status.json"), "w", encoding="utf-8") as f:
        json.dump(public_status, f, ensure_ascii=False, indent=2)

    # 生成 shields 徽章并更新 README 状态表
    total = len(cfg.get("sources", []))
    write_badge(ok_count, total)
    update_readme(status, ok_count, total)

    print("\n" + "=" * 50)
    print(f"本次更新：{ok_count}/{total} 个源成功")
    print(f"多仓订阅：{sub_path}")
    if ok_count == 0:
        print("没有任何源更新成功，返回非 0 退出码。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
