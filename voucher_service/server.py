"""Cross-market voucher settlement HTTP service (Python stdlib only).

Run:
    python -m voucher_service.server --host 127.0.0.1 --port 8000 \
        --data-dir /workspace/data [--reset] [--no-seed]
"""
from __future__ import annotations

import argparse
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .engine import VoucherService
from .errors import ServiceError
from .rules import contract_summary, voucher_summary
from .seed import seed_reference_data
from .state import State

log = logging.getLogger("voucher_service")


def build_service(data_dir: str, reset: bool, seed: bool) -> VoucherService:
    state = State(data_dir)
    if reset:
        state.reset()
    svc = VoucherService(state)
    if seed and not state.data["markets"] and not state.data["contracts"]:
        seed_reference_data(svc)
        state.save()
    return svc


class Handler(BaseHTTPRequestHandler):
    server_version = "VoucherSettlement/1.0"
    svc: VoucherService = None  # type: ignore[assignment]

    def log_message(self, fmt, *args):  # quieter logs
        log.info("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------- plumbing
    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Service", "cross-market-voucher-settlement")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ServiceError("BAD_JSON", f"请求体不是合法 JSON: {exc}", 400)
        if not isinstance(data, dict):
            raise ServiceError("BAD_BODY", "请求体必须是 JSON 对象", 400)
        return data

    def _handle(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            body = self._read_body() if method in ("POST", "PUT", "PATCH") else {}
            result = self.route(method, path, body, parsed.query)
            if result is None:
                self._send_json(204, {})
            else:
                self._send_json(200, result)
        except ServiceError as exc:
            self._send_json(exc.http_status, exc.to_dict())
        except KeyError as exc:
            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": f"缺少资源: {exc}"}})
        except Exception as exc:  # noqa: BLE001 - surface as 500 with traceback on stderr
            log.exception("unhandled error")
            self._send_json(500, {"error": {"code": "INTERNAL", "message": str(exc)}})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    # --------------------------------------------------------------- routing
    def route(self, method: str, path: str, body: dict, query: str) -> dict:
        svc = self.svc
        parts = [p for p in path.split("/") if p]

        if path in ("/", "/index") and method == "GET":
            return {
                "service": "cross-market-voucher-settlement",
                "description": "乡镇跨场联名券共同补助结算：拆份 / 预约占容 / 确认消耗 / 停业迁移 / 重复调查更正 / 担保账与追回挂起 / 应收补贴垫款 / 移动工具箱调度",
                "endpoints": [
                    "GET  /health", "GET  /report", "GET  /state", "GET  /ledger",
                    "POST /accounts", "GET /accounts",
                    "POST /markets", "GET /markets",
                    "POST /stores", "GET /stores", "POST /stores/{sid}/close",
                    "POST /contracts", "GET /contracts", "GET /contracts/{cid}",
                    "POST /contracts/{cid}/funding",
                    "POST /vouchers", "GET /vouchers", "GET /vouchers/{vid}",
                    "POST /vouchers/{vid}/split", "POST /vouchers/{vid}/close",
                    "POST /reservations", "GET /reservations",
                    "POST /reservations/{rid}/confirm", "POST /reservations/{rid}/cancel",
                    "POST /reservations/{rid}/migrate",
                    "POST /receipts", "GET /receipts",
                    "POST /investigations", "GET /investigations",
                    "GET /payments", "POST /payments/{pid}/pay",
                    "GET /recoveries", "POST /recoveries/{rid}/recover",
                    "POST /mandates", "GET /mandates", "GET /mandates/{mid}",
                    "POST /mandates/{mid}/withdraw",
                    "POST /matches", "GET /matches", "GET /matches/{id}",
                    "# 应收补贴垫款（金额一律整数分；现金操作支持 biz_id 去重）",
                    "POST /lenders", "GET /lenders", "GET /lenders/{lid}",
                    "POST /lenders/{lid}/funding",
                    "POST /advances", "GET /advances", "GET /advances/{aid}",
                    "GET  /stores/{sid}/payment-orders",
                    "POST /payments/{pid}/receive",
                    "GET  /payments/{pid}/receipt", "GET /payment-receipts",
                    "POST /store-repayments", "GET /store-dues",
                    "# 移动工具箱调度（按营业日盘点；时段可用 toolbox_type 声明设备要求）",
                    "GET  /toolbox-days", "POST /toolbox-days",
                    "GET  /toolbox-days/{date}",
                    "POST /toolboxes", "GET /toolboxes?date=",
                    "POST /toolbox-travel-times", "POST /travel-times",
                    "GET  /travel-times?date=",
                    "POST /toolbox-borrows", "GET /toolbox-borrows?date=",
                    "POST /toolbox-borrows/{bid}/cancel",
                    "GET  /toolbox-schedule?date=YYYY-MM-DD&box_id=",
                    "GET  /toolbox-plan?date=   # /toolbox-schedule 别名",
                ],
                "demo": "bash scripts/run_demo.sh   # 重置数据并跑完整 HTTP 剧本",
                "tests": "bash scripts/run_tests.sh",
            }
        if path == "/health" and method == "GET":
            return {"status": "ok", "service": "cross-market-voucher-settlement",
                    "collections": {k: len(v) for k, v in svc.state.data.items()
                                    if isinstance(v, list)}}
        if path == "/report" and method == "GET":
            return svc.report()
        if path == "/state" and method == "GET":
            return svc.state.data

        if path == "/accounts" and method == "GET":
            return {"accounts": svc.state.data["accounts"]}
        if path == "/accounts" and method == "POST":
            return svc.create_account(body)
        if path == "/markets" and method == "GET":
            return {"markets": svc.state.data["markets"]}
        if path == "/markets" and method == "POST":
            return svc.create_market(body)
        if path == "/stores" and method == "GET":
            return {"stores": svc.state.data["stores"]}
        if path == "/stores" and method == "POST":
            return svc.create_store(body)
        if path == "/contracts" and method == "GET":
            return {"contracts": [contract_summary(svc.state, c) for c in svc.state.data["contracts"]]}
        if path == "/contracts" and method == "POST":
            return svc.create_contract(body)
        if path == "/vouchers" and method == "GET":
            return {"vouchers": [voucher_summary(svc.state, v) for v in svc.state.data["vouchers"]]}
        if path == "/vouchers" and method == "POST":
            return svc.issue_voucher(body)
        if path == "/reservations" and method == "GET":
            return {"reservations": svc.state.data["reservations"]}
        if path == "/reservations" and method == "POST":
            return svc.reserve(body)
        if path == "/receipts" and method == "GET":
            return {"receipts": svc.state.data["receipts"]}
        if path == "/receipts" and method == "POST":
            return svc.submit_receipt(body)
        if path == "/payments" and method == "GET":
            return {"payments": svc.state.data["payments"]}
        if path == "/recoveries" and method == "GET":
            return {"recoveries": svc.state.data["recoveries"]}
        if path == "/investigations" and method == "GET":
            return {"investigations": svc.state.data["investigations"]}
        if path == "/investigations" and method == "POST":
            return svc.investigate(body)
        if path == "/ledger" and method == "GET":
            return {"ledger": svc.state.data["ledger"]}
        if path == "/mandates" and method == "GET":
            return {"mandates": svc.state.data["mandates"]}
        if path == "/mandates" and method == "POST":
            return svc.create_mandate(body)
        if path == "/matches" and method == "GET":
            return {"matches": svc.state.data["matches"]}
        if path == "/matches" and method == "POST":
            return svc.run_match(body)

        # ---- 应收补贴垫款 ------------------------------------------------
        if path == "/lenders" and method == "GET":
            return svc.list_lenders()
        if path == "/lenders" and method == "POST":
            return svc.create_lender(body)
        if path == "/advances" and method == "GET":
            return svc.list_advances()
        if path == "/advances" and method == "POST":
            return svc.create_advance(body)
        if path == "/payment-receipts" and method == "GET":
            return svc.list_payment_receipts()
        if path == "/store-repayments" and method == "POST":
            return svc.create_store_repayment(body)
        if path == "/store-dues" and method == "GET":
            return svc.list_store_dues()

        # ---- 移动工具箱调度 ------------------------------------------------
        qs = parse_qs(query)

        def qparam(name: str) -> str | None:
            values = qs.get(name)
            return values[0] if values else None

        if path == "/toolbox-days" and method == "GET":
            return svc.list_toolbox_days()
        if path == "/toolbox-days" and method == "POST":
            return svc.register_toolbox_day(body)
        if path in ("/toolbox-schedule", "/toolbox-plan", "/toolbox-arrangements",
                    "/toolbox-timeline") and method == "GET":
            date = qparam("date")
            if not date:
                raise ServiceError("TOOLBOX_DATE_REQUIRED",
                                   "查询安排必须带 ?date=YYYY-MM-DD", 400)
            return svc.toolbox_schedule(date, box_id=qparam("box_id"))
        if path in ("/toolboxes", "/toolbox-inventory") and method == "GET":
            return svc.list_toolboxes(qparam("date"))
        if path in ("/toolboxes", "/toolbox-inventory") and method == "POST":
            return svc.register_toolbox(body)
        if path in ("/toolbox-travel-times", "/travel-times", "/toolbox-routes",
                    "/toolbox-travel") and method == "GET":
            return svc.list_travel_times(qparam("date"))
        if path in ("/toolbox-travel-times", "/travel-times", "/toolbox-routes",
                    "/toolbox-travel") and method == "POST":
            return svc.register_travel_times(body)
        if path in ("/toolbox-borrows", "/toolbox-loans") and method == "GET":
            return svc.list_toolbox_borrows(qparam("date"))
        if path in ("/toolbox-borrows", "/toolbox-loans") and method == "POST":
            return svc.register_toolbox_borrow(body)

        # /toolbox-borrows/{bid}/cancel, /toolbox-loans/{bid}/cancel and /toolbox-days/{date}
        if len(parts) == 3 and parts[0] in ("toolbox-borrows", "toolbox-loans") \
                and parts[2] == "cancel" and method == "POST":
            return svc.cancel_toolbox_borrow(parts[1])
        if len(parts) == 2 and parts[0] == "toolbox-days" and method == "GET":
            return svc.toolbox_day_detail(parts[1])

        # /stores/{sid}/close and /stores/{sid}/payment-orders
        if len(parts) == 3 and parts[0] == "stores" and parts[2] == "close" and method == "POST":
            return svc.close_store(parts[1], body)
        if len(parts) == 3 and parts[0] == "stores" and parts[2] == "payment-orders" and method == "GET":
            return svc.list_payment_orders(parts[1])
        # /lenders/{lid}/funding and /lenders/{lid}
        if len(parts) == 3 and parts[0] == "lenders" and parts[2] == "funding" and method == "POST":
            return svc.fund_lender(parts[1], body)
        if len(parts) == 2 and parts[0] == "lenders" and method == "GET":
            return svc.lender_summary(svc.state.get("lenders", parts[1]))
        # /advances/{aid}
        if len(parts) == 2 and parts[0] == "advances" and method == "GET":
            return svc.get_advance(parts[1])
        # /payments/{pid}/receive and /payments/{pid}/receipt
        if len(parts) == 3 and parts[0] == "payments" and parts[2] == "receive" and method == "POST":
            return svc.record_payment_receipt(parts[1], body)
        if len(parts) == 3 and parts[0] == "payments" and parts[2] == "receipt" and method == "GET":
            return svc.payment_receipt(parts[1])
        # /contracts/{cid}/funding
        if len(parts) == 3 and parts[0] == "contracts" and parts[2] == "funding" and method == "POST":
            return svc.add_funding(parts[1], body)
        # /contracts/{cid}
        if len(parts) == 2 and parts[0] == "contracts" and method == "GET":
            return contract_summary(svc.state, svc.state.get("contracts", parts[1]))
        # /vouchers/{vid}
        if len(parts) == 2 and parts[0] == "vouchers" and method == "GET":
            return voucher_summary(svc.state, svc.state.get("vouchers", parts[1]))
        # /vouchers/{vid}/split
        if len(parts) == 3 and parts[0] == "vouchers" and parts[2] == "split" and method == "POST":
            return svc.split_voucher(parts[1], body)
        # /vouchers/{vid}/close
        if len(parts) == 3 and parts[0] == "vouchers" and parts[2] == "close" and method == "POST":
            return svc.close_voucher(parts[1], body)
        # /reservations/{rid}/confirm | cancel | migrate
        if len(parts) == 3 and parts[0] == "reservations":
            rid, action = parts[1], parts[2]
            if action == "confirm" and method == "POST":
                return svc.confirm_reservation(rid, body)
            if action == "cancel" and method == "POST":
                return svc.cancel_reservation(rid)
            if action == "migrate" and method == "POST":
                return svc.migrate_reservation(rid, body)
        # /payments/{pid}/pay
        if len(parts) == 3 and parts[0] == "payments" and parts[2] == "pay" and method == "POST":
            return svc.pay_payment(parts[1])
        # /recoveries/{rid}/recover
        if len(parts) == 3 and parts[0] == "recoveries" and parts[2] == "recover" and method == "POST":
            return svc.recover(parts[1], body)
        # /mandates/{mid} and /mandates/{mid}/withdraw
        if len(parts) == 2 and parts[0] == "mandates" and method == "GET":
            return svc.state.get("mandates", parts[1])
        if len(parts) == 3 and parts[0] == "mandates" and parts[2] == "withdraw" and method == "POST":
            return svc.withdraw_mandate(parts[1])
        # /matches/{id}
        if len(parts) == 2 and parts[0] == "matches" and method == "GET":
            return svc.state.get("matches", parts[1])

        raise ServiceError("ROUTE_NOT_FOUND", f"没有这样的接口: {method} {path}", 404)


def make_server(host: str, port: int, svc: VoucherService) -> ThreadingHTTPServer:
    Handler.svc = svc
    httpd = ThreadingHTTPServer((host, port), Handler)
    return httpd


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="跨场联名券共同补助结算 HTTP 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--data-dir", default="/workspace/data")
    parser.add_argument("--reset", action="store_true", help="启动前清空状态")
    parser.add_argument("--no-seed", action="store_true", help="不写入参考数据")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    svc = build_service(args.data_dir, args.reset, not args.no_seed)
    httpd = make_server(args.host, args.port, svc)
    print(f"Voucher settlement API listening on http://{args.host}:{args.port}")
    print(f"  data dir: {args.data_dir}  (state.json)")
    print("  endpoints: GET /health  GET /report  POST /vouchers ...")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
