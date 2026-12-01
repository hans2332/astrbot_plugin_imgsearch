"""搜图运行时与 WebUI 共用的配置读取规则。"""

from collections.abc import Mapping


def identity_threshold(config: Mapping) -> float:
    value = config.get("identity_threshold")
    if value is None:
        value = config.get("image_similarity_threshold")
    if type(value) in {int, float} and 0 <= value <= 1:
        return float(value)
    return 0.90
