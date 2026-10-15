
import sys
import os
sys.path.insert(0, os.getcwd())


from datetime import date
from ati_shared_sdk.common.broker.contract_builder import ContractParams
from ati_shared_sdk.common.broker.instrument_factory import BrokerContractFactory

def test_contract_resolution():
    factory = BrokerContractFactory()
    
    # Test case: Jan 31, 2025
    ref_date = date(2025, 1, 31)
    params = ContractParams(
        symbol="MNQ",
        sec_type="FUT",
        metadata={"reference_date": ref_date.isoformat()}
    )
    
    result = factory.build(params)
    print(f"Reference Date: {ref_date}")
    print(f"Resolved Contract: {result.contract}")
    print(f"Expiry: {result.contract.lastTradeDateOrContractMonth}")

    # Test case: March 20, 2025 (Before expiry)
    ref_date = date(2025, 3, 20)
    params = ContractParams(
        symbol="MNQ",
        sec_type="FUT",
        metadata={"reference_date": ref_date.isoformat()}
    )
    result = factory.build(params)
    print(f"Reference Date: {ref_date}")
    print(f"Expiry: {result.contract.lastTradeDateOrContractMonth}")

    # Test case: March 22, 2025 (After expiry)
    ref_date = date(2025, 3, 22)
    params = ContractParams(
        symbol="MNQ",
        sec_type="FUT",
        metadata={"reference_date": ref_date.isoformat()}
    )
    result = factory.build(params)
    print(f"Reference Date: {ref_date}")
    print(f"Expiry: {result.contract.lastTradeDateOrContractMonth}")

if __name__ == "__main__":
    test_contract_resolution()
