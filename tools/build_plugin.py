"""把 plugin/ 目录打成可导入的扩展包（.eext / .zip）。

规则来自客户端实测：
- 导入对话框 accept = ".eext, .zip"；实测 .zip 可用
- 包内 extension.json 必须在根目录
- files 字段是「路径 → md5」，内置扩展同样带这个字段
- headerMenus 的 registerFn 指向入口文件导出的方法名
"""
import hashlib
import json
import os
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PLUGIN = os.path.join(ROOT, "plugin")
OUT_DIR = os.path.join(ROOT, "dist")

NAME = "datasheet-radar"
UUID = "5f3c9a71b8d24e06a1c7d35e9b40f28a"   # 固定不变，升级时保持同一 uuid
DISPLAY = "手册雷达"
VERSION = "0.1.11"
PUBLISHER = "datasheet-radar"
DESCRIPTION = "选中器件，把数据手册变成带页码引用的结构化要点卡"

# 菜单挂载点：schematic = 原理图编辑器
HEADER_MENUS = {
    "schematic": [
        {
            "id": "datasheetRadar",
            "title": "手册雷达",
            "menuItems": [
                {
                    "id": "datasheetRadarOpenPanel",
                    "title": "打开要点卡面板",
                    "registerFn": "openPanel",
                },
                {
                    "id": "datasheetRadarDrawCircuit",
                    "title": "生成参考电路（上次查询的器件）",
                    "registerFn": "drawCircuit",
                },
            ],
        }
    ]
}


def md5_of(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def collect():
    files = []
    for root, _dirs, names in os.walk(PLUGIN):
        for n in names:
            full = os.path.join(root, n)
            rel = "/" + os.path.relpath(full, PLUGIN).replace("\\", "/")
            if rel == "/extension.json":
                continue
            files.append((rel, full))
    return sorted(files)


def build():
    os.makedirs(OUT_DIR, exist_ok=True)
    entries = collect()
    manifest = {
        "name": NAME,
        "uuid": UUID,
        "displayName": DISPLAY,
        "description": DESCRIPTION,
        "version": VERSION,
        "publisher": PUBLISHER,
        "categories": "辅助设计",
        "keywords": ["datasheet", "手册", "AI", "要点卡"],
        "images": {},
        "activationEvents": {"onStartupFinished": True, "onLogged": True},
        "entry": "js/index.js",
        "headerMenus": HEADER_MENUS,
        "files": {rel: md5_of(full) for rel, full in entries},
    }

    eext = os.path.join(OUT_DIR, f"{NAME}_v{VERSION}.eext")
    with zipfile.ZipFile(eext, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("extension.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for rel, full in entries:
            z.write(full, rel.lstrip("/"))

    zpath = os.path.join(OUT_DIR, f"{NAME}_v{VERSION}.zip")
    with open(eext, "rb") as src, open(zpath, "wb") as dst:
        dst.write(src.read())

    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(f"\n包文件：\n  {zpath}  ({os.path.getsize(zpath)} B)")
    print(f"  {eext}  ({os.path.getsize(eext)} B)")
    with zipfile.ZipFile(zpath) as z:
        print("\n包内条目：")
        for i in z.infolist():
            print(f"  {i.filename:<24} {i.file_size:>6} B")


if __name__ == "__main__":
    build()