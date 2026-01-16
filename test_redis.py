import asyncio
import redis.asyncio as redis
import os

async def main():
    # Use the URL from .env
    url = "redis://:jNrTO7gRcO6MN68LpR2IB51Sm@192.168.50.70:6379/0"
    print(f"Connecting to {url}...")
    try:
        r = redis.from_url(url)
        print("Client created, attempting ping...")
        await r.ping()
        print("Successfully connected and pinged!")
        await r.close()
    except Exception as e:
        print(f"Connection failed: {e}")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"Main execution failed: {e}")
