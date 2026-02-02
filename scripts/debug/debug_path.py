
import sys
import os

print("CWD:", os.getcwd())
print("sys.path:", sys.path)

try:
    import src
    print("src imported from:", src.__file__)
except ImportError as e:
    print("Failed to import src:", e)

try:
    import src.market_data
    print("src.market_data imported from:", src.market_data.__file__)
except ImportError as e:
    print("Failed to import src.market_data:", e)

try:
    from src.market_data import history_chunks
    print("history_chunks imported from:", history_chunks.__file__)
except ImportError as e:
    print("Failed to import history_chunks:", e)
