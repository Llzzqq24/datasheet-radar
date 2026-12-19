"""Datasheet Radar sidecar：数据手册解析与要点卡构建。

模块划分：
    table_extract  章节定位 + 表格还原（有框线 / 无框线聚类 / 目录页防御）
    ocr_fallback   扫描件 OCR（离线 RapidOCR），词框可直接复用聚类逻辑
    card_build     规则版要点卡 + 页码归属校验器
    compare        规则版与模型版的同口径对拍
"""

__version__ = "0.1.0"