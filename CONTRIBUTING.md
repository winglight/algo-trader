# Contributing to ATI Trading System

Use the [source build guide](README.md#build-the-docker-images-from-source) to run the trading console against Sim. The Shared SDK is a sibling checkout. The console and broker adapters are Git submodules pinned by the Trader commit.

Keep fixes focused. Describe the affected service, the user-visible issue, and the checks you ran when opening a pull request against `main`. Test adapter changes with the corresponding package and add Sim, Paper, or Demo evidence as appropriate.

Post reproducible runtime defects in Issues and general questions in the project discussion area once it is available. For private vulnerability reports, follow [SECURITY.md](SECURITY.md).

## 贡献说明

按[源码构建说明](README.zh-CN.md#从源码构建-docker-镜像)在 Sim 环境验证。提交 PR 时写明受影响的服务、复现步骤和验证结果。公开问题中请移除凭据、账户标识和私人交易数据。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。

## License scope / 许可范围

Read [ATI Source Available License 1.0](LICENSE) and the [licensing exceptions](LICENSE-EXCEPTIONS.md) before contributing. Preserve separately licensed material and its notices. Contributors retain their copyright; any additional commercial-relicensing permission requires a separate express agreement.

贡献前请阅读[正式许可证](LICENSE)及[许可例外](LICENSE-EXCEPTIONS.md)，保留单独许可材料及其声明。贡献者保留版权；额外的商业再许可权限须另行明确约定。
