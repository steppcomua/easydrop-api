"""Launch the MCP server from the project environment on Windows or Linux."""

from pathlib import Path
import subprocess
import sys


root = Path(__file__).resolve().parents[1]
python_path = root / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")
if not python_path.is_file():
    python_path = Path(sys.executable)
raise SystemExit(subprocess.run([str(python_path), "-m", "app.mcp_server"], cwd=root, check=False).returncode)
