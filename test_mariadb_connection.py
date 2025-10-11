#!/usr/bin/env python3
"""
测试 MariaDB 连接的脚本
"""
import asyncio
import os
from dotenv import load_dotenv
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings

async def test_mariadb_connection():
    """测试 MariaDB 连接"""
    # 加载环境变量
    load_dotenv()
    
    # 获取 MariaDB URL
    mariadb_url = os.getenv('MARIADB_URL')
    print(f"使用 MariaDB URL: {mariadb_url}")
    
    try:
        # 创建数据库设置对象
        settings = DatabaseSettings(dsn=mariadb_url)
        
        # 创建异步引擎
        engine = create_async_engine(settings)
        print("✅ 成功创建 SQLAlchemy 异步引擎")
        
        # 测试连接
        session_factory = engine.session_factory()
        async with session_factory() as session:
            result = await session.execute("SELECT 1 as test")
            row = await result.fetchone()
            print(f"✅ 数据库连接测试成功，查询结果: {row}")
            
        print("✅ MariaDB 连接测试完成")
        
    except Exception as e:
        print(f"❌ MariaDB 连接测试失败: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_mariadb_connection())