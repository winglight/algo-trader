#!/bin/bash

# Build and Push Base Image Script
# This script builds the base image locally and pushes it to GitHub Container Registry

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Function to print colored output
print_status() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Check if GitHub username is provided
if [ -z "$1" ]; then
    print_error "请提供 GitHub 用户名作为参数"
    echo "用法: $0 <github_username> [tag]"
    echo "示例: $0 myusername latest"
    exit 1
fi

GITHUB_USERNAME="$1"
TAG="${2:-latest}"
REGISTRY="ghcr.io"
IMAGE_NAME="$REGISTRY/$GITHUB_USERNAME/algo-trader/algo-trader-base"

print_status "开始构建基础镜像..."
print_status "GitHub 用户名: $GITHUB_USERNAME"
print_status "镜像标签: $TAG"
print_status "完整镜像名: $IMAGE_NAME:$TAG"

# Navigate to project root
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_ROOT"

print_status "项目根目录: $PROJECT_ROOT"

# Check if user is logged in to GitHub Container Registry
print_status "检查 GitHub Container Registry 登录状态..."
if ! docker info | grep -q "ghcr.io"; then
    print_warning "请先登录到 GitHub Container Registry:"
    echo "echo \$GITHUB_TOKEN | docker login ghcr.io -u $GITHUB_USERNAME --password-stdin"
    echo ""
    echo "或者使用个人访问令牌:"
    echo "docker login ghcr.io -u $GITHUB_USERNAME"
    echo ""
    read -p "是否继续构建? (y/N): " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        print_error "构建已取消"
        exit 1
    fi
fi

# Build the base image
print_status "构建基础镜像..."
docker build \
    -f docker/Dockerfile.base \
    -t "$IMAGE_NAME:$TAG" \
    -t "$IMAGE_NAME:latest" \
    --platform linux/amd64,linux/arm64 \
    .

if [ $? -eq 0 ]; then
    print_success "基础镜像构建成功!"
else
    print_error "基础镜像构建失败!"
    exit 1
fi

# Push the image
print_status "推送镜像到 GitHub Container Registry..."
docker push "$IMAGE_NAME:$TAG"

if [ "$TAG" != "latest" ]; then
    docker push "$IMAGE_NAME:latest"
fi

if [ $? -eq 0 ]; then
    print_success "镜像推送成功!"
    print_success "镜像地址: $IMAGE_NAME:$TAG"
    echo ""
    print_status "现在您可以使用以下命令更新所有 Dockerfile:"
    echo "python3 scripts/update_dockerfiles.py"
    echo ""
    print_status "或者手动将所有 Dockerfile 中的基础镜像更新为:"
    echo "FROM $IMAGE_NAME:$TAG"
else
    print_error "镜像推送失败!"
    exit 1
fi