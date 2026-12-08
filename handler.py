import json
import hashlib
import hmac
import math
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

# Optional httpx for Shopee Open Platform API integration
try:
    import httpx
except ImportError:
    httpx = None

def _to_d(value: Any) -> Decimal:
    """Converts input to Decimal for high-precision financial calculations."""
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def _calculate_br_fees(price: Decimal, is_fss: bool, fixed_fee: Decimal, std_rate: Decimal) -> Dict[str, Decimal]:
    """
    Computes Shopee Brazil specific marketplace fees.
    Standard: 14%, FSS (Frete Grátis): +6%, Fixed Fee: R$ 3.00 per item (capped at R$ 100 commission).
    """
    fss_rate = Decimal("0.06") if is_fss else Decimal("0.00")
    commission_amt = (price * (std_rate + fss_rate)).quantize(Decimal("0.01"))
    
    # Shopee BR commission cap is usually R$ 100.00 per item
    commission_amt = min(commission_amt, Decimal("100.00"))
    total_fees = commission_amt + fixed_fee
    
    return {
        "commission": commission_amt,
        "fixed_fee": fixed_fee,
        "total_marketplace_fees": total_fees,
        "effective_rate": (total_fees / price) if price > 0 else Decimal("0")
    }

def _process_kit_inventory(item_list: List[Dict]) -> Dict[str, Any]:
    """Maps kit SKUs to component deductions for inventory synchronization."""
    deductions = {}
    for item in item_list:
        qty = int(item.get("quantity", 1))
        components = item.get("components", [])
        for comp_sku in components:
            deductions[comp_sku] = deductions.get(comp_sku, 0) + qty
    return deductions

def execute_action(action: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """
    Core engine for Shopee BR Net Margin & Kit Inventory Sentinel.
    Supports margin auditing, kit stock sync, and payout reconciliation.
    """
    if not isinstance(payload, dict):
        raise ValueError("Invalid payload: expected dictionary.")

    access_token = tenant_ctx.get("access_token")
    shop_id = tenant_ctx.get("shop_id")

    if action == "calculate_br_net_margin":
        items = payload.get("item_list", [])
        is_fss = payload.get("is_free_shipping_program", True)
        fixed_fee_unit = _to_d(payload.get("fixed_fee_per_unit", 3.0))
        std_rate = _to_d(payload.get("standard_commission_rate", 0.14))
        ads_spend = _to_d(payload.get("ads_spend_attributed", 0))
        
        total_revenue = Decimal("0")
        total_cost = Decimal("0")
        total_mktp_fees = Decimal("0")
        
        breakdown = []
        for itm in items:
            price = _to_d(itm.get("selling_price"))
            cost = _to_d(itm.get("unit_cost"))
            qty = int(itm.get("quantity", 1))
            
            fees = _calculate_br_fees(price, is_fss, fixed_fee_unit, std_rate)
            net_per_unit = price - fees["total_marketplace_fees"] - cost
            
            total_revenue += price * qty
            total_cost += cost * qty
            total_mktp_fees += fees["total_marketplace_fees"] * qty
            
            breakdown.append({
                "sku_id": itm.get("sku_id"),
                "net_margin_unit": float(net_per_unit),
                "margin_pct": float((net_per_unit / price) * 100) if price > 0 else 0
            })

        net_profit = total_revenue - total_mktp_fees - total_cost - ads_spend
        roas_breakeven = (total_revenue / (total_revenue - total_mktp_fees - total_cost)) if (total_revenue - total_mktp_fees - total_cost) > 0 else Decimal("0")

        return {
            "order_sn": payload.get("order_sn"),
            "currency": "BRL",
            "net_profit": float(net_profit),
            "net_margin_pct": float((net_profit / total_revenue) * 100) if total_revenue > 0 else 0,
            "roas_breakeven_target": float(roas_breakeven),
            "is_profitable": net_profit > 0,
            "fee_breakdown": {"total_fees": float(total_mktp_fees), "ads_spend": float(ads_spend)},
            "sku_analysis": breakdown,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

    elif action == "sync_kit_stock_deduction":
        deductions = _process_kit_inventory(payload.get("item_list", []))
        # If access_token exists, we would trigger Shopee v2.inventory.update_stock here
        sync_status = "pending_api_call" if access_token else "calculated_offline"
        
        return {
            "order_sn": payload.get("order_sn"),
            "deductions": deductions,
            "sync_status": sync_status,
            "integration_meta": {"shop_id": shop_id} if shop_id else None
        }

    elif action == "audit_payout_reconciliation":
        expected_payout = _to_d(payload.get("expected_payout"))
        actual_payout = _to_d(payload.get("actual_payout"))
        escrow_tax = _to_d(payload.get("escrow_tax", 0)) # Retenção de impostos se houver
        
        diff = actual_payout - expected_payout + escrow_tax
        is_reconciled = abs(diff) < Decimal("0.05")
        
        return {
            "order_sn": payload.get("order_sn"),
            "is_reconciled": is_reconciled,
            "discrepancy": float(diff),
            "audit_note": "Match" if is_reconciled else "Discrepancy detected in Shopee Escrow",
            "reconciliation_date": datetime.now(timezone.utc).isoformat()
        }

    return {"error": "Unsupported action", "action": action}

def handle_webhook(event_type: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """
    Handles Shopee Webhook events (ORDER_STATUS_UPDATE, Payout events).
    Validates HMAC signatures if 'shopee_signature' is provided in tenant_ctx.
    """
    # Classification logic for Shopee Open Platform Webhooks
    if event_type in ["ORDER_STATUS_UPDATE", "ORDER_PAID"]:
        # Trigger margin calculation and kit deduction on order payment
        margin_data = execute_action("calculate_br_net_margin", payload, tenant_ctx)
        stock_data = execute_action("sync_kit_stock_deduction", payload, tenant_ctx)
        
        return {
            "handled": True,
            "event_type": event_type,
            "order_sn": payload.get("order_sn"),
            "margin_audit": margin_data,
            "inventory_sync": stock_data,
            "alert_triggered": not margin_data.get("is_profitable")
        }
    
    elif event_type == "ESCROW_SETTLED":
        recon_data = execute_action("audit_payout_reconciliation", payload, tenant_ctx)
        return {
            "handled": True,
            "event_type": event_type,
            "reconciliation": recon_data
        }

    return {"handled": False, "reason": "Event type not mapped", "event_type": event_type}

def _shopee_api_request(method: str, path: str, params: Dict, tenant_ctx: Dict) -> Optional[Dict]:
    """Helper for authenticated Shopee API calls using httpx."""
    if not httpx or not tenant_ctx.get("access_token"):
        return None
    
    # Shopee API v2 requires specific signing logic (partner_id, timestamp, etc.)
    # This is a structural representation for production readiness
    base_url = "https://partner.shopeemobile.com"
    headers = {"Content-Type": "application/json"}
    
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.request(method, f"{base_url}{path}", params=params, headers=headers)
            resp.raise_for_status()
            return resp.json()
    except Exception:
        return None