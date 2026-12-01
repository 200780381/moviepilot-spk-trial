# 群晖私人套件自动化

使用 GitHub Actions 编排构建与发布，复用 spksrc 构建流程；私人套件源使用 sspks-imnks。

## 当前自动流程

1. 每 6 小时检查白名单软件的新稳定版本，也可手动触发。
2. MoviePilot 使用现有 x86_64 / DSM 7.2 基线构建；Tailscale 获取未修改的官方 DSM 7 / x86_64 SPK。
3. 校验包标识、版本、架构、DSM要求、依赖与SHA256，并记录来源。
4. 每包每版本发布独立 Release，包含 SPK、manifest.json 和 SHA256SUMS；不覆盖已发布版本。
5. NAS 侧同步服务定期拉取并校验，更新私人套件源索引。

自动检查时刻为北京时间 02:23、08:23、14:23、20:23；GitHub实际调度可能延迟。
目前白名单为 MoviePilot、Tailscale，后续软件需增加相应适配。
构建发布不执行NAS应用安装或升级，也不保存NAS管理凭据。

## 查看与操作

- [自动工作流](https://github.com/200780381/moviepilot-spk-trial/actions/workflows/packages-auto.yml)
- [安装包与清单](https://github.com/200780381/moviepilot-spk-trial/releases)
- [自动化代码和规则](automation/)
- [首次成功构建](https://github.com/200780381/moviepilot-spk-trial/actions/runs/46641506494)

旧的单次构建工作流仅保留为手动诊断入口。安装包放在Release/Actions产物中，不提交到Git源码。
本地部署地址和管理凭据由NAS维护，不放入此公开仓库。

## 验证范围

当前已经验证云端构建、官方包摘要、发布、版本去重、NAS拉取校验、索引刷新及套件中心源注册。图标和分段下载也已检查。
目标包为候选安装包，构建通过不等于在所有DSM版本上完成了安装、升级及运行验收。
自动分发流程拒绝声明silent_upgrade的包，保持应用升级与构建分发分离。

## 来源

- [MoviePilot套件构建项目](https://github.com/tbc0309/moviepilot-spk)
- [MoviePilot](https://github.com/jxxghp/MoviePilot)
- [spksrc](https://github.com/SynoCommunity/spksrc)
- [sspks-imnks](https://github.com/tbc0309/sspks-imnks)
- [Tailscale官方包](https://pkgs.tailscale.com/stable/#spks)

上游软件与打包脚本分别保留各自的许可证。每个Release的manifest记录实际版本、来源和摘要。
