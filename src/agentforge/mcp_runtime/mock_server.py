"""Offline MCP provider with deterministic state and receipts for every resource category."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from agentforge.contracts.external import external_digest
from agentforge.mcp_runtime.protocol import TOOLS, McpOperationError, validate_arguments

_DOC = {
    "doc_id": "orders-policy", "title": "Order policy", "source_type": "wiki",
    "doc_status": "published", "doc_version": "v1", "updated_at": "2022-01-01T00:00:00Z",
    "acl_scope": "team:demo", "external_url": "https://mock.invalid/docs/orders-policy",
    "snippet": "An offline fixture for request validation.",
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


class MockProvider:
    def call(self, state: dict, tool: str, args: dict) -> dict:
        ref = args["resource_ref"]
        params = ref.get("params", {})
        key = f"{ref['environment']}:{ref['physical_target_key']}"
        resource = state.setdefault("resources", {}).setdefault(key, {
            "version": 1, "values": {}, "plans": {}, "receipts": {}, "statuses": {},
            "rollbacks": {}, "publications": {},
        })
        resource.setdefault("statuses", {})
        version = f"v{resource['version']}"
        if params.get("acl_denied") == "true" and tool in {"af_kb_search", "af_kb_fetch", "af_publish"}:
            raise McpOperationError("ERR_ACL_DENIED", "Resource ACL rejected the request")
        if tool == "af_kb_search":
            return {"items": [
                _DOC,
                {**_DOC, "doc_id": "draft", "doc_status": "draft"},
                {**_DOC, "doc_id": "deprecated", "doc_status": "deprecated"},
            ]}
        if tool == "af_kb_fetch":
            doc_id = args.get("doc_id")
            if doc_id == "large":
                body = "Bearer sk-proj-mocksecret1234567890 " + ("x" * 70_000)
                return {**_DOC, "doc_id": "large", "title": "Large doc", "markdown_content": body}
            if doc_id not in {None, "orders-policy", "draft", "deprecated"} or (
                args.get("doc_url") and args["doc_url"] != _DOC["external_url"]
            ):
                raise McpOperationError("ERR_NOT_FOUND", "Document not found")
            status = doc_id if doc_id in {"draft", "deprecated"} else "published"
            return {**_DOC, "doc_id": doc_id or "orders-policy", "doc_status": status,
                    "markdown_content": "Fixture document."}
        if tool == "af_translate":
            return {"translated_text": f"[{args['target_language']}] {args['text']}"}
        if tool == "af_inspect":
            return {"current_version": version, "observed_at": _now(), "state_summary": {
                "acl_scope": params.get("acl_scope", "team:demo"),
                "max_data_classification": params.get("max_data_classification", "internal"),
                "values": resource["values"],
            }}
        if tool == "af_plan":
            changes = args["change_spec"]["changes"]
            digest = external_digest([key, version, changes])
            reversible = params.get("reversible", "true").lower() != "false"
            blocker = params.get("static_blocker", "false").lower() == "true"
            empty_diff = params.get("empty_diff", "false").lower() == "true"
            risk = params.get("risk_level", "low")
            resource["plans"][digest] = {
                "changes": changes, "expected_version": version, "before": dict(resource["values"]),
            }
            return {
                "plan_id": digest, "plan_hash": digest, "expected_version": version, "risk_level": risk,
                "reversible": reversible, "snapshot_ref": digest if reversible else None,
                "static_checks": [{
                    "rule_id": "MOCK_CONTRACT", "passed": not blocker, "severity": "blocker",
                    "message": "Blocked by mock static policy" if blocker else "",
                }],
                "diff_items": [] if empty_diff else [
                    {"target_object": item["target_object"], "action": item["operation"],
                     "before": resource["values"].get(item["target_object"]), "after": item["payload"]}
                    for item in changes
                ],
            }
        if tool == "af_apply":
            return self._apply(resource, args, version, params)
        if tool == "af_get_apply_status":
            if status_row := resource["statuses"].get(args["idempotency_key"]):
                return status_row
            receipt = resource["receipts"].get(args["idempotency_key"])
            return {"status": "applied", "receipt": {"ok": True, **receipt}} if receipt else {"status": "not_found"}
        if tool == "af_rollback":
            idem = args["idempotency_key"]
            if idem in resource["rollbacks"]:
                return resource["rollbacks"][idem]
            if version != args["expected_current_version"]:
                raise McpOperationError("ERR_VERSION_CONFLICT", "Unexpected version for rollback")
            resource["values"] = dict(resource["plans"][args["snapshot_id"]]["before"])
            resource["version"] += 1
            receipt = {"rolled_back": True, "after_version": f"v{resource['version']}"}
            resource["rollbacks"][idem] = receipt
            return receipt
        if tool in {"af_acquire_lease", "af_release_lease"}:
            return self._lease(resource, tool, args)
        if tool == "af_publish":
            if params.get("publish_fail") == "true":
                raise McpOperationError("ERR_UPSTREAM_TIMEOUT", "Simulated publish failure", retryable=True)
            return self._publish(resource, args)
        raise McpOperationError("ERR_INVALID_PARAMS", "Unknown operation")

    @staticmethod
    def _apply(resource: dict, args: dict, version: str, params: dict) -> dict:
        idem = args["idempotency_key"]
        if idem in resource["receipts"]:
            return resource["receipts"][idem]
        plan = resource["plans"][args["plan_id"]]
        if args["expected_version"] != version or plan["expected_version"] != version:
            raise McpOperationError("ERR_VERSION_CONFLICT", "Unexpected version for apply")
        mode = params.get("apply_mode", "")
        if mode == "unknown_apply":
            resource["statuses"][idem] = {"status": "unknown"}
            raise McpOperationError("ERR_UPSTREAM_TIMEOUT", "Simulated unknown apply outcome", retryable=True)
        if mode == "partial_apply":
            resource["version"] += 1
            resource["statuses"][idem] = {"status": "partially_applied", "observed_version": f"v{resource['version']}"}
            raise McpOperationError("ERR_UPSTREAM_TIMEOUT", "Simulated partial apply", retryable=True)
        if args["mode"] == "ticket_submit":
            ticket = f"MOCK-{idem[:12]}"
            receipt = {"apply_status": "ticket_created", "ticket_id": ticket,
                       "ticket_url": f"https://mock.invalid/tickets/{ticket}",
                       "ticket_status": args.get("ticket_state", "ready")}
        else:
            lease = resource.get("lease")
            if lease and lease["expires_at"] > _now() and args.get("metadata", {}).get("lease_token") != lease["lease_token"]:
                raise McpOperationError("ERR_LEASE_CONFLICT", "Missing active lease")
            for change in plan["changes"]:
                if change["operation"] in {"delete", "revoke"}:
                    resource["values"].pop(change["target_object"], None)
                else:
                    resource["values"][change["target_object"]] = change["payload"]
            resource["version"] += 1
            receipt = {"apply_status": "applied", "snapshot_id": args["plan_id"],
                       "after_version": f"v{resource['version']}"}
        resource["receipts"][idem] = receipt
        if mode == "crash_after_apply":
            raise McpOperationError("ERR_UPSTREAM_TIMEOUT", "Simulated crash after commit", retryable=True)
        return receipt

    @staticmethod
    def _lease(resource: dict, tool: str, args: dict) -> dict:
        lease = resource.get("lease")
        owner = args["owner_id"]
        if lease and lease["expires_at"] > _now() and lease["owner"] != owner:
            raise McpOperationError("ERR_LEASE_CONFLICT", "Test environment already leased")
        token = external_digest([args["physical_target_key"], owner])
        expiry = (datetime.now(UTC) + timedelta(seconds=args["ttl_sec"])).isoformat()
        if tool == "af_acquire_lease":
            resource["lease"] = {"owner": owner, "lease_token": token, "expires_at": expiry}
        elif args["lease_token"] != token:
            raise McpOperationError("ERR_LEASE_CONFLICT", "Lease token does not match")
        else:
            resource.pop("lease", None)
        return {"lease_token": token, "expires_at": expiry}

    @staticmethod
    def _publish(resource: dict, args: dict) -> dict:
        key = args["artifact_key"]
        prior = resource["publications"].get(key)
        version = args["expected_pub_version"]
        digest = external_digest(args["markdown_content"])
        if prior and (prior["pub_version"] > version or prior["pub_version"] == version and prior["digest"] != digest):
            raise McpOperationError("ERR_VERSION_CONFLICT", "Publication version was superseded")
        identity = external_digest(key)[:24]
        if args.get("existing_external_id") not in {None, identity}:
            raise McpOperationError("ERR_IDEMPOTENCY_CONFLICT", "External ID does not match the artifact key")
        resource["publications"][key] = {"pub_version": version, "digest": digest, "external_id": identity}
        return {"external_id": identity, "external_url": f"https://mock.invalid/docs/{identity}", "pub_version": version}


async def serve(db: Path, *, delay_tool: str | None = None, delay: float = 0) -> None:
    server = Server("agentforge-offline-mock")
    mock = MockProvider()
    with closing(sqlite3.connect(db, timeout=20)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS fixture (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO fixture VALUES(1,'{}')")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, inputSchema=models[0].model_json_schema()) for name, models in TOOLS.items()]

    @server.call_tool()
    async def call_tool(name, arguments):
        try:
            args = validate_arguments(name, arguments)
            with closing(sqlite3.connect(db, timeout=20)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                state = json.loads(conn.execute("SELECT data FROM fixture WHERE id=1").fetchone()[0])
                try:
                    result = {"ok": True, **mock.call(state, name, args)}
                except (McpOperationError, ValueError, KeyError) as exc:
                    result = {"ok": False, "error_code": getattr(exc, "code", "ERR_INVALID_PARAMS"),
                              "message": str(exc), "retryable": False, "details": {}}
                finally:
                    conn.execute("UPDATE fixture SET data=? WHERE id=1", (json.dumps(state),))
            if delay_tool == name:
                await asyncio.sleep(delay)
        except (McpOperationError, ValueError, KeyError) as exc:
            result = {"ok": False, "error_code": getattr(exc, "code", "ERR_INVALID_PARAMS"),
                      "message": str(exc), "retryable": False, "details": {}}
        return types.CallToolResult(
            isError=not result["ok"], structuredContent=result,
            content=[types.TextContent(type="text", text=json.dumps(result))],
        )

    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--delay-tool", choices=TOOLS)
    parser.add_argument("--delay", type=float, default=0)
    args = parser.parse_args()
    asyncio.run(serve(args.state, delay_tool=args.delay_tool, delay=args.delay))


if __name__ == "__main__":
    main()
