# 以图搜图

`astrbot_plugin_imgsearch` 是 AstrBot 的多引擎以图搜图插件，适用于通过 OneBot 接入的 QQ 群聊和私聊。可以用触发词指定引擎，也可以让 LLM 按默认组合并行搜索。插件提供独立的 WebUI，用于管理引擎、配置和单引擎测试。

运行环境为 **AstrBot 4.29.4** 和 **Python 3.12**。项目采用 [MIT 许可证](LICENSE)。

## 安装与配置

1. 在 AstrBot 管理面板打开「插件 → 已安装」，点击「安装插件（+）」并选择「从链接安装」。填入仓库地址 `https://github.com/hans2332/astrbot_plugin_imgsearch`，安装后确认「以图搜图」已加载并启用。[AstrBot 插件安装说明](https://docs.astrbot.app/use/plugin.html#从仓库或文件安装)
2. 点击插件卡片的齿轮打开配置。根据下表填写所需凭据，并按需设置引擎开关 `engine_enabled`、别名 `engine_aliases` 和默认组合 `default_engines`。默认启用 SauceNAO、TraceMoe 和 IQDB，默认搜索顺序也按这三个引擎排列。SauceNAO 需要先填 API key，初次测试可直接选 IQDB。
3. 在已接入 OneBot 的 QQ 会话发一张测试图，随图发送 `搜图 IQDB`。需要使用自然语言入口时，确认当前会话允许插件、当前人格允许 `multi_engine_image_search`，且主模型支持工具调用。[AstrBot 插件能力配置](https://docs.astrbot.app/use/plugin.html#配置与管理)

依赖列在 [requirements.txt](requirements.txt)。遇到缺少模块的错误，在 AstrBot 实际运行的 Python 3.12 环境进入插件目录，运行 `python -m pip install -r requirements.txt`，再从 AstrBot 管理面板重载插件。

### 常用配置

| 字段 | 默认值 | 用途 |
| --- | --- | --- |
| `trigger_words` | `["以图搜图", "搜图"]` | QQ 关键词入口 |
| `default_engines` | `["saucenao", "tracemoe", "iqdb"]` | 自然语言未点名时的搜索组合及展示顺序 |
| `llm_tool_enabled` | `true` | 自然语言搜图工具开关 |
| `session_timeout_seconds` | `120` | 等待用户选择引擎的秒数 |
| `engine_timeout_seconds` | `25` | 单个引擎请求的超时秒数 |
| `image_similarity_threshold` | `0.90` | 待搜图片与消息附件的 dHash 校验阈值，范围 0 至 1 |
| `image_context_enabled` | `true` | 会话图片上下文开关：记住本会话最近的图片，未带图搜图时回退使用最近一张 |
| `image_context_max_images` | `20` | 每个会话最多记住的图片数 |
| `image_context_ttl_seconds` | `0` | 会话图片上下文保留时长（秒），0 表示不过期 |
| `image_context_max_sessions` | `200` | 最多保留图片上下文的会话数，超出时淘汰最久未用的会话 |
| `tracemoe_cut_borders` | `true` | TraceMoe 搜索前裁去截图黑边，提高带黑边截图的命中率 |
| `image_host_enabled` | `true` | 搜图前先把图片上传到 imgbb 图床（链接公开，1 小时后自动删除），支持链接搜索的引擎直接用链接搜索、免逐个上传原图；需在全局配置中填 `imgbb_api_key` |
| `imgbb_api_key` | （空） | imgbb 图床 API key（选填），供所有支持链接搜索的引擎共用 |
| `proxy` | 空 | 引擎请求的代理地址，留空直连 |

代理可填 `http://proxy:7890` 或 `socks5://proxy:1080`，其中主机名和端口换成 AstrBot 容器可访问的地址。容器内的 `127.0.0.1` 指向该容器自身。在插件 WebUI 保存新代理时，空输入保留原设置，勾选「清除代理，改为直连」可切回直连。字段完整定义见 [_conf_schema.json](_conf_schema.json)。

### 引擎与凭据

在 AstrBot 插件配置中按表中的字段填写，也可在插件 WebUI 的引擎面板中设置。展开「引擎管理」中的对应引擎，在面板底部的「凭据获取指南」查看官网及填写步骤。

| 引擎 | ID | 填写要求 |
| --- | --- | --- |
| SauceNAO | `saucenao` | 必填 `credentials.saucenao.api_key` |
| TraceMoe | `tracemoe` | 选填 `credentials.tracemoe.api_key` |
| IQDB | `iqdb` | 免凭据 |
| AnimeTrace | `animetrace` | 免凭据 |
| E-Hentai | `ehentai` | 必填 `credentials.ehentai.ipb_member_id`、`credentials.ehentai.ipb_pass_hash`，选填 `credentials.ehentai.igneous` |
| Yandex Images | `yandex` | 免凭据 |
| SerpApi | `serpapi` | 必填 `credentials.serpapi.api_key` |

SerpApi 默认停用。升级后，在「引擎管理 → SerpApi」填入 API key 并开启引擎。此前为 Google Lens 配置的开关、别名和默认组合需要重新为 `serpapi` 设置。

## 在 QQ 中搜图

### 关键词搜图

- 随图发送 `搜图` 或 `以图搜图`。机器人列出可用引擎后，回复引擎名称、ID 或已配置的别名，例如 `TraceMoe` 或 `tracemoe`。
- 也可以随图直接发送 `搜图 TraceMoe`，或在回复一条图片消息时发送同样的文字。
- 选引擎的等待状态按会话和发送者隔离。超过等待时间后重新发图并触发搜图。
- 插件会记住本会话最近的图片（见 `image_context_*` 配置）。只发 `搜图` 或 `搜图 引擎名` 而未带图时，会自动使用本会话最近的一张图片；自然语言搜图同理。

### 自然语言搜图

随图或引用一条图片消息问「这张图出自哪里？」。主模型调用 `multi_engine_image_search` 后，会并行查询默认组合中已启用的引擎。问「用 TraceMoe 看看这张图出自哪里」，工具会匹配点名的引擎。在 AstrBot 的「插件 → 管理行为」可检查工具注册状态。插件 WebUI 的「全局配置 → LLM 工具」控制插件侧开关。

两种入口优先取当前消息的第一张图片，其次取引用消息中的第一张，再次取会话图片上下文中最近的一张。图片校验低于阈值、参考图不可用或解码失败时，本次搜索会停止。群聊和私聊优先收到一条合并转发，首节点是结论，后续每个参与引擎各占一条，包含该引擎的首条结果、无匹配或失败原因。

SerpApi 将校验过的图片 URL 作为 `image_url` 提交给 Google Reverse Image API。QQ 地址需要能被 SerpApi 访问。[SerpApi 接口说明](https://serpapi.com/google-reverse-image)

图片没有公开链接时（例如本地文件），插件会先把图片上传一次到图床 [imgbb](https://api.imgbb.com)（链接公开，1 小时后自动删除；需先在全局配置中填入免费申请的 `imgbb_api_key`），之后 SauceNAO、TraceMoe、IQDB、AnimeTrace、SerpApi 直接用这条链接搜索，不再逐个上传原图，慢出口下明显更快；Yandex 与 E-Hentai 不支持链接搜索，仍走文件上传。某个引擎用链接搜索失败时会自动回退到文件直传。不需要图床中转时可在配置中关闭 `image_host_enabled`。

结论采用符合来源条件的 SauceNAO Pixiv 作品或 TraceMoe AniList 条目。其余命中显示为候选，供打开链接核实。

## 插件 WebUI

1. 在 AstrBot 的插件配置中打开 `webui.enabled`，设置 `webui.initial_password`。启用后如果初始密码为空，插件会在日志提示先设密，QQ 搜图照常运行。
2. 保存并重载插件。从可访问监听地址的环境打开 WebUI。默认 `webui.host` 为 `127.0.0.1`，`webui.port` 为 `8765`，同机运行时打开 `http://127.0.0.1:8765/`。Docker 中默认地址只在容器内可达。若从宿主机访问，将插件监听地址设为 `0.0.0.0`，并按实际部署将容器端口映射到宿主机，例如将 `127.0.0.1:8765:8765` 用作宿主机本地映射。
3. 用刚设置的密码登录。日后可在「全局配置 → WebUI 安全」校验旧密码并更改密码。普通设置保存后即时应用。监听地址和端口保存后，页面仍显示当前绑定，重载插件后再从新地址访问。

- **引擎管理**可编辑别名、即时切换引擎、查看凭据是否已设置及单项清除。凭据输入留空保存时保留原值。文件型引擎可使用公用测试图或面板内选定的图片，SerpApi 单测在面板内填写公开图片 URL。测试只展示状态、耗时和摘要。
- **批量测试**在引擎旁勾选「待测」，然后点「测试所选」。所选文件型引擎共用公用测试图，SerpApi 读取其面板内的公开图片 URL。各引擎面板分别显示测试结果或输入错误。批量测试会跳过正在单测的引擎，其余所选引擎继续执行。待测勾选独立于引擎启用开关。
- **全局配置**可调整触发词、默认组合、LLM 开关、图片阈值、代理、超时与 WebUI 安全设置。
- **使用教程**按生效配置展示当前用法与已启用引擎。

## 排障与验收

- [常见问题与排障](docs/TROUBLESHOOTING.md)
- [真机验收清单](docs/PLAN.md#真机验收清单)

GitHub Actions 在 Python 3.12 上运行 `py_compile` 和离线 `pytest`。实际 QQ 转发、引擎与代理连通性及 Docker WebUI 访问按真机清单记录。
