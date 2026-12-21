# 第三方运行组件

邮箱模块的有限轮询、重扫和取消机制参考并改造 Postage v1.5.25，固定提交 `30c71cbbeddb40b90748dff0509cd9a51933cf35`，Copyright (c) 2026 David，MIT许可。原来的整封领取改为严格校验的单附件领取，桌面端另加精确数量规划；不要求安装Postage，也不包含其字体、界面资源或其他功能。完整许可见`licenses/Postage-MIT.txt`，游戏插件同时附带`Postage-LICENSE.txt`。

来源：https://github.com/DrKlampz/Postage/tree/30c71cbbeddb40b90748dff0509cd9a51933cf35

全市场行情取数方式参考 PriceLog（Copyright (c) 2026 Kenny (masterred92)，MIT），固定参考提交 `4af584616f9d9a0695bd40a4efa0aba9f02d04b5`：https://github.com/masterred92/PriceLog/tree/4af584616f9d9a0695bd40a4efa0aba9f02d04b5 。本项目独立实现采集、互斥调度、存储和图表，不内嵌或要求安装PriceLog；其许可证原文见 https://github.com/masterred92/PriceLog/blob/4af584616f9d9a0695bd40a4efa0aba9f02d04b5/LICENSE 。

客户端接口核对使用 Forever 生成API文档镜像，固定提交 `e52e9b10ac9a55e7e3a7956f407da0872bf8a922`：https://github.com/Gethe/wow-ui-source/blob/e52e9b10ac9a55e7e3a7956f407da0872bf8a922/Interface/AddOns/Blizzard_APIDocumentationGenerated/AuctionHouseDocumentation.lua 。本项目不包含游戏客户端或该镜像源码。

Windows 发布包包含 CPython（Python Software Foundation License）、Tcl/Tk（各组件的 BSD 风格许可）、SQLite（public domain）及 PyInstaller bootloader（GPL with bootloader exception）。实际构建版本见包内 `BUILD_INFO.json`。应用运行时使用标准库，不包含其他拍卖插件或游戏客户端。

PyInstaller 的许可允许其构建的程序按应用自己的许可发布。原许可证文件随 `licenses` 目录提供；Python 许可见 https://docs.python.org/3/license.html，Tcl/Tk 许可见 https://www.tcl.tk/software/tcltk/license.html，PyInstaller 许可见 https://pyinstaller.org/en/stable/license.html。
