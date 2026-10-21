#!/bin/bash

# Build and Push Base Image to GitHub Container Registry (GHCR)
# This script builds the base Docker image and pushes it to GHCR using GitHub CLI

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

# Check if GitHub CLI is installed
if ! command -v gh &> /dev/null; then
    print_error "GitHub CLI (gh) 未安装!"
    print_status "请安装 GitHub CLI:"
    echo "  macOS: brew install gh"
    echo "  其他系统: https://cli.github.com/"
    exit 1
fi

# Check if user is authenticated with GitHub CLI
if ! gh auth status &> /dev/null; then
    print_error "GitHub CLI 未认证!"
    print_status "请先运行: gh auth login"
    print_status "选择 HTTPS 协议并授权 'write:packages' 权限"
    exit 1
fi

# Get GitHub username from gh CLI
GITHUB_USERNAME=$(gh api user --jq '.login' 2>/dev/null)
if [ -z "$GITHUB_USERNAME" ]; then
    print_error "无法获取 GitHub 用户名"
    exit 1
fi

VERSION=""
CURRENT_VERSION=""
DEFAULT_VERSION="0.0.1"
TAG=""
IMAGE_NAME="ghcr.io/$GITHUB_USERNAME/algo-trader/algo-trader-base"

# Parse arguments
while [[ $# -gt 0 ]]; do
    case "$1" in
        --version)
            VERSION="$2"; shift 2 ;;
        --current-version)
            CURRENT_VERSION="$2"; shift 2 ;;
        --tag)
            TAG="$2"; shift 2 ;;
        *)
            break ;;
    esac
done

bump_patch() {
    local v="$1"
    IFS='.' read -r MAJ MIN PAT <<<"$v"
    MAJ="${MAJ:-0}"; MIN="${MIN:-0}"; PAT="${PAT:-0}"
    PAT=$((PAT+1))
    if [ "$PAT" -ge 10 ]; then
        PAT=0
        MIN=$((MIN+1))
    fi
    echo "${MAJ}.${MIN}.${PAT}"
}

if [[ -n "$VERSION" ]]; then
    TAG="$VERSION"
elif [[ -n "$CURRENT_VERSION" ]]; then
    TAG="$(bump_patch "$CURRENT_VERSION")"
fi
TAG="${TAG:-$DEFAULT_VERSION}"

print_status "开始构建基础镜像..."
print_status "GitHub 用户名: $GITHUB_USERNAME"
print_status "镜像标签: $TAG"
print_status "完整镜像名: $IMAGE_NAME:$TAG"

# Navigate to project root
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
cd "$PROJECT_ROOT"
source "${SCRIPT_DIR}/native_build_platform.sh"

# Login to GHCR using GitHub CLI token
print_status "使用 GitHub CLI 登录到 GHCR..."
if gh auth token | docker login ghcr.io -u "$GITHUB_USERNAME" --password-stdin; then
    print_success "GHCR 登录成功!"
else
    print_error "GHCR 登录失败!"
    print_status "请确保 GitHub CLI 已正确认证并具有 'write:packages' 权限"
    exit 1
fi

# Build the base image
PLATFORMS="${PLATFORMS:-$(native_build_platform)}"
print_status "构建并推送基础镜像: $PLATFORMS"

if ! docker buildx version >/dev/null 2>&1; then
    print_error "Docker Buildx 未安装"
    exit 1
fi

BUILDER="${BUILDX_BUILDER_NAME:-algo-trader-builder}"
if ! docker buildx inspect "$BUILDER" >/dev/null 2>&1; then
    docker buildx create --name "$BUILDER" --use >/dev/null 2>&1 || docker buildx use default >/dev/null 2>&1 || true
else
    docker buildx use "$BUILDER" >/dev/null 2>&1 || true
fi
docker buildx inspect --bootstrap >/dev/null 2>&1 || true
if [[ ",${PLATFORMS}," == *,linux/arm64,* && "$(native_build_platform)" != linux/arm64 ]]; then
    docker run --privileged --rm tonistiigi/binfmt --install arm64 >/dev/null 2>&1 || true
fi

docker buildx build \
    --platform "$PLATFORMS" \
    -f docker/Dockerfile.base \
    -t "$IMAGE_NAME:$TAG" \
    -t "$IMAGE_NAME:latest" \
    --push \
    .

if [ $? -eq 0 ]; then
    print_success "镜像推送成功!"
    print_success "镜像地址: $IMAGE_NAME:$TAG"
    echo ""
    print_status "现在您可以使用以下命令更新所有 Dockerfile:"
    echo "python3 scripts/deploy/update_dockerfiles.py"
    echo ""
    print_status "或者手动将所有 Dockerfile 中的基础镜像更新为:"
    echo "FROM $IMAGE_NAME:$TAG"
else
    print_error "镜像推送失败!"
    exit 1
fi
