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

async def get_riot_auth(session: aiohttp.ClientSession, ssid: str):
    """透過 ssid Cookie 換取 Access Token、Entitlements Token 與 PUUID"""
    auth_url = "https://auth.riotgames.com/api/v1/authorization"
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "RiotClient/63.0.9.4909983.4789131 rso-auth (Windows;10;;Professional, x64)"
    }
    payload = {
        "client_id": "play-valorant-web-prod",
        "nonce": "1",
        "redirect_uri": "https://playvalorant.com/opt_in",
        "response_type": "token id_token",
        "scope": "account openid"
    }
    cookies = {"ssid": ssid}

   async with session.post(auth_url, json=payload, headers=headers, cookies=cookies) as resp:
        text = await resp.text()
        print(f"🔍 [DEBUG] Auth Status: {resp.status}")
        print(f"🔍 [DEBUG] Auth Response: {text[:500]}")

        try:
            data = await resp.json()
        except Exception:
            raise ValueError(f"Riot 回傳非 JSON（狀態碼 {resp.status}），可能是被 Cloudflare 或防火牆擋下！")

        if "response" not in data or "parameters" not in data["response"]:
            error_msg = data.get("error", data.get("type", "未知原因"))
            raise ValueError(f"ssid 驗證失敗（狀態碼 {resp.status}，原因：{error_msg}）")
        uri = data["response"]["parameters"]["uri"]

    # 從回傳網址中擷取 access_token
    match = re.search(r"access_token=([^&]+)", uri)
    if not match:
        raise ValueError("無法解析 access_token")
    access_token = match.group(1)

    auth_headers = {"Authorization": f"Bearer {access_token}"}

    # 取得 Entitlements Token
    async with session.post("https://entitlements.auth.riotgames.com/api/token/v1", headers=auth_headers, json={}) as resp:
        ent_data = await resp.json()
        entitlements_token = ent_data["entitlements_token"]

    # 取得玩家 PUUID
    async with session.get("https://auth.riotgames.com/userinfo", headers=auth_headers) as resp:
        user_data = await resp.json()
        puuid = user_data["sub"]

    return access_token, entitlements_token, puuid

async def fetch_daily_store():
    """抓取今日商店 4 把槍枝的中文名稱、價格與圖片"""
    async with aiohttp.ClientSession() as session:
        # 1. 取得 Riot 驗證
        access_token, entitlements_token, puuid = await get_riot_auth(session, RIOT_SSID)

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
