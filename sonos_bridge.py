#!/usr/bin/env python3
"""小爱同学 -> Sonos 桥接服务.

两种触发入口，共用同一套指令解析和播放逻辑：

1. 小爱音箱语音（默认开启）
   小爱音箱把对它的提问同步到小米云；本程序通过 MiService 轮询
   get_latest_ask，读到含 "sonos" 的那句话后直接控制 Sonos。
   不需要额外智能开关，也不需要 Home Assistant。

2. HTTP webhook（可选）
   GET/POST /command ，方便 Home Assistant、Node-RED、快捷指令调用。

语音示例：
   小爱同学，用 sonos 播放渡口
   小爱同学，让 sonos 暂停
   小爱同学，sonos 下一首
   小爱同学，sonos 音量调到 30

首次使用需要设置环境变量 MI_USER / MI_PASS（小米账号），
并先运行一次 `python3 -m miservice mina` 完成登录/OTP 验证。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import mimetypes
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

try:
    import soco
    from soco.music_library import MusicLibrary
except ImportError:  # 只在 selftest 下允许缺失
    soco = None
    MusicLibrary = None

try:
    import zhconv
except ImportError:  # 缺库时退回下面的内置简繁小表
    zhconv = None


CONFIG_FILE = Path(__file__).with_name("config.json")
AUDIO_EXT = {".mp3", ".flac", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".wma", ".ape"}
PUNCT_RE = re.compile(r"[\s，。！？、,!?.'\"《》〈〉【】\[\]()（）\-—_]")

# iTunes（港台区）返回繁体、小爱与 Sonos 队列多为简体，统一归一到简体再比较，
# 否则「朴树」永远匹配不上「朴樹」，歌手过滤会整个失效。
_T2S = str.maketrans({
    "兒": "儿", "倫": "伦", "傑": "杰", "華": "华", "樹": "树", "樸": "朴",
    "葉": "叶", "聽": "听", "聲": "声", "發": "发", "會": "会", "時": "时",
    "說": "说", "簡": "简", "單": "单", "愛": "爱", "風": "风", "雲": "云",
    "龍": "龙", "歲": "岁", "歸": "归", "來": "来", "戀": "恋", "橋": "桥",
    "卻": "却", "舊": "旧", "邊": "边", "無": "无", "與": "与", "專": "专",
    "場": "场", "現": "现", "錄": "录", "迴": "回", "這": "这", "個": "个",
    "們": "们", "樣": "样", "還": "还", "進": "进", "過": "过", "開": "开",
    "關": "关", "間": "间", "題": "题", "實": "实", "際": "际", "對": "对",
    "應": "应", "該": "该", "總": "总", "為": "为", "將": "将", "於": "于",
    "裡": "里", "後": "后", "餘": "余", "鬆": "松", "週": "周", "樺": "桦",
    "靜": "静", "麗": "丽", "夢": "梦", "離": "离", "輕": "轻", "溫": "温",
    "給": "给", "誰": "谁", "難": "难", "願": "愿", "憶": "忆", "燦": "灿",
    "爛": "烂", "繽": "缤", "紛": "纷", "陽": "阳", "熱": "热", "別": "别",
    "獵": "猎", "戶": "户", "喚": "唤", "鋼": "钢", "灣": "湾", "騰": "腾",
    "盪": "荡", "帶": "带", "壞": "坏", "歡": "欢", "氣": "气", "淚": "泪",
    "隨": "随", "靈": "灵", "尋": "寻", "讓": "让", "認": "认", "識": "识",
    "語": "语", "讀": "读", "書": "书", "畫": "画", "當": "当", "嚐": "尝",
})

# 现场版 / 演唱会 / 混音 / 伴奏等低质量结果，一律排除，
# 避免「播放朴树的歌」变成整场 Live 演唱会（曾误播「空帆船 (Live)」）。
BAD_MUSIC_RE = re.compile(
    r"(?:\(live\)|（live）|\blive\b|現場|现场|演唱會|演唱会|巡迴|巡回|"
    r"錄音棚|录音棚|超級版|超级版|remix|混音|伴奏|instrumental|karaoke|"
    r"\bdemo\b|吉他版|鋼琴版|钢琴版|純音樂|纯音乐)",
    re.I,
)


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def norm(text: str) -> str:
    """归一化中文语音文本：去标点、繁转简、小写，便于包含匹配。

    用 zhconv 做完整简繁转换（手写字符表会漏字，曾漏掉「藍/蓮」导致
    「藍蓮花」匹配不上「蓝莲花」，起播曲目错成《旅行》）。
    """
    s = str(text or "")
    if zhconv is not None:
        try:
            s = zhconv.convert(s, "zh-cn")
        except Exception:
            s = s.translate(_T2S)
    else:
        s = s.translate(_T2S)
    return PUNCT_RE.sub("", s).lower()


def load_config(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("webhook", {})
    cfg.setdefault("xiaomi", {})
    cfg.setdefault("aliases", {})
    cfg["webhook"].setdefault("host", "0.0.0.0")
    cfg["webhook"].setdefault("port", 8123)
    cfg["webhook"].setdefault("token", "")
    cfg["xiaomi"].setdefault("poll_seconds", 1.5)
    cfg["xiaomi"].setdefault("require_keyword", "sonos")
    return cfg


@dataclass
class Command:
    action: str                 # play / pause / resume / next / prev / volume
    query: str = ""
    volume: Optional[int] = None
    online: bool = False        # 是否强制走公网音源搜索
    songs: Optional[list[str]] = None   # 小爱云端返回的本次歌单（按顺序），用于精准对齐
    artist: str = ""            # 云端歌单里的歌手名，用于纠正「徐渭」->「许巍」这类识别偏差


def parse_command(text: str, keyword: str = "sonos") -> Optional[Command]:
    """把小爱听到的一句话解析成控制指令；不是给 Sonos 的话返回 None。"""
    n = norm(text)
    kw = norm(keyword)
    if kw and kw not in n:
        return None
    n = n.replace(kw, "")
    for filler in ("小爱同学", "帮我", "麻烦你", "麻烦", "请你", "请", "用", "让", "叫", "一下", "把"):
        n = n.replace(norm(filler), "")

    if any(k in n for k in ("暂停", "停止播放", "停播放", "停一下", "别放", "别播")):
        return Command("pause")
    if "下一首" in n or "切歌" in n or "下一个" in n:
        return Command("next")
    if "上一首" in n or "前一个" in n:
        return Command("prev")
    m = re.search(r"音量(?:调到|设为|设置|到)?(\d{1,3})", n)
    if m:
        return Command("volume", volume=max(0, min(100, int(m.group(1)))))
    if "继续播放" in n or n.startswith("继续") or "恢复播放" in n:
        return Command("resume")

    query = n
    for prefix in ("播放", "放一首", "来一首", "放一下", "放首", "放", "来点"):
        if prefix in n:
            query = n.split(prefix, 1)[1]
            break
    query = query.strip("的了吧呀嘛一首")
    return Command("play", query=query)


def parse_voice_command(text: str) -> Optional[Command]:
    """解析小爱的原始提问（不含 sonos 关键词），只认音乐相关指令。"""
    n = norm(text)
    n = n.replace("小爱同学", "").replace("帮我", "").replace("请", "")
    n = n.replace("麻烦你", "").replace("麻烦", "").replace("一下", "")
    if not n:
        return None
    # 明确的播放控制
    if any(k in n for k in ("暂停播放", "停止播放", "暂停音乐", "别放了", "别播了")) or n in ("暂停", "停", "停止"):
        return Command("pause")
    if "下一首" in n or "切歌" in n or "下一曲" in n:
        return Command("next")
    if "上一首" in n or "上一曲" in n:
        return Command("prev")
    m = re.search(r"音量(?:调到|设为|设置|到)?(\d{1,3})", n)
    if m:
        return Command("volume", volume=max(0, min(100, int(m.group(1)))))
    # 播放意图：必须有明确的播放动词或“听/来点”等
    prefix = None
    for p in ("播放", "放一首", "来一首", "放一下", "放首", "来点", "来一首", "听一首", "听", "放"):
        if p in n:
            prefix = p
            break
    if not prefix:
        return None
    query = n.split(prefix, 1)[1].strip("的了吧呀嘛啊一首一点点")
    if not query:
        return None
    return Command("play", query=query)


def search_netease(query: str, limit: int = 10, artist_mode: bool = False) -> list[tuple[str, str]]:
    """在网易云音乐搜索歌曲，返回 [(标题, 播放URL)]，无需登录。"""
    if not query:
        return []
    url = "https://music.163.com/api/search/get/web?" + urllib.parse.urlencode(
        {"s": query, "type": 1, "offset": 0, "limit": max(limit * 3, 30)}
    )
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Referer": "https://music.163.com/",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        log(f"网易云搜索失败：{exc}")
        return []
    songs = ((data.get("result") or {}).get("songs") or [])
    nq = norm(query)
    items: list[tuple[str, str]] = []
    for song in songs:
        sid = song.get("id")
        if not sid:
            continue
        artists = song.get("artists") or []
        artist = artists[0].get("name", "") if artists else ""
        name = song.get("name", "") or query
        if artist_mode and nq and nq not in norm(artist):
            continue
        # 试听版权受限的歌曲会返回 404，这里先收下，播放时由 Sonos 决定
        uri = f"https://music.163.com/song/media/outer/url?id={sid}.mp3"
        items.append((f"{name} - {artist}".strip(" -"), uri))
        if len(items) >= limit:
            break
    return items


def netease_query(raw: str) -> tuple[str, bool]:
    """把「周杰伦的歌」拆成 (周杰伦, True)，其余原样返回。"""
    q = norm(raw)
    patterns = (r"^(.*?)的(?:热门)?(?:歌|歌曲|音乐|精选)$",
                r"^(.*?)(?:热门|经典)歌曲$",
                r"^(.*?)的歌单$")
    for pat in patterns:
        m = re.match(pat, q)
        if m and m.group(1):
            return m.group(1), True
    return raw.strip(), False


def search_apple_albums(keyword: str, countries: tuple[str, ...] = ("tw", "hk", "us"),
                        limit: int = 8,
                        preferred_songs: tuple[str, ...] = ()) -> tuple[list[tuple[str, str]], dict]:
    """按歌手搜 Apple Music 热门单曲，映射成可播放的正式专辑。

    关键点：
    - 用 entity=song + attribute=artistTerm，iTunes 只返回该歌手的歌，
      不会混进 Live 演唱会整张、remix、无关艺人（旧版 entity=album 的坑）。
    - 音箱本身已登录 Apple Music，播放时由音箱用自身登录态取流，
      所以这里只需要专辑 ID，不需要任何账号或 token。
    - preferred_songs 是小爱本次云端返回的歌单，把里面的歌排到前面，
      返回的 start_hint 用于让 Sonos 从这首歌开始播（例如《平凡之路》）。

    返回 ([(标题, URI)], start_hint)；start_hint 含 title / track_number。
    """
    tracks: list[dict] = []
    seen_track: set[str] = set()
    for country in countries:
        url = "https://itunes.apple.com/search?" + urllib.parse.urlencode({
            "term": keyword, "country": country, "entity": "song",
            "attribute": "artistTerm", "limit": 30,
        })
        try:
            with urllib.request.urlopen(url, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:
            log(f"iTunes 搜索失败（{country}）：{exc}")
            continue
        for t in data.get("results") or []:
            tid = str(t.get("trackId") or "")
            cid = str(t.get("collectionId") or "")
            if not tid or not cid or tid in seen_track:
                continue
            title = t.get("trackName") or ""
            album = t.get("collectionName") or ""
            if BAD_MUSIC_RE.search(title) or BAD_MUSIC_RE.search(album):
                continue
            seen_track.add(tid)
            tracks.append({
                "title": title, "album": album,
                "artist": t.get("artistName") or "", "cid": cid,
                "tn": int(t.get("trackNumber") or 0),
            })
        # 第一个地区够用就不再请求其他地区，避免三次 iTunes 往返造成十几秒延迟
        if len(tracks) >= max(limit, 5):
            break

    # 用小爱本次歌单重排：命中的歌优先，且保持歌单里的先后顺序（稳定排序）
    if preferred_songs and tracks:
        pref = [norm(s) for s in preferred_songs if norm(s)]
        def rank(t: dict):
            nt = norm(t["title"])
            for i, p in enumerate(pref):
                if p and (p in nt or nt in p):
                    return (0, i)
            return (1, 0)
        tracks.sort(key=rank)

    items: list[tuple[str, str]] = []
    seen_cid: set[str] = set()
    for t in tracks:
        if t["cid"] in seen_cid:
            continue
        seen_cid.add(t["cid"])
        uri = (f"x-rincon-cpcontainer:1004206calbum%3A{t['cid']}"
               f"?sid=204&flags=8300&sn=5")
        items.append((f"{t['album']} - {t['artist']}".strip(" -"), uri))
        if len(items) >= limit:
            break

    start_hint: dict = {}
    if tracks:
        start_hint = {
            "title": tracks[0]["title"],
            "track_number": tracks[0]["tn"],
            # 小爱歌单第一首是最权威的起播目标，即使重排没命中也先按它在队列里找
            "preferred": preferred_songs[0] if preferred_songs else "",
        }
    return items, start_hint


def lan_ip_for(remote_ip: Optional[str] = None) -> str:
    """找出与 Sonos 同网段的本机 IP，用于生成本地音频流 URL。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((remote_ip or "223.5.5.5", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class SonosBridge:
    """SoCo 封装：设备发现、曲目解析、播放控制。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.room = cfg.get("sonos_room", "") or ""
        music_dir = cfg.get("music_dir")
        self.music_dir = Path(music_dir).expanduser() if music_dir else None
        self.token = str(cfg.get("webhook", {}).get("token", "") or "")
        self.port = int(cfg.get("webhook", {}).get("port", 8123))
        self.stream_host = cfg.get("stream_host", "") or ""
        self._speakers = []
        self._speakers_ts = 0.0
        self._lock = threading.Lock()
        self._queue_generation = 0        # 防止上一轮后台补队列污染新一轮指令

    # ---------- 设备 ----------
    def speakers(self, force: bool = False) -> list:
        with self._lock:
            if force or not self._speakers or time.time() - self._speakers_ts > 60:
                try:
                    found = soco.discover() or set()
                    self._speakers = list(found)
                except Exception as exc:
                    log(f"发现 Sonos 设备失败：{exc}")
                    self._speakers = []
                self._speakers_ts = time.time()
            return list(self._speakers)

    def target(self):
        devices = self.speakers()
        if not devices:
            raise RuntimeError("没有发现 Sonos 设备：请确认 Sonos 与运行本程序的电脑在同一局域网")
        if self.room:
            matched = [d for d in devices if norm(self.room) in norm(d.player_name)]
            if not matched:
                names = ", ".join(d.player_name for d in devices)
                raise RuntimeError(f"找不到房间「{self.room}」，当前发现：{names}")
            device = matched[0]
        else:
            device = devices[0]
        try:
            return device.group.coordinator  # 组内非主音箱不能直接改队列
        except Exception:
            return device

    # ---------- 曲目解析 ----------
    def _favorites(self):
        try:
            return MusicLibrary(self.target()).get_sonos_favorites() or []
        except Exception as exc:
            log(f"读取 Sonos 收藏失败：{exc}")
            return []

    def find_favorite(self, query: str):
        nq = norm(query)
        if not nq:
            return None
        for fav in self._favorites():
            title = getattr(fav, "title", "") or ""
            resources = getattr(fav, "resources", None) or []
            if not resources:
                continue
            uri = getattr(resources[0], "uri", None)
            if uri and (nq in norm(title) or norm(title) in nq):
                return title, uri
        return None

    def find_library(self, query: str):
        try:
            library = MusicLibrary(self.target())
        except Exception:
            return None
        for method in ("search_tracks", "search"):
            fn = getattr(library, method, None)
            if not fn:
                continue
            try:
                for item in (fn(query) or [])[:10]:
                    uri = getattr(item, "uri", None)
                    if uri:
                        return getattr(item, "title", "") or query, uri
            except Exception as exc:
                log(f"Sonos 曲库搜索（{method}）失败：{exc}")
        return None

    def find_online(self, query: str, preferred_songs: tuple[str, ...] = (), artist: str = ""):
        """从公网音乐平台搜索，返回 (多首歌, 起播提示)。

        优先 Apple Music（用音箱已登录的账号播放），失败再退回网易云公网流。
        preferred_songs 为小爱本次云端歌单；artist 为歌单里的歌手名，
        比语音识别结果更可靠（例如把「徐渭」纠正成「许巍」）。
        """
        keyword, artist_mode = netease_query(query)
        if artist:
            keyword = artist
        om = self.cfg.get("online_music", {})
        limit = int(om.get("limit", 10))
        if om.get("provider", "apple") in ("apple", "auto"):
            aliases = self.cfg.get("aliases", {})
            search_term = aliases.get(keyword, keyword)
            apple, hint = search_apple_albums(
                search_term, limit=limit, preferred_songs=preferred_songs)
            if apple:
                return apple, hint
        items = search_netease(keyword, limit=limit, artist_mode=artist_mode)
        if not items and artist_mode:
            items = search_netease(keyword, limit=limit, artist_mode=False)
        return items, {}

    def find_local(self, query: str):
        if not self.music_dir or not self.music_dir.is_dir():
            return None
        nq = norm(query)
        if not nq:
            return None
        files = [p for p in self.music_dir.rglob("*")
                 if p.is_file() and p.suffix.lower() in AUDIO_EXT]
        matched = [p for p in files if nq in norm(p.stem)]
        if not matched:
            scored = [(sum(ch in norm(p.stem) for ch in nq), p) for p in files]
            scored = [(score, p) for score, p in scored if score >= max(2, len(nq) // 2)]
            scored.sort(key=lambda x: x[0], reverse=True)
            matched = [p for _, p in scored[:5]]
        if not matched:
            return None
        path = matched[0]
        host = self.stream_host or lan_ip_for(getattr(self.target(), "ip_address", None))
        rel = path.relative_to(self.music_dir).as_posix()
        url = (f"http://{host}:{self.port}/stream/{urllib.parse.quote(rel)}"
               f"?token={urllib.parse.quote(self.token)}")
        return path.stem, url

    # ---------- 执行 ----------
    def _start_index(self, player, hint: dict) -> int:
        """在展开后的队列里定位起播曲目。

        顺序：小爱歌单第一首（preferred） -> iTunes 首选曲（title） -> 曲目编号。
        所有比较都先做简繁归一，否则「藍蓮花」匹配不上「蓝莲花」。
        """
        if not hint:
            return 0
        try:
            queue = player.get_queue(max_items=200) or []
        except Exception:
            queue = []
        titles = [norm(getattr(t, "title", "") or "") for t in queue]
        for key in ("preferred", "title"):
            target = norm(hint.get(key, ""))
            if not target:
                continue
            for i, nt in enumerate(titles):
                if nt and (target in nt or nt in target):
                    return i
        tn = int(hint.get("track_number") or 0)
        if 0 < tn <= len(queue):
            return tn - 1
        return 0

    def _queue_and_play(self, uri: str, title: str):
        return self._queue_and_play_many([(title, uri)])

    def _queue_and_play_many(self, items: list[tuple[str, str]], start_hint: Optional[dict] = None):
        from soco.data_structures import DidlMusicTrack, DidlResource
        player = self.target()
        apple_desc = "SA_RINCON52231_X_#Svc52231-0-Token"
        self._queue_generation += 1
        generation = self._queue_generation

        def add(index: int, title: str, uri: str):
            if uri.startswith("x-rincon-cpcontainer:"):
                # Apple Music 容器：需要服务描述符，音箱用自身登录态播放
                resource = DidlResource(uri=uri, protocol_info="x-rincon-cpcontainer:*:*:*")
                item = DidlMusicTrack(
                    title=title, parent_id="",
                    item_id=urllib.parse.unquote(uri.split(":", 1)[1].split("?", 1)[0]),
                    resources=[resource], desc=apple_desc)
            else:
                resource = DidlResource(uri=uri, protocol_info="http-get:*:audio/mpeg:*")
                item = DidlMusicTrack(title=title, parent_id="NeteaseCloud",
                                      item_id=f"netease:{index}", resources=[resource])
            return player.add_to_queue(item)

        player.clear_queue()
        # 先只把第一张可用专辑入队并立刻起播，其余专辑后台追加到队尾。
        # 逐张同步入队会累积十几秒延迟，用户会以为程序没反应而重复下指令。
        started = False
        pending: list[tuple[int, str, str]] = []
        for index, (title, uri) in enumerate(items, 1):
            if not started:
                try:
                    add(index, title, uri)
                    started = True
                except Exception as exc:
                    log(f"跳过无法入队的曲目《{title}》：{exc}")
                continue
            pending.append((index, title, uri))
        if not started:
            raise RuntimeError("所有曲目都无法加入 Sonos 队列")

        start = self._start_index(player, start_hint)
        player.play_from_queue(start)
        volume = self.cfg.get("volume")
        if volume:
            player.volume = max(0, min(100, int(volume)))

        if pending:
            def append_rest():
                for index, title, uri in pending:
                    if self._queue_generation != generation:
                        log("收到新指令，停止补全上一轮队列")
                        return
                    try:
                        add(index, title, uri)
                    except Exception as exc:
                        log(f"跳过无法追加的曲目《{title}》：{exc}")
                log(f"已后台补全 {len(pending)} 张专辑到队列")
            threading.Thread(target=append_rest, daemon=True).start()

        apple = any(u.startswith("x-rincon-cpcontainer:") for _, u in items)
        if len(items) == 1:
            base = f"Sonos 正在播放《{items[0][0]}》"
        else:
            base = f"Sonos 正在播放 {len(items)} 张专辑：{items[0][0]} 等"
        if start and start_hint:
            base += f"，从《{start_hint.get('title', '')}》开始"
        return f"{base}（来源：{'Apple Music' if apple else '公网音源'}）"

    def execute(self, cmd: Command) -> str:
        player = self.target()  # 先确认设备在线
        if cmd.action == "pause":
            player.pause()
            return "Sonos 已暂停"
        if cmd.action == "resume":
            player.play()
            return "Sonos 已继续播放"
        if cmd.action == "next":
            player.next()
            return "Sonos 下一首"
        if cmd.action == "prev":
            player.previous()
            return "Sonos 上一首"
        if cmd.action == "volume":
            player.volume = cmd.volume
            return f"Sonos 音量已设为 {cmd.volume}"

        query = self.cfg.get("aliases", {}).get(cmd.query, cmd.query)
        if not query:
            raise RuntimeError("没听清要播放什么，试试：用 sonos 播放渡口")

        online_cfg = self.cfg.get("online_music", {})
        _, artist_mode = netease_query(query)
        preferred = tuple(cmd.songs or ())
        # 「播放周杰伦的歌」这类歌手点播，或显式 online，直接走公网搜索
        if online_cfg.get("enabled", True) and (cmd.online or artist_mode):
            items, hint = self.find_online(query, preferred_songs=preferred, artist=cmd.artist or "")
            if items:
                return self._queue_and_play_many(items, hint)

        for resolver, source in ((self.find_favorite, "Sonos 收藏"),
                                 (self.find_library, "Sonos 曲库"),
                                 (self.find_local, "本地曲库")):
            found = resolver(query)
            if found:
                title, uri = found
                return self._queue_and_play(uri, title) + f"（来源：{source}）"

        if online_cfg.get("enabled", True):
            items, hint = self.find_online(query, preferred_songs=preferred, artist=cmd.artist or "")
            if items:
                return self._queue_and_play_many(items, hint)
        raise RuntimeError(f"没找到《{query}》：可在 Sonos App 里收藏这首歌，或把音频文件放进 music_dir")


class BridgeHandler(BaseHTTPRequestHandler):
    bridge: SonosBridge
    cfg: dict

    def log_message(self, fmt: str, *args) -> None:
        log("HTTP " + (fmt % args))

    def _send(self, code: int, body: bytes, content_type: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, obj: dict):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _authorized(self) -> bool:
        expected = str(self.cfg.get("webhook", {}).get("token", "") or "")
        if not expected:
            return True
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        supplied = (qs.get("token", [""])[0]
                    or self.headers.get("X-Token", "")
                    or self.headers.get("Authorization", "").removeprefix("Bearer "))
        return supplied == expected

    def _run_text(self, text: str, songs: Optional[list[str]] = None, artist: str = ""):
        keyword = self.cfg.get("xiaomi", {}).get("require_keyword", "sonos")
        cmd = parse_command(text, keyword)
        if not cmd:
            return self._json(400, {"ok": False, "error": f"指令里没有「{keyword}」，不处理"})
        if songs:
            cmd.songs = songs
        if artist:
            cmd.artist = artist
        try:
            return self._json(200, {"ok": True, "text": text, "action": cmd.action,
                                    "result": self.bridge.execute(cmd)})
        except Exception as exc:
            return self._json(500, {"ok": False, "error": str(exc)})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            devices = []
            try:
                devices = [d.player_name for d in self.bridge.speakers()]
            except Exception:
                pass
            return self._json(200, {"ok": True, "speakers": devices})

        if path == "/stream/":
            return self._json(404, {"error": "missing file"})

        if path.startswith("/stream/") and self._authorized():
            return self._serve_audio(parsed.path)

        if not self._authorized():
            return self._json(401, {"ok": False, "error": "token 不正确"})
        if path in ("/command", "/xiaoai") and qs.get("text"):
            songs = [s.strip() for s in (qs.get("songs", [""])[0] or "").split("|") if s.strip()]
            artist = (qs.get("artist", [""])[0] or "").strip()
            return self._run_text(qs["text"][0], songs, artist)
        if path in ("/rooms",):
            return self._json(200, {"rooms": [d.player_name for d in self.bridge.speakers()]})
        if path in ("/favorites",):
            try:
                return self._json(200, {"favorites": [getattr(f, "title", "")
                                                      for f in self.bridge._favorites()]})
            except Exception as exc:
                return self._json(500, {"error": str(exc)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if not self._authorized():
            return self._json(401, {"ok": False, "error": "token 不正确"})
        if parsed.path not in ("/command", "/xiaoai"):
            return self._json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        text = ""
        songs: list[str] = []
        artist = ""
        if raw:
            try:
                payload = json.loads(raw)
                text = payload.get("text") or payload.get("query") or ""
                songs = payload.get("songs") or []
                artist = str(payload.get("artist") or "")
                if not text and payload.get("action"):
                    verb = {"pause": "暂停", "resume": "继续播放", "next": "下一首",
                            "prev": "上一首"}.get(payload["action"], "播放")
                    text = f"用 sonos {verb} {payload.get('query', '')}".strip()
            except ValueError:
                text = raw.strip()
        if not text:
            return self._json(400, {"ok": False, "error": "缺少 text 参数"})
        return self._run_text(text, songs, artist)

    def _serve_audio(self, raw_path: str):
        music_dir = self.bridge.music_dir
        if not music_dir or not music_dir.is_dir():
            return self._json(404, {"error": "未配置 music_dir"})
        rel = urllib.parse.unquote(raw_path[len("/stream/"):].split("?", 1)[0])
        base = music_dir.resolve()
        target = (base / rel).resolve()
        if base != target and base not in target.parents:
            return self._json(403, {"error": "非法路径"})
        if not target.is_file():
            return self._json(404, {"error": "文件不存在"})
        size = target.stat().st_size
        ctype = mimetypes.guess_type(target.name)[0] or "audio/mpeg"
        start, end = 0, size - 1
        range_header = self.headers.get("Range", "")
        match = re.match(r"bytes=(\d*)-(\d*)", range_header)
        if match:
            if match.group(1):
                start = int(match.group(1))
            elif match.group(2):
                start = max(0, size - int(match.group(2)))
            if match.group(2) and match.group(1):
                end = int(match.group(2))
            end = min(end, size - 1)
            if start > end or start >= size:
                return self._send(416, b"", ctype)
        self.send_response(206 if match else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if match:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(target, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def mi_listener(cfg: dict, bridge: SonosBridge, stop_event: threading.Event) -> None:
    """轮询小爱音箱最近一次对话，命中 Sonos 指令就执行。"""
    if not cfg.get("xiaomi", {}).get("use_conversation_poll", True):
        log("对话历史轮询已在配置中关闭，改用播放状态嗅探")
        return
    user = os.environ.get("MI_USER", "")
    password = os.environ.get("MI_PASS", "")
    token_path = os.path.expanduser("~/.mi.token")
    using_token = False
    if not (user and password):
        if not os.path.isfile(token_path):
            log("未设置 MI_USER / MI_PASS，也没有 ~/.mi.token，跳过小爱语音监听（HTTP webhook 仍可用）")
            return
        using_token = True
        user = user or "token-user"
        password = password or "token-pass"
    try:
        from miservice import MiAccount, MiNAService
    except ImportError:
        log("缺少 miservice，请先 pip install miservice")
        return

    async def run():
        account = MiAccount(None, user, password, token_path)
        speaker = MiNAService(account)
        if using_token:
            log("使用已保存的 ~/.mi.token 连接小爱音箱")
        devices = await speaker.device_list() or []
        xcfg = cfg.get("xiaomi", {})
        configured = xcfg.get("device_id")
        if isinstance(configured, list):
            device_ids = [str(x) for x in configured if x]
        elif configured:
            device_ids = [str(configured)]
        else:
            name_kw = xcfg.get("device_name", "")
            if name_kw:
                device_ids = [str(d.get("deviceID", "")) for d in devices
                              if name_kw in json.dumps(d, ensure_ascii=False)]
            else:
                index = xcfg.get("device_index")
                if index is not None:
                    idx = int(index)
                    device_ids = [str(devices[idx].get("deviceID", ""))] if idx < len(devices) else []
                else:
                    device_ids = [str(d.get("deviceID", "")) for d in devices]
        device_ids = [did for did in device_ids if did]
        if not device_ids:
            log("账号下没有找到小爱音箱；可在 config.json 里填 xiaomi.device_id")
            return
        id_to_name = {str(d.get("deviceID", "")): (d.get("name") or d.get("deviceName") or "小爱音箱")
                      for d in devices}
        log(f"开始监听 {len(device_ids)} 台小爱音箱："
            f"{', '.join(id_to_name.get(did, did) for did in device_ids)}，"
            f"每 {cfg['xiaomi']['poll_seconds']} 秒检查一次")

        keyword = str(xcfg.get("require_keyword", "sonos"))
        since_ms = int(time.time() * 1000) - 3000
        seen = set()
        fail_counts = {}
        while not stop_event.is_set():
            for device_id in device_ids:
                try:
                    messages = await speaker.get_latest_ask(device_id) or []
                    fail_counts[device_id] = 0
                    for msg in sorted(messages, key=lambda m: m.get("timestamp_ms", 0)):
                        ts = int(msg.get("timestamp_ms", 0) or 0)
                        rid = str(msg.get("request_id") or ts)
                        if ts < since_ms or rid in seen:
                            continue
                        seen.add(rid)
                        for answer in msg.get("response", {}).get("answer", []):
                            spoken = answer.get("question", "") or ""
                            if not spoken:
                                continue
                            cmd = parse_command(spoken, keyword)
                            if not cmd:
                                continue
                            log(f"收到「{id_to_name.get(device_id, device_id)}」说：{spoken} -> {cmd.action} {cmd.query}")
                            try:
                                log(bridge.execute(cmd))
                            except Exception as exc:
                                log(f"执行失败：{exc}")
                except Exception as exc:
                    fail_counts[device_id] = fail_counts.get(device_id, 0) + 1
                    if fail_counts[device_id] in (1, 20) or fail_counts[device_id] % 20 == 0:
                        log(f"轮询小爱 {id_to_name.get(device_id, device_id)} 失败（第 {fail_counts[device_id]} 次）：{exc}")
            await asyncio.sleep(float(cfg["xiaomi"]["poll_seconds"]))

    asyncio.run(run())


def fetch_xiaoai_conversation(device_id: str, hardware: str, token: dict,
                              limit: int = 5) -> list[dict]:
    """读取小爱云端对话记录，返回用户原始提问（query）。"""
    uid = str(token.get("userId", "") or "")
    service_token = ""
    mico = token.get("micoapi") or []
    if isinstance(mico, list) and len(mico) > 1:
        service_token = str(mico[1] or "")
    if not (uid and service_token and hardware):
        return []
    url = ("https://userprofile.mina.mi.com/device_profile/v2/conversation?"
           + urllib.parse.urlencode({
               "source": "dialogu",
               "hardware": hardware,
               "timestamp": int(time.time() * 1000),
               "limit": limit,
           }))
    req = urllib.request.Request(url, headers={
        "Cookie": f"userId={uid}; serviceToken={service_token}; deviceId={device_id}",
        "User-Agent": "MiHome/6.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        if payload.get("code") != 0:
            return []
        data = payload.get("data")
        if isinstance(data, str):
            data = json.loads(data)
        return list((data or {}).get("records") or [])
    except Exception as exc:
        log(f"读取小爱对话记录失败：{exc}")
        return []


def extract_xiaoai_playlist(record: dict) -> list[str]:
    """从小爱云端对话里取出它本次准备播放的歌单（AUDIO answer）。

    小米云会同时记录用户原话与小爱实际选的歌，例如说「播放朴树的歌」，
    这里能拿到「平凡之路、送别、NEW BOY…」，用来让 Sonos 精准对齐，
    而不是靠关键词去猜专辑。
    """
    songs: list[str] = []
    for answer in record.get("answers") or []:
        if answer.get("type") != "AUDIO":
            continue
        audio = answer.get("audio") or {}
        for info in audio.get("audioInfoList") or []:
            title = str(info.get("title") or "").strip()
            if title and not BAD_MUSIC_RE.search(title):
                songs.append(title)
    return songs


def extract_xiaoai_artist(record: dict) -> str:
    """取小爱本次歌单里的歌手名，用来纠正语音识别偏差。

    用户说「徐渭」小爱却播《蓝莲花》时，云端歌单的 artist 是「许巍」，
    用它去搜 Apple Music 比用识别出来的错字可靠得多。
    """
    for answer in record.get("answers") or []:
        if answer.get("type") != "AUDIO":
            continue
        for info in (answer.get("audio") or {}).get("audioInfoList") or []:
            artist = str(info.get("artist") or "").strip()
            if artist:
                return re.split(r"[,，、/&]", artist)[0].strip()
    # 退化：从 TTS「会员尊享歌曲：许巍的蓝莲花」里取歌手
    for answer in record.get("answers") or []:
        if answer.get("type") == "TTS":
            text = str((answer.get("tts") or {}).get("text") or "")
            m = re.search(r"歌曲[：:]\s*([^的，。\s]+)的", text)
            if m:
                return m.group(1)
    return ""


def conversation_listener(cfg: dict, bridge: SonosBridge, stop_event: threading.Event) -> None:
    """轮询小爱的原始提问，识别播放意图后让 Sonos 接手。

    不再依赖 sonos 关键词，也不依赖小爱的 audio_id 绑定。
    """
    if not cfg.get("xiaomi", {}).get("use_conversation_query", True):
        log("已关闭原始提问监听")
        return
    token_path = os.path.expanduser("~/.mi.token")
    if not os.path.isfile(token_path):
        log("没有 ~/.mi.token，跳过语音监听（HTTP webhook 仍可用）")
        return
    try:
        with open(token_path, encoding="utf-8") as f:
            token = json.load(f)
        from miservice import MiAccount, MiNAService
    except Exception as exc:
        log(f"初始化语音监听失败：{exc}")
        return

    user = os.environ.get("MI_USER") or "token-user"
    password = os.environ.get("MI_PASS") or "token-pass"

    async def run():
        account = MiAccount(None, user, password, token_path)
        speaker = MiNAService(account)
        devices = await speaker.device_list() or []
        xcfg = cfg.get("xiaomi", {})
        configured = xcfg.get("device_id") or xcfg.get("trigger_device_id")
        if isinstance(configured, list):
            device_ids = [str(x) for x in configured if x]
        elif configured:
            device_ids = [str(configured)]
        else:
            device_ids = [str(d.get("deviceID", "")) for d in devices if d.get("deviceID")]
        device_ids = [did for did in device_ids if did]
        info = {str(d.get("deviceID", "")): (d.get("hardware") or "",
                                            d.get("name") or "小爱音箱")
                for d in devices}
        if not device_ids:
            log("账号下没有找到小爱音箱")
            return
        log(f"开始监听小爱原话：{', '.join(info.get(d, (None, d))[1] for d in device_ids)}")

        since_ms = int(time.time() * 1000) - 3000
        seen: set[str] = set()
        poll = float(cfg.get("xiaomi", {}).get("poll_seconds", 1.5))
        while not stop_event.is_set():
            for device_id in device_ids:
                hardware, name = info.get(device_id, ("", device_id))
                if not hardware:
                    continue
                records = fetch_xiaoai_conversation(device_id, hardware, token)
                for rec in sorted(records, key=lambda r: r.get("time", 0)):
                    ts = int(rec.get("time", 0) or 0)
                    rid = str(rec.get("requestId") or ts)
                    spoken = str(rec.get("query") or "")
                    if ts < since_ms or rid in seen or not spoken:
                        continue
                    seen.add(rid)
                    # 带 sonos 关键词的指令交给另一个监听器，避免重复执行
                    if "sonos" in norm(spoken):
                        continue
                    cmd = parse_voice_command(spoken)
                    if not cmd:
                        continue
                    if cmd.action == "play" and cfg.get("xiaomi", {}).get("use_xiaoai_playlist", True):
                        cmd.songs = extract_xiaoai_playlist(rec)
                        cmd.artist = extract_xiaoai_artist(rec)
                    extra = f"，歌单：{'、'.join(cmd.songs[:3])}…" if cmd.songs else ""
                    if cmd.artist:
                        extra += f"，歌手：{cmd.artist}"
                    log(f"收到「{name}」原话：{spoken} -> {cmd.action} {cmd.query}{extra}")
                    try:
                        log(bridge.execute(cmd))
                        if cmd.action == "play":
                            try:
                                await speaker.player_pause(device_id)
                                log("小爱已暂停，Sonos 接管")
                            except Exception:
                                pass
                    except Exception as exc:
                        log(f"执行失败：{exc}")
            await asyncio.sleep(poll)
        try:
            await account.close()
        except Exception:
            pass

    asyncio.run(run())


def xiaoai_status_listener(cfg: dict, bridge: SonosBridge, stop_event: threading.Event) -> None:
    """嗅探小爱开始播放已绑定的歌曲，暂停小爱并让 Sonos 接手。"""
    audio_map = {str(k): str(v) for k, v in cfg.get("xiaoai_audio_map", {}).items()}
    did = str(cfg.get("xiaomi", {}).get("trigger_device_id", "") or "")
    if not audio_map or not did:
        log("未配置 xiaoai_audio_map 或 trigger_device_id，跳过播放状态嗅探")
        return
    user = os.environ.get("MI_USER", "") or "token-user"
    password = os.environ.get("MI_PASS", "") or "token-pass"
    token_path = os.path.expanduser("~/.mi.token")
    try:
        from miservice import MiAccount, MiNAService
    except ImportError:
        log("缺少 miservice，无法嗅探小爱播放状态")
        return

    async def run():
        account = MiAccount(None, user, password, token_path)
        speaker = MiNAService(account)
        log(f"开始嗅探小爱 {did} 的播放状态，已绑定 {len(audio_map)} 首歌")
        try:
            initial = await speaker.player_get_status(did) or {}
            last_id = str(((initial.get("play_song_detail") or {}).get("audio_id") or ""))
        except Exception:
            last_id = ""
        while not stop_event.is_set():
            try:
                status = await speaker.player_get_status(did) or {}
                detail = status.get("play_song_detail") or {}
                audio_id = str(detail.get("audio_id") or "")
                if not audio_id or status.get("status") in (0, 2):  # 0=空闲, 2=暂停
                    last_id = ""
                elif audio_id != last_id:
                    last_id = audio_id
                    song = audio_map.get(audio_id)
                    if song:
                        log(f"识别到小爱播放《{song}》(audio_id={audio_id})，交给 Sonos")
                        try:
                            log(bridge.execute(Command("play", query=song)))
                            await speaker.player_pause(did)
                            log("小爱已暂停，Sonos 接管")
                        except Exception as exc:
                            log(f"接手播放失败：{exc}")
            except Exception as exc:
                log(f"嗅探小爱播放状态失败：{exc}")
            await asyncio.sleep(1)
        await account.close()

    asyncio.run(run())


def selftest() -> None:
    cases = [
        ("用sonos播放渡口", "play", "渡口"),
        ("小爱同学，让 sonos 播放渡口", "play", "渡口"),
        ("小爱同学，用sonos播放蔡琴的渡口", "play", "蔡琴的渡口"),
        ("sonos 暂停", "pause", ""),
        ("让sonos下一首", "next", ""),
        ("sonos音量调到30", "volume", ""),
        ("播放周杰伦", None, ""),
    ]
    for text, action, query in cases:
        cmd = parse_command(text)
        if action is None:
            assert cmd is None, f"{text} 不应被识别为 Sonos 指令"
        else:
            assert cmd and cmd.action == action, f"{text} -> {cmd}"
            if query:
                assert cmd.query == query, f"{text} -> {cmd.query} != {query}"
    voice_cases = [
        ("播放周杰伦的歌", "play", "周杰伦的歌"),
        ("小爱同学，放一首渡口", "play", "渡口"),
        ("来点蔡琴的歌", "play", "蔡琴的歌"),
        ("暂停", "pause", ""),
        ("下一首", "next", ""),
        ("打开新风", None, ""),
        ("今天天气怎么样", None, ""),
    ]
    for text, action, query in voice_cases:
        cmd = parse_voice_command(text)
        if action is None:
            assert cmd is None, f"原话「{text}」不应被识别"
        else:
            assert cmd and cmd.action == action, f"原话「{text}」-> {cmd}"
            if query:
                assert cmd.query == query, f"原话「{text}」-> {cmd.query} != {query}"
    assert netease_query("周杰伦的歌") == ("周杰伦", True)
    assert netease_query("渡口") == ("渡口", False)
    # 简繁归一：修复「朴树」匹配不上「朴樹」导致歌手过滤失效
    assert norm("朴樹") == "朴树" and norm("樸樹") == "朴树"
    assert norm("周杰倫") == "周杰伦" and norm("那些花兒") == "那些花儿"
    # 现场版/演唱会内容必须被排除
    assert BAD_MUSIC_RE.search("空帆船 (Live)")
    assert BAD_MUSIC_RE.search("乐人·Live:朴树演唱会上海站 (Live)")
    assert not BAD_MUSIC_RE.search("平凡之路")
    # 云端歌单提取：过滤掉 Live 曲目
    rec = {"answers": [
        {"type": "TTS", "tts": {"text": "好的，会员歌曲：朴树的平凡之路"}},
        {"type": "AUDIO", "audio": {"audioInfoList": [
            {"title": "平凡之路", "artist": "朴树"},
            {"title": "白桦林 (Live)", "artist": "朴树"},
            {"title": "生如夏花", "artist": "朴树"},
        ]}},
    ]}
    assert extract_xiaoai_playlist(rec) == ["平凡之路", "生如夏花"]
    # 「藍/蓮」曾漏出映射表，导致《蓝莲花》重排失效、起播错成《旅行》
    assert norm("藍蓮花") == "蓝莲花" and norm("許巍") == "许巍"
    assert norm("每一刻都是嶄新的") == "每一刻都是崭新的"
    # 歌手纠错：云端歌单里的 artist 比语音识别出的错字可靠
    rec2 = {"answers": [
        {"type": "TTS", "tts": {"text": "好呀，小爱和你一起欣赏，会员尊享歌曲：许巍的蓝莲花"}},
        {"type": "AUDIO", "audio": {"audioInfoList": [
            {"title": "蓝莲花", "artist": "许巍"},
            {"title": "旅行", "artist": "许巍"},
        ]}},
    ]}
    assert extract_xiaoai_playlist(rec2) == ["蓝莲花", "旅行"]
    assert extract_xiaoai_artist(rec2) == "许巍"
    assert extract_xiaoai_artist({"answers": [
        {"type": "TTS", "tts": {"text": "会员尊享歌曲：许巍的蓝莲花"}}]}) == "许巍"
    print("selftest OK：指令解析 + 歌手拆分 + 简繁归一 + 歌单/歌手提取通过")


def main() -> None:
    parser = argparse.ArgumentParser(description="小爱同学控制 Sonos 的桥接服务")
    parser.add_argument("--config", default=str(CONFIG_FILE), help="配置文件路径")
    parser.add_argument("--no-xiaomi", action="store_true", help="只启动 HTTP 服务，不监听小爱语音")
    parser.add_argument("--selftest", action="store_true", help="只做本地自检")
    args = parser.parse_args()

    if args.selftest:
        selftest()
        return

    cfg = load_config(Path(args.config).expanduser())
    bridge = SonosBridge(cfg)
    BridgeHandler.bridge = bridge
    BridgeHandler.cfg = cfg
    host = cfg["webhook"]["host"]
    port = int(cfg["webhook"]["port"])
    server = ThreadingHTTPServer((host, port), BridgeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"HTTP 服务已启动：http://127.0.0.1:{port}/health")
    log(f"目标房间：{cfg.get('sonos_room') or '自动选择第一台'}；本地曲库：{cfg.get('music_dir') or '未配置'}")

    stop_event = threading.Event()
    if not args.no_xiaomi:
        threading.Thread(target=conversation_listener, args=(cfg, bridge, stop_event), daemon=True).start()
        threading.Thread(target=mi_listener, args=(cfg, bridge, stop_event), daemon=True).start()
        threading.Thread(target=xiaoai_status_listener, args=(cfg, bridge, stop_event), daemon=True).start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log("正在退出")
        stop_event.set()
        server.shutdown()


if __name__ == "__main__":
    main()
