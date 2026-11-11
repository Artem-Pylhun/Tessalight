"""Standard-library stdio JSON-RPC 2.0 dispatch and message framing helper for MCP."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import sys
from typing import Any, Callable, TextIO

JSONRPC_VERSION = "2.0"

# Standard JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


@dataclass(frozen=True, slots=True)
class MCPToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]


@dataclass(frozen=True, slots=True)
class MCPResourceDefinition:
    uri: str
    name: str
    description: str
    mime_type: str
    handler: Callable[[str], Any]


@dataclass(frozen=True, slots=True)
class MCPResourceTemplateDefinition:
    uri_template: str
    prefix: str
    name: str
    description: str
    mime_type: str
    handler: Callable[[str, str], Any]


@dataclass(frozen=True, slots=True)
class MCPPromptDefinition:
    name: str
    description: str
    arguments: list[dict[str, Any]]
    handler: Callable[[dict[str, Any]], str | list[dict[str, Any]]]


class JSONRPCServer:
    """Lightweight stdio JSON-RPC 2.0 MCP server runner."""

    def __init__(
        self,
        server_name: str,
        server_version: str = "0.1.0",
        protocol_version: str = "2024-11-05",
    ) -> None:
        self.server_name = server_name
        self.server_version = server_version
        self.protocol_version = protocol_version
        self._tools: dict[str, MCPToolDefinition] = {}
        self._resources: dict[str, MCPResourceDefinition] = {}
        self._resource_templates: list[MCPResourceTemplateDefinition] = []
        self._prompts: dict[str, MCPPromptDefinition] = {}

    def register_tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[[dict[str, Any]], Any],
    ) -> None:
        self._tools[name] = MCPToolDefinition(
            name=name,
            description=description,
            input_schema=input_schema,
            handler=handler,
        )

    def register_resource(
        self,
        uri: str,
        name: str,
        description: str,
        handler: Callable[[str], Any],
        mime_type: str = "text/markdown",
    ) -> None:
        self._resources[uri] = MCPResourceDefinition(
            uri=uri,
            name=name,
            description=description,
            mime_type=mime_type,
            handler=handler,
        )

    def register_resource_template(
        self,
        uri_template: str,
        prefix: str,
        name: str,
        description: str,
        handler: Callable[[str, str], Any],
        mime_type: str = "text/markdown",
    ) -> None:
        self._resource_templates.append(
            MCPResourceTemplateDefinition(
                uri_template=uri_template,
                prefix=prefix,
                name=name,
                description=description,
                mime_type=mime_type,
                handler=handler,
            )
        )

    def register_prompt(
        self,
        name: str,
        description: str,
        arguments: list[dict[str, Any]],
        handler: Callable[[dict[str, Any]], str | list[dict[str, Any]]],
    ) -> None:
        self._prompts[name] = MCPPromptDefinition(
            name=name,
            description=description,
            arguments=arguments,
            handler=handler,
        )

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 message dict and return response dict (or None for notifications)."""
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}

        # Notification without id
        if "id" not in message:
            # notifications/initialized or other client notifications require no response
            return None

        if not isinstance(method, str):
            return self._make_error(msg_id, INVALID_REQUEST, "Missing or invalid 'method'")

        if method == "initialize":
            return self._make_result(
                msg_id,
                {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {
                        "tools": {},
                        "resources": {},
                        "prompts": {},
                    },
                    "serverInfo": {
                        "name": self.server_name,
                        "version": self.server_version,
                    },
                },
            )

        if method == "ping":
            return self._make_result(msg_id, {})

        if method == "resources/list":
            resources_list = [
                {
                    "uri": r.uri,
                    "name": r.name,
                    "description": r.description,
                    "mimeType": r.mime_type,
                }
                for r in self._resources.values()
            ]
            templates_list = [
                {
                    "uriTemplate": rt.uri_template,
                    "name": rt.name,
                    "description": rt.description,
                    "mimeType": rt.mime_type,
                }
                for rt in self._resource_templates
            ]
            return self._make_result(
                msg_id,
                {"resources": resources_list, "resourceTemplates": templates_list},
            )

        if method == "resources/read":
            uri = str(params.get("uri") or "").strip()
            if not uri:
                return self._make_error(msg_id, INVALID_PARAMS, "Missing 'uri' parameter.")
            if uri in self._resources:
                res_def = self._resources[uri]
                try:
                    raw_val = res_def.handler(uri)
                    text_val = (
                        json.dumps(raw_val, ensure_ascii=False, indent=2, default=str)
                        if isinstance(raw_val, (dict, list))
                        else str(raw_val)
                    )
                    return self._make_result(
                        msg_id,
                        {
                            "contents": [
                                {
                                    "uri": uri,
                                    "mimeType": res_def.mime_type,
                                    "text": text_val,
                                }
                            ]
                        },
                    )
                except Exception as exc:
                    return self._make_error(msg_id, INTERNAL_ERROR, f"Resource read failed: {exc}")

            for tmpl in self._resource_templates:
                if uri.startswith(tmpl.prefix):
                    param_val = uri[len(tmpl.prefix) :]
                    try:
                        raw_val = tmpl.handler(uri, param_val)
                        text_val = (
                            json.dumps(raw_val, ensure_ascii=False, indent=2, default=str)
                            if isinstance(raw_val, (dict, list))
                            else str(raw_val)
                        )
                        return self._make_result(
                            msg_id,
                            {
                                "contents": [
                                    {
                                        "uri": uri,
                                        "mimeType": tmpl.mime_type,
                                        "text": text_val,
                                    }
                                ]
                            },
                        )
                    except Exception as exc:
                        return self._make_error(msg_id, INTERNAL_ERROR, f"Resource read failed: {exc}")

            return self._make_error(msg_id, INVALID_PARAMS, f"Resource {uri!r} not found.")

        if method == "prompts/list":
            prompts_list = [
                {
                    "name": p.name,
                    "description": p.description,
                    "arguments": p.arguments,
                }
                for p in self._prompts.values()
            ]
            return self._make_result(msg_id, {"prompts": prompts_list})

        if method == "prompts/get":
            prompt_name = str(params.get("name") or "").strip()
            prompt_args = params.get("arguments") or {}
            if prompt_name not in self._prompts:
                return self._make_error(msg_id, INVALID_PARAMS, f"Prompt {prompt_name!r} not found.")
            p_def = self._prompts[prompt_name]
            try:
                rendered = p_def.handler(prompt_args)
                if isinstance(rendered, list):
                    messages = rendered
                else:
                    messages = [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": str(rendered)},
                        }
                    ]
                return self._make_result(
                    msg_id,
                    {"description": p_def.description, "messages": messages},
                )
            except Exception as exc:
                return self._make_error(msg_id, INTERNAL_ERROR, f"Prompt render failed: {exc}")

        if method == "tools/list":
            tools_list = [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.input_schema,
                }
                for t in self._tools.values()
            ]
            return self._make_result(msg_id, {"tools": tools_list})

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(tool_name, str) or tool_name not in self._tools:
                return self._make_result(
                    msg_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": f"Tool {tool_name!r} not found.",
                            }
                        ],
                        "isError": True,
                    },
                )

            tool = self._tools[tool_name]
            try:
                result_data = tool.handler(arguments)
                text_content = (
                    json.dumps(result_data, ensure_ascii=False, indent=2, default=str)
                    if isinstance(result_data, (dict, list))
                    else str(result_data)
                )
                return self._make_result(
                    msg_id,
                    {
                        "content": [{"type": "text", "text": text_content}],
                        "isError": False,
                    },
                )
            except Exception as exc:
                return self._make_result(
                    msg_id,
                    {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                )

        return self._make_error(msg_id, METHOD_NOT_FOUND, f"Method {method!r} not supported.")

    def _make_result(self, msg_id: Any, result: Any) -> dict[str, Any]:
        return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "result": result}

    def _make_error(self, msg_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": JSONRPC_VERSION,
            "id": msg_id,
            "error": {"code": code, "message": message},
        }

    def run_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Run stdio loop until EOF."""
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout

        while True:
            line = in_stream.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue

            # Support Content-Length framing (LSP style) or plain NDJSON
            if stripped.lower().startswith("content-length:"):
                try:
                    length = int(stripped.split(":", 1)[1].strip())
                    # Consume following blank line if present
                    blank = in_stream.readline()
                    while blank.strip() != "":
                        blank = in_stream.readline()
                    raw_body = in_stream.read(length)
                    data = json.loads(raw_body)
                except Exception as exc:
                    err_resp = self._make_error(None, PARSE_ERROR, f"Parse error: {exc}")
                    out_stream.write(json.dumps(err_resp) + "\n")
                    out_stream.flush()
                    continue
            else:
                try:
                    data = json.loads(stripped)
                except Exception as exc:
                    err_resp = self._make_error(None, PARSE_ERROR, f"Parse error: {exc}")
                    out_stream.write(json.dumps(err_resp) + "\n")
                    out_stream.flush()
                    continue

            response = self.handle_request(data)
            if response is not None:
                out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
                out_stream.flush()
