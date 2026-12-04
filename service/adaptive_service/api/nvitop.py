from __future__ import annotations

import html
import json
import re

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from ..collector.nvitop import is_local
from .common import find_node, latest_snapshot

router = APIRouter(tags=["nvitop"])

_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_NO_STORE = {"Cache-Control": "no-store"}
_LOCAL_REFRESH_REQUIRED = "本机 GPU 不自动采样；请使用 ?refresh=1 按需读取。"


def _node(request: Request, alias: str) -> dict:
    node = find_node(latest_snapshot(request), alias)
    if node is None:
        raise HTTPException(status_code=404, detail=f"unknown node: {alias}")
    node_alias = str(node.get("alias") or "")
    if not _ALIAS_PATTERN.fullmatch(node_alias):
        raise HTTPException(status_code=400, detail=f"invalid node alias: {node_alias}")
    if node.get("reachable") is False or node.get("stale"):
        raise HTTPException(status_code=502, detail=f"node is unreachable: {node_alias}")
    return node


@router.get("/nodes/{alias}/nvitop")
async def node_nvitop(
    alias: str,
    request: Request,
    retry: bool = Query(default=False),
    refresh: bool = Query(default=False),
) -> JSONResponse:
    node = _node(request, alias)
    node_alias = str(node["alias"])
    manager = request.app.state.nvitop
    if is_local(node):
        if not refresh:
            cached = manager.cached(node_alias, local=True)
            if cached is None:
                return JSONResponse({"error": _LOCAL_REFRESH_REQUIRED}, status_code=503, headers=_NO_STORE)
            return JSONResponse(cached, headers=_NO_STORE)
        try:
            payload = await manager.sample_local(node)
        except (OSError, RuntimeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502, headers=_NO_STORE)
        return JSONResponse(payload, headers=_NO_STORE)

    cached = manager.cached(node_alias)
    error = manager.error(node_alias)
    if cached is not None and (not retry or error is None):
        return JSONResponse(cached)
    if not retry and error is not None:
        return JSONResponse({"error": error}, status_code=502)
    try:
        payload = await manager.retry(node)
    except (OSError, RuntimeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse(payload)


@router.get("/nodes/{alias}/gpu-state")
async def node_gpu_state(alias: str, request: Request) -> JSONResponse:
    node = _node(request, alias)
    settings = request.app.state.settings
    try:
        payload = await request.app.state.nvitop.gpu_states(
            node,
            window_s=settings.gpu_idle_window_s,
            max_memory_mib=settings.gpu_idle_max_memory_mib,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=503, headers=_NO_STORE)
    return JSONResponse(payload, headers=_NO_STORE)


@router.get("/nodes/{alias}/nvitop/text", response_class=PlainTextResponse)
async def node_nvitop_text(
    alias: str,
    request: Request,
    refresh: bool = Query(default=False),
) -> PlainTextResponse:
    node = _node(request, alias)
    if is_local(node) and not refresh:
        return PlainTextResponse(_LOCAL_REFRESH_REQUIRED, status_code=503, headers=_NO_STORE)
    try:
        output = await request.app.state.nvitop.run_text(node)
    except (OSError, RuntimeError) as exc:
        return PlainTextResponse(f"读取 nvitop 失败：{exc}", status_code=502, headers=_NO_STORE)
    return PlainTextResponse(output, headers=_NO_STORE)


def nvitop_page(alias: str, request: Request) -> str:
    node = _node(request, alias)
    local = is_local(node)
    escaped = html.escape(alias)
    alias_json = json.dumps(alias)
    auto_refresh = json.dumps(not local)
    refresh_label = "本机仅按需刷新" if local else "每 5 秒刷新"
    initial_output = "点击刷新读取本机 GPU。" if local else "读取中..."
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>nvitop · {escaped}</title>
<style>
  :root {{ color-scheme: light; }}
  body {{
    margin: 0;
    padding: 16px;
    background: #f6f8fa;
    color: #1f2328;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }}
  header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    margin-bottom: 12px;
  }}
  h1 {{ margin: 0; font-size: 16px; }}
  .meta {{ color: #59636e; font-size: 12px; }}
  pre {{
    margin: 0;
    padding: 12px;
    min-height: 240px;
    overflow: auto;
    background: #ffffff;
    border: 1px solid #d0d7de;
    border-radius: 8px;
    font-size: 12px;
    line-height: 1.3;
  }}
  .error {{ color: #b42318; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>nvitop · {escaped}</h1>
    <div class="meta" id="meta">{refresh_label}</div>
  </div>
  <button id="refresh" type="button">刷新</button>
</header>
<pre id="output">{initial_output}</pre>
<script>
const alias = {alias_json};
const autoRefresh = {auto_refresh};
const output = document.getElementById("output");
const meta = document.getElementById("meta");
const refreshButton = document.getElementById("refresh");

async function load(requested = false) {{
  if (refreshButton.disabled) return;
  refreshButton.disabled = true;
  try {{
    const suffix = requested ? "?refresh=1" : "";
    const response = await fetch(`/api/v1/nodes/${{encodeURIComponent(alias)}}/nvitop/text${{suffix}}`);
    const text = await response.text();
    output.textContent = text;
    output.classList.toggle("error", !response.ok);
    meta.textContent = response.ok
      ? `更新于 ${{new Date().toLocaleTimeString()}} · {refresh_label}`
      : "读取失败";
  }} catch (error) {{
    output.textContent = `读取失败：${{error}}`;
    output.classList.add("error");
    meta.textContent = "读取失败";
  }} finally {{
    refreshButton.disabled = false;
  }}
}}

refreshButton.addEventListener("click", () => void load(true));
if (autoRefresh) {{
  void load();
  window.setInterval(load, 5000);
}}
</script>
</body>
</html>
"""
