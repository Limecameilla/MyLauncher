# -*- coding: utf-8 -*-
"""实例管理：每个实例是 instances/ 下的一个目录。"""

import shutil

from utils import ensure_dir, get_instance_dir, get_instances_dir, write_json

INSTANCE_MARKER = ".instance"


class InstanceManager:
    def __init__(self):
        ensure_dir(get_instances_dir())

    def list_instances(self):
        root = get_instances_dir()
        result = []
        for d in root.iterdir():
            if not d.is_dir():
                continue
            # 兼容旧数据：有 instance_config.json 或标记文件都算实例
            if (d / INSTANCE_MARKER).exists() or (d / "instance_config.json").exists():
                result.append(d.name)
        return sorted(result)

    def create_instance(self, name):
        if not name or name in (".", ".."):
            raise ValueError("无效的实例名称")
        instance_path = get_instance_dir(name)
        if instance_path.exists():
            # 目录已存在：若是完整实例则拒绝；否则视为残缺旧实例，自动补全结构
            if (instance_path / INSTANCE_MARKER).exists() or (
                instance_path / "instance_config.json"
            ).exists():
                raise ValueError(f"实例 {name} 已存在")
        else:
            instance_path.mkdir(parents=True, exist_ok=True)
        ensure_dir(instance_path / ".minecraft")
        for sub in ("mods", "mods_disabled", "shaderpacks", "resourcepacks",
                    "downloads", "versions", "assets", "libraries", "saves"):
            ensure_dir(instance_path / ".minecraft" / sub)
        write_json(instance_path / "instance_config.json", {"name": name, "version": None})
        (instance_path / INSTANCE_MARKER).write_text("", encoding="utf-8")
        return name

    def delete_instance(self, name):
        target = get_instance_dir(name).resolve()
        root = get_instances_dir().resolve()
        if target == root or root not in target.parents:
            return
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)

    def get_minecraft_dir(self, name):
        return get_instance_dir(name) / ".minecraft"

    def get_instance_config(self, name):
        """读取实例配置（instance_config.json），不存在返回空字典。"""
        p = get_instance_dir(name) / "instance_config.json"
        try:
            import json
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def set_instance_config(self, name, **kw):
        """更新实例配置（保留原有字段）。"""
        import json
        cfg = self.get_instance_config(name)
        cfg.update(kw)
        write_json(get_instance_dir(name) / "instance_config.json", cfg)
