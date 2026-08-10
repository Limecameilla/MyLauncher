# -*- coding: utf-8 -*-
"""Mod 管理：启用 / 禁用通过移动到 mods / mods_disabled 实现。"""

import shutil
from pathlib import Path

from utils import ensure_dir


class ModManager:
    def __init__(self, minecraft_dir):
        self.mods_dir = Path(minecraft_dir) / "mods"
        self.mods_disabled_dir = Path(minecraft_dir) / "mods_disabled"
        ensure_dir(self.mods_dir)
        ensure_dir(self.mods_disabled_dir)

    def install_mod(self, jar_path):
        dst = self.mods_dir / Path(jar_path).name
        shutil.copy2(jar_path, dst)
        return dst

    def set_enabled(self, mod_name, enabled):
        src = self.mods_disabled_dir / mod_name if enabled else self.mods_dir / mod_name
        dst = self.mods_dir / mod_name if enabled else self.mods_disabled_dir / mod_name
        if src.exists() and not dst.exists():
            shutil.move(str(src), str(dst))
            return True
        return False

    def uninstall_mod(self, mod_name):
        for d in (self.mods_dir, self.mods_disabled_dir):
            target = d / mod_name
            if target.exists():
                target.unlink()
                return True
        return False
