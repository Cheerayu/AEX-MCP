import asyncio
import io
import sys
import json
import os
import re
import pickle
import tempfile
import subprocess
import traceback
from mcp.server import Server, NotificationOptions
from mcp.server.models import InitializationOptions
import mcp.server.stdio
import mcp.types as types


STATE_FILE = os.path.join(tempfile.gettempdir(), "mcp_repl_state.pkl")


def _build_runner_script(code: str, state_file: str) -> str:
    """Write runner to a temp .py file — avoids Windows -c quoting issues."""
    return f"""
import sys, io, json, pickle, os, traceback, contextlib

state_file = r"{state_file}"

if os.path.exists(state_file):
    try:
        with open(state_file, "rb") as f:
            namespace = pickle.load(f)
        namespace.setdefault("__builtins__", __builtins__)
    except Exception:
        namespace = {{"__builtins__": __builtins__}}
else:
    namespace = {{"__builtins__": __builtins__}}

code = {json.dumps(code)}

stdout_buf = io.StringIO()
stderr_buf = io.StringIO()
error = None

try:
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        exec(code, namespace)
except Exception:
    error = traceback.format_exc()

safe_ns = {{}}
for k, v in namespace.items():
    if k.startswith("_"):
        continue
    try:
        pickle.dumps(v)
        safe_ns[k] = v
    except Exception:
        pass

try:
    with open(state_file, "wb") as f:
        pickle.dump(safe_ns, f)
except Exception:
    pass

print(json.dumps({{
    "stdout": stdout_buf.getvalue(),
    "stderr": stderr_buf.getvalue(),
    "error": error
}}))
"""


def _run_in_subprocess(code: str) -> dict:
    """Execute code in isolated subprocess — protects MCP stdio from C-level output."""
    script_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(_build_runner_script(code, STATE_FILE))
            script_path = f.name

        proc = subprocess.run(
            [sys.executable, script_path],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL
        )

        # Parse last JSON line from stdout
        for line in reversed(proc.stdout.strip().splitlines()):
            try:
                return json.loads(line)
            except Exception:
                continue

        return {
            "stdout": "",
            "stderr": proc.stderr or proc.stdout,
            "error": f"No JSON output from subprocess.\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
        }
    finally:
        if script_path and os.path.exists(script_path):
            try:
                os.unlink(script_path)
            except Exception:
                pass


class PythonREPLServer:
    def __init__(self):
        self.server = Server("python-repl")
        if os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)

        @self.server.list_tools()
        async def handle_list_tools() -> list[types.Tool]:
            return await self.handle_list_tools()

        @self.server.call_tool()
        async def handle_call_tool(name: str, arguments: dict | None) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
            return await self.handle_call_tool(name, arguments)

    async def handle_list_tools(self) -> list[types.Tool]:
        return [
            types.Tool(
                name="execute_python",
                description="Execute Python code and return the output. Variables persist between executions.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "code": {"type": "string", "description": "Python code to execute"},
                        "reset": {"type": "boolean", "description": "Reset the Python session (clear all variables)", "default": False}
                    },
                    "required": ["code"],
                },
            ),
            types.Tool(
                name="list_variables",
                description="List all variables in the current session",
                inputSchema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="install_package",
                description="Install a Python package into the current Python environment",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "package": {"type": "string", "description": "Package name to install (e.g., 'pandas')"}
                    },
                    "required": ["package"],
                },
            )
        ]

    async def handle_call_tool(self, name: str, arguments: dict | None) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
        if not arguments:
            raise ValueError("Missing arguments")

        # ── execute_python ────────────────────────────────────────────────
        if name == "execute_python":
            code = arguments.get("code")
            if not code:
                raise ValueError("Missing code parameter")

            if arguments.get("reset", False):
                if os.path.exists(STATE_FILE):
                    os.remove(STATE_FILE)
                return [types.TextContent(type="text", text="Python session reset. All variables cleared.")]

            try:
                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(None, lambda: _run_in_subprocess(code))

                if result.get("error"):
                    return [types.TextContent(type="text", text=f"Error:\n{result['error']}")]

                output = result.get("stdout", "").rstrip()
                errors = result.get("stderr", "").rstrip()
                text = ""
                if output:
                    text += f"Output:\n{output}"
                if errors:
                    text += (("\n" if text else "") + f"Stderr:\n{errors}")
                if not text:
                    text = "Code executed successfully (no output)"

                return [types.TextContent(type="text", text=text)]

            except subprocess.TimeoutExpired:
                return [types.TextContent(type="text", text="Execution timed out after 120 seconds.")]
            except Exception:
                return [types.TextContent(type="text", text=f"Error:\n{traceback.format_exc()}")]

        # ── install_package ───────────────────────────────────────────────
        elif name == "install_package":
            package = arguments.get("package")
            if not package:
                raise ValueError("Missing package name")

            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[.*\])?$", package):
                return [types.TextContent(type="text", text=f"Invalid package name: {package}")]

            def _install():
                return subprocess.run(
                    [sys.executable, "-m", "pip", "install", package, "-q", "--no-input"],
                    capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL
                )

            try:
                loop = asyncio.get_event_loop()
                proc = await loop.run_in_executor(None, _install)
                if proc.returncode != 0:
                    return [types.TextContent(type="text", text=f"Failed to install '{package}':\n{proc.stderr}")]
                return [types.TextContent(type="text", text=f"Successfully installed '{package}'.\nNow run: import {package.split('[')[0]}")]
            except subprocess.TimeoutExpired:
                return [types.TextContent(type="text", text=f"Install timed out. Run manually:\n  uv pip install {package}")]
            except Exception:
                return [types.TextContent(type="text", text=f"Error:\n{traceback.format_exc()}")]

        # ── list_variables ────────────────────────────────────────────────
        elif name == "list_variables":
            if not os.path.exists(STATE_FILE):
                return [types.TextContent(type="text", text="No variables in current session.")]
            try:
                with open(STATE_FILE, "rb") as f:
                    ns = pickle.load(f)
                if not ns:
                    return [types.TextContent(type="text", text="No variables in current session.")]
                var_list = "\n".join(f"{k} = {repr(v)}" for k, v in ns.items())
                return [types.TextContent(type="text", text=f"Current session variables:\n\n{var_list}")]
            except Exception:
                return [types.TextContent(type="text", text="Could not read session variables.")]

        else:
            raise ValueError(f"Unknown tool: {name}")

    async def run(self):
        async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
            await self.server.run(
                read_stream, write_stream,
                InitializationOptions(
                    server_name="python-repl",
                    server_version="0.1.0",
                    capabilities=self.server.get_capabilities(
                        notification_options=NotificationOptions(),
                        experimental_capabilities={},
                    ),
                ),
            )


async def main():
    server = PythonREPLServer()
    await server.run()


if __name__ == "__main__":
    asyncio.run(main())