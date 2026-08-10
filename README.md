# MyLauncher — Minecraft Java Edition Launcher

A portable **Python + PySide6 (Qt)** Minecraft Java Edition launcher. It supports
downloading/launching vanilla and popular mod loaders, Microsoft account sign-in,
Mod / Shader / Resource Pack / Modpack downloads, multi-instance management,
memory optimization, a glassmorphism UI, custom wallpapers, and skin / cape management.

> ⚠️ **Please read this first**
>
> This project is **immature**. It is an early, experimental launcher written by a
> hobbyist (not a professional software team), and a **large part of the code was
> written with the assistance of AI**. Expect rough edges, missing edge cases,
> and possible bugs. Use it at your own risk, and please back up your
> `.minecraft` data before letting it manage your game files.
>
> This is a personal open-source project. It is **not affiliated with Mojang,
> Microsoft, PCL, HMCL, Prism, or Modrinth**, and it contains **no cracking,
> piracy, or paid-content unlock features**.

---

## Features

- **Game download & launch**: Vanilla / Forge / NeoForge / Fabric / Quilt / OptiFine —
  all official versions sorted newest → oldest, with built-in common-version fallback when offline
- **Microsoft account sign-in**: device-code flow (no localhost callback needed);
  you can use your own Azure app Client ID, or set it via the `MYLAUNCHER_MS_CLIENT_ID`
  environment variable
- **Resource download**: browse & download Mods / Shaders / Resource Packs / Modpacks
  (Modrinth official source + MCIM mirror fallback)
- **Multi-instance management**: each instance has its own `.minecraft` directory with
  independent memory settings and version isolation
- **Memory optimization**: automatic optimal memory allocation + JVM tuning flags (G1 GC, etc.)
- **Faster downloads**: multi-threaded concurrency + segmented downloads for large files
  (direct → system-proxy fallback, BMCLAPI CN mirror first)
- **Personalization**: glassmorphism UI, one-click dark / light themes, custom wallpaper
  (fills the background naturally, cards float on top), accent color, frosted-intensity slider
- **Skin / cape**: upload skins (Classic / Slim) and switch between owned capes for licensed accounts
- **Crash report**: when the game crashes, a friendly dialog explains the likely cause and
  shows the log path for easy troubleshooting
- **Auto-download Java**: when no Java is present, any download action automatically downloads a
  Java runtime first (with a progress bar)

## Screenshots

Screenshots will be added later.

## Requirements

- OS: **Windows 10 / 11** (tested on Windows only; Linux / macOS are not verified yet)
- Python: **3.10+** (3.12 recommended)
- Dependencies: PySide6, minecraft-launcher-lib, requests (see `requirements.txt`)
- Minecraft Java Edition + Microsoft account (for online mode)

## Installation

### Run from source

```bash
git clone https://github.com/Limecameilla/MyLauncher.git
cd MyLauncher
# Create a virtual environment (Windows)
python -m venv .venv
.venv\Scripts\activate
# Install dependencies
pip install -r requirements.txt
# Run
python main.py
```

> On Windows you can also double-click `启动.bat` — it creates the venv and installs
> dependencies automatically on first run.

## Configuration

On first run the launcher creates `config.json` in the program directory; see
`config.example.json` for a template.

Common options:

| Key | Description |
|---|---|
| `ms_client_id` | Azure app Client ID for Microsoft sign-in (empty = built-in authorized ID) |
| `theme` / `glass` / `accent` / `frosted` | UI theme / frosted glass / accent color / frosted intensity |
| `memory` / `memory_auto` | Allocated memory / auto-allocate |
| `download_source` | `auto` / `official` / `bmclapi` |
| `game_root` | Game install root (empty = `<program>/instances`) |
| `version_isolation` | Version isolation (separate saves/mods per version) |

**Microsoft sign-in security note**: the Client ID is a public client identifier, not a secret.
However, **Access Tokens, Refresh Tokens, Cookies, etc. are sensitive** — they are stored only in
the local `config.json` and `ms_token_cache.json` and are **never written to code or committed
to the repository**.

## Build an EXE

This project uses PyInstaller with a size-optimized build config:

```bash
pip install -r requirements-dev.txt
python -m PyInstaller launcher_onefile.spec
```

The output is `dist/MinecraftLauncher.exe` (~33 MB, unused Qt modules removed).
The build **does not** bundle Minecraft game files / versions / libraries / assets / JDK —
those are managed by the launcher at runtime.

## Project Structure

```
project/
├─ main.py                    # Entry point
├─ launcher_window.py         # Main window / UI / download engine / login flow
├─ ms_auth.py                 # Microsoft → Xbox → Minecraft sign-in
├─ themes.py                  # Theme system (glassmorphism QSS)
├─ pcl_style.py               # Animation engine
├─ i18n.py                    # zh-CN / zh-TW / en localization
├─ utils.py / logger_utils.py # Utilities & logging
├─ instance_manager.py        # Instance management
├─ mod_manager.py             # Local mod management
├─ icon_loader.py             # Async icon loading
├─ version_list_dialog.py     # Resource version picker
├─ resource_card_widget.py    # Resource card widget
├─ assets/                    # Icons and loader images
├─ requirements.txt           # Runtime dependencies
├─ requirements-dev.txt       # Dev / build tools
├─ config.example.json        # Config template (no secrets)
├─ launcher.spec / launcher_onefile.spec  # PyInstaller config
└─ docs/ (planned)
```

## Security

Do **not** commit the following (already excluded by `.gitignore`):

- `config.json`, `config.local.json` (contains account tokens)
- `ms_token_cache.json` (login token cache)
- `history.json` (personal usage records)
- `instances/`, `*.minecraft/` (Minecraft game data, libraries, assets, JDK, etc.)
- `logs/`, `.cache/`, `.icon_cache/`
- Build outputs `build/`, `dist/`, `*.exe`

## Contributing

Issues and Pull Requests are welcome. Before contributing:

1. Fork the repository and clone it locally
2. Create a feature branch: `git checkout -b feat/xxx`
3. Run `python -m compileall .` to ensure the code compiles
4. Commit and push, then open a Pull Request

## License

This project is licensed under the **Apache License 2.0**. See [LICENSE](LICENSE).

## Credits

This project references, learns from, or uses the following open-source projects / services.
Thanks to all the authors:

- [Plain Craft Launcher (PCL)](https://github.com/Meloong-Git/PCL) (by 龙腾猫跃) — animation / UI / device-code sign-in ideas
- [HMCL](https://github.com/HMCL-dev/HMCL) (GPL-3.0) — Microsoft sign-in Client ID & auth chain reference
- [Prism Launcher](https://github.com/PrismLauncher/PrismLauncher) (GPL-3.0) — sign-in architecture reference
- [minecraft_launcher_lib](https://gitlab.com/DMeurKay/minecraft_launcher_lib) (MIT)
- Qt / [PySide6](https://wiki.qt.io/Qt_for_Python) (LGPL-3.0)
- [PyInstaller](https://pyinstaller.org/) (GPL + exception)
- [BMCLAPI](https://bmclapi.bangbang93.com) (by bangbang93) — CN download mirror
- [Modrinth](https://modrinth.com) — resource data source

---

*This README was also written with AI assistance. If you find mistakes, feel free to open an issue or a PR — it would honestly help.*
