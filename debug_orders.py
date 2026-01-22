import sys
from pathlib import Path
sys.path.append(str(Path.cwd()))

try:
    print("Importing src.orders.models...")
    from src.orders import models
    print("Import src.orders.models successful")

    print("Importing src.orders.repository...")
    from src.orders import repository
    print("Import src.orders.repository successful")

    print("Importing src.orders.service...")
    from src.orders import service
    print("Import src.orders.service successful")

    print("Importing src.orders.routes.orders...")
    from src.orders.routes import orders
    print("Import src.orders.routes.orders successful")

    print("Importing src.orders.routes.trade_logs...")
    from src.orders.routes import trade_logs
    print("Import src.orders.routes.trade_logs successful")

except RecursionError:
    print("RecursionError caught during import")
    import traceback
    traceback.print_exc()
except Exception as e:
    print(f"Other error: {e}")
    import traceback
    traceback.print_exc()
