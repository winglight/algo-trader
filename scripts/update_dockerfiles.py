#!/usr/bin/env python3
"""
Script to update all service Dockerfiles to use GHCR base image
"""

import os
import re
from pathlib import Path

def update_dockerfile(dockerfile_path: Path, github_username: str):
    """Update a single Dockerfile to use GHCR base image"""
    if not dockerfile_path.exists():
        print(f"Warning: {dockerfile_path} does not exist")
        return False
    
    with open(dockerfile_path, 'r') as f:
        content = f.read()
    
    # Replace patterns for different scenarios
    patterns_and_replacements = [
        # Pattern 1: Replace old local base image reference
        (r'FROM algo-trader-base:latest', f'FROM ghcr.io/{github_username}/algo-trader/algo-trader-base:latest'),
        # Pattern 2: Replace YOUR_GITHUB_USERNAME placeholder
        (r'FROM ghcr\.io/YOUR_GITHUB_USERNAME/algo-trader/algo-trader-base:latest', f'FROM ghcr.io/{github_username}/algo-trader/algo-trader-base:latest'),
        # Pattern 3: Replace any existing username with the new one (in case of username change)
        (r'FROM ghcr\.io/[^/]+/algo-trader/algo-trader-base:latest', f'FROM ghcr.io/{github_username}/algo-trader/algo-trader-base:latest'),
    ]
    
    updated_content = content
    changes_made = False
    
    for pattern, replacement in patterns_and_replacements:
        new_content = re.sub(pattern, replacement, updated_content)
        if new_content != updated_content:
            updated_content = new_content
            changes_made = True
            break  # Only apply the first matching pattern
    
    if changes_made:
        with open(dockerfile_path, 'w') as f:
            f.write(updated_content)
        print(f"Updated: {dockerfile_path}")
        return True
    else:
        print(f"No changes needed: {dockerfile_path}")
        return False

def main():
    # Get GitHub username from user input or environment
    github_username = input("请输入您的 GitHub 用户名: ").strip()
    if not github_username:
        print("错误: 必须提供 GitHub 用户名")
        return
    
    # Define the docker directory
    docker_dir = Path(__file__).parent.parent / "docker"
    
    # List of service Dockerfiles to update
    service_dockerfiles = [
        "Dockerfile",  # Main backend service Dockerfile
        "Dockerfile.account",
        "Dockerfile.market_data", 
        "Dockerfile.orders",
        "Dockerfile.risk",
        "Dockerfile.strategy",
        "Dockerfile.optimizer"
    ]
    
    updated_count = 0
    
    for dockerfile_name in service_dockerfiles:
        dockerfile_path = docker_dir / dockerfile_name
        if update_dockerfile(dockerfile_path, github_username):
            updated_count += 1
    
    print(f"\n完成! 更新了 {updated_count} 个 Dockerfile")
    print(f"基础镜像现在指向: ghcr.io/{github_username}/algo-trader/algo-trader-base:latest")

if __name__ == "__main__":
    main()