import pytest
from decimal import Decimal
from datetime import datetime
from handler import execute_action, handle_webhook

@pytest.fixture
def sample_tenant_ctx():
    """Provides a standard tenant context for Shopee API simulation."""
    return {
        "access_token": "sp_at_998877665544",
        "shop_id": 550123,
        "shopee_signature": "hmac_sha256_placeholder"
    }

def test_calculate_br_net_margin_primary_flow(sample_tenant_ctx):
    """
    Requirement 1: Test primary margin calculation with specific sample payload.
    Verifies BRL marketplace fee logic, ads deduction, and profitability flags.
    """
    payload = {
        "order_sn": "231027ABC9876Z",
        "is_free_shipping_program": True,
        "fixed_fee_per_unit": 3.0,
        "item_list": [{
            "sku_id": "KIT-POWER-01",
            "components": ["BAT-01", "CHG-02"],
            "unit_cost": 42.5,
            "selling_price": 120.0,
            "quantity": 1
        }],
        "ads_spend_attributed": 15.4,
        "standard_commission_rate": 0.14
    }
    
    result = execute_action("calculate_br_net_margin", payload, sample_tenant_ctx)
    
    # Calculation Breakdown:
    # Commission: 120 * (0.14 + 0.06 FSS) = 24.00
    # Total Fees: 24.00 + 3.00 (fixed) = 27.00
    # Net per unit: 120 - 27 - 42.5 = 50.5
    # Net Profit: 50.5 - 15.4 (ads) = 35.1
    # Margin %: (35.1 / 120) * 100 = 29.25%
    # ROAS Breakeven: 120 / 50.5 = 2.376...
    
    assert result["order_sn"] == "231027ABC9876Z"
    assert result["currency"] == "BRL"
    assert result["net_profit"] == 35.1
    assert result["net_margin_pct"] == pytest.approx(29.25)
    assert result["is_profitable"] is True
    assert result["fee_breakdown"]["total_fees"] == 27.0
    assert result["roas_breakeven_target"] == pytest.approx(2.376237, rel=1e-5)
    
    sku_data = result["sku_analysis"][0]
    assert sku_data["sku_id"] == "KIT-POWER-01"
    assert sku_data["net_margin_unit"] == 50.5

def test_secondary_actions_kit_and_payout(sample_tenant_ctx):
    """
    Requirement 2: Test kit inventory mapping and payout reconciliation.
    Verifies component deduction aggregation and escrow discrepancy logic.
    """
    # Test Kit Stock Deduction
    kit_payload = {
        "order_sn": "KIT-SYNC-001",
        "item_list": [
            {"sku_id": "K1", "components": ["COMP-A", "COMP-B"], "quantity": 2},
            {"sku_id": "K2", "components": ["COMP-A", "COMP-C"], "quantity": 1}
        ]
    }
    kit_res = execute_action("sync_kit_stock_deduction", kit_payload, sample_tenant_ctx)
    assert kit_res["deductions"]["COMP-A"] == 3
    assert kit_res["deductions"]["COMP-B"] == 2
    assert kit_res["deductions"]["COMP-C"] == 1
    assert kit_res["sync_status"] == "pending_api_call"
    assert kit_res["integration_meta"]["shop_id"] == 550123

    # Test Payout Reconciliation (Discrepancy Case)
    payout_payload = {
        "order_sn": "PAY-999",
        "expected_payout": 150.00,
        "actual_payout": 140.00,
        "escrow_tax": 2.50
    }
    # Diff = 140 - 150 + 2.5 = -7.5
    audit_res = execute_action("audit_payout_reconciliation", payout_payload, {})
    assert audit_res["is_reconciled"] is False
    assert audit_res["discrepancy"] == -7.5
    assert "Discrepancy" in audit_res["audit_note"]

def test_handle_webhook_integration(sample_tenant_ctx):
    """
    Requirement 3: Test handle_webhook with realistic Shopee event.
    Verifies that ORDER_PAID triggers both margin and inventory logic.
    """
    webhook_payload = {
        "order_sn": "WH-ORDER-123",
        "item_list": [{
            "sku_id": "PROD-001",
            "selling_price": 50.0,
            "unit_cost": 10.0,
            "quantity": 1,
            "components": ["RAW-01"]
        }],
        "is_free_shipping_program": False,
        "standard_commission_rate": 0.14,
        "fixed_fee_per_unit": 3.0
    }
    
    response = handle_webhook("ORDER_PAID", webhook_payload, sample_tenant_ctx)
    
    assert response["handled"] is True
    assert response["event_type"] == "ORDER_PAID"
    assert "margin_audit" in response
    assert "inventory_sync" in response
    
    # Verify margin audit nested data
    # Fees: 50 * 0.14 = 7.0 + 3.0 = 10.0. Net: 50 - 10 - 10 = 30.0
    assert response["margin_audit"]["net_profit"] == 30.0
    assert response["alert_triggered"] is False
    
    # Verify inventory sync nested data
    assert response["inventory_sync"]["deductions"]["RAW-01"] == 1

def test_boundary_and_resilience_cases():
    """
    Requirement 4: Test boundary values, zero prices, and invalid inputs.
    Verifies commission caps and error handling.
    """
    # Test Shopee BR Commission Cap (R$ 100.00)
    # 14% of 1000 is 140, should be capped at 100
    cap_payload = {
        "item_list": [{"selling_price": 1000.0, "unit_cost": 200.0}],
        "standard_commission_rate": 0.14,
        "fixed_fee_per_unit": 0.0,
        "is_free_shipping_program": False
    }
    res_cap = execute_action("calculate_br_net_margin", cap_payload, {})
    assert res_cap["fee_breakdown"]["total_fees"] == 100.0
    
    # Test Zero Price (Division by Zero Resilience)
    zero_payload = {
        "item_list": [{"selling_price": 0, "unit_cost": 5.0}],
        "ads_spend_attributed": 0
    }
    res_zero = execute_action("calculate_br_net_margin", zero_payload, {})
    assert res_zero["net_margin_pct"] == 0
    assert res_zero["roas_breakeven_target"] == 0
    assert res_zero["is_profitable"] is False

    # Test Invalid Payload Type
    with pytest.raises(ValueError, match="Invalid payload"):
        execute_action("calculate_br_net_margin", ["not", "a", "dict"], {})

    # Test Unsupported Action
    res_unsupported = execute_action("invalid_action", {}, {})
    assert "error" in res_unsupported
    assert res_unsupported["action"] == "invalid_action"

def test_payout_reconciliation_precision():
    """Verifies that small floating point differences are handled by Decimal logic."""
    payload = {
        "expected_payout": 100.00,
        "actual_payout": 99.98,
        "escrow_tax": 0.01
    }
    # Diff = 99.98 - 100.00 + 0.01 = -0.01
    # is_reconciled = abs(-0.01) < 0.05 -> True
    res = execute_action("audit_payout_reconciliation", payload, {})
    assert res["is_reconciled"] is True
    assert res["discrepancy"] == -0.01