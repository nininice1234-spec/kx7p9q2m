# -*- coding: utf-8 -*-
"""
羊毛雷达 - 后台自动抓取 + Gemini 选品大脑 + 每日底价记忆本
运行环境：GitHub Actions (Python 3.11+)，100% 零成本免费运行。
"""

import json
import os
import re
import statistics
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

import config

# 北京时间 (UTC+8)
BJ_TZ = timezone(timedelta(hours=8))

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DEALS_FILE = DATA_DIR / "deals.json"
BASELINE_FILE = DATA_DIR / "price_baseline.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def now_bj() -> datetime:
    return datetime.now(BJ_TZ)


def iso_now() -> str:
    return now_bj().isoformat(timespec="seconds")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[警告] 读取 {path.name} 失败: {e}")
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# =====================================================================
# 1. 豆瓣小组抓取（支持 Cookie 翻末尾回复测车走/车回）
# =====================================================================
def parse_douban_time(time_str: str) -> datetime:
    """把豆瓣列表里的简写时间（如 '05-12 14:20' 或 '2025-12-10'）转成北京时间。"""
    now = now_bj()
    s = time_str.strip()
    try:
        if re.match(r"^\d{2}-\d{2}\s+\d{2}:\d{2}$", s):
            dt = datetime.strptime(f"{now.year}-{s}", "%Y-%m-%d %H:%M").replace(tzinfo=BJ_TZ)
            # 防止跨年（比如 1 月看 12 月的帖）
            if dt > now + timedelta(days=2):
                dt = dt.replace(year=now.year - 1)
            return dt
        if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=BJ_TZ)
    except Exception:
        pass
    return now


def fetch_douban_group_direct(group: Dict[str, str], cookie: str) -> List[Dict[str, Any]]:
    """抓取豆瓣小组最多前 8 页（约 200 条，按最后回应时间排序），手动刷新也能一路覆盖 2~4 小时前！"""
    headers = dict(DEFAULT_HEADERS)
    headers["Referer"] = f"https://www.douban.com/group/{group['id']}/"
    if cookie:
        headers["Cookie"] = cookie

    cutoff = now_bj() - timedelta(hours=6)
    items: List[Dict[str, Any]] = []
    seen_ids = set()

    for page_idx, start in enumerate((0, 25, 50, 75, 100, 125, 150, 175)):
        url = f"https://www.douban.com/group/{group['id']}/discussion?start={start}"
        if page_idx > 0:
            time.sleep(0.45)
        resp = requests.get(url, headers=headers, timeout=15)
        if resp.status_code != 200:
            if page_idx == 0:
                raise RuntimeError(f"HTTP {resp.status_code}")
            break

        soup = BeautifulSoup(resp.text, "html.parser")
        rows = soup.select("table.olt tr")
        if len(rows) <= 1:
            if page_idx == 0:
                raise RuntimeError("页面未包含帖子列表（可能触发风控或需要 Cookie）")
            break

        fresh_on_page = 0
        for row in rows[1:]:
            title_a = row.select_one("td.title a")
            if not title_a:
                continue
            raw_title = (title_a.get("title") or title_a.get_text(strip=True)).strip()
            href = title_a.get("href", "").strip()
            m_id = re.search(r"/topic/(\d+)/", href)
            topic_id = m_id.group(1) if m_id else href
            if topic_id in seen_ids:
                continue

            tds = row.find_all("td")
            reply_count = 0
            last_time = now_bj()
            if len(tds) >= 4:
                rc_text = tds[2].get_text(strip=True)
                if rc_text.isdigit():
                    reply_count = int(rc_text)
                last_time = parse_douban_time(tds[3].get_text(strip=True))

            # 跳过置顶老公告帖或超过时间窗口的旧帖（绝不因第1页置顶帖提前终止翻页！）
            if last_time < cutoff:
                continue

            seen_ids.add(topic_id)
            fresh_on_page += 1
            items.append({
                "raw_id": f"db_{topic_id}",
                "topic_id": topic_id,
                "source_type": "douban",
                "source_name": group["name"],
                "raw_title": raw_title,
                "raw_content": raw_title,
                "url": href,
                "reply_count": reply_count,
                "active_time": last_time.isoformat(timespec="seconds"),
            })
            if len(items) >= config.MAX_ITEMS_PER_SOURCE:
                return items

        if page_idx > 0 and fresh_on_page == 0:
            break

    return items


def fetch_rss_fallback(path: str, source_type: str, source_name: str) -> List[Dict[str, Any]]:
    """通过 RSSHub 公共实例兜底抓取。"""
    cutoff = now_bj() - timedelta(hours=config.ACTIVE_HOURS_WINDOW)
    for base in config.RSSHUB_INSTANCES:
        url = f"{base.rstrip('/')}/{path.lstrip('/')}"
        try:
            resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=15)
            if resp.status_code != 200 or "<rss" not in resp.text[:400].lower():
                continue
            root = ET.fromstring(resp.text)
            items = []
            for item in root.findall(".//item")[: config.MAX_ITEMS_PER_SOURCE]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                desc = (item.findtext("description") or "").strip()
                clean_desc = BeautifulSoup(desc, "html.parser").get_text(" ", strip=True)
                pub_raw = (item.findtext("pubDate") or "").strip()
                pub_dt = now_bj()
                try:
                    from email.utils import parsedate_to_datetime
                    pub_dt = parsedate_to_datetime(pub_raw).astimezone(BJ_TZ)
                except Exception:
                    pass
                if pub_dt < cutoff:
                    continue

                m_id = re.search(r"/(\d+)", link)
                raw_id = f"{source_type[:2]}_{m_id.group(1) if m_id else abs(hash(link))}"
                items.append({
                    "raw_id": raw_id,
                    "topic_id": m_id.group(1) if m_id else "",
                    "source_type": source_type,
                    "source_name": source_name,
                    "raw_title": title,
                    "raw_content": (title + " | " + clean_desc[:350]).strip(" |"),
                    "url": link,
                    "reply_count": 0,
                    "active_time": pub_dt.isoformat(timespec="seconds"),
                })
            if items:
                print(f"  [RSS兜底成功] {source_name} via {base}: {len(items)} 条")
                return items
        except Exception as e:
            print(f"  [RSS跳过] {base}: {e}")
    return []


def check_douban_last_replies(topic_url: str, reply_count: int, cookie: str) -> Tuple[str, bool]:
    """
    翻到豆瓣帖子最后一页回复，检查最新回复状态。
    返回: (status: 'active' | 'gone', is_fake_takeout: bool)
    """
    if not cookie or not topic_url or reply_count < 3:
        return "active", False

    # 豆瓣每页 100 条回复，跳到最后一页
    last_start = max(0, ((max(reply_count, 1) - 1) // 100) * 100)
    url = f"{topic_url.rstrip('/')}/?start={last_start}"
    headers = dict(DEFAULT_HEADERS)
    headers["Cookie"] = cookie
    headers["Referer"] = topic_url

    try:
        time.sleep(0.4)  # 温和延迟且大幅提速，避免单轮耗时过长
        resp = requests.get(url, headers=headers, timeout=6)
        if resp.status_code != 200:
            return "active", False
        soup = BeautifulSoup(resp.text, "html.parser")
        reply_nodes = soup.select("li.comment-item .reply-content")
        if not reply_nodes:
            return "active", False

        recent_replies = [n.get_text(" ", strip=True) for n in reply_nodes[-12:]]
        # 越靠后的回复越新
        last_gone_idx = -1
        last_back_idx = -1
        gone_hits = 0
        fake_takeout_hits = 0

        for idx, text in enumerate(recent_replies):
            if any(kw in text for kw in config.GONE_KEYWORDS):
                gone_hits += 1
                last_gone_idx = idx
            if any(kw in text for kw in config.BACK_KEYWORDS):
                last_back_idx = idx
            if any(kw in text for kw in config.FAKE_TAKEOUT_KEYWORDS):
                fake_takeout_hits += 1

        is_fake_takeout = fake_takeout_hits >= 2
        # 如果最新回复里有人喊“车回/有货了”，且时间晚于“车走”，则自动复活！
        if last_back_idx > last_gone_idx and last_back_idx >= 0:
            return "active", is_fake_takeout
        if gone_hits >= 2 or (gone_hits >= 1 and last_gone_idx >= len(recent_replies) - 3):
            return "gone", is_fake_takeout
        return "active", is_fake_takeout
    except Exception as e:
        print(f"  [回复检查跳过] {topic_url}: {e}")
        return "active", False


# =====================================================================
# 2. 微博博主抓取（自动支持按昵称查 UID + 移动端接口 + RSS 兜底）
# =====================================================================
def resolve_weibo_uid(nickname: str, cookie: str) -> str:
    url = "https://m.weibo.cn/api/container/getIndex"
    params = {"containerid": f"100103type=3&q={nickname}&t=0"}
    headers = dict(DEFAULT_HEADERS)
    headers["Referer"] = "https://m.weibo.cn/"
    if cookie:
        headers["Cookie"] = cookie
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=12)
        data = resp.json()
        for card in data.get("data", {}).get("cards", []):
            for item in card.get("card_group", []):
                user = item.get("user") or {}
                if user.get("screen_name") == nickname:
                    return str(user.get("id", ""))
            # 若没精确匹配，取第一个用户结果
            for item in card.get("card_group", []):
                user = item.get("user") or {}
                if user.get("id"):
                    return str(user.get("id"))
    except Exception as e:
        print(f"  [微博UID解析失败] {nickname}: {e}")
    return ""


def parse_weibo_time(created_at: str) -> datetime:
    now = now_bj()
    s = (created_at or "").strip()
    if "刚刚" in s:
        return now
    m_min = re.search(r"(\d+)\s*分钟前", s)
    if m_min:
        return now - timedelta(minutes=int(m_min.group(1)))
    m_hr = re.search(r"(\d+)\s*小时前", s)
    if m_hr:
        return now - timedelta(hours=int(m_hr.group(1)))
    if s.startswith("昨天"):
        m_hm = re.search(r"(\d{2}):(\d{2})", s)
        if m_hm:
            y = now - timedelta(days=1)
            return y.replace(hour=int(m_hm.group(1)), minute=int(m_hm.group(2)), second=0)
    try:
        # 标准 RFC 格式: Thu Dec 10 12:30:00 +0800 2026
        return datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y").astimezone(BJ_TZ)
    except Exception:
        pass
    return now


def fetch_weibo_user(user_cfg: Dict[str, str], cookie: str) -> List[Dict[str, Any]]:
    uid = (user_cfg.get("uid") or "").strip()
    if not uid:
        uid = resolve_weibo_uid(user_cfg["nickname"], cookie)
    if not uid:
        print(f"  [跳过] 暂未解析到微博博主 {user_cfg['nickname']} 的 UID（可在 scripts/config.py 填入）")
        return []

    cutoff = now_bj() - timedelta(hours=config.ACTIVE_HOURS_WINDOW)

    # 方案 1：优先走网页版 weibo.com AJAX 接口（翻前 2 页，隔 4~5 小时刷新也不漏！）
    if cookie:
        try:
            ajax_url = "https://weibo.com/ajax/statuses/mymblog"
            ajax_headers = dict(DEFAULT_HEADERS)
            ajax_headers["Referer"] = f"https://weibo.com/u/{uid}"
            ajax_headers["Cookie"] = cookie
            ajax_headers["X-Requested-With"] = "XMLHttpRequest"
            items: List[Dict[str, Any]] = []
            seen_wb = set()
            for page_num in (1, 2):
                if page_num > 1:
                    time.sleep(0.4)
                resp = requests.get(
                    ajax_url,
                    params={"uid": uid, "page": page_num, "feature": 0},
                    headers=ajax_headers,
                    timeout=15,
                )
                if resp.status_code != 200:
                    break
                j = resp.json()
                posts_list = j.get("data", {}).get("list", [])
                if not posts_list:
                    break
                reached_old = False
                for mblog in posts_list:
                    if mblog.get("isTop"):
                        continue
                    created = parse_weibo_time(mblog.get("created_at", ""))
                    if created < cutoff:
                        reached_old = True
                        continue
                    mid = str(mblog.get("idstr") or mblog.get("id") or "")
                    if mid in seen_wb:
                        continue
                    seen_wb.add(mid)
                    clean_text = (mblog.get("text_raw") or "").strip()
                    if not clean_text:
                        clean_text = BeautifulSoup(mblog.get("text") or "", "html.parser").get_text(" ", strip=True)
                    mblogid = mblog.get("mblogid") or mid
                    items.append({
                        "raw_id": f"wb_{mid or mblogid}",
                        "topic_id": mid,
                        "source_type": "weibo",
                        "source_name": user_cfg["name"],
                        "raw_title": clean_text[:80],
                        "raw_content": clean_text[:700],
                        "url": f"https://weibo.com/{uid}/{mblogid}",
                        "reply_count": int(mblog.get("comments_count") or 0),
                        "active_time": created.isoformat(timespec="seconds"),
                    })
                    if len(items) >= config.MAX_ITEMS_PER_SOURCE:
                        break
                if reached_old or len(items) >= config.MAX_ITEMS_PER_SOURCE:
                    break
            if items:
                print(f"  [微博网页接口成功] {user_cfg['name']}: {len(items)} 条")
                return items
        except Exception as e:
            print(f"  [微博网页接口跳过] {user_cfg['name']}: {e}")

    # 方案 2：移动端 m.weibo.cn 接口
    url = "https://m.weibo.cn/api/container/getIndex"
    params = {"type": "uid", "value": uid, "containerid": f"107603{uid}"}
    headers = dict(DEFAULT_HEADERS)
    headers["Referer"] = f"https://m.weibo.cn/u/{uid}"
    if cookie:
        headers["Cookie"] = cookie

    try:
        resp = requests.get(url, params=params, headers=headers, timeout=15)
        data = resp.json()
        cards = data.get("data", {}).get("cards", [])
        items = []
        for card in cards:
            if card.get("card_type") != 9:
                continue
            mblog = card.get("mblog") or {}
            if mblog.get("isTop"):
                continue
            created = parse_weibo_time(mblog.get("created_at", ""))
            if created < cutoff:
                continue
            raw_html = mblog.get("text") or ""
            clean_text = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)
            bid = mblog.get("bid") or mblog.get("id")
            items.append({
                "raw_id": f"wb_{mblog.get('id', bid)}",
                "topic_id": str(mblog.get("id", "")),
                "source_type": "weibo",
                "source_name": user_cfg["name"],
                "raw_title": clean_text[:80],
                "raw_content": clean_text[:600],
                "url": f"https://m.weibo.cn/detail/{mblog.get('id', bid)}",
                "reply_count": int(mblog.get("comments_count") or 0),
                "active_time": created.isoformat(timespec="seconds"),
            })
            if len(items) >= config.MAX_ITEMS_PER_SOURCE:
                break
        if items:
            return items
    except Exception as e:
        print(f"  [微博直连失败] {user_cfg['name']}: {e}，尝试 RSS 兜底...")

    return fetch_rss_fallback(f"weibo/user/{uid}", "weibo", user_cfg["name"])


# =====================================================================
# 3. Gemini AI 选品大脑（黑话翻译 + 合集拆分 + 精准分 3 栏 + 去垃圾）
# =====================================================================
def build_gemini_prompt(batch: List[Dict[str, Any]], baseline: Dict[str, Any]) -> str:
    strictness_guide = {
        "strict": "筛选标准【严格】：只有真正非常划算、显著低于常价的才进入 god（神价）；普通小折扣直接丢弃或仅极优质才进 daily。",
        "medium": "筛选标准【适中】：真正破天荒/显著低于常价/大牌史低的进 god（神价）；去掉垃圾后所有正常靠谱好价进 daily（日常）；抖音刷券和普通拼单进 coupon（刷券）。",
        "loose": "筛选标准【宽松】：只要看起来较划算就可以进 god 或 daily，宁可多留给用户挑，但黑名单垃圾仍必须坚决丢弃。",
    }.get(config.STRICTNESS_LEVEL, "")

    baseline_summary = {
        k: f"{v.get('typical_price')}元/{v.get('unit')}"
        for k, v in baseline.get("items", {}).items()
    }

    exclude_text = "\n".join(f"- {x}" for x in config.HARD_EXCLUDE_CATEGORIES)

    compact_posts = [
        {
            "raw_id": p["raw_id"],
            "source": p["source_name"],
            "text": p["raw_content"],
        }
        for p in batch
    ]

    return f"""你是我的私人“羊毛选品大脑”，非常懂豆瓣买组/拼组和微博白菜博主的各种黑话、谐音梗和隐喻（例如“人类幼崽嗝屁袋”=避孕套、“大棕瓶”=雅诗兰黛小棕瓶、“r”=元、“作业”=优惠攻略）。

{strictness_guide}

【一、坚决丢弃（不要输出）】
{exclude_text}

【二、保留后的分类规则（tab 字段三选一）】
⚠️ **【极其重要：严格控制神价比例！】**
这 4 个渠道本来就是专门发优惠价的，所以大部分“比外面便宜的正常好价”都属于 **日常（daily）**，绝不能把一半以上都标成神价！
- **神价（god）必须是优等生里的尖子生——最多只能占本批保留商品的前 15%~20%（约 1/5）！**
1. "god"（神价）：**宁缺毋滥！** 只有真正破天荒的史低、反常漏洞价、显著低于组内常价 30% 以上、或者大牌罕见白菜价，才配标为 "god"！（大牌高价值神价拼单也进 "god" 并把 is_group_buy 设为 true）。
2. "daily"（日常）：**绝大多数正常靠谱好价都应该进这里（占约 70%~80%）！** 例如组内常见的好价抽纸、牛奶、洗护、零食、衣服、猫粮等，哪怕挺划算、但达不到“破天荒神车”级别的，一律标 "daily"！
3. "coupon"（刷券）：抖音商城需要看运气刷券/领券、或普通非神价的拼单/领券车。

【三、特殊处理要求】
- 如果一条微博里一口气写了多个商品（合集），请把它**拆分成多条独立的 JSON 对象**，共用同一个 raw_id！
- 标题（name）必须翻译成**简短清晰的大白话商品名**（不超过 18 个字），**如果原帖里有品牌名，必须保留品牌名**（例如“简爱干噎酸奶”“悦鲜活鲜奶”，不要把品牌删掉！只有原帖真没写品牌才不写）。
- 必须提取**纯数字总价（total_price，只填数字如 "16" 或 "20"，绝对不要带 "r"、"元"、"¥"）**和**数量规格（quantity_desc，如“2罐”“24包”“100ml”）**；如果能算出单价，填 unit_price_desc（如“8元/罐”）。
- **keywords（品类同义词）极其重要，用于前端精准匹配“急买”**：
  - 必须是商品的**真实品类及常见叫法**！例如“悦鲜活鲜奶”的 keywords 必须包含 `["牛奶", "鲜奶", "纯牛奶", "悦鲜活"]`；“骆驼抓绒外套/硬壳”的 keywords 包含 `["冲锋衣", "外套", "抓绒"]`。
  - **绝对不要把无关材质词放进 keywords！** 例如“牛奶绒四件套”是床上用品，category 填“家居床品”，keywords 只能填 `["四件套", "床品", "床上用品", "被套"]`，绝对不能包含“牛奶”！
- 如果是需要抖音刷券/领券的，把 is_coupon 设为 true；
- **拼单识别非常重要**：只要原帖标题里出现“【拼】、拼单、拼车、自留、车位、拼运费、一起拼”或属于需要和别人拼单购买的帖子，必须把 is_group_buy 设为 true！
- **专属分区标记（for_him_only）**：
  - 如果是 **游戏充值/点卡/Steam/网游礼包/主机游戏**，或者 **数码电子/电脑硬件（如内存条、固态硬盘、显卡、键鼠、手机、平板、相机、路由器、贵价耳机等）**，请**保留**它并把 `"for_him_only": true`！
  - 其他日常用品、护肤美妆、鞋服、零食水果、猫粮、普通小家电等，把 `"for_him_only": false`。
- 如果标题里已经明确写着“已结束/黄了/车走/无货”，把 title_says_gone 设为 true。
- 如果帖子是外卖券，把 is_takeout 设为 true（要拉人助力的直接丢弃）。

【四、当前组内常见商品日常优惠价参考（底价记忆本）】
{json.dumps(baseline_summary, ensure_ascii=False)}

【五、待处理的原始帖子列表】
{json.dumps(compact_posts, ensure_ascii=False)}

请**仅返回合法的 JSON 数组**（不要加 markdown 代码块以外的任何废话），每个保留的商品对象格式如下：
[
  {{
    "raw_id": "原帖的raw_id",
    "name": "真心黄桃罐头",
    "total_price": "16",
    "quantity_desc": "2罐",
    "unit_price_desc": "8元/罐",
    "discount_note": "少见尝鲜价",
    "tab": "daily",
    "is_group_buy": false,
    "is_takeout": false,
    "for_him_only": false,
    "title_says_gone": false,
    "category": "水果罐头",
    "brand_key": "真心黄桃罐头",
    "unit_price_num": 8.0,
    "unit_name": "罐",
    "keywords": ["黄桃罐头", "罐头", "水果", "零食"]
  }}
]
说明：brand_key 用于细分底价记忆本，格式为“常见品牌+核心品类（如有关键克重规格如140g卷纸可带上，例如'维达140g卷纸'、'可悠然沐浴露'、'舒适达牙膏'）”，若无明确品牌则留空字符串 ""。
如果这一批全部都是垃圾，请返回空数组 []。"""


def discover_available_flash_models(api_key: str) -> List[str]:
    """优先使用配置的模型，并自动向 Google 查询当前账号可用的最新 Flash 模型兜底。"""
    candidates = list(config.GEMINI_MODELS)
    try:
        resp = requests.get(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}",
            timeout=15,
        )
        if resp.status_code == 200:
            for m in resp.json().get("models", []):
                name = (m.get("name") or "").replace("models/", "")
                methods = m.get("supportedGenerationMethods") or []
                if "generateContent" in methods and "flash" in name.lower():
                    if name not in candidates and "tts" not in name.lower() and "audio" not in name.lower() and "image" not in name.lower():
                        candidates.append(name)
    except Exception:
        pass
    return candidates[:4]


def call_gemini_batch(
    batch: List[Dict[str, Any]],
    baseline: Dict[str, Any],
    api_key: str,
    model_list: List[str],
) -> List[Dict[str, Any]]:
    prompt = build_gemini_prompt(batch, baseline)
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }

    for model_name in model_list:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={api_key}"
        )
        for attempt in range(1, 3):
            try:
                resp = requests.post(url, json=payload, timeout=30)
                if resp.status_code in (429, 503):
                    wait_sec = 3 * attempt
                    print(f"  [繁忙重试 {attempt}/2] {model_name} HTTP {resp.status_code}，等待 {wait_sec} 秒...")
                    time.sleep(wait_sec)
                    continue
                if resp.status_code != 200:
                    print(f"  [跳过模型] {model_name}: HTTP {resp.status_code}")
                    break

                data = resp.json()
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                    .strip()
                )
                text = re.sub(r"^```(?:json)?\s*", "", text)
                text = re.sub(r"\s*```$", "", text)
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    print(f"  [成功] 使用 {model_name} 筛出 {len(parsed)} 条")
                    return parsed
            except Exception as e:
                print(f"  [解析异常] {model_name} 第{attempt}次: {e}")
                time.sleep(2)
    return []


# =====================================================================
# 4. 多渠道热度聚合 + 每日一次更新底价记忆本
# =====================================================================
def mark_multi_channel(deals: List[Dict[str, Any]]) -> None:
    """如果同一商品/品类核心词在 2 个及以上渠道同时出现，标为多渠道刷屏并升格神价。"""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for d in deals:
        if d.get("status") == "gone":
            continue
        # 用标准化商品名前 4 个中文字 + 品类做轻量聚合键
        clean = re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9]", "", d.get("name", ""))
        if len(clean) < 3:
            continue
        key = f"{d.get('category', '')}:{clean[:4]}"
        groups.setdefault(key, []).append(d)

    for key, items in groups.items():
        sources = {x.get("source_name") for x in items}
        if len(sources) >= 2:
            for x in items:
                x["is_multi_channel"] = True
                if not x.get("discount_note"):
                    x["discount_note"] = "多渠道都在推"


def update_daily_baseline_if_needed(deals: List[Dict[str, Any]], baseline: Dict[str, Any]) -> bool:
    """
    每天盘点一次底价记忆本：
    1. 大品类常价平滑更新，永久保留；
    2. 常见品牌/规格采用滑动窗口：最近 30 天内出现 >= 3 次自动晋升进本；
    3. 已进本的品牌若连续 90 天未再出现，自动退场，保持长期清爽。
    """
    today_dt = now_bj().date()
    today_str = today_dt.strftime("%Y-%m-%d")
    if baseline.get("last_updated_date") == today_str:
        return False

    cutoff_30d = (today_dt - timedelta(days=30)).strftime("%Y-%m-%d")
    cutoff_90d = (today_dt - timedelta(days=90)).strftime("%Y-%m-%d")

    cat_samples: Dict[str, List[Tuple[float, str]]] = {}
    brand_samples: Dict[str, List[Tuple[float, str]]] = {}

    for d in deals:
        price = d.get("unit_price_num")
        unit = (d.get("unit_name") or "").strip()
        if not isinstance(price, (int, float)) or price <= 0 or not unit:
            continue
        cat = (d.get("category") or "").strip()
        if cat:
            cat_samples.setdefault(cat, []).append((float(price), unit))
        bkey = (d.get("brand_key") or "").strip()
        if bkey and bkey != cat and len(bkey) <= 14:
            brand_samples.setdefault(bkey, []).append((float(price), unit))

    items_map = baseline.setdefault("items", {})
    pending_brands = baseline.setdefault("pending_brands", {})
    updated_count = 0

    # 1. 更新大品类常价（永久保留）
    for cat, vals in cat_samples.items():
        unit_counts: Dict[str, List[float]] = {}
        for p, u in vals:
            unit_counts.setdefault(u, []).append(p)
        best_unit, prices = max(unit_counts.items(), key=lambda kv: len(kv[1]))
        if len(prices) < 2 and cat not in items_map:
            continue
        med = round(statistics.median(prices), 2)
        if cat in items_map and items_map[cat].get("unit") == best_unit:
            old_p = float(items_map[cat]["typical_price"])
            items_map[cat]["typical_price"] = round(old_p * 0.7 + med * 0.3, 2)
            items_map[cat]["seen_days"] = int(items_map[cat].get("seen_days", 1)) + 1
            items_map[cat]["last_seen"] = today_str
        else:
            items_map[cat] = {
                "typical_price": med,
                "unit": best_unit,
                "seen_days": 1,
                "last_seen": today_str,
                "is_brand": False,
            }
        updated_count += 1

    # 2. 常见品牌/规格：30 天内出现 >= 3 次自动晋升
    for bkey, vals in brand_samples.items():
        unit_counts = {}
        for p, u in vals:
            unit_counts.setdefault(u, []).append(p)
        best_unit, prices = max(unit_counts.items(), key=lambda kv: len(kv[1]))
        med = round(statistics.median(prices), 2)

        if bkey in items_map:
            if items_map[bkey].get("unit") == best_unit:
                old_p = float(items_map[bkey]["typical_price"])
                items_map[bkey]["typical_price"] = round(old_p * 0.7 + med * 0.3, 2)
                items_map[bkey]["seen_days"] = int(items_map[bkey].get("seen_days", 1)) + 1
                items_map[bkey]["last_seen"] = today_str
                updated_count += 1
        else:
            rec = pending_brands.get(bkey) or {"unit": best_unit, "records": []}
            if rec.get("unit") == best_unit:
                # 先清理超过 30 天的旧观察记录
                fresh = [r for r in rec.get("records", []) if r.get("date", "") >= cutoff_30d]
                for p in prices:
                    fresh.append({"date": today_str, "price": p})
                if len(fresh) >= 3:
                    items_map[bkey] = {
                        "typical_price": round(statistics.median([r["price"] for r in fresh]), 2),
                        "unit": best_unit,
                        "seen_days": 1,
                        "last_seen": today_str,
                        "is_brand": True,
                    }
                    pending_brands.pop(bkey, None)
                    updated_count += 1
                else:
                    pending_brands[bkey] = {"unit": best_unit, "records": fresh}

    # 3. 清理观察池中超过 30 天无记录的条目
    for bkey in list(pending_brands.keys()):
        fresh = [r for r in pending_brands[bkey].get("records", []) if r.get("date", "") >= cutoff_30d]
        if fresh:
            pending_brands[bkey]["records"] = fresh
        else:
            pending_brands.pop(bkey, None)

    # 4. 退场机制：已进本的品牌若连续 90 天未出现，自动悄悄退出
    retired_count = 0
    for k in list(items_map.keys()):
        info = items_map[k]
        if info.get("is_brand") and info.get("last_seen", today_str) < cutoff_90d:
            items_map.pop(k, None)
            retired_count += 1

    baseline["last_updated_date"] = today_str
    print(f"[底价记忆本] 今日盘点完成：更新/晋升 {updated_count} 项，自动退场 {retired_count} 项。")
    return True


# =====================================================================
# 5. 主流程
# =====================================================================
def main() -> None:
    print(f"=== 羊毛雷达巡检开始 ({iso_now()}) ===")
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    douban_cookie = os.environ.get("DOUBAN_COOKIE", "").strip()
    weibo_cookie = os.environ.get("WEIBO_COOKIE", "").strip()

    if not gemini_key:
        raise SystemExit("❌ 未检测到 GEMINI_API_KEY 环境变量！请在 GitHub Secrets 中配置。")

    baseline = load_json(BASELINE_FILE, {"last_updated_date": "", "items": {}})
    old_data = load_json(DEALS_FILE, {"updated_at": "", "deals": []})
    old_deals: List[Dict[str, Any]] = old_data.get("deals", [])

    # 1. 抓取 4 个渠道
    raw_posts: List[Dict[str, Any]] = []

    for g in config.DOUBAN_GROUPS:
        print(f"-> 正在抓取豆瓣【{g['name']}】...")
        try:
            posts = fetch_douban_group_direct(g, douban_cookie)
            print(f"   直连抓到 {len(posts)} 条近期活跃帖")
        except Exception as e:
            print(f"   直连受限 ({e})，切换 RSS 兜底...")
            posts = fetch_rss_fallback(f"douban/group/{g['id']}", "douban", g["name"])
        raw_posts.extend(posts)

    for w in config.WEIBO_USERS:
        print(f"-> 正在抓取微博【{w['name']}】...")
        posts = fetch_weibo_user(w, weibo_cookie)
        print(f"   抓到 {len(posts)} 条近期微博")
        raw_posts.extend(posts)

    if not raw_posts:
        print("⚠️ 本次未抓到任何新帖，保留现有数据并更新巡检时间。")
        old_data["updated_at"] = iso_now()
        old_data["last_run_note"] = "本次巡检暂未抓到新帖（可能渠道短暂限流）"
        save_json(DEALS_FILE, old_data)
        return

    raw_by_id = {p["raw_id"]: p for p in raw_posts}

    # 建立已有帖子缓存（同 raw_id 已由 Gemini 分析过的帖子，无需重复送给 AI，直接更新最新顶帖时间即可，大幅提速！）
    old_by_raw_id: Dict[str, List[Dict[str, Any]]] = {}
    for od in old_deals:
        if od.get("is_demo"):
            continue
        rid = od.get("raw_id")
        if rid:
            old_by_raw_id.setdefault(rid, []).append(od)

    fresh_for_ai: List[Dict[str, Any]] = []
    reused_deals: List[Dict[str, Any]] = []
    for p in raw_posts:
        rid = p["raw_id"]
        if rid in old_by_raw_id:
            for cached in old_by_raw_id[rid]:
                updated_item = dict(cached)
                updated_item["active_time"] = p["active_time"]
                reused_deals.append(updated_item)
        else:
            fresh_for_ai.append(p)

    print(f"-> 命中缓存直接复用 {len(reused_deals)} 条，仅 {len(fresh_for_ai)} 条全新帖需要呼叫 Gemini")

    # 2. 仅将全新帖子分批交给 Gemini AI 筛选与结构化
    model_list = discover_available_flash_models(gemini_key)
    print(f"-> 可用模型候选列表: {model_list[:5]}")
    ai_results: List[Dict[str, Any]] = []
    batch_size = 50
    for i in range(0, len(fresh_for_ai), batch_size):
        batch = fresh_for_ai[i : i + batch_size]
        print(f"-> 呼叫 Gemini 分析新帖第 {i + 1}~{i + len(batch)} 条...")
        res = call_gemini_batch(batch, baseline, gemini_key, model_list)
        ai_results.extend(res)
        if i + batch_size < len(fresh_for_ai):
            time.sleep(1.5)

    print(f"-> Gemini 筛选出 {len(ai_results)} 条新有效好价商品")

    # 3. 对筛选出的豆瓣帖子翻最后一页回复，检测“车走/车回/假外卖”
    # 优先检查神价、外卖帖和最新回复>=3条的帖子，单轮上限 20 贴，将整轮刷新压在 1 分钟左右！
    reply_cache: Dict[str, Tuple[str, bool]] = {}
    reply_checks_done = 0
    MAX_REPLY_CHECKS = 20
    new_deals: List[Dict[str, Any]] = []

    for idx, item in enumerate(ai_results):
        raw_id = item.get("raw_id", "")
        src = raw_by_id.get(raw_id)
        if not src:
            continue

        status = "gone" if item.get("title_says_gone") else "active"
        is_fake_takeout = False

        should_check = (
            src["source_type"] == "douban"
            and bool(douban_cookie)
            and src.get("reply_count", 0) >= 3
            and (
                item.get("tab") == "god"
                or item.get("is_takeout")
                or reply_checks_done < MAX_REPLY_CHECKS
            )
        )
        if should_check:
            if raw_id not in reply_cache:
                reply_cache[raw_id] = check_douban_last_replies(
                    src["url"], src.get("reply_count", 0), douban_cookie
                )
                reply_checks_done += 1
            rep_status, is_fake_takeout = reply_cache[raw_id]
            if rep_status == "gone":
                status = "gone"
            elif rep_status == "active" and not item.get("title_says_gone"):
                status = "active"

        # 评论区一片喊领不到的假外卖券，直接丢弃！
        if item.get("is_takeout") and is_fake_takeout:
            print(f"   [丢弃假外卖] {item.get('name')}")
            continue

        clean_price = re.sub(r"[rR元¥￥\s]", "", str(item.get("total_price") or "")).strip()
        raw_t = src.get("raw_title", "")
        is_gb = bool(item.get("is_group_buy")) or any(
            kw in raw_t for kw in ("【拼】", "拼单", "拼车", "自留", "车位", "求拼")
        )
        name_and_cat = f"{item.get('name', '')} {item.get('category', '')} {raw_t}"
        for_him_only = bool(item.get("for_him_only")) or bool(
            re.search(
                r"内存条|DDR4|DDR5|固态硬盘|SSD|显卡|主板|CPU|机械键盘|游戏充值|点卡|点券|Q币|Steam|PS5|Switch|任天堂|腾讯充值|网易充值|王者荣耀|和平精英|原神|手机|平板|相机|路由器",
                name_and_cat,
                re.IGNORECASE,
            )
        )
        deal_id = f"{raw_id}_{idx}"
        new_deals.append({
            "id": deal_id,
            "raw_id": raw_id,
            "name": (item.get("name") or src["raw_title"][:18]).strip(),
            "total_price": clean_price,
            "quantity_desc": str(item.get("quantity_desc") or "").strip(),
            "unit_price_desc": str(item.get("unit_price_desc") or "").strip(),
            "discount_note": str(item.get("discount_note") or "").strip(),
            "tab": item.get("tab") if item.get("tab") in ("god", "daily", "coupon") else "daily",
            "is_group_buy": is_gb,
            "is_coupon": bool(item.get("is_coupon")),
            "for_him_only": for_him_only,
            "source_type": src["source_type"],
            "is_multi_channel": False,
            "status": status,
            "category": str(item.get("category") or "").strip(),
            "brand_key": str(item.get("brand_key") or "").strip(),
            "unit_price_num": item.get("unit_price_num"),
            "unit_name": str(item.get("unit_name") or "").strip(),
            "keywords": item.get("keywords") or [],
            "source_name": src["source_name"],
            "url": src["url"],
            "active_time": src["active_time"],
        })

    # 4. 合并本轮新筛出的 + 本轮复用更新时间的 + 历史 48 小时数据
    all_this_run = new_deals + reused_deals
    new_raw_ids = {d["raw_id"] for d in all_this_run}
    cutoff_max = now_bj() - timedelta(hours=config.KEEP_HOURS_MAX)
    merged: List[Dict[str, Any]] = list(all_this_run)

    for old in old_deals:
        if old.get("is_demo"):
            continue
        if old.get("raw_id") in new_raw_ids:
            continue
        try:
            t = datetime.fromisoformat(old.get("active_time", ""))
            if t.tzinfo is None:
                t = t.replace(tzinfo=BJ_TZ)
            if t >= cutoff_max:
                merged.append(old)
        except Exception:
            pass

    # 5. 多渠道热度聚合 + 按最新活跃时间倒序排列
    mark_multi_channel(merged)
    merged.sort(key=lambda x: x.get("active_time", ""), reverse=True)

    # 6. 每天一次更新底价记忆本
    if update_daily_baseline_if_needed(merged, baseline):
        save_json(BASELINE_FILE, baseline)

    # 7. 更新游戏「喜加一 & 精选史低」（内置 6 小时冷却，不拖慢日常刷新）
    games_data = old_data.get("games") or {"updated_at": "", "freebies": [], "deals": []}
    try:
        import fetch_games
        games_data = fetch_games.run_game_update(existing_games=games_data, force=False)
    except Exception as e:
        print(f"[游戏模块跳过] {e}")

    save_json(DEALS_FILE, {
        "updated_at": iso_now(),
        "total_count": len(merged),
        "strictness": config.STRICTNESS_LEVEL,
        "has_douban_cookie": bool(douban_cookie),
        "deals": merged,
        "games": games_data,
    })
    print(f"=== 巡检完成！当前看板共保留 {len(merged)} 条好价 ===")


if __name__ == "__main__":
    main()
