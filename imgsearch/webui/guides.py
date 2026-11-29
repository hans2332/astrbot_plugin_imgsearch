"""教程中的官网链接及凭据字段说明。"""

REQUIRED_FIELDS = {
    "saucenao": ("api_key",),
    "ehentai": ("ipb_member_id", "ipb_pass_hash"),
    "serpapi": ("api_key",),
}

GUIDES = {
    "saucenao": {
        "url": "https://saucenao.com/",
        "steps": ["在官网注册并登录，打开账户中的 API 页面。", "生成或复制 API Key，填入 api_key。"],
    },
    "tracemoe": {
        "url": "https://trace.moe/",
        "steps": ["可直接使用。已有 TraceMoe API Key 时，可从账户管理处复制并填入 api_key。"],
    },
    "iqdb": {"url": "https://iqdb.org/", "steps": ["免凭据，启用后可直接使用。"]},
    "animetrace": {"url": "https://www.animetrace.com/", "steps": ["免凭据，启用后可直接使用。"]},
    "ehentai": {
        "url": "https://e-hentai.org/",
        "steps": [
            "在官网用自己的账户登录。",
            "在浏览器开发者工具的存储面板查看该站点 Cookie，把 ipb_member_id 和 ipb_pass_hash 的值分别填入同名字段。",
            "若当前站点会话已有 igneous，可单独填入 igneous。",
        ],
    },
    "yandex": {"url": "https://yandex.com/images", "steps": ["免凭据，启用后可直接使用。"]},
    "serpapi": {
        "url": "https://serpapi.com/manage-api-key",
        "steps": [
            "注册并登录 SerpApi，在 API Key 页面复制密钥，填入 api_key 后启用引擎。",
            "通过 Google Reverse Image API 搜索，需要 SerpApi 可访问的图片 URL。",
            "图床中转（供 SerpApi 以及其他支持链接搜索的引擎共用）：在 imgbb.com 注册后打开 api.imgbb.com，把 API key 填入 imgbb_api_key（选填）。插件会先把图片传到图床，支持链接搜索的引擎直接用链接搜，省带宽。",
        ],
    },
}
