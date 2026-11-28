from astrbot.api.star import Context, Star, register


@register(
    "astrbot_plugin_imgsearch",
    "hans2332",
    "多引擎以图搜图插件",
    "0.1.0",
)
class ImgSearchPlugin(Star):
    """以图搜图插件（骨架，功能按 docs/PLAN.md 分阶段实现）。"""

    def __init__(self, context: Context):
        super().__init__(context)

    async def terminate(self):
        pass
