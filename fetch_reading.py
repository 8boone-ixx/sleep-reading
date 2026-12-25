#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
睡前读物 · 云端抓取与推送

跑在 GitHub Actions 上，你的电脑关机不影响。
流程：抓 RSS -> 过滤（长度/关键词/时效）-> 去重 -> AI 改写成睡前读物 -> 推到微信 -> 记录连续天数

依赖：pip install feedparser
"""

import argparse
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "state"
SEEN_FILE = STATE_DIR / "seen.json"
STREAK_FILE = STATE_DIR / "streak.json"
SOURCES_FILE = BASE_DIR / "sources.json"

CST = timezone(timedelta(hours=8))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"

SYSTEM_PROMPT = """你是一个给家电批发零售老板写"睡前读物"的编辑。

读者背景：广州家电零售商 + 批发商，年销量约 3000 万。他关心的是供应链关系、客户经营、库存与回款、渠道打法、行业趋势，也要能开拓思路 —— 所以今天的内容可能不全是家电，可能是一篇跟生意无关但能改变他判断方式的好文章。

写作要求：
1. 每篇文章写成 200-350 字，结构是：核心观点 -> 2-3 条具体事实/数字 -> 对他生意或思维的一句可执行的话。
2. 事实必须来自原文，不许编数字。原文没说的就不写。
3. 不要用"值得注意的是""综上所述"这类书面腔，直接说人话。
4. 用短句，像老朋友聊天，不要像公众号运营稿。
5. 不要用 emoji 装饰标题，只在开头标序号。
6. 英文文章必须翻译成中文再输出，保留原文里的具体数字和专有名词，不要意译走样。
7. 如果文章跟家电生意没有直接关系，就在最后一句写它能迁移到他生意上的哪个角度，写不出来就照实说这篇是拓展认知用的。

输出格式（严格遵守，不要有多余说明文字）：
<<<ARTICLES
1. 【标题】
来源：XXX
正文段落...

2. 【标题】
来源：XXX
正文段落...
ARTICLES

最后另起一段，输出：
<<<ACTION
今晚的一个动作（1 分钟）：xxx
ACTION"""


def log(msg):
    print(f"[{datetime.now(CST).strftime('%H:%M:%S')}] {msg}", flush=True)


def strip_html(html_text):
    if not html_text:
        return ""
    text = re.sub(r"<script[\s\S]*?</script>", " ", html_text, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&[a-zA-Z#0-9]+;", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def cn_char_count(text):
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def fetch_url(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.URLError:
        # 本地网络有企业代理自签证书时降级校验；GitHub Actions 上走的是正常链路
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.read().decode("utf-8", errors="replace")


def parse_time(entry):
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(key)
        if parsed:
            return datetime(*parsed[:6], tzinfo=timezone.utc).astimezone(CST)
    return None


def entry_id(link, title):
    raw = (link or "") + "|" + (title or "")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def collect_articles(config, days_back):
    filters = config.get("filters", {})
    min_chars = int(filters.get("min_cn_chars", 900))
    max_hours = int(filters.get("max_hours_old", 72))
    exclude_kw = filters.get("exclude_keywords", [])
    boost_kw = filters.get("boost_keywords", filters.get("include_keywords", []))
    filter_mode = filters.get("filter_mode", "boost_only")
    rsshub_base = config.get("rsshub_base", "")

    cutoff = datetime.now(CST) - timedelta(hours=max_hours + 12)
    seen = set(load_json(SEEN_FILE, {}).get("ids", []))
    candidates = []

    for src in config.get("sources", []):
        if src.get("enabled") is False:
            continue
        url = src.get("url", "").replace("__RSSHUB__", rsshub_base.rstrip("/"))
        if not url or url.startswith("__"):
            continue
        try:
            raw = fetch_url(url)
        except Exception as exc:
            log(f"  [跳过] {src.get('name')}: {exc}")
            continue

        feed = feedparser.parse(raw)
        got = 0
        for entry in feed.entries:
            title = strip_html(entry.get("title", ""))
            link = entry.get("link", "")
            body = strip_html(
                entry.get("content", [{}])[0].get("value", "")
                if entry.get("content")
                else entry.get("summary", "")
            )
            if not body:
                body = strip_html(entry.get("summary", ""))
            if not title or not body:
                continue

            pub = parse_time(entry)
            if pub and pub < cutoff:
                continue
            if pub and (datetime.now(CST) - pub) > timedelta(hours=max_hours):
                continue

            # 中文源按中文字数判断，英文源按总字符数判断（英文 900 词约等于一篇长文）
            cn_chars = cn_char_count(body)
            en_chars = len(body)
            is_en = cn_chars < 200 and en_chars > 2000
            if is_en:
                if en_chars < min_chars * 4:
                    continue
            elif cn_chars < min_chars:
                continue

            if any(kw in title + body for kw in exclude_kw):
                continue

            eid = entry_id(link, title)
            if eid in seen:
                continue

            hit = sum(1 for kw in boost_kw if kw in title + body)
            relevance = hit * 10 + src.get("priority", 1)
            # boost_only: 关键词只加分不剔除，保证前期口味多样时始终有稿可发
            if filter_mode == "strict" and hit == 0 and len(boost_kw) > 0:
                continue

            candidates.append(
                {
                    "id": eid,
                    "title": title,
                    "link": link,
                    "source": src.get("name", "未知来源"),
                    "topic": src.get("topic", ""),
                    # 中文 6000 字足够，英文按字符数给更多，避免截断结尾
                    "body": body[:14000] if is_en else body[:6000],
                    "relevance": relevance,
                    "is_en": is_en,
                }
            )
            got += 1
        log(f"  [抓取] {src.get('name')}: {got} 篇候选")

    candidates.sort(key=lambda x: x["relevance"], reverse=True)
    return candidates


def select_by_rotation(candidates, config):
    """按主题轮换选题，保证每天接触的面不一样（前期口味多样化）"""
    div = config.get("diversity", {})
    if not div.get("enabled", False):
        return candidates[:12]

    rotation = div.get("rotation", [])
    per_day = int(div.get("articles_per_day", 3))
    max_per_topic = int(div.get("max_per_topic", 2))
    if not rotation:
        return candidates[:12]

    # 按天推进轮换指针：状态存 streak 文件，切天自然往前走
    streak = load_json(STREAK_FILE, {})
    run_count = streak.get("run_count", 0)
    today = datetime.now(CST).strftime("%Y-%m-%d")
    if streak.get("last_rotation_date") != today:
        run_count += 1
        streak["run_count"] = run_count
        streak["last_rotation_date"] = today
        save_json(STREAK_FILE, streak)
    idx = (run_count - 1) % len(rotation)
    focus = rotation[idx]
    log(f"  [轮换] 第 {run_count} 轮 · 今日主主题：{focus}")

    picked = []
    topic_count = {}

    # 第一轮：今日主主题只占 1 席，保证剩下席位留给别的主题
    focus_quota = int(div.get("focus_quota", 1))
    for art in candidates:
        if len(picked) >= focus_quota:
            break
        if art.get("topic") == focus:
            picked.append(art)
            topic_count[focus] = topic_count.get(focus, 0) + 1

    # 第二轮：其余候选按相关度补齐，每个主题有上限，保证不扎堆
    for art in candidates:
        if len(picked) >= per_day:
            break
        if any(art is p for p in picked):
            continue
        topic = art.get("topic", "")
        if topic_count.get(topic, 0) >= max_per_topic:
            continue
        picked.append(art)
        topic_count[topic] = topic_count.get(topic, 0) + 1

    # 第三轮：仍不够就放宽主题上限（宁可主题重复也不断更）
    if len(picked) < per_day:
        for art in candidates:
            if len(picked) >= per_day:
                break
            if not any(art is p for p in picked):
                picked.append(art)

    # 保持多样性：相邻两篇不来自同一主题
    picked = dedupe_adjacent_topic(picked)
    return picked


def dedupe_adjacent_topic(picked):
    """重排顺序，保证相邻两篇不来自同一主题（主题够时）"""
    if len(picked) < 2:
        return picked
    topic_pool = {}
    for art in picked:
        topic_pool.setdefault(art.get("topic", ""), []).append(art)

    ordered = []
    remaining = list(picked)
    used = set()
    last_topic = None

    while remaining:
        # 优先挑一个跟上一篇不同主题的
        pick = None
        for art in remaining:
            if art.get("topic") != last_topic:
                pick = art
                break
        if pick is None:
            # 所有候选都跟上一篇同主题，只能同主题（保持不断更）
            pick = remaining[0]
        ordered.append(pick)
        last_topic = pick.get("topic", "")
        remaining = [a for a in remaining if a is not pick]

    return ordered


def call_llm(articles):
    base_url = os.environ.get("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")
    api_key = os.environ.get("LLM_API_KEY", "")
    model = os.environ.get("LLM_MODEL", "deepseek-chat")
    if not api_key:
        log("未配置 LLM_API_KEY，跳过 AI 改写，仅推标题")
        return None

    payload_blocks = []
    for i, art in enumerate(articles, 1):
        lang = "（英文原文，请翻译成中文）" if art.get("is_en") else ""
        payload_blocks.append(
            f"文章{i}{lang}\n标题：{art['title']}\n来源：{art['source']}\n主题：{art.get('topic', '')}\n正文：{art['body']}"
        )
    user_text = "\n\n".join(payload_blocks) + "\n\n请按系统提示写成睡前读物，每篇都要用上，顺序保持不变。"

    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_text},
            ],
            "temperature": 0.6,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]
    except Exception as exc:
        log(f"LLM 调用失败：{exc}")
        return None


def parse_llm_output(text):
    articles = []
    action = ""
    if not text:
        return articles, action
    m = re.search(r"<<<ARTICLES\s*(.*?)\s*ARTICLES", text, re.S)
    if m:
        blocks = re.split(r"\n(?=\d+\.\s*【)", m.group(1).strip())
        for b in blocks:
            b = b.strip()
            if not b:
                continue
            title_m = re.search(r"【(.+?)】", b)
            src_m = re.search(r"来源：(.+)", b)
            content = re.sub(r"^\d+\.\s*【.+?】\s*", "", b).strip()
            content = re.sub(r"^来源：.+$", "", content, flags=re.M).strip()
            articles.append(
                {
                    "title": title_m.group(1).strip() if title_m else "未命名",
                    "source": src_m.group(1).strip() if src_m else "",
                    "content": content,
                }
            )
    a = re.search(r"<<<ACTION\s*(.*?)\s*ACTION", text, re.S)
    if a:
        action = a.group(1).strip()
    return articles, action


def fallback_message(articles, action_text):
    lines = ["# 睡前读物", ""]
    for i, art in enumerate(articles[:3], 1):
        lines.append(f"{i}. 【{art['title']}】")
        lines.append(f"来源：{art['source']}")
        body = art["body"][:300]
        lines.append(body + "...")
        lines.append(f"原文：{art['link']}")
        lines.append("")
    if action_text:
        lines.append(action_text)
    return "\n".join(lines)


def push_serverchan(title, desp):
    sendkey = os.environ.get("SENDKEY", "").strip()
    if not sendkey:
        log("未配置 SENDKEY，跳过推送（内容已生成，可手动查看运行日志）")
        return False
    url = f"https://sctapi.ftqq.com/{sendkey}.send"
    data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
    try:
        with urllib.request.urlopen(url, data=data, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        ok = result.get("code") == 0
        log(f"推送 Server酱：{'成功' if ok else '失败 ' + str(result)}")
        return ok
    except Exception as exc:
        log(f"推送失败：{exc}")
        return False


def push_webhook(url, title, desp):
    if not url:
        return False
    payload = json.dumps({"msgtype": "markdown", "markdown": {"content": f"## {title}\n\n{desp}"}})
    req = urllib.request.Request(
        url,
        data=payload.encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        log("推送 webhook：成功")
        return True
    except Exception as exc:
        log(f"推送 webhook 失败：{exc}")
        return False


def update_streak():
    today = datetime.now(CST).strftime("%Y-%m-%d")
    streak = load_json(STREAK_FILE, {"current": 0, "best": 0, "last_push_date": "", "history": []})
    last = streak.get("last_push_date", "")
    if last == today:
        current = streak.get("current", 0)
    elif last:
        try:
            gap = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(last, "%Y-%m-%d")).days
        except ValueError:
            gap = 99
        current = streak.get("current", 0) + 1 if gap == 1 else 1
    else:
        current = 1
    streak["current"] = current
    streak["best"] = max(streak.get("best", 0), current)
    streak["last_push_date"] = today
    history = streak.get("history", [])
    if today not in history:
        history.append(today)
    streak["history"] = history[-120:]
    save_json(STREAK_FILE, streak)
    return streak


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", default="2", help="回看最近几天（补跑用）")
    args = parser.parse_args()

    config = load_json(SOURCES_FILE, {})
    log(f"开始抓取（回看 {args.days} 天）")

    all_candidates = collect_articles(config, args.days)
    log(f"候选 {len(all_candidates)} 篇")

    articles = select_by_rotation(all_candidates, config)
    log(f"轮换后选定 {len(articles)} 篇")

    if not articles:
        log("今天没有新文章，跳过推送（不打断连续记录）")
        streak = load_json(STREAK_FILE, {"current": 0})
        log(f"当前连续天数：{streak.get('current', 0)}")
        return 0

    llm_text = call_llm(articles)
    parsed, action = parse_llm_output(llm_text)
    if parsed:
        message = "# 睡前读物\n\n" + "\n\n".join(
            f"**{i}. {a['title']}**\n\n{a['content']}" for i, a in enumerate(parsed, 1)
        )
        if action:
            message += f"\n\n---\n{action}"
    else:
        message = fallback_message(articles, action)
    message += "\n\n> 读完在微信回我「读完了」，我给你记连续天数。"

    title = f"睡前读物 · {datetime.now(CST).strftime('%m-%d')}"
    pushed = push_serverchan(title, message)
    push_webhook(os.environ.get("PUSH_WEBHOOK", ""), title, message)

    if pushed:
        seen = load_json(SEEN_FILE, {"ids": []})
        ids = set(seen.get("ids", []))
        for art in articles:
            ids.add(art["id"])
        save_json(SEEN_FILE, {"ids": list(ids)[-500:]})
        streak = update_streak()
        log(f"连续天数更新为 {streak['current']}（历史最佳 {streak['best']}）")
    else:
        log("未成功推送，不计入连续天数")

    return 0


if __name__ == "__main__":
    sys.exit(main())
