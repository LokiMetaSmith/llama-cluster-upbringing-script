import sys
from pathlib import Path

# Add capture-node and mcp-bridge to path for imports
_tools_dir = Path(__file__).parent.parent
_capture = str(_tools_dir / "capture-node")
_bridge = str(_tools_dir / "mcp-bridge")
if _capture not in sys.path:
    sys.path.insert(0, _capture)
if _bridge not in sys.path:
    sys.path.insert(0, _bridge)
