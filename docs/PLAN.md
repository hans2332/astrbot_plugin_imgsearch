# 开发计划

从零开发的多引擎以图搜图插件（AstrBot 4.29.4，Python 3.12）。

执行规则：每完成一项把 `[ ]` 改 `[x]`；从 main 切新分支开发、开 PR 回 main、不直接推 main；接口文档与实际行为矛盾时停下在 PR 里提问；测试不访问真实网络。

## 阶段 0 骨架

- [x] 0.1 仓库骨架：metadata.yaml / LICENSE（MIT）/ README / main.py 占位插件类
- [x] 0.2 requirements.txt 与 .gitignore
- [x] 0.3 本计划文档

## 阶段 1 核心框架

- [ ] 1.1 引擎统一接口与注册表（异步 `search(file/url)` -> 结构化结果列表）
- [ ] 1.2 结构化结果模型与渲染（文本 / 结果图片两种输出，与引擎解耦）
- [ ] 1.3 关键词触发的选引擎会话流程（状态按 会话+发送者 隔离；超时与异常明确报错，不静默吞）
- [ ] 1.4 LLM 工具 `multi_engine_image_search`（默认引擎组合并行搜索）
- [ ] 1.5 `_conf_schema.json`（引擎开关 / 凭据 / 别名 / 工具开关 / 代理）
- [ ] 1.6 pytest（mock 网络）+ GitHub Actions CI（py_compile + pytest）

## 阶段 2 第一梯队引擎（二次元 / 插画）

- [ ] 2.1 SauceNAO（官方 API，需 key）
- [ ] 2.2 TraceMoe（官方 API，key 可选；动画截图定位集数与时间点）
- [ ] 2.3 Ascii2D（网页表单流；配置手填 _session_id / cf_clearance）
- [ ] 2.4 IQDB（网页表单，无 key）
- [ ] 2.5 AnimeTrace（官方 API）
- [ ] 2.6 E-Hentai（网页搜索，cookie 配置）

## 阶段 3 第二梯队引擎（通用 / 真人）

- [ ] 3.1 TinEye
- [ ] 3.2 Yandex Images
- [ ] 3.3 Google Lens
- [ ] 3.4 百度识图
- [ ] 3.5 搜狗图片
- [ ] 3.6 360 识图

## 阶段 4 WebUI

- [ ] 4.1 登录与会话安全（限流、HttpOnly、SameSite）
- [ ] 4.2 配置编辑热生效；凭据只写不读（留空 = 不修改）
- [ ] 4.3 引擎开关与别名编辑
- [ ] 4.4 单引擎连通性测试（只回状态与耗时，不回原始结果）
- [ ] 4.5 使用教程页

## 明确不做

- Copyseeker、必应（已查证接口不可用，不要尝试实现）
