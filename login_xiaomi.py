#!/usr/bin/env python3
"""一次性交互式登录小米账号，保存 token 供桥接程序使用。

密码不会写入任何文件；登录成功后只保存 ~/.mi.token。
如果账号开启短信/邮箱二次验证，脚本会提示输入验证码。
也可以先 export MI_OTP=验证码，让脚本在非交互环境下使用一次。
"""

import asyncio
import getpass
import os

from miservice import MiAccount, MiNAService


async def main():
    user = input("小米账号（手机号）: ").strip() or os.environ.get("MI_USER", "")
    password = getpass.getpass("密码（输入时不显示）: ") or os.environ.get("MI_PASS", "")
    if not user or not password:
        print("账号或密码为空，已退出")
        return

    otp_once = os.environ.get("MI_OTP", "").strip()

    async def otp_callback(method: str) -> str:
        nonlocal otp_once
        if otp_once:
            code = otp_once
            otp_once = ""
        else:
            code = input(f"请输入{method}验证码: ").strip()
        return code

    token_path = os.path.expanduser("~/.mi.token")
    account = MiAccount(None, user, password, token_path, otp_callback=otp_callback)
    try:
        devices = await MiNAService(account).device_list()
        print("登录成功。")
        for device in devices or []:
            print("-", device.get("deviceID", ""), device.get("name") or device.get("deviceName") or "")
        print(f"token 已保存到 {token_path}")
    except Exception as exc:
        print(f"登录失败：{exc}")
    finally:
        await account.close()


if __name__ == "__main__":
    asyncio.run(main())
