# 基础镜像设置指南

本指南说明如何将基础镜像推送到 GitHub Container Registry (GHCR) 并让所有项目容器继承这个基础镜像。

## 概述

这个设置将：
1. 将基础镜像推送到您的个人 GitHub Container Registry
2. 更新所有服务的 Dockerfile 来使用 GHCR 基础镜像
3. 通过 GitHub Actions 自动构建和推送基础镜像

## 前置条件

1. GitHub 账户和仓库
2. Docker 已安装
3. GitHub Personal Access Token (PAT) 具有 `write:packages` 权限

## 设置步骤

### 1. 创建 GitHub Personal Access Token

1. 访问 GitHub Settings > Developer settings > Personal access tokens
2. 创建新的 token，确保选择 `write:packages` 权限
3. 保存 token

### 2. 登录到 GitHub Container Registry

```bash
echo $GITHUB_TOKEN | docker login ghcr.io -u YOUR_GITHUB_USERNAME --password-stdin
```

或者交互式登录：
```bash
docker login ghcr.io -u YOUR_GITHUB_USERNAME
```

### 3. 更新 Dockerfile 中的用户名

运行脚本来更新所有 Dockerfile：

```bash
python3 scripts/update_dockerfiles.py
```

或者手动替换所有 Dockerfile 中的 `YOUR_GITHUB_USERNAME` 为您的实际 GitHub 用户名。

### 4. 构建和推送基础镜像

使用提供的脚本：

```bash
./scripts/build_and_push_base.sh YOUR_GITHUB_USERNAME [tag]
```

示例：
```bash
./scripts/build_and_push_base.sh myusername latest
```

### 5. GitHub Actions 自动化

GitHub Actions workflow (`.github/workflows/build-base-image.yml`) 将在以下情况下自动构建和推送基础镜像：

- 推送到 `main` 或 `develop` 分支
- 修改 `docker/Dockerfile.base` 或 `requirements.txt`
- 手动触发 workflow

## 镜像命名规范

基础镜像将被推送到：
```
ghcr.io/YOUR_GITHUB_USERNAME/algo-trader/algo-trader-base:latest
```

## 使用基础镜像

更新后，所有服务的 Dockerfile 将使用：

```dockerfile
FROM ghcr.io/YOUR_GITHUB_USERNAME/algo-trader/algo-trader-base:latest
```

## 本地开发

对于本地开发，您可以：

1. 使用远程基础镜像（推荐）
2. 或者本地构建基础镜像：

```bash
docker build -f docker/Dockerfile.base -t algo-trader-base:latest .
```

然后临时将 Dockerfile 中的 FROM 行改回：
```dockerfile
FROM algo-trader-base:latest
```

## 故障排除

### 权限问题
确保您的 GitHub token 具有 `write:packages` 权限。

### 镜像拉取失败
确保镜像名称正确，并且您有访问权限。公共仓库的镜像可以被任何人拉取。

### 构建失败
检查 Dockerfile.base 中的依赖项和路径是否正确。

## 文件结构

```
.github/workflows/
  └── build-base-image.yml     # GitHub Actions workflow
docker/
  ├── Dockerfile.base          # 基础镜像 Dockerfile
  ├── Dockerfile.*             # 各服务 Dockerfile (已更新)
  └── BASE_IMAGE_SETUP.md      # 本文档
scripts/
  ├── build_and_push_base.sh   # 本地构建脚本
  └── update_dockerfiles.py    # 更新 Dockerfile 脚本
```

## 优势

1. **一致性**: 所有服务使用相同的基础环境
2. **效率**: 基础镜像层可以被缓存和重用
3. **维护性**: 只需要在一个地方更新依赖项
4. **自动化**: GitHub Actions 自动构建和推送
5. **版本控制**: 可以使用不同的标签管理不同版本