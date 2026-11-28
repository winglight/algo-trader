# ATI交易系统源码开放声明

[English](#ati-trading-system-source-release-statement)

ATI交易系统的交易端可通过 Docker 在自己的电脑上运行，使用本机账号登录。首次安装可选择 Sim，检查账户、订单、策略包、风控和运行报告。需要云端研究或设备连接时，可以按需连接 ATI策略研究。

## 发布范围

开放范围以对应版本的发布清单为准，覆盖清单列出的交易端、控制台、安装器、本地共享依赖及适配器。watchdog 和 ATI Options 各自发行。ATI策略研究的云端应用由其产品单独提供。

## 个人使用与商业授权

- 个人自用免费，包括个人学习、修改、研究，以及使用本人资金与账户交易。
- 机构生产研究或自营交易、为第三方托管、白标、商业再分发及商业嵌入需要另行授权。请通过官方支持页联系授权团队。 [商业授权与支持](https://ati.broyustudio.com/support)
- 本版本明确采用本许可的 ATI 自有代码适用 [ATI Source Available License 1.0](../LICENSE)，可阅读[中文全文](../LICENSE.zh-CN.md)。这是附商业用途限制的源码开放许可，并非 OSI 开源许可。
- 各组件的使用和再分发以随该版本提供的许可证为准。第三方组件、broker SDK 和适配器原有的单独许可继续适用，见[许可例外](../LICENSE-EXCEPTIONS.md)。

## 安装和反馈

按同一版本的发行清单获取源码、安装器及校验信息。首次使用和从旧版升级均可参照本地安装手册。 [安装与升级](https://ati.broyustudio.com/docs/local-runtime)

反馈时请附上版本、操作系统、适配器及已脱敏的错误信息。安全问题请通过私密渠道报告。 [问题反馈](https://ati.broyustudio.com/support) · [安全报告](../SECURITY.md)

# ATI Trading System source release statement

Run the ATI Trading System trading runtime on your own computer with Docker and sign in with a local account. Start with Sim to check accounts, orders, strategy packages, risk controls, and runtime reports. Connect ATI Strategy Studio when you need cloud research or device features.

## Release scope

The release manifest identifies the source made available for each version, covering the listed trading runtime, console, installer, shared local dependencies, and adapters. Watchdog and ATI Options have separate distributions. The ATI Strategy Studio cloud application is provided through Studio.

## Personal use and commercial authorization

- Personal use is free. This includes learning, modification, research, and trading with your own funds and accounts.
- Institutional production research or proprietary trading, hosting for third parties, white labeling, commercial redistribution, and commercial embedding require separate authorization. Contact the licensing team through official support. [Commercial licensing and support](https://ati.broyustudio.com/support)
- ATI-owned code expressly offered under this license in this version is governed by [ATI Source Available License 1.0](../LICENSE), with a [Chinese translation](../LICENSE.zh-CN.md). This is a source-available license with commercial-use restrictions, not an OSI open-source license.
- Use and redistribution of each component are governed by the license shipped with that version. Third-party components and the separately licensed broker SDK and adapters retain their respective terms; see [licensing exceptions](../LICENSE-EXCEPTIONS.md).

## Installation and feedback

Use the manifest for the version you install to locate its source, installer, and verification information. Follow the local installation guide for first-time setup and upgrades. [Installation and upgrades](https://ati.broyustudio.com/docs/local-runtime)

Include the version, operating system, adapter, and sanitized error details when reporting a problem. Use the private reporting channel for security issues. [Support](https://ati.broyustudio.com/support) · [Security reporting](../SECURITY.md)
