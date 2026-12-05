"""Deterministic reference data for the demonstration scenario.

The seed only creates *reference* data (markets, stores with time slots and
subsidy rates/capacities, merchant funding contracts).  Vouchers, accounts and
all lifecycle events are created through the HTTP API by the demo client so the
whole flow is observable over HTTP.
"""
from __future__ import annotations

from .engine import VoucherService


def seed_reference_data(svc: VoucherService) -> None:
    st = svc.state

    # ---- 乡镇市集 -----------------------------------------------------------
    if not st.find("markets", "id", "M-EAST"):
        svc.create_market({"id": "M-EAST", "name": "青溪镇东市", "locality": "青溪镇"})
    if not st.find("markets", "id", "M-WEST"):
        svc.create_market({"id": "M-WEST", "name": "青溪镇西市", "locality": "青溪镇"})
    if not st.find("markets", "id", "M-SOUTH"):
        svc.create_market({"id": "M-SOUTH", "name": "邻镇南集", "locality": "龙门镇"})

    # ---- 餐饮门店（当天餐饮份额） -------------------------------------------
    if not st.find("stores", "id", "ST-NOODLE"):
        svc.create_store({
            "id": "ST-NOODLE", "name": "东市一碗香面馆", "market_id": "M-EAST",
            "category": "dining", "local_zone": True,
            "slots": [{
                "id": "SL-DINE-E-1205", "date": "2026-12-05", "start": "11:30", "end": "13:30",
                "capacity": 30, "rates": {"dining": 20.0},
            }],
        })
    if not st.find("stores", "id", "ST-CANTEEN"):
        svc.create_store({
            "id": "ST-CANTEEN", "name": "西市惠民食堂", "market_id": "M-WEST",
            "category": "dining", "local_zone": True,
            "slots": [{
                "id": "SL-DINE-W-1205", "date": "2026-12-05", "start": "11:00", "end": "14:00",
                "capacity": 20, "rates": {"dining": 25.0},
            }],
        })
    # 费率 30 > 餐饮份额上限 25：用于演示费率超标不合规。
    if not st.find("stores", "id", "ST-LUXE"):
        svc.create_store({
            "id": "ST-LUXE", "name": "东市老字号酒楼", "market_id": "M-EAST",
            "category": "dining", "local_zone": True,
            "slots": [{
                "id": "SL-DINE-LUXE-1205", "date": "2026-12-05", "start": "12:00", "end": "15:00",
                "capacity": 10, "rates": {"dining": 30.0},
            }],
        })
    # 跨 locality 的餐饮/修补门店：用于地点约束演示（测试用）。
    if not st.find("stores", "id", "ST-OUT-OF-TOWN"):
        svc.create_store({
            "id": "ST-OUT-OF-TOWN", "name": "龙门镇流动修补摊", "market_id": "M-SOUTH",
            "category": "repair", "local_zone": False,
            "slots": [{
                "id": "SL-REP-SOUTH-1206", "date": "2026-12-06", "start": "09:00", "end": "11:00",
                "capacity": 5, "rates": {"local_repair": 40.0},
            }],
        })

    # ---- 当地修补门店（只限当地修补份额） -----------------------------------
    if not st.find("stores", "id", "ST-REPAIR-OLD"):
        svc.create_store({
            "id": "ST-REPAIR-OLD", "name": "西市老周修补铺", "market_id": "M-WEST",
            "category": "repair", "local_zone": True,
            "slots": [{
                "id": "SL-REP-OLD-1206", "date": "2026-12-06", "start": "09:00", "end": "11:00",
                "capacity": 8, "rates": {"local_repair": 70.0},
            }],
        })
    if not st.find("stores", "id", "ST-REPAIR-NEW"):
        svc.create_store({
            "id": "ST-REPAIR-NEW", "name": "东市李姐修补店", "market_id": "M-EAST",
            "category": "repair", "local_zone": True,
            "slots": [{
                "id": "SL-REP-NEW-1206", "date": "2026-12-06", "start": "08:00", "end": "10:00",
                "capacity": 6, "rates": {"local_repair": 85.0},
            }],
        })
    if not st.find("stores", "id", "ST-REPAIR-SHUT"):
        svc.create_store({
            "id": "ST-REPAIR-SHUT", "name": "南巷陈师傅修补（即将停业）", "market_id": "M-WEST",
            "category": "repair", "local_zone": True,
            "slots": [{
                "id": "SL-REP-SHUT-1207", "date": "2026-12-07", "start": "09:00", "end": "11:00",
                "capacity": 4, "rates": {"local_repair": 55.0},
            }],
        })
    if not st.find("stores", "id", "ST-REPAIR-WANG"):
        svc.create_store({
            "id": "ST-REPAIR-WANG", "name": "西市王记综合修补", "market_id": "M-WEST",
            "category": "repair", "local_zone": True,
            "slots": [{
                "id": "SL-REP-WANG-1207", "date": "2026-12-07", "start": "08:30", "end": "11:30",
                "capacity": 10, "rates": {"local_repair": 55.0},
            }],
        })

    # ---- 商户出资担保合同（按权益种类担保份额） -----------------------------
    if not st.find("contracts", "id", "C-FOOD"):
        svc.create_contract({
            "id": "C-FOOD", "merchant": "青溪东市餐饮商户联保合同",
            "market_id": "M-EAST", "guarantee_total": 120.0,
            "coverage": {"dining": 120.0},
            "note": "餐饮份额共同补助担保，按餐饮权益份额计",
        })
    if not st.find("contracts", "id", "C-REPAIR"):
        svc.create_contract({
            "id": "C-REPAIR", "merchant": "青溪镇修补行会出资合同",
            "market_id": "M-WEST", "guarantee_total": 300.0,
            "coverage": {"local_repair": 300.0},
            "note": "当地修补份额担保，按修补权益份额计",
        })
