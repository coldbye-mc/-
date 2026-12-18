# 溟辙专用启动器 / MingZhe Personal Launcher

A personal, non-public Minecraft: Java Edition launcher for Windows, implemented in Python. This repository is a source snapshot provided for Minecraft AppID review. The application is for personal use only and is not distributed or sold.

## What the launcher does

- Lets the owner sign in with their own Microsoft account and launch Minecraft: Java Edition.
- Downloads and integrity-checks official game files (client JAR, libraries, assets, Java runtime).
- Installs Fabric, Quilt, Forge and NeoForge with their client-side installation steps.
- Uses a Python + pywebview desktop interface.

## Microsoft authentication and ownership verification

The launcher implements the official Microsoft / Xbox / Minecraft authentication chain:

1. Microsoft OAuth 2.0 device authorization grant using a **public client** (no client secret, no redirect URI).
2. Scopes: `XboxLive.signin` and `offline_access`.
3. Xbox Live user authentication and XSTS authorization.
4. Minecraft Services `login_with_xbox`.
5. Reads the Minecraft profile from `https://api.minecraftservices.com/minecraft/profile` and verifies that the signed-in account owns Minecraft: Java Edition.
6. Only after this succeeds can the launcher pass the verified session to the game process.

The account type used by the app registration is **personal Microsoft accounts only** (`consumers` authority).

`offline_access` above is the standard Microsoft OAuth token-lifetime scope. It is not an offline game mode.

## No offline or guest mode

The release/desktop application contains no offline, guest, or authentication-bypass login or launch path.

- The current `AppController` exposes only the Microsoft login and official launch methods; there is no offline launch method or offline UI in the source.
- The game cannot be launched unless a Microsoft account is signed in and has a verified Minecraft: Java Edition profile.
- The launcher does not use another launcher's Client ID, client credentials, or access/refresh tokens.

## Token handling

- Access tokens are kept in memory only.
- The Microsoft refresh token is encrypted locally with Windows DPAPI before being written to the local account file (under the launcher's own data directory).
- The application does not upload tokens to the game file mirror or to any analytics service.
- No telemetry is collected.

## Downloads and network use

- Microsoft identity / Xbox Live / Minecraft Services are contacted only for authentication and profile verification.
- Game files and the Java runtime are fetched from Mojang endpoints and the public BMCLAPI mirror, with an official fallback.
- Libraries and mod-loader artifacts are fetched from their respective Maven repositories.
- No Minecraft game assets are redistributed with this source.

## Source review map

| Path | Role |
|---|---|
| `mclauncher/core/microsoft.py` | OAuth device-code flow, Xbox Live / XSTS / Minecraft login, ownership/profile verification |
| `mclauncher/core/accounts.py`, `mclauncher/core/crypto.py` | Account storage and Windows DPAPI token protection |
| `mclauncher/core/launch.py` | Launch arguments, account placeholders, game process creation |
| `mclauncher/core/offline.py` | Not present; offline launch support has been removed |
| `mclauncher/ui/controller.py` | Desktop controller: official login, account switching, launch gating, install management |
| `mclauncher/ui/app.py` | pywebview window and local WebView2 data-path setup |
| `mclauncher/ui/web/` | Local HTML/CSS/JS interface (no external website) |
| `mclauncher/core/loaders.py` | Fabric / Quilt / Forge / NeoForge installation |
| `tests/` | Unit tests, including mocked Microsoft authentication chain tests |

## Tests

Run from the repository root with Python 3.12:

```powershell
python -m unittest discover -s tests -v
```

At the time of this snapshot the suite contains 40 passing tests. Microsoft/Xbox/Minecraft HTTP calls are simulated in the login tests; DPAPI tests exercise the real Windows interface.

## Current status

- Minecraft AppID review is being requested separately for the launcher's own Microsoft Entra Client ID.
- No private keys, client secrets, tokens, account data, game files, caches, logs, or virtual environments are included in this source snapshot.
- The launcher does not redistribute Minecraft content; it downloads game files from official services or a public mirror and verifies them.

## Running from source (developer notes)

- Python 3.12 on Windows.
- Core: standard library only.
- UI: optional dependency `pywebview` (listed in `pyproject.toml` under the `ui` extra).
- The application keeps its data under its own project/data directory; it does not read or reuse an existing `.minecraft` directory.
