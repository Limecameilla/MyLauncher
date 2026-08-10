# MyLauncher · Minecraft Java Edition 启动器

一个基于 **Python + PySide6 (Qt)** 的 Minecraft Java Edition 启动器（便携版）。
支持原版与主流加载器的下载/启动、微软正版登录、Mod / 光影 / 材质包 / 整合包下载、
多实例管理、内存优化、磨砂玻璃 UI、自定义壁纸、皮肤 / 披风管理等功能。

> 本项目为个人开源项目，与 Mojang、Microsoft、PCL、HMCL、Prism、Modrinth 等无隶属关系；
> 不含任何破解、盗版或付费内容解锁功能。

---

## 功能

- **游戏下载与启动**：原版 / Forge / NeoForge / Fabric / Quilt / OptiFine，全部官方版本按新 → 旧排列；离线自动使用内置常见版本兜底
- **微软正版登录**：设备码登录（无需 localhost 回调），可填写自己的 Azure 应用 Client ID（或环境变量 `MYLAUNCHER_MS_CLIENT_ID`）
- **资源下载**：Mod / 光影 / 材质包 / 整合包在线浏览与下载（Modrinth 官方源 + MCIM 镜像自动回退）
- **多实例管理**：每个实例独立的 `.minecraft` 目录，可独立设置内存与版本隔离
- **内存优化**：自动分配最优内存 + JVM 优化参数（G1 垃圾回收等）
- **下载提速**：多线程并发 + 大文件分段下载（直连 → 系统代理自动回退，BMCLAPI 国内镜像优先）
- **个性化**：磨砂玻璃 UI、深 / 浅色主题一键切换、自定义壁纸（自然铺满、卡片悬浮）、强调色、磨砂强度调节
- **皮肤 / 披风**：正版账号上传皮肤（经典 / 纤细）、切换已有披风
- **崩溃提示**：游戏崩溃后弹出「我好像有点死了……」，用大白话说明原因并附日志路径
- **自动下载 Java**：本机无 Java 时，任意下载入口先自动下载 Java 运行时（带进度条）

## 截图

Screenshots will be added later.

## 环境要求

- 操作系统：**Windows 10 / 11**（当前仅在 Windows 上测试，Linux / macOS 未验证，暂不承诺支持）
- Python：**3.10+**（推荐 3.12）
- 依赖：PySide6、minecraft-launcher-lib、requests（见 `requirements.txt`）
- Minecraft Java Edition + Microsoft 账户（在线模式）

## 安装

### 从源码运行

```bash
git clone https://github.com/YOUR_GITHUB_USERNAME/YOUR_REPOSITORY.git
cd YOUR_REPOSITORY
# 创建虚拟环境（Windows）
python -m venv .venv
.venv\Scripts\activate
# 安装依赖
pip install -r requirements.txt
# 运行
python main.py
```

> 也可直接双击项目里的 `启动.bat`（首次运行会自动创建虚拟环境并安装依赖）。

## 配置

首次运行会自动在程序目录生成 `config.json`；模板见 `config.example.json`。

常用配置项：

| 字段 | 说明 |
|---|---|
| `ms_client_id` | 微软登录用 Azure 应用 Client ID（留空 = 内置默认授权 ID） |
| `theme` / `glass` / `accent` / `frosted` | UI 主题 / 毛玻璃 / 强调色 / 磨砂强度 |
| `memory` / `memory_auto` | 分配内存 / 自动分配 |
| `download_source` | `auto` / `official` / `bmclapi` |
| `game_root` | 游戏安装根目录（留空 = 程序目录/instances） |
| `version_isolation` | 版本隔离（每版本独立存档/模组） |

**微软登录的安全说明**：Client ID 不是密钥（公开客户端 ID），但 **Access Token、Refresh Token、Cookie 等属于敏感信息**，仅保存在本地 `config.json` 与 `ms_token_cache.json`，**绝不会写入代码或提交到仓库**。

## 打包成 EXE

本项目使用 PyInstaller，已提供裁剪过体积的打包配置：

```bash
pip install -r requirements-dev.txt
python -m PyInstaller launcher_onefile.spec
```

产物在 `dist/MinecraftLauncher.exe`（约 33 MB，已移除未使用的 Qt 模块）。
打包**不会**把 Minecraft 游戏文件 / 版本 / libraries / assets / JDK 打进 exe —— 这些由启动器在运行时管理。

## 项目结构

```
project/
├─ main.py                    # 程序入口
├─ launcher_window.py         # 主窗口 / UI / 下载引擎 / 登录流程
├─ ms_auth.py                 # 微软 → Xbox → Minecraft 登录
├─ themes.py                  # 主题系统（磨砂玻璃 QSS）
├─ pcl_style.py               # 动画引擎
├─ i18n.py                    # 中/繁/英 国际化
├─ utils.py / logger_utils.py # 工具与日志
├─ instance_manager.py        # 实例管理
├─ mod_manager.py             # 本地 Mod 管理
├─ icon_loader.py             # 图标异步加载
├─ version_list_dialog.py     # 资源版本选择
├─ resource_card_widget.py    # 资源卡片
├─ assets/                    # 图标与加载器图片
├─ requirements.txt           # 运行依赖
├─ requirements-dev.txt       # 开发/打包工具
├─ config.example.json        # 配置模板（无密钥）
├─ launcher.spec / launcher_onefile.spec  # PyInstaller 配置
└─ docs/（规划中）
```

## 安全

请**不要**提交以下内容到仓库（已在 `.gitignore` 中排除）：

- `config.json`、`config.local.json`（含账号令牌）
- `ms_token_cache.json`（登录 Token 缓存）
- `history.json`（个人使用记录）
- `instances/`、`*.minecraft/`（Minecraft 游戏数据、libraries、assets、JDK 等）
- `logs/`、`.cache/`、`.icon_cache/`
- 构建产物 `build/`、`dist/`、`*.exe`

## 参与贡献

欢迎提交 Issue 与 Pull Request。开发前请：

1. Fork 本仓库并 clone 到本地
2. 创建特性分支：`git checkout -b feat/xxx`
3. 运行 `python -m compileall .` 保证语法无误
4. 提交并推送，发起 PR

## 许可证

本项目许可证尚未确定（见下方说明）。在确定之前，请勿直接用于商业分发。

- **MIT**：宽松，可自由使用/修改/商用，只需保留版权声明。适合个人开源、希望别人随便用的项目。
- **Apache-2.0**：类似 MIT，另含专利授权与贡献者条款，适合有规范的大项目。
- **GPL-3.0**：传染性许可证，衍生作品必须同样开源。若你希望他人改进后也必须开源，可选它。

**推荐**：个人 Minecraft 启动器建议选 **MIT**（简单、友好、方便他人学习使用）。请确认后我再添加 `LICENSE` 文件。

## 致谢

本项目参考、学习或使用了以下开源项目 / 服务，感谢各位作者：

- [Plain Craft Launcher (PCL)](https://github.com/Meloong-Git/PCL)（作者：龙腾猫跃）—— 动画 / UI / 设备码登录思路
- [HMCL](https://github.com/HMCL-dev/HMCL)（GPL-3.0）—— 微软登录 Client ID 与认证链参考
- [Prism Launcher](https://github.com/PrismLauncher/PrismLauncher)（GPL-3.0）—— 登录架构参考
- [minecraft_launcher_lib](https://gitlab.com/DMeurKay/minecraft_launcher_lib)（MIT）
- Qt / [PySide6](https://wiki.qt.io/Qt_for_Python)（LGPL-3.0）
- [PyInstaller](https://pyinstaller.org/)（GPL + 例外）
- [BMCLAPI](https://bmclapi.bangbang93.com)（作者：bangbang93）—— 国内下载镜像
- [Modrinth](https://modrinth.com) —— 资源数据源

完整说明见「使用说明书.txt」（仅随发布包分发，不提交源码仓库）。
