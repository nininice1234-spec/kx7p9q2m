# -*- coding: utf-8 -*-
"""
买买小袋 & 省钱小盒 - 游戏「喜加一 + 精选史低」抓取与 AI 鉴赏模块
100% 0元免费、免Cookie、官方公开接口（Epic 官方 + Steam 官方国区人民币价 + CheapShark 评分/折扣）。
"""

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

import config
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
    """游戏折扣每天变化不大，默认 6 小时内更新过且有数据就跳过，避免拖慢日常刷新。"""
    if force:
        return False
    updated = existing.get("updated_at", "")
    if not updated or (not existing.get("freebies") and not existing.get("deals")):
        return False
    try:
        dt = datetime.fromisoformat(updated)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ_TZ)
        if now_bj() - dt < timedelta(hours=6):
            return True
    except Exception:
        pass
    return False


# =====================================================================
# 1. Epic 官方免费喜加一（国区中文）
# =====================================================================
def fetch_epic_freebies() -> List[Dict[str, Any]]:
    url = "https://store-site-backend-static-ipv4.ak.epicgames.com/freeGamesPromotions"
    params = {"locale": "zh-CN", "country": "CN", "allowCountries": "CN"}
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
            promos = el.get("promotions") or {}
            offers_groups = promos.get("promotionalOffers") or []
            active_end = None
            for grp in offers_groups:
                for off in grp.get("promotionalOffers") or []:
                    disc = (off.get("discountSetting") or {}).get("discountPercentage")
                    if disc != 0:
                        continue
                    try:
                        s_dt = datetime.fromisoformat(off["startDate"].replace("Z", "+00:00"))
                        e_dt = datetime.fromisoformat(off["endDate"].replace("Z", "+00:00"))
                        if s_dt <= now_utc <= e_dt:
                            active_end = e_dt.astimezone(BJ_TZ)
                            break
                    except Exception:
                        continue
                if active_end:
                    break

            if not active_end:
                continue

            title = (el.get("title") or "").strip()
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
            orig_price = (el.get("price", {}).get("totalPrice", {}).get("fmtPrice") or {}).get(
                "originalPrice", ""
            )
            results.append({
                "id": f"epic_{el.get('id', slug or title)}",
                "raw_title": title,
                "platform": "Epic",
                "type": "freebie",
                "price_cny": 0,
                "original_price": orig_price,
                "discount_pct": 100,
                "rating_pct": None,
                "rating_count": None,
                "end_note": f"{active_end.month}月{active_end.day}日截止",
                "url": game_url,
            })
        print(f"  [Epic喜加一] 抓到 {len(results)} 款正在免费送")
    except Exception as e:
        print(f"  [Epic跳过] {e}")
    return results


# =====================================================================
# 2. Steam 喜加一 & 高口碑深度折扣（CheapShark + Steam 国区人民币价）
# =====================================================================
def fetch_steam_cny_prices(app_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """批量向 Steam 官方国区接口查询准确人民币价格与折扣。"""
    prices: Dict[str, Dict[str, Any]] = {}
    if not app_ids:
        return prices
    # 每次最多查 40 个 appid
    for i in range(0, len(app_ids), 40):
        chunk = app_ids[i : i + 40]
        try:
            resp = requests.get(
                "https://store.steampowered.com/api/appdetails",
                params={
                    "appids": ",".join(chunk),
                    "cc": "cn",
                    "l": "schinese",
                    "filters": "price_overview",
                },
                headers=HEADERS,
                timeout=18,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            for aid, info in data.items():
                if not isinstance(info, dict) or not info.get("success"):
                    continue
                po = (info.get("data") or {}).get("price_overview")
                if po:
                    prices[str(aid)] = {
                        "price_cny": round(po.get("final", 0) / 100, 1),
                        "orig_cny": round(po.get("initial", 0) / 100, 1),
                        "discount_pct": int(po.get("discount_percent", 0)),
                    }
        except Exception as e:
            print(f"  [Steam国区查价跳过] {e}")
        time.sleep(0.5)
    return prices


def fetch_steam_freebies_and_deals() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    freebies: List[Dict[str, Any]] = []
    candidates: List[Dict[str, Any]] = []

    # A. Steam 限时免费送（100% 折扣）
    try:
        resp = requests.get(
            "https://www.cheapshark.com/api/1.0/deals",
            params={"storeID": "1", "onSale": "1", "upperPrice": "0", "pageSize": "15"},
            headers=HEADERS,
            timeout=15,
        )
        if resp.status_code == 200:
            for item in resp.json():
                aid = str(item.get("steamAppID") or "").strip()
                if not aid:
                    continue
                rc = int(item.get("steamRatingCount") or 0)
                rp = int(item.get("steamRatingPercent") or 0)
                if rc < 200 or rp < 70:
                    continue
                freebies.append({
                    "id": f"steam_free_{aid}",
                    "raw_title": (item.get("title") or "").strip(),
                    "platform": "Steam",
                    "type": "freebie",
                    "price_cny": 0,
                    "original_price": f"${item.get('normalPrice', '')}",
                    "discount_pct": 100,
                    "rating_pct": rp,
                    "rating_count": rc,
                    "end_note": "限时免费",
                    "url": f"https://store.steampowered.com/app/{aid}/",
                })
        print(f"  [Steam喜加一] 抓到 {len(freebies)} 款限时免费")
    except Exception as e:
        print(f"  [Steam喜加一跳过] {e}")

    # B. Steam 高口碑深度折扣/史低候选（评价人数 >= 1000，好评率 >= 80%，折扣 >= 50%）
    seen_aids = set()
    raw_deals: List[Dict[str, Any]] = []
    for sort_by in ("DealRating", "Savings"):
        try:
            resp = requests.get(
                "https://www.cheapshark.com/api/1.0/deals",
                params={
                    "storeID": "1",
                    "onSale": "1",
                    "upperPrice": "25",
                    "steamRating": "80",
                    "sortBy": sort_by,
                    "pageSize": "60",
                },
                headers=HEADERS,
                timeout=15,
            )
            if resp.status_code != 200:
                continue
            for item in resp.json():
                aid = str(item.get("steamAppID") or "").strip()
                if not aid or aid in seen_aids:
                    continue
                rc = int(item.get("steamRatingCount") or 0)
                rp = int(item.get("steamRatingPercent") or 0)
                sav = float(item.get("savings") or 0)
                sp = float(item.get("salePrice") or 0)
                if sp <= 0 or rc < 1000 or rp < 80 or sav < 50:
                    continue
                seen_aids.add(aid)
                raw_deals.append({
                    "aid": aid,
                    "raw_title": (item.get("title") or "").strip(),
                    "rating_pct": rp,
                    "rating_count": rc,
                    "savings": int(round(sav)),
                    "usd_sale": sp,
                    "deal_rating": float(item.get("dealRating") or 0),
                })
        except Exception as e:
            print(f"  [Steam折扣抓取跳过] {sort_by}: {e}")

    # 按综合评分和口碑排序，取前 65 款查 Steam 官方国区人民币价
    raw_deals.sort(key=lambda x: (x["deal_rating"], x["rating_count"]), reverse=True)
    raw_deals = raw_deals[:65]

    cny_map = fetch_steam_cny_prices([d["aid"] for d in raw_deals])
    for d in raw_deals:
        cny_info = cny_map.get(d["aid"])
        if cny_info:
            price_cny = cny_info["price_cny"]
            disc = cny_info["discount_pct"] or d["savings"]
        else:
            # 兜底估算人民币价
            price_cny = round(d["usd_sale"] * 5.2, 1)
            disc = d["savings"]

        # 超过 150 元直接不要（太太上限 100，老公上限 150）
        if price_cny <= 0 or price_cny > 150:
            continue

        candidates.append({
            "id": f"steam_{d['aid']}",
            "raw_title": d["raw_title"],
            "platform": "Steam",
            "type": "deal",
            "price_cny": int(price_cny) if price_cny == int(price_cny) else price_cny,
            "discount_pct": disc,
            "rating_pct": d["rating_pct"],
            "rating_count": d["rating_count"],
            "url": f"https://store.steampowered.com/app/{d['aid']}/",
        })

    print(f"  [Steam史低候选] 筛出 {len(candidates)} 款（>=1000评, >=80%好评, <=150元）")
    return freebies, candidates


# =====================================================================
# 3. Gemini AI 游戏买手（翻中文名 + 水平鉴定 + 太太/老公双轨口味筛选）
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

    prompt = f"""你是一位资深单机游戏买手，非常懂 Steam 和 Epic 平台的所有知名游戏。请帮我和我老公筛选这份“喜加一 & 史低精选”清单。

【一、喜加一（type="freebie"）筛选规则】
- 只要是知名大作、高分佳作或正经好玩的游戏（例如《文明6》《双人成行》等），不管什么类型，**都保留**，并且 for_her 和 for_him 都设为 true！
- 只有充数的垃圾小游戏/差评凑数作才丢弃。

【二、史低游戏（type="deal"）双轨筛选规则】
1. **太太（for_her）**：
   - 价格必须 **<= 100 元**（超过 100 元 for_her 必须为 false）。
   - 做“减法”：只排除 **高难度动作/魂类受苦、枪战射击（FPS/TPS）、纯PVP打架竞技、血腥恐怖**！
   - 其余所有高口碑佳作都保留（比如剧情RPG、模拟经营、治愈慢生活、解谜推理、策略、互动叙事、像《灵魂摆渡人》《接线员》《古剑奇谭》《模拟人生》《蜡笔小新》《文明》这类统统保留）。
2. **老公（for_him）**：
   - 价格 **<= 150 元**。
   - 玩瓦罗兰特和英雄联盟的工科男生口味：排除纯古风言情RPG、恋爱相亲、慢节奏治愈种田/模拟人生类；保留 FPS 射击、3A 动作大作、策略竞技、联机开黑、硬核生存建造、肉鸽爽游等高口碑作品！
- 如果一款游戏既不适合太太也不适合老公，或者本身名气太低/质量一般，请直接丢弃（不要输出）！

【三、输出要求】
- `name`：必须翻译成玩家最熟悉的**简体中文名**（如 Civilization VI -> 文明6，Spiritfarer -> 灵魂摆渡人）。
- `level_note`：极简一句话水平+类型鉴定（**不超过 10 个字**，如“知名3A大作”“治愈叙事神作”“策略经典神作”“硬核FPS佳作”）。
- 仅返回合法 JSON 数组，不要多余文字：
[
  {{
    "id": "原数据的id",
    "name": "中文游戏名",
    "level_note": "治愈叙事神作",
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
        # 严格兜底价格上限
        if src["type"] == "deal" and src["price_cny"] > 100:
            for_her = False
        if src["type"] == "deal" and src["price_cny"] > 150:
            for_him = False
        if not for_her and not for_him:
            continue

        entry = {
            "id": src["id"],
            "name": (item.get("name") or src["raw_title"]).strip(),
            "platform": src["platform"],
            "price_cny": src["price_cny"],
            "discount_pct": src["discount_pct"],
            "rating_pct": src["rating_pct"],
            "rating_count": src["rating_count"],
            "level_note": (item.get("level_note") or "").strip(),
            "end_note": src.get("end_note", ""),
            "for_her": for_her,
            "for_him": for_him,
            "url": src["url"],
        }
        if src["type"] == "freebie":
            out_freebies.append(entry)
        else:
            out_deals.append(entry)

    # 史低按好评率与热度排序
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
        "updated_at": iso_now(),
        "freebies": out_freebies,
        "deals": out_deals,
    }
    save_json(GAMES_FILE, result)
    print(f"=== 游戏更新完成：喜加一 {len(out_freebies)} 款，精选史低 {len(out_deals)} 款 ===")
    return result


if __name__ == "__main__":
    run_game_update(force=True)
