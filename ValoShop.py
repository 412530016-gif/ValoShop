import os
import re
import base64
import json
import datetime
from aiohttp import web
import aiohttp
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID"))
RIOT_SSID = os.getenv("RIOT_SSID")

# 台灣所在區域為 ap (亞太區)
REGION = "ap"

# 固定 Windows 平台識別資訊
CLIENT_PLATFORM = base64.b64encode(json.dumps({
    "platformType": "PC",
    "platformOS": "Windows",
    "platformOSVersion": "10.0.19042.1.256.64bit",
    "platformChipset": "Unknown"
}).encode()).decode()

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
SSID_SAFE_CHARS_RE = re.compile(r"^[A-Za-z0-9._-]+$")

def is_valid_ssid(value: str) -> bool:
    """確認 Riot 輪換的新 ssid 為合法的 3 段式 JWT"""
    if not value or not isinstance(value, str):
        return False
    cleaned = value.strip()
    if len(cleaned) < 20 or not SSID_SAFE_CHARS_RE.match(cleaned):
        return False
    parts = cleaned.split(".")
    return len(parts) == 3 and all(len(part) >= 4 for part in parts)

from curl_cffi import requests as cffi_requests

async def get_riot_auth(session: aiohttp.ClientSession, ssid: str):
    """透過 curl_cffi 模擬 Chrome + ssid Cookie 換取 Access Token、Entitlements Token 與 PUUID"""
    auth_url = (
        "https://auth.riotgames.com/authorize"
        "?redirect_uri=https%3A%2F%2Fplayvalorant.com%2Fopt_in"
        "&client_id=play-valorant-web-prod"
        "&response_type=token%20id_token"
        "&nonce=1"
        "&scope=account%20openid"
    )
    clean_ssid = ssid.strip()
    cffi_session = cffi_requests.Session(impersonate="chrome")
    r = cffi_session.get(
        auth_url,
        cookies={"ssid": clean_ssid},
        allow_redirects=False,
        timeout=30,
    )
    location = r.headers.get("Location", "")
    print(f"🔍 [DEBUG] Authorize Status: {r.status_code}, Location: {location[:150]}", flush=True)

    if "access_token=" not in location:
        raise ValueError(f"ssid 驗證失敗（狀態碼 {r.status_code}，未取得 access_token）")

    match = re.search(r"access_token=([^&]+)", location)
    if not match:
        raise ValueError("無法解析 access_token")
    access_token = match.group(1)
    auth_headers = {"Authorization": f"Bearer {access_token}"}

    # 取得 Entitlements Token
    ent_res = cffi_session.post(
        "https://entitlements.auth.riotgames.com/api/token/v1",
        headers=auth_headers,
        json={},
        timeout=30,
    )
    entitlements_token = ent_res.json()["entitlements_token"]

    # 取得玩家 PUUID
    user_res = cffi_session.get(
        "https://auth.riotgames.com/userinfo",
        headers=auth_headers,
        timeout=30,
    )
    puuid = user_res.json()["sub"]

    # 檢查 Riot 有沒有發送新的 ssid（用於自動續命）
    raw_new_ssid = r.cookies.get("ssid") or cffi_session.cookies.get("ssid")
    candidate_ssid = raw_new_ssid.strip() if isinstance(raw_new_ssid, str) else ""
    rotated_ssid = None
    if candidate_ssid and candidate_ssid != clean_ssid:
        if is_valid_ssid(candidate_ssid):
            rotated_ssid = candidate_ssid
        else:
            print(f"⚠️ [WARN] 忽略格式異常的新 ssid (len={len(candidate_ssid)})", flush=True)

    return access_token, entitlements_token, puuid, rotated_ssid

async def fetch_daily_store():
    """抓取今日商店 4 把槍枝的中文名稱、價格與圖片"""
    global RIOT_SSID
    async with aiohttp.ClientSession() as session:
        # 1. 取得 Riot 驗證
        access_token, entitlements_token, puuid, rotated_ssid = await get_riot_auth(session, RIOT_SSID)

        # 若 Riot 有發新的 ssid，立刻更新到記憶體中續命
        if rotated_ssid:
            RIOT_SSID = rotated_ssid
            print("🔄 [OK] 已收到 Riot 輪換的新 ssid，記憶體內自動續命成功！", flush=True)

        # 2. 取得目前遊戲版本號
        async with session.get("https://valorant-api.com/v1/version") as resp:
            version_data = await resp.json()
            client_version = version_data["data"]["riotClientVersion"]

        # 3. 呼叫 Valorant 每日商店 API (新版 v3 端點，改用 POST)
        store_url = f"https://pd.{REGION}.a.pvp.net/store/v3/storefront/{puuid}"
        store_headers = {
            "Authorization": f"Bearer {access_token}",
            "X-Riot-Entitlements-JWT": entitlements_token,
            "X-Riot-ClientPlatform": CLIENT_PLATFORM,
            "X-Riot-ClientVersion": client_version
        }
        async with session.post(store_url, headers=store_headers, json={}) as resp:
            store_data = await resp.json()

        offers = store_data["SkinsPanelLayout"]["SingleItemStoreOffers"]
        results = []

        # 4. 查詢每一把槍的繁體中文名稱與圖片 (必須縮排在 session 區塊裡面)
        for offer in offers:
            skin_uuid = offer["OfferID"]
            price = list(offer["Cost"].values())[0]

            api_url = f"https://valorant-api.com/v1/weapons/skinlevels/{skin_uuid}?language=zh-TW"
            async with session.get(api_url) as resp:
                skin_info = await resp.json()
                data = skin_info["data"]
                results.append({
                    "name": data["displayName"],
                    "price": price,
                    "icon": data["displayIcon"]
                })
        return results

async def send_store_embeds(channel):
    """發送美觀的 Discord Embed 卡片"""
    try:
        items = await fetch_daily_store()
        today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y/%m/%d")
        
        await channel.send(f"🛒 **{today} Valorant 每日商店已刷新！**")
        for item in items:
            embed = discord.Embed(
                title=item["name"],
                description=f"💰 價格：**{item['price']} VP**",
                color=0xFF4655
            )
            if item["icon"]:
                embed.set_image(url=item["icon"])
            await channel.send(embed=embed)
    except Exception as e:
        await channel.send(f"⚠️ 抓取商店失敗：{e}")

# 設定台灣時間每天早上 08:05 自動執行
tz = datetime.timezone(datetime.timedelta(hours=8))
trigger_time = datetime.time(hour=8, minute=5, tzinfo=tz)

@tasks.loop(time=trigger_time)
async def daily_store_task():
    channel = bot.get_channel(CHANNEL_ID)
    if channel:
        await send_store_embeds(channel)

@bot.command()
async def shop(ctx):
    """手動測試指令：輸入 !shop 立即查詢商店"""
    await ctx.send("🔍 正在查詢今日商店...")
    await send_store_embeds(ctx.channel)

async def handle_health(request):
    return web.Response(text="ValoShop Bot is running!")

async def start_keep_alive():
    app = web.Application()
    app.router.add_get("/", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"🌐 Keep-alive 網頁已啟動於 Port {port}")

@bot.event
async def on_ready():
    print(f"✅ 機器人已上線：{bot.user}")
    if not daily_store_task.is_running():
        daily_store_task.start()
    await start_keep_alive()

bot.run(DISCORD_TOKEN)
