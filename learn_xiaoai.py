#!/usr/bin/env python3
"""绑定一首歌：让小爱先播一遍，程序记下它的 audio_id。

用法：
    .venv/bin/python learn_xiaoai.py 渡口
然后按提示对小爱说「小爱同学，播放渡口」（或「回音壁播放渡口」）。
程序捕获到新歌曲后，把 audio_id -> 歌名 写进 config.json。
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from miservice import MiAccount, MiNAService

CONFIG = Path(__file__).with_name("config.json")


async def main(song: str) -> None:
    cfg = json.load(open(CONFIG, encoding="utf-8"))
    did = str(cfg.get("xiaomi", {}).get("trigger_device_id", "") or "")
    if not did:
        print("请先在 config.json 的 xiaomi.trigger_device_id 里填小爱音箱的 deviceID")
        return

    account = MiAccount(None, "token-user", "token-pass", os.path.expanduser("~/.mi.token"))
    speaker = MiNAService(account)
    print(f"开始监听 90 秒，请现在对小爱说：小爱同学，播放{song}", flush=True)
    last_id = ""
    deadline = time.time() + 90
    try:
        while time.time() < deadline:
            try:
                status = await speaker.player_get_status(did) or {}
                detail = status.get("play_song_detail") or {}
                audio_id = str(detail.get("audio_id") or "")
                if audio_id and audio_id != last_id:
                    last_id = audio_id
                    cfg.setdefault("xiaoai_audio_map", {})[audio_id] = song
                    with open(CONFIG, "w", encoding="utf-8") as f:
                        json.dump(cfg, f, ensure_ascii=False, indent=2)
                    print(f"已绑定：《{song}》 -> audio_id {audio_id}", flush=True)
                    print("现在可以启动 sonos_bridge.py 了", flush=True)
                    return
            except Exception as exc:
                print(f"读取状态失败：{exc}", flush=True)
            await asyncio.sleep(1)
        print("90 秒内没有检测到新歌曲，请确认小爱是否真的开始播放了", flush=True)
    finally:
        await account.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法：python learn_xiaoai.py <歌名>")
        raise SystemExit(1)
    asyncio.run(main(sys.argv[1]))
