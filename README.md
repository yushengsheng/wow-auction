# 魔兽拍卖助手

Windows 桌面程序与魔兽世界无限专用“和平”插件，支持物品查价、条件买入与上架、行情图表和本地交易账单。多物品轮转、逐笔确认，F12 紧急停止。

## 下载与使用

从 [Releases](https://github.com/yushengsheng/wow-auction/releases/latest) 下载 `WoWAuctionAssist-0.6.0-windows-x64.zip`，完整解压到可写目录，双击 `WoWAuctionAssist.exe`，不需要安装 Python。

1. 退出魔兽客户端，点击主界面“开始运行”左侧的 **安装插件**。
2. 自动发现一个无限客户端时可直接安装；发现多个时选择一个。未找到时选择 `_forever_` 目录。
3. 点击 **安装并启用**。程序校验无限版本，备份现有插件和启用列表，再安装“和平”。权限不足时明确报错；若游戏以管理员身份运行，助手须有同等权限。
4. 启动游戏并登录角色，打开拍卖行。添加自己的物品规则和预算，先查价，再开始运行。首次启动规则为空、预算为零，程序不会自行交易。

仅支持 Windows 10/11 x64 及无限客户端（`_forever_/Wow.exe`，`wowf`，1.60.1 / Interface 16001），不适用于正式服、经典服或任意同名可执行文件。32 位 Windows 不支持。未在每台电脑及每个未来游戏版本上实测，客户端更新后应先核对插件加载和只读查价。

已有角色会更新其插件启用条目；尚未登录过的客户端首次登录时应在插件列表确认“和平”已勾选。更新插件必须退出并重启游戏。

配置、日志和账单存储在 EXE 同目录，请解压到有写入权限的位置，不要直接从压缩包内启动。升级时完整替换 EXE 与 `_internal`，保留旧目录中的 `config.json`、`journal.json`、`accounting.sqlite3`、`Logs`、缓存及备份；程序包不附带这些个人文件。不要同时启动多个助手。

详细规则、未决交易处理及使用边界见 [使用说明](使用说明.md)。

## 开发与构建

运行时仅依赖 Python 标准库（含 tkinter / SQLite）。源码使用 Python 3.10+；正式包使用 Windows x64 Python 3.14 与 PyInstaller 6.17。

正式发布只在 GitHub Actions 的全新 `windows-2022` 虚拟机中构建。推送 `v*` 标签会执行完整 Python/Tk/Lua 回归、打包、ZIP 解压与离线运行验证，成功后发布正式 Release；手动运行 `Clean Windows Release` 工作流仅生成可下载构建产物。构建脚本拒绝本地打包。

依赖版本固定在 `requirements-build.txt`，Actions 固定提交；Lua 5.1.5 测试库从官方源码按 SHA256 校验后在干净 runner 内编译。发布包附 `BUILD_INFO.json`，记录源码 commit、GitHub run ID、Python 与 PyInstaller 版本；同名 SHA256 文件用于下载校验。

`python -B addon_installer.py --help` 查看安装脚本参数；桌面安装按钮使用同一个实现。

测试前将 `TEMP`、`TMP`、`WAA_ACCOUNTING_TEST_ROOT`、`WAA_HISTORY_TEST_ROOT`、`WAA_TRADE_LOG_TEST_ROOT`、`WAA_UI_TEST_ROOT` 指向本次 `测试文件夹` 下的独立目录，再运行 `python -B -m unittest discover`。Lua 回归要求兼容 Lua 5.1 DLL，通过 `WAA_LUA_DLL` 指定；没有此 DLL 时对应测试会跳过，不能视为完整验收。

打包后可运行 `WoWAuctionAssist.exe --self-check 报告.json` 做离线运行库、Tk、SQLite、插件资源检查。该检查不连接游戏、不交易，不等价于真实客户端验收。
