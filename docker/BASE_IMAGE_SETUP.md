# 基础镜像设置指南

本指南将帮助您将基础镜像推送到 GitHub Container Registry (GHCR)，并配置项目中的所有容器使用该基础镜像。

## 概述

通过使用统一的基础镜像，您可以：
- 减少构建时间（共享层缓存）
- 确保所有服务使用相同的基础环境
- 简化依赖管理
- 提高镜像分发效率

## 快速开始

如果您想快速开始，按照以下步骤：

1. **设置 GitHub CLI**：
   ```bash
   # 运行自动设置脚本
   ./scripts/deploy/setup_github_cli.sh
   ```

2. **构建并推送基础镜像**：
   ```bash
   # 自动获取用户名并推送
   ./scripts/deploy/build_and_push_base.sh
   ```

3. **更新 Dockerfiles**：
   ```bash
   # 更新所有服务的 Dockerfile
   python scripts/deploy/update_dockerfiles.py
   ```

4. **构建服务镜像**：
   ```bash
   docker-compose build
   ```

就这么简单！GitHub CLI 会自动处理认证和权限管理。

## 前置条件

1. **GitHub 账户**：确保您有 GitHub 账户
2. **Docker**：本地安装 Docker
3. **GitHub CLI**：用于简化认证和权限管理

## 设置步骤

### 1. 安装和设置 GitHub CLI

#### 安装 GitHub CLI

```bash
# macOS (使用 Homebrew)
brew install gh

# Ubuntu/Debian
sudo apt install gh

# 其他系统请访问: https://cli.github.com/
```

#### 使用自动设置脚本（推荐）

我们提供了一个自动设置脚本来简化整个过程：

```bash
# 运行 GitHub CLI 设置向导
./scripts/deploy/setup_github_cli.sh
```

这个脚本会：
- 检查并安装 GitHub CLI（如果需要）
- 引导您完成认证流程
- 验证权限和 GHCR 访问
- 显示下一步操作指南

#### 手动设置 GitHub CLI

如果您喜欢手动设置：

```bash
# 认证 GitHub CLI
gh auth login

# 选择以下选项：
# 1. GitHub.com
# 2. HTTPS 协议
# 3. Yes (认证 Git 操作)
# 4. Login with a web browser
# 5. 在浏览器中完成认证
```

### 2. 验证认证状态

```bash
# 检查认证状态
gh auth status

# 获取当前用户名
gh api user --jq '.login'
```

### 3. 构建和推送基础镜像

#### 使用本地脚本（推荐）

```bash
# 构建并推送基础镜像（自动获取用户名）
./scripts/deploy/build_and_push_base.sh [tag]

# 示例：推送 latest 标签
./scripts/deploy/build_and_push_base.sh latest

# 示例：推送特定版本标签
./scripts/deploy/build_and_push_base.sh v1.0.0
```

这个脚本会：
- 自动从 GitHub CLI 获取您的用户名
- 使用 GitHub CLI token 登录 GHCR
- 构建多平台镜像（linux/amd64, linux/arm64）
- 推送到 GitHub Container Registry

### 4. 更新 Dockerfile 中的用户名

#### 使用自动化脚本（推荐）

```bash
# 运行脚本更新所有 Dockerfile
python scripts/deploy/update_dockerfiles.py
```

这个脚本会：
- 提示您输入 GitHub 用户名
- 自动更新所有服务的 Dockerfile
- 将 `FROM algo-trader-base:latest` 替换为 `FROM ghcr.io/YOUR_GITHUB_USERNAME/algo-trader/algo-trader-base:latest`

#### 手动更新

如果您喜欢手动更新，需要修改以下文件中的 `FROM` 语句：

- `docker/Dockerfile`
- `docker/Dockerfile.account`
- `docker/Dockerfile.market_data`
- `docker/Dockerfile.orders`
- `docker/Dockerfile.risk`
- `docker/Dockerfile.strategy`
- `docker/Dockerfile.optimizer`

将：
```dockerfile
FROM algo-trader-base:latest
```

替换为：
```dockerfile
FROM ghcr.io/YOUR_GITHUB_USERNAME/algo-trader/algo-trader-base:latest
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

### 常见问题

1. **GitHub CLI 认证失败**：
   ```bash
   # 重新认证
   gh auth logout
   gh auth login --scopes "write:packages,repo"
   
   # 检查认证状态
   gh auth status
   ```

2. **GHCR 登录失败**：
   ```bash
   # 手动测试登录
   gh auth token | docker login ghcr.io -u $(gh api user --jq '.login') --password-stdin
   
   # 检查 token 权限
   gh auth status --show-token
   ```

3. **权限不足错误**：
   - 确保 GitHub CLI 认证时选择了正确的权限范围
   - 重新运行 `gh auth login` 并确保包含 `write:packages` 权限
   - 对于组织仓库，确保您有足够的权限

4. **构建失败**：
   - 检查 Dockerfile.base 是否存在
   - 确保 requirements.txt 文件正确
   - 检查 Docker 守护进程是否运行

5. **GitHub Actions 失败**：
   - 确保仓库设置中启用了 Actions
   - 检查 GITHUB_TOKEN 权限
   - 查看 Actions 日志获取详细错误信息

6. **GitHub CLI 未安装**：
   ```bash
   # macOS
   brew install gh
   
   # Ubuntu/Debian
   sudo apt install gh
   
   # 其他系统访问: https://cli.github.com/
   ```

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