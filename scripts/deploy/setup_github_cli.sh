#!/bin/bash

# GitHub CLI Setup and Authentication Script
# This script helps set up GitHub CLI for GHCR access

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

print_status() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_header() {
    echo -e "${BLUE}================================${NC}"
    echo -e "${BLUE}  GitHub CLI 设置向导${NC}"
    echo -e "${BLUE}================================${NC}"
    echo ""
}

print_header

# Step 1: Check if GitHub CLI is installed
print_status "步骤 1: 检查 GitHub CLI 安装状态..."
if command -v gh &> /dev/null; then
    GH_VERSION=$(gh --version | head -n1)
    print_success "GitHub CLI 已安装: $GH_VERSION"
else
    print_warning "GitHub CLI 未安装"
    print_status "正在安装 GitHub CLI..."
    
    # Detect OS and install accordingly
    if [[ "$OSTYPE" == "darwin"* ]]; then
        if command -v brew &> /dev/null; then
            brew install gh
        else
            print_error "请先安装 Homebrew 或手动安装 GitHub CLI"
            print_status "访问: https://cli.github.com/"
            exit 1
        fi
    elif [[ "$OSTYPE" == "linux-gnu"* ]]; then
        print_status "Linux 系统检测到，请手动安装 GitHub CLI:"
        echo "  Ubuntu/Debian: sudo apt install gh"
        echo "  CentOS/RHEL: sudo yum install gh"
        echo "  或访问: https://cli.github.com/"
        exit 1
    else
        print_error "不支持的操作系统: $OSTYPE"
        print_status "请手动安装 GitHub CLI: https://cli.github.com/"
        exit 1
    fi
    
    if command -v gh &> /dev/null; then
        print_success "GitHub CLI 安装成功!"
    else
        print_error "GitHub CLI 安装失败"
        exit 1
    fi
fi

echo ""

# Step 2: Check authentication status
print_status "步骤 2: 检查 GitHub CLI 认证状态..."
if gh auth status &> /dev/null; then
    GITHUB_USER=$(gh api user --jq '.login' 2>/dev/null)
    print_success "已认证用户: $GITHUB_USER"
    
    # Check if token has packages scope
    print_status "检查权限范围..."
    TOKEN_SCOPES=$(gh auth token | base64 -d 2>/dev/null | jq -r '.scopes[]?' 2>/dev/null || echo "")
    if echo "$TOKEN_SCOPES" | grep -q "write:packages\|repo"; then
        print_success "Token 具有所需权限"
    else
        print_warning "Token 可能缺少 'write:packages' 权限"
        print_status "建议重新认证以确保权限正确"
    fi
else
    print_warning "GitHub CLI 未认证"
    print_status "开始认证流程..."
    
    echo ""
    print_status "请按照以下步骤进行认证:"
    echo "1. 选择 'GitHub.com'"
    echo "2. 选择 'HTTPS' 协议"
    echo "3. 选择 'Y' 来认证 Git 操作"
    echo "4. 选择 'Login with a web browser'"
    echo "5. 在浏览器中完成认证"
    echo ""
    
    read -p "按 Enter 键开始认证..." -r
    
    if gh auth login --scopes "write:packages,repo"; then
        GITHUB_USER=$(gh api user --jq '.login' 2>/dev/null)
        print_success "认证成功! 用户: $GITHUB_USER"
    else
        print_error "认证失败"
        exit 1
    fi
fi

echo ""

# Step 3: Test GHCR access
print_status "步骤 3: 测试 GitHub Container Registry 访问..."
if gh auth token | docker login ghcr.io -u "$GITHUB_USER" --password-stdin &> /dev/null; then
    print_success "GHCR 登录成功!"
else
    print_error "GHCR 登录失败"
    print_status "可能的解决方案:"
    echo "1. 确保 token 具有 'write:packages' 权限"
    echo "2. 重新运行: gh auth login --scopes 'write:packages,repo'"
    echo "3. 检查网络连接"
    exit 1
fi

echo ""

# Step 4: Show next steps
print_success "GitHub CLI 设置完成!"
echo ""
print_status "下一步操作:"
echo "1. 构建并推送基础镜像:"
echo "   ./scripts/deploy/build_and_push_base.sh [tag]"
echo ""
echo "2. 更新 Dockerfiles 中的用户名:"
echo "   ./scripts/deploy/update_dockerfiles.py"
echo ""
echo "3. 或者手动替换所有 Dockerfile 中的 'YOUR_GITHUB_USERNAME' 为: $GITHUB_USER"
echo ""

print_status "GitHub 用户名: $GITHUB_USER"
print_status "基础镜像将推送到: ghcr.io/$GITHUB_USER/algo-trader/algo-trader-base"