"""教程中的官网链接及凭据字段说明。"""

REQUIRED_FIELDS = {
    "saucenao": ("api_key",),
    "ascii2d": ("_session_id",),
    "ehentai": ("ipb_member_id", "ipb_pass_hash"),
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
    "ascii2d": {
        "url": "https://ascii2d.net/",
        "steps": [
            "在浏览器中打开官网并建立自己的站点会话。",
            "在浏览器开发者工具的存储面板找到 ascii2d.net 的 Cookie，将 _session_id 的值填入同名字段。",
            "若浏览器已有 cf_clearance，可将其值填入同名选填字段。会话过期后用当前值替换。",
        ],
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
    "tineye": {"url": "https://tineye.com/", "steps": ["免凭据，启用后可直接使用。"]},
    "yandex": {"url": "https://yandex.com/images", "steps": ["免凭据，启用后可直接使用。"]},
    "google_lens": {
        "url": "https://lens.google.com/",
        "steps": [
            "可直接使用。已有 Google 网页会话时，可选填该会话发送给 Lens 的 Cookie。",
            "在浏览器开发者工具的网络面板查看自己访问 Lens 的请求，复制 Cookie 请求头的值并填入 cookie。",
        ],
    },
    "baidu": {"url": "https://graph.baidu.com/", "steps": ["免凭据，启用后可直接使用。"]},
    "sogou": {"url": "https://pic.sogou.com/", "steps": ["免凭据，启用后可直接使用。"]},
    "so360": {"url": "https://st.so.com/", "steps": ["免凭据，启用后可直接使用。"]},
}
