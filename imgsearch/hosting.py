"""把图片上传到 imgbb 图床，换取可公开访问的直链（1 小时后自动删除）。"""

import base64

import httpx

IMGBB_API = "https://api.imgbb.com/1/upload"


async def upload_imgbb(content: bytes, client: httpx.AsyncClient, api_key: str) -> str:
    """上传成功返回 i.ibb.co 直链；任何失败都返回空字符串，由调用方回退直传。"""
    try:
        response = await client.post(
            IMGBB_API,
            params={"key": api_key},
            data={
                "image": base64.b64encode(content).decode("ascii"),
                "expiration": "3600",
            },
            follow_redirects=False,
        )
    except httpx.HTTPError:
        return ""
    if response.status_code != 200:
        return ""
    try:
        payload = response.json()
    except ValueError:
        return ""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or payload.get("success") is not True:
        return ""
    url = data.get("url")
    if not isinstance(url, str):
        return ""
    url = url.strip()
    parsed = httpx.URL(url)
    if parsed.scheme != "https" or parsed.host != "i.ibb.co":
        return ""
    return url
