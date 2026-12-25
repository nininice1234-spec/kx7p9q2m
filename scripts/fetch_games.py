# -*- coding: utf-8 -*-
"""
买买小袋 & 省钱小盒 - 游戏「喜加一 + 精选史低」抓取与 AI 鉴赏模块
100% 0元免费、免Cookie、直连 Epic 官方 & Steam 官方国区商店接口！
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

from fetch_and_filter import discover_available_flash_models

BJ_TZ = timezone(timedelta(hours=8))
ROOT_DIR = Path(__file__).resolve().parent.parent
GAMES_FILE = ROOT_DIR / "data" / "games.json"

HEADERS = {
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
    except Exception:
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def should_skip_update(existing: Dict[str, Any], force: bool = False) -> bool:
    """游戏折扣每天只更新一次：只要今天（北京时间）已经更新过且有新版数据，当天剩余所有自动/手动刷新全部直接跳过！"""
    if force:
        return False
    if existing.get("schema_version") != 4:
        return False
    updated = existing.get("updated_at", "")
    if not updated or (not existing.get("freebies") and not existing.get("deals")):
        return False
    try:
        dt = datetime.fromisoformat(updated)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ_TZ)
        if dt.date() == now_bj().date():
            return True
    except Exception:
        pass
    return False


# =====================================================================
# 1. Epic 官方免费喜加一（US 区防国区锁区隐藏 + zh-CN 中文名）
# =====================================================================
def fetch_epic_freebies() -> List[Dict[str, Any]]:
    url = "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions"
    params = {"locale": "zh-CN", "country": "US", "allowCountries": "US"}
    results: List[Dict[str, Any]] = []
    try:
        resp = requests.get(url, params=params, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return []
        elements = (
            resp.json()
            .get("data", {})
            .get("Catalog", {})
            .get("searchStore", {})
            .get("elements", [])
        )
        now_utc = datetime.now(timezone.utc)
        for el in elements:
            title = (el.get("title") or "").strip()
            if not title or "mystery game" in title.lower():
                continue

            tp = (el.get("price") or {}).get("totalPrice") or {}
            disc_price = tp.get("discountPrice")
            promos = el.get("promotions") or {}
            offers_groups = promos.get("promotionalOffers") or []

            active_end = None
            is_free_promo = False
            for grp in offers_groups:
                for off in grp.get("promotionalOffers") or []:
                    disc_pct = (off.get("discountSetting") or {}).get("discountPercentage")
                    if disc_pct == 0 or disc_price == 0:
                        try:
                            s_dt = datetime.fromisoformat(off["startDate"].replace("Z", "+00:00"))
                            e_dt = datetime.fromisoformat(off["endDate"].replace("Z", "+00:00"))
                            if s_dt <= now_utc <= e_dt:
                                active_end = e_dt.astimezone(BJ_TZ)
                                is_free_promo = True
                                break
                        except Exception:
                            if disc_price == 0:
                                is_free_promo = True
                if is_free_promo:
                    break

            if not is_free_promo:
                continue

            slug = (
                el.get("productSlug")
                or (el.get("catalogNs", {}).get("mappings") or [{}])[0].get("pageSlug")
                or el.get("urlSlug")
                or ""
            ).split("/")[0]
            game_url = (
                f"https://store.epicgames.com/zh-CN/p/{slug}"
                if slug
                else "https://store.epicgames.com/zh-CN/free-games"
            )
            end_note = f"{active_end.month}月{active_end.day}日截止" if active_end else "限时免费"
            results.append({
                "id": f"epic_{el.get('id', slug or title)}",
                "raw_title": title,
                "platform": "Epic",
                "type": "freebie",
                "price_cny": 0,
                "discount_pct": 100,
                "rating_pct": None,
                "rating_count": None,
                "end_note": end_note,
                "url": game_url,
            })
        print(f"  [Epic喜加一] 抓到 {len(results)} 款正在免费送")
    except Exception as e:
        print(f"  [Epic跳过] {e}")
    return results


# =====================================================================
# 2. Steam 官方国区商店搜索接口（直出中文名 + 准确人民币价 + 评测数与好评率）
# =====================================================================
def parse_steam_search_html(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    items: List[Dict[str, Any]] = []
    for row in soup.select("a.search_result_row"):
        appid = (row.get("data-ds-appid") or "").split(",")[0].strip()
        if not appid or not appid.isdigit():
            continue
        title_el = row.select_one(".title")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            continue

        # 折扣百分比
        disc_el = row.select_one(".discount_pct")
        disc_pct = 0
        if disc_el:
            m_d = re.search(r"(\d+)%", disc_el.get_text(strip=True))
            if m_d:
                disc_pct = int(m_d.group(1))

        # 国区人民币现价
        price_el = row.select_one(".discount_final_price")
        price_cny = None
        if price_el:
            p_txt = price_el.get_text(strip=True)
            if "免费" in p_txt or "Free" in p_txt:
                price_cny = 0.0
            else:
                m_p = re.search(r"([\d,.]+)", p_txt)
                if m_p:
                    try:
                        price_cny = float(m_p.group(1).replace(",", ""))
                    except Exception:
                        pass

        # 评价总数与好评率（从 tooltip 里提取）
        rev_el = row.select_one(".search_review_summary")
        rating_pct = None
        rating_count = None
        if rev_el:
            tip = rev_el.get("data-tooltip-html") or ""
            m_pct = re.search(r"(\d+)%", tip)
            if m_pct:
                rating_pct = int(m_pct.group(1))
            # 匹配中文 "12,345 篇用户评测" 或英文 "12,345 user reviews"
            m_cnt = re.search(r"([\d,]+)\s*(?:篇|user)", tip)
            if m_cnt:
                try:
                    rating_count = int(m_cnt.group(1).replace(",", ""))
                except Exception:
                    pass

        items.append({
            "appid": appid,
            "raw_title": title,
            "price_cny": price_cny,
            "discount_pct": disc_pct,
            "rating_pct": rating_pct,
            "rating_count": rating_count,
            "url": f"https://store.steampowered.com/app/{appid}/",
        })
    return items


def fetch_gamerpower_steam_freebies() -> List[Dict[str, Any]]:
    """通过 GamerPower 免费公开接口补充抓取 Steam 限时免费本体 + 付费 DLC 喜加一（如模拟火车等）。"""
    results: List[Dict[str, Any]] = []
    try:
        resp = requests.get(
            "https://www.gamerpower.com/api/giveaways",
            params={"platform": "steam"},
            headers=HEADERS,
            timeout=15,
        )
        if resp.status_code != 200:
            return []
        for item in resp.json():
            gtype = (item.get("type") or "").strip()
            worth = (item.get("worth") or "N/A").strip()
            title = (item.get("title") or "").strip()
            if gtype not in ("Game", "DLC"):
                continue
            # 过滤没有原价的免费试玩/测试码
            if worth == "N/A" or "playtest" in title.lower() or "beta" in title.lower():
                continue
            end_raw = (item.get("end_date") or "").strip()
            end_note = "限时免费"
            if end_raw and end_raw != "N/A":
                m_d = re.search(r"\d{4}-(\d{2})-(\d{2})", end_raw)
                if m_d:
                    end_note = f"{int(m_d.group(1))}月{int(m_d.group(2))}日截止"
            clean_title = re.sub(r"\s*\(Steam\)\s*(?:DLC\s*)?Giveaway$", "", title, flags=re.IGNORECASE)
            clean_title = re.sub(r"\s*Steam\s*(?:Key\s*)?(?:DLC\s*)?Giveaway$", "", clean_title, flags=re.IGNORECASE).strip()
            results.append({
                "id": f"gp_steam_{item.get('id')}",
                "raw_title": clean_title + (" (DLC)" if gtype == "DLC" and "dlc" not in clean_title.lower() else ""),
                "platform": "Steam",
                "type": "freebie",
                "price_cny": 0,
                "discount_pct": 100,
                "rating_pct": None,
                "rating_count": None,
                "end_note": end_note,
                "url": item.get("open_giveaway_url") or "https://store.steampowered.com/",
            })
        print(f"  [GamerPower Steam喜加一] 抓到 {len(results)} 款（含正篇与付费DLC）")
    except Exception as e:
        print(f"  [GamerPower跳过] {e}")
    return results


def fetch_steam_freebies_and_deals() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    freebies: List[Dict[str, Any]] = []
    candidates: List[Dict[str, Any]] = []
    seen = set()
    seen_free_titles = set()

    # A1. Steam 商店直连限时免费（100% 折扣，同时包含游戏本体与 DLC，不因褒贬不一误杀名作）
    try:
        resp = requests.get(
            "https://store.steampowered.com/search/results/",
            params={
                "query": "",
                "start": 0,
                "count": 80,
                "maxprice": "free",
                "specials": 1,
                "cc": "cn",
                "l": "schinese",
                "infinite": 1,
            },
            headers=HEADERS,
            timeout=18,
        )
        if resp.status_code == 200:
            rows = parse_steam_search_html(resp.json().get("results_html", ""))
            for r in rows:
                if r["discount_pct"] == 100:
                    seen_free_titles.add(r["raw_title"].lower())
                    freebies.append({
                        "id": f"steam_free_{r['appid']}",
                        "raw_title": r["raw_title"],
                        "platform": "Steam",
                        "type": "freebie",
                        "price_cny": 0,
                        "discount_pct": 100,
                        "rating_pct": r["rating_pct"],
                        "rating_count": r["rating_count"],
                        "end_note": "限时免费",
                        "url": r["url"],
                    })
        print(f"  [Steam直连喜加一] 抓到 {len(freebies)} 款100%折扣免费")
    except Exception as e:
        print(f"  [Steam喜加一跳过] {e}")

    # A2. 合并 GamerPower 的 Steam 喜加一（去重）
    for gp in fetch_gamerpower_steam_freebies():
        key = gp["raw_title"].lower()[:20]
        if not any(key in t or t[:20] in key for t in seen_free_titles):
            freebies.append(gp)

    # B. Steam 热门深度折扣/史低候选（热销特惠前 100 + 好评特惠前 100）
    for sort_filter in ("topsellers", ""):
        try:
            params = {
                "query": "",
                "start": 0,
                "count": 100,
                "specials": 1,
                "category1": 998,  # 仅游戏本体
                "cc": "cn",
                "l": "schinese",
                "infinite": 1,
            }
            if sort_filter:
                params["filter"] = sort_filter
            else:
                params["sort_by"] = "Reviews_DESC"

            resp = requests.get(
                "https://store.steampowered.com/search/results/",
                params=params,
                headers=HEADERS,
                timeout=18,
            )
            if resp.status_code != 200:
                continue
            rows = parse_steam_search_html(resp.json().get("results_html", ""))
            for r in rows:
                aid = r["appid"]
                if aid in seen:
                    continue
                p = r["price_cny"]
                disc = r["discount_pct"]
                rc = r["rating_count"] or 0
                rp = r["rating_pct"] or 0
                # 硬门槛：1~150元、折扣>=50%、评测>=1000人、好评率>=80%
                if p is None or p <= 0 or p > 150:
                    continue
                if disc < 50 or rc < 1000 or rp < 80:
                    continue
                seen.add(aid)
                candidates.append({
                    "id": f"steam_{aid}",
                    "raw_title": r["raw_title"],
                    "platform": "Steam",
                    "type": "deal",
                    "price_cny": int(p) if p == int(p) else round(p, 1),
                    "discount_pct": disc,
                    "rating_pct": rp,
                    "rating_count": rc,
                    "url": r["url"],
                })
        except Exception as e:
            print(f"  [Steam特惠抓取跳过] {e}")

    # 按折扣力度与好评热度综合排序，取前 65 款交给 AI 精挑细选
    candidates.sort(key=lambda x: (x["discount_pct"] >= 70, x["rating_pct"], x["rating_count"]), reverse=True)
    candidates = candidates[:65]
    print(f"  [Steam史低候选] 筛出 {len(candidates)} 款（>=1000评, >=80%好评, >=50%折扣, <=150元）")
    return freebies, candidates


# =====================================================================
# 3. Gemini AI 游戏买手（中文名校对 + 水平鉴定 + 太太/老公双轨口味筛选）
# =====================================================================
def curate_games_with_gemini(
    freebies: List[Dict[str, Any]],
    deals: List[Dict[str, Any]],
    api_key: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    all_items = freebies + deals
    if not all_items:
        return [], []

    compact = [
        {
            "id": g["id"],
            "type": g["type"],
            "platform": g["platform"],
            "title": g["raw_title"],
            "price_cny": g["price_cny"],
            "discount_pct": g["discount_pct"],
            "rating_pct": g["rating_pct"],
            "rating_count": g["rating_count"],
        }
        for g in all_items
    ]

    prompt = f"""你是一位资深单机游戏买手，非常懂 Steam 和 Epic 平台的所有知名游戏。请帮我和我老公筛选这份“喜加一 & 精选史低”清单。

【一、喜加一（type="freebie"）筛选规则——宁可多留，切勿误杀！】
- **所有 Steam 100% 折扣限免游戏本体、Epic 免费游戏，以及知名系列（如《模拟火车 / Train Sim World / Train Simulator Classic》等）的限免付费 DLC，请全部保留！**
- 保留的喜加一，for_her 和 for_him 都设为 true！
- 只有在极其明显是无名凑数测试码/纯垃圾小作坊时才丢弃。绝对不要把 Steam 的正经限免游戏或模拟火车 DLC 全删掉！

【二、史低游戏（type="deal"）双轨筛选规则】
1. **太太（for_her）**：
   - 价格必须 **<= 100 元**（超过 100 元 for_her 必须为 false）。
   - 做“减法”：只排除 **高难度动作/魂类受苦、枪战射击（FPS/TPS）、纯PVP打架竞技、血腥恐怖**！
   - 其余所有高口碑佳作都保留（剧情RPG、模拟经营、治愈慢生活、解谜推理、策略、互动叙事、像《灵魂摆渡人》《接线员》《古剑奇谭》《模拟人生》《蜡笔小新》《文明》这类统统保留）。
2. **老公（for_him）**：
   - 价格 **<= 150 元**。
   - 玩瓦罗兰特和英雄联盟的工科男生口味：排除纯古风言情RPG、恋爱相亲、慢节奏治愈种田/模拟人生类；保留 FPS 射击、3A 动作大作、策略竞技、联机开黑、硬核生存建造、肉鸽爽游等高口碑作品！
- 如果一款游戏既不适合太太也不适合老公，或者本身质量一般，请直接丢弃（不要输出）！

【三、输出要求】
- `name`：必须翻译成玩家最熟悉的**简体中文名**（如 Civilization VI -> 文明6，Spiritfarer -> 灵魂摆渡人，Overcooked -> 分手厨房）。
- `genre`：**必填**，所有游戏都必须给一个简洁准确的游戏类型（2~4个字，如“模拟经营”“治愈解谜”“推理叙事”“动作冒险”“合作聚会”“卡牌构筑”“策略建造”“肉鸽动作”）。
- `fame`：**选填（严格把关）**，只有真正出圈的头部名作才填 `"知名大作"`（如刺客信条、文明、分手厨房、双人成行、空洞骑士、大表哥等）或 `"经典佳作"`（如逆转裁判、传说之下、杀戮尖塔、纪念碑谷、INSIDE等）；名气一般的独立小游戏请务必留空字符串 `""`！
- 仅返回合法 JSON 数组，不要多余文字：
[
  {{
    "id": "原数据的id",
    "name": "中文游戏名",
    "genre": "推理叙事",
    "fame": "经典佳作",
    "for_her": true,
    "for_him": false
  }}
]

【待鉴定的游戏列表】
{json.dumps(compact, ensure_ascii=False)}"""

    model_list = discover_available_flash_models(api_key)
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }

    parsed: List[Dict[str, Any]] = []
    for model_name in model_list:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={api_key}"
        )
        for attempt in range(1, 3):
            try:
                resp = requests.post(url, json=payload, timeout=35)
                if resp.status_code in (429, 503):
                    time.sleep(3 * attempt)
                    continue
                if resp.status_code != 200:
                    break
                text = (
                    resp.json()
                    .get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                    .strip()
                )
                text = re.sub(r"^```(?:json)?\s*", "", text)
                text = re.sub(r"\s*```$", "", text)
                data = json.loads(text)
                if isinstance(data, list):
                    parsed = data
                    print(f"  [游戏AI鉴赏成功] 使用 {model_name} 精选出 {len(parsed)} 款")
                    break
            except Exception as e:
                print(f"  [游戏AI解析异常] {model_name}: {e}")
                time.sleep(2)
        if parsed:
            break

    by_id = {g["id"]: g for g in all_items}
    out_freebies: List[Dict[str, Any]] = []
    out_deals: List[Dict[str, Any]] = []

    for item in parsed:
        src = by_id.get(item.get("id", ""))
        if not src:
            continue
        for_her = bool(item.get("for_her"))
        for_him = bool(item.get("for_him"))
        if src["type"] == "deal" and src["price_cny"] > 100:
            for_her = False
        if src["type"] == "deal" and src["price_cny"] > 150:
            for_him = False
        if not for_her and not for_him:
            continue

        g_genre = (item.get("genre") or "").strip()
        g_fame = (item.get("fame") or "").strip()
        g_note = " · ".join([x for x in (g_genre, g_fame) if x])
        entry = {
            "id": src["id"],
            "name": (item.get("name") or src["raw_title"]).strip(),
            "platform": src["platform"],
            "price_cny": src["price_cny"],
            "discount_pct": src["discount_pct"],
            "rating_pct": src["rating_pct"],
            "rating_count": src["rating_count"],
            "genre": g_genre,
            "fame": g_fame,
            "level_note": g_note,
            "end_note": src.get("end_note", ""),
            "for_her": for_her,
            "for_him": for_him,
            "url": src["url"],
        }
        if src["type"] == "freebie":
            out_freebies.append(entry)
        else:
            out_deals.append(entry)

    out_deals.sort(key=lambda x: ((x.get("rating_pct") or 0), (x.get("rating_count") or 0)), reverse=True)
    return out_freebies, out_deals


def run_game_update(existing_games: Optional[Dict[str, Any]] = None, force: bool = False) -> Dict[str, Any]:
    print(f"=== 游戏喜加一 & 精选史低巡检 ({iso_now()}) ===")
    existing = existing_games if isinstance(existing_games, dict) else load_json(
        GAMES_FILE, {"updated_at": "", "freebies": [], "deals": []}
    )
    if should_skip_update(existing, force=force):
        print("-> 游戏数据 6 小时内已更新过，本次跳过以保持快速刷新。")
        return existing

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("-> 未检测到 GEMINI_API_KEY，跳过游戏更新。")
        return existing

    epic_free = fetch_epic_freebies()
    steam_free, steam_deals = fetch_steam_freebies_and_deals()
    all_freebies = epic_free + steam_free

    out_freebies, out_deals = curate_games_with_gemini(all_freebies, steam_deals, api_key)

    if not out_freebies and not out_deals and (existing.get("freebies") or existing.get("deals")):
        print("-> 本轮未获取新游戏数据，保留上次结果。")
        return existing

    result = {
        "schema_version": 4,
        "updated_at": iso_now(),
        "freebies": out_freebies,
        "deals": out_deals,
    }
    save_json(GAMES_FILE, result)
    print(f"=== 游戏更新完成：喜加一 {len(out_freebies)} 款，精选史低 {len(out_deals)} 款 ===")
    return result


if __name__ == "__main__":
    run_game_update(force=True)
