# xiaoai-sonos-bridge

用小米小爱音箱的语音，控制 Sonos 播放 Apple Music（或其他在线/本地音乐）的桥接服务。

说一句「小爱同学，用 sonos 播放周杰伦的歌」，Sonos 就开始播——不需要 Sonos 收藏歌单，也不需要在两边绑定账号。

## 它是怎么工作的

小爱和 Sonos 之间**没有官方联动**，本项目在中间架了一层桥接程序：

1. **小爱负责听见**：你对小爱说话，它把对话原话和它自己生成的歌单记录到小米云端。
2. **桥接程序去偷听**：用你的小米账号 token 轮询小米云端的对话接口，抓到含触发词（默认 `sonos`）的新指令。
3. **解析 + 找歌**：从原话/云端歌单里解析出歌手和歌曲，去 Apple Music（iTunes Search API）定位对应的正式专辑，避开 Live / 演唱会 / 伴奏版。
4. **Sonos 出声**：通过 SoCo 在局域网内把专辑加入 Sonos 队列并播放，用的是 **Sonos 上已登录的 Apple Music 账号**。
5. **收尾**：暂停小爱音箱，避免两个音箱同时响。

另外还提供一个 HTTP webhook 入口，方便 Home Assistant / Node-RED / 快捷指令调用。

## 功能

- 语音播放歌手或歌曲：「播放周杰伦的歌」「播放渡口」
- 播放控制：暂停、继续、下一首、音量调节
- 小爱 AUDIO 歌单优先，能纠正语音识别错字（如「徐渭」→「许巍」）
- 简繁归一（「藍蓮花」= 「蓝莲花」），起播曲目精准定位
- 首个地区命中即停 + 首张专辑先起播、其余后台追加，端到端延迟约 4~5 秒
- 网易云公网流兜底（Apple Music 不可用时）
- token 鉴权的 HTTP webhook，供自动化系统调用

## 快速开始

### 1. 安装依赖

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. 登录小米账号

```bash
.venv/bin/python login_xiaomi.py
```

按提示输入手机号和密码；如开启二次验证，按提示输入验证码。密码不会写入任何文件，登录成功后只把 token 保存到 `~/.mi.token`。

### 3. 配置

```bash
cp config.example.json config.json
```

编辑 `config.json`，至少填写：

- `xiaomi.trigger_device_id`：小爱音箱的 deviceID（登录脚本会打印设备列表）
- `sonos_room`：Sonos 房间名，如「客厅」；留空则自动选第一台
- `webhook.token`：改成一段随机字符串

> Sonos 需要已经在 Sonos App 里登录过 Apple Music（免费账号亦可）。

### 4. 启动

```bash
.venv/bin/python sonos_bridge.py
```

只启动 HTTP 服务、不监听小爱语音：

```bash
.venv/bin/python sonos_bridge.py --no-xiaomi
```

本地自检（不需要网络设备）：

```bash
.venv/bin/python sonos_bridge.py --selftest
```

## 语音指令示例

- 小爱同学，用 sonos 播放渡口
- 小爱同学，用 sonos 播放周杰伦的歌
- 小爱同学，让 sonos 暂停 / 继续
- 小爱同学，sonos 下一首
- 小爱同学，sonos 音量调到 30

## HTTP webhook

```bash
curl "http://127.0.0.1:8123/command?token=<你的token>&text=播放周杰伦的歌"
```

也支持 `songs`、`artist` 参数精确指定。详见 `sonos_bridge.py` 里的 `BridgeHandler`。

## 注意事项

- 本项目使用小米云端的非公开接口，接口变更可能导致失效，不保证长期可用。
- 这是个人玩具项目，非小米 / Sonos / Apple 官方产品，与上述公司无关。
- 请遵守各平台服务条款，勿用于商业用途。
- `config.json` 含你的私有凭证，已在 `.gitignore` 中排除，**切勿提交或分享**。

## 许可证

MIT
