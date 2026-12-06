# 第三方运行组件

全市场行情取数方式参考 PriceLog（Copyright (c) 2026 Kenny (masterred92)，MIT），固定参考提交 `4af584616f9d9a0695bd40a4efa0aba9f02d04b5`：https://github.com/masterred92/PriceLog/tree/4af584616f9d9a0695bd40a4efa0aba9f02d04b5 。本项目独立实现采集、互斥调度、存储和图表，不内嵌或要求安装PriceLog；其许可证原文见 https://github.com/masterred92/PriceLog/blob/4af584616f9d9a0695bd40a4efa0aba9f02d04b5/LICENSE 。

客户端接口核对使用 Forever 生成API文档镜像，固定提交 `e52e9b10ac9a55e7e3a7956f407da0872bf8a922`：https://github.com/Gethe/wow-ui-source/blob/e52e9b10ac9a55e7e3a7956f407da0872bf8a922/Interface/AddOns/Blizzard_APIDocumentationGenerated/AuctionHouseDocumentation.lua 。本项目不包含游戏客户端或该镜像源码。

Windows 发布包包含 CPython 3.14（Python Software Foundation License）、Tcl/Tk（各组件的 BSD 风格许可）、SQLite（public domain）及 PyInstaller bootloader（GPL with bootloader exception）。应用运行时使用标准库，不包含其他拍卖插件或游戏客户端。

PyInstaller 的许可允许其构建的程序按应用自己的许可发布。原许可证文件随 `licenses` 目录提供；Python 许可见 https://docs.python.org/3/license.html，Tcl/Tk 许可见 https://www.tcl.tk/software/tcltk/license.html，PyInstaller 许可见 https://pyinstaller.org/en/stable/license.html。
