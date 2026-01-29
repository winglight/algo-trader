import redis
import time
import os
from urllib.parse import urlparse

redis_url = "redis://:jNrTO7gRcO6MN68LpR2IB51Sm@192.168.50.70:6379/0"

print(f"Testing connection to {redis_url}")

try:
    r = redis.from_url(redis_url)
    print("Ping...")
    print(r.ping())
    print("Connection successful.")
    
    print("Testing stability (10 pings)...")
    for i in range(10):
        start = time.time()
        r.ping()
        print(f"Ping {i+1}: {time.time() - start:.4f}s")
        time.sleep(0.5)
        
except Exception as e:
    print(f"Connection failed: {e}")
