# Development Guide

This guide provides detailed information for developers who want to modify or extend the KiCad MCP Server.

## Development Environment Setup

1. **Set up your Python environment**:
   ```bash
   # Create and activate a virtual environment
   python3 -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   
   # Install development dependencies
   pip install -r requirements.txt
   ```

2. **Run the server**:
   ```bash
   python main.py
   ```

3. **Use the MCP Inspector** for debugging:
   ```bash
   npx @modelcontextprotocol/inspector uv --directory . run main.py
   ```

## Project Structure

The KiCad MCP Server follows a modular architecture:

```
.
├── main.py                     # Entry point
└── kcaa/                       # Main package
    ├── __init__.py
    ├── server.py               # Server creation and setup
    ├── context.py              # Lifespan context management
    ├── tools/                  # Tool handlers
    │   ├── __init__.py
    │   ├── project_tools.py    # Project management tools
    │   ├── analysis_tools.py   # Design analysis tools
    │   ├── drc_tools.py        # DRC check tools
    │   ├── export_tools.py     # Export and thumbnail tools
    │   ├── bom_tools.py        # BOM management tools
    │   ├── erc_tools.py        # ERC check tools
    │   ├── netlist_tools.py    # Netlist extraction and analysis
    │   ├── pcb_query_tools.py  # Read-only PCB inspection
    │   ├── pcb_routing_tools.py # Track and via editing
    │   ├── render_board_tools.py # Board rendering
    │   ├── sheet_tools.py      # Schematic sheet CRUD
    │   ├── symbol_tools.py     # Symbol lookup and placement
    │   └── ...                 # other tool modules
    └── utils/                  # Utility functions
        ├── __init__.py
        ├── config.py           # Config singleton and KiCad paths
        ├── file_utils.py       # Project file discovery
        ├── kicad_utils.py      # KiCad-specific functions
        ├── netlist_parser.py   # S-expression netlist extraction
        ├── sexp_utils.py       # S-expression helpers
        ├── project_resolution.py # Project path resolution
        ├── version_manager.py  # KiCad version handling
        └── ...                 # other utility modules
```

## Adding New Features

### Creating a New Tool

Tools are functions that perform actions or computations. To add a new tool:

1. Add your function to an existing tool file or create a new one in `kcaa/tools/`:

```python
from typing import Dict, Any
from mcp.server.fastmcp import FastMCP, Context

def register_my_tools(mcp: FastMCP) -> None:
    """Register my custom tools with the MCP server."""
    
    @mcp.tool()
    async def my_custom_tool(parameter: str, ctx: Context) -> Dict[str, Any]:
        """Description of what this tool does.
        
        Args:
            parameter: Description of parameter
            ctx: MCP context for progress reporting
            
        Returns:
            Dictionary with tool results
        """
        # Report progress to the user
        await ctx.report_progress(10, 100)
        ctx.info(f"Starting operation on {parameter}")
        
        # Implementation goes here
        
        # Complete progress
        await ctx.report_progress(100, 100)
        ctx.info("Operation complete")
        
        return {
            "success": True,
            "message": "Operation completed successfully",
            "result": "Some result data"
        }
```

2. Register your tools in `kcaa/server.py`:

```python
from kcaa.tools.my_tools import register_my_tools

def create_server() -> FastMCP:
    # ...
    register_my_tools(mcp)
    # ...
```

## Using the Lifespan Context

The KiCad MCP Server uses a typed lifespan context to share data across requests:

```python
from kcaa.context import KiCadAppContext

@mcp.tool()
def my_tool(parameter: str, ctx: Context) -> Dict[str, Any]:
    """Example tool using lifespan context."""
    # Access the typed context
    app_context: KiCadAppContext = ctx.request_context.lifespan_context
    
    # Check if KiCad modules are available
    if app_context.kicad_modules_available:
        # Use KiCad Python modules
        pass
    else:
        # Fall back to alternative method
        pass
    
    # Use the cache to store expensive results
    cache_key = f"my_operation_{parameter}"
    if cache_key in app_context.cache:
        return app_context.cache[cache_key]
    
    # Perform operation
    result = {}
    
    # Cache the result
    app_context.cache[cache_key] = result
    
    return result
```

## Testing

To run tests:

```bash
# Run all tests
pytest

# Run specific tests:
pytest tests/test_tools.py::test_run_drc_check
```

## Debugging

For debugging, use:

1. The Python debugger (pdb)
2. Print statements to the console (captured in Claude Desktop logs)
3. The MCP Inspector tool

## Performance Considerations

1. Use caching for expensive operations
2. Report progress to the user for long-running operations
3. Include proper error handling and fallbacks
4. Use asyncio for concurrent operations

## Security Best Practices

1. Validate all file paths and user inputs
2. Use absolute paths for better predictability
3. Implement proper error handling
4. Don't expose sensitive information in responses
5. Sanitize output before returning it to the client

## Documentation

When adding new features, remember to:

1. Add thorough docstrings to all functions and classes
2. Update relevant documentation files in the `docs/` directory
3. Include examples of how to use your feature
