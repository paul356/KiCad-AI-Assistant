"""
Netlist extraction and analysis tools for KiCad schematics.
"""

import os
import re
from typing import Any

from fastmcp import Context, FastMCP

from kcaa.utils.file_utils import get_project_files
from kcaa.utils.netlist_parser import extract_netlist, iter_component_pins, net_name_leaf


def register_netlist_tools(mcp: FastMCP) -> None:
    """Register netlist-related tools with the MCP server.

    Args:
        mcp: The FastMCP server instance
    """

    @mcp.tool()
    async def extract_schematic_netlist(
        schematic_path: str,
        include_wire_topology: bool = False,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Extract component inventory, net analysis, and wire geometry for a KiCad schematic.

        This tool returns the **whole netlist**, and therefore the placement of
        **every** placed symbol: ``components[ref]["units"][n]["position"]``
        (``{x, y, rotation}``) plus that unit's ``body_bbox`` and the
        world-coordinate ``pins``.  For a **single reference**, prefer
        ``find_component_connections(project_path, component_ref)``: it returns
        only that reference's own ``component_info`` (also containing
        ``units[n].position``, ``body_bbox``, and world-coordinate ``pins``)
        and its connections, not the whole netlist.  For a symbol **definition**
        in a library (no placement) use ``get_library_symbol`` /
        ``get_library_symbol_pins``.  The netlist payload is large, so use this
        tool when you need connectivity and/or geometry across the design, not
        for a single coordinate.

        A net is a named group of pins that are electrically connected by wires.
        For example, if R1/pin2, C1/pin1, and a GND power symbol are all joined
        by wires, they form one net named "GND".

        Connectivity is KiCad's: membership and names come from
        ``kicad-cli sch export netlist --format kicadsexpr``, so the tool
        requires a working ``kicad-cli`` installation. Net names are used
        verbatim (``/MID`` for a local label, ``unconnected-(R1-Pad1)`` for an
        unconnected pin, sheet-path-qualified names in hierarchical designs).
        There is no synthetic ``Net-(<ref>-Pin<n>)`` naming layer.

        This is the primary tool for spatial and connectivity reasoning. Each
        entry in ``components`` (keyed by reference) contains:

        - Sub-sheets also appear in ``components`` with ``type="sheet"``.
          They share the ``units[n]`` nesting but **not** the component-pin
          fields; see the sheet-pin variant under ``pins`` below. Sheet
          symbols are not components in KiCad's netlist export, so their pins
          carry ``net: null``; ``find_component_connections`` on a sheet
          reference therefore returns no connections.

        Each entry is ``{value, type, units}``; ``value`` and ``type`` live at
        the component level, not inside units.

        - ``units``: per-unit dict (``"1"``, ``"2"``, … for multi-unit parts).
          Each unit carries ``position`` when available:
          ``{x, y, rotation}`` placement anchor in mm (KiCad screen coords,
          **+Y is down**; sub-sheet entries use ``{x, y}`` without
          ``rotation``; ``rotation`` is a field of ``position``, not a
          separate unit key), and its own ``body_bbox``:
          ``{min_x, min_y, max_x, max_y}`` world-space bounding box of that
          unit's footprint. Units carry no ``mirror``, ``lib_id``, or
          ``footprint`` keys. Use ``body_bbox`` to check overlaps before
          calling ``schematic_apply_placement_plan`` / ``add_symbol_to_schematic``. May be
          absent for graphics-less symbols (e.g. PWR_FLAG).
        - ``pins``: **per-unit** list of
          ``{num, name, electrical, x, y, direction, net}``. ``net`` is the
          name of the net the pin belongs to; the key is always present and
          an unconnected pin still gets KiCad's name,
          ``unconnected-(<ref>-Pad<n>)``. The value is ``null`` only for
          pins absent from KiCad's netlist export: pins of ``#``-prefixed
          references (power symbols, flags), pins without a number, and
          sub-sheet pins (see below). ``x``/``y`` are world
          coordinates already accounting for placement and rotation;
          ``direction`` is the screen-space exit direction
          (``"right"|"up"|"left"|"down"``). ``name`` is the pin name
          (e.g. ``"VCC"``, ``"GPIO1"``). ``electrical`` is the pin's
          electrical type (e.g. ``"input"``, ``"output"``, ``"power_in"``,
          ``"bidirectional"``). **Sub-sheet** pins instead use
          ``{num, number, name, x, y, net}``: there is no ``electrical`` or
          ``direction`` key at all (absent, not ``null`` — ``pin["direction"]``
          raises ``KeyError``), ``num``, ``number``, and ``name`` all equal the
          sheet-pin name (sheet pins are addressed by name, never ``REF.N``),
          and the unit's ``position`` has no ``rotation`` (see ``units``
          above). KiCad's netlist export contains component pins only —
          sheet symbols are not components — so a sub-sheet pin's ``net`` is
          ``null`` unless its reference happens to name an exported component.
          When choosing which two pins to
          wire, the **electrically correct pin** comes first — only fall
          back to "closest pin pair" geometry when both candidates are
          electrically interchangeable (e.g. the two leads of a non-polar
          R/C/L, or any two pins already on the same net). Never pick by
          distance for polarised parts (diodes, electrolytic caps, LEDs,
          transistors), ICs, connectors, or named pins.

        Net entries contain only ``component``/``pin`` references (pin
        coordinates live on the component side to avoid duplication).

        Set ``include_wire_topology=True`` to also receive a top-level ``wires``
        dict keyed by wire ID. Each wire entry includes its net name (``null``
        if unconnected), start/end mm coordinates, and which component pins touch
        each endpoint. Required input for ``delete_wire_from_schematic``.

        Args:
            schematic_path: Path to the KiCad schematic file (.kicad_sch)
            include_wire_topology: When True, a top-level ``wires`` dict is
                added to the analysis. Each wire carries its own ``net`` field
                (the net name, or null if the wire is unconnected). Default
                False — set it only when you need wire geometry.
            ctx: MCP context for progress reporting

        Returns:
            Dictionary with the following structure on success:
            {
                "success": True,
                "schematic_path": "<path>",
                "analysis": {
                    "component_count": <int>,
                    "net_count": <int>,
                    "component_types": {"R": 3, "C": 2, ...},
                    "components": {
                        "R1": {"value": "10k",
                               "type": "component",
                               "units": {
                                   "1": {"position": {"x": ..., "y": ..., "rotation": ...},
                                         "body_bbox": {"min_x": ..., "min_y": ...,
                                                       "max_x": ..., "max_y": ...},
                                         "pins": [{"num": "1", "name": "VCC",
                                                   "electrical": "power_in",
                                                   "x": ..., "y": ...,
                                                   "direction": ..., "net": "GND"}, ...]},
                               }},
                               # name: pin name (e.g. "VCC", "GPIO1"); electrical: electrical type
                        ...
                    },
                    "power_nets": [
                        {
                            "name": "GND",
                            "pin_count": <int>
                        },
                        ...
                    ],
                    "signal_nets": [ <same structure as power_nets> ],
                    "floating_nets": [
                        {
                            "net": "<net name>",
                            "description": "<explanation>"
                        }, ...
                    ],
                    # if include_wire_topology=True:
                    "wires": {
                        "0": {"net": "GND",
                              "start": {"x": ..., "y": ..., "pins": [{"ref": "R1", "pin": "1"}]},
                              "end":   {"x": ..., "y": ...},
                              "dangling_end": True},
                        "3": {"net": "VCC",
                              "start": {"x": ..., "y": ...},
                              "end":   {"x": ..., "y": ...},
                              "redundant": True},
                        "5": {"net": null,
                              "start": {"x": ..., "y": ...},
                              "end":   {"x": ..., "y": ...},
                              "dangling_start": True,
                              "dangling_end": True},
                        ...
                    }
                    # pins field is omitted when empty.
                    # dangling_start/dangling_end: only present (True) when the endpoint
                    #   has no other wire, pin, label, or junction.
                    # redundant: only present (True) when the wire is NOT a bridge in its
                    #   net's wire graph — an alternate path already connects its endpoints,
                    #   so the wire can be safely deleted without changing connectivity.
                    }
                }
            }
            On failure: {"success": False, "error": "<error message>"}
        """
        print(f"Extracting netlist from schematic: {schematic_path}")

        if not os.path.exists(schematic_path):
            print(f"Schematic file not found: {schematic_path}")
            if ctx:
                ctx.info(f"Schematic file not found: {schematic_path}")
            return {"success": False, "error": f"Schematic file not found: {schematic_path}"}

        # Report progress
        if ctx:
            await ctx.report_progress(10, 100)
            ctx.info(f"Extracting netlist from: {os.path.basename(schematic_path)}")

        # Extract netlist information
        try:
            netlist_data = extract_netlist(schematic_path)

            if "error" in netlist_data:
                print(f"Error extracting netlist: {netlist_data['error']}")
                if ctx:
                    ctx.info(f"Error extracting netlist: {netlist_data['error']}")
                return {"success": False, "error": netlist_data["error"]}

            if ctx:
                await ctx.report_progress(40, 100)

            # Advanced connection analysis
            if ctx:
                ctx.info("Performing connection analysis...")

            raw_components = netlist_data.get("components", {})

            # Build pin→net lookup so each pin entry can carry its net name
            _raw_nets = netlist_data.get("nets", {})
            pin_to_net: dict[tuple, str] = {}
            for _net_name, _net_pins in _raw_nets.items():
                for _p in _net_pins:
                    pin_to_net[(_p.get("component", ""), str(_p.get("pin", "")))] = _net_name

            components = {
                ref: {
                    "value": cdata.get("value", ""),
                    "type": cdata.get("type", "component"),
                    # Units are nested per reference (issue #89): each unit
                    # keeps its own anchor/pins; every pin gains its net.
                    "units": {
                        unit_key: {
                            **(
                                {"position": unit_data.get("position")}
                                if unit_data.get("position")
                                else {}
                            ),
                            **(
                                {"body_bbox": unit_data["body_bbox"]}
                                if "body_bbox" in unit_data
                                else {}
                            ),
                            "pins": [
                                {
                                    **pin,
                                    "net": pin_to_net.get(
                                        (ref, str(pin.get("num", pin.get("number", ""))))
                                    ),
                                }
                                for pin in unit_data.get("pins", [])
                            ],
                        }
                        for unit_key, unit_data in (cdata.get("units") or {}).items()
                    },
                }
                for ref, cdata in raw_components.items()
            }
            analysis = {
                "component_count": netlist_data["component_count"],
                "net_count": netlist_data["net_count"],
                "component_types": {},
                "components": components,
                "power_nets": [],
                "signal_nets": [],
                "floating_nets": [],
            }

            # Analyze component types
            for ref, cdata in components.items():
                if cdata.get("type") == "sheet":
                    analysis["component_types"]["sheet"] = (
                        analysis["component_types"].get("sheet", 0) + 1
                    )
                    continue
                comp_type_match = re.match(r"^([A-Za-z_]+)", ref)
                if comp_type_match:
                    comp_type = comp_type_match.group(1)
                    analysis["component_types"][comp_type] = (
                        analysis["component_types"].get(comp_type, 0) + 1
                    )

            if ctx:
                await ctx.report_progress(60, 100)

            # Classify nets and detect floating ones in a single pass
            _POWER_PREFIXES = ("VCC", "VDD", "GND", "+5V", "+3V3", "+12V")
            nets = netlist_data.get("nets", {})
            for net_name, pins in nets.items():
                is_power = any(net_name_leaf(net_name).startswith(pfx) for pfx in _POWER_PREFIXES)
                net_entry = {
                    "name": net_name,
                    "pin_count": len(pins),
                }
                if is_power:
                    analysis["power_nets"].append(net_entry)
                else:
                    analysis["signal_nets"].append(net_entry)
                    if len(pins) <= 1:
                        analysis["floating_nets"].append(
                            {
                                "net": net_name,
                                "description": f"Net '{net_name}' appears to be floating (only has {len(pins)} connection)",
                            }
                        )

            if ctx:
                await ctx.report_progress(80, 100)

            if include_wire_topology:
                ROUND = 4

                def rpt(x, y):
                    return (round(float(x), ROUND), round(float(y), ROUND))

                # Reuse the wire→net mapping already resolved by the parser
                point_to_net = netlist_data.get("point_to_net", {})

                # Dangling endpoints identified by the parser
                dangling_pts = {
                    (round(float(p[0]), ROUND), round(float(p[1]), ROUND))
                    for p in netlist_data.get("dangling_points", [])
                }

                # Build point → component-pins lookup from component pin world coords
                from collections import defaultdict as _dd

                pin_at: dict[Any, list] = _dd(list)
                for ref, cdata in components.items():
                    for _unit, pinfo in iter_component_pins(cdata):
                        pin_at[rpt(pinfo["x"], pinfo["y"])].append(
                            {"ref": ref, "pin": str(pinfo.get("num", ""))}
                        )

                # Build global wire registry
                all_wires = netlist_data.get("wires", [])
                wires: dict[str, Any] = {}
                for wire_id, wdata in enumerate(all_wires):
                    sp = rpt(wdata["start"]["x"], wdata["start"]["y"])
                    ep = rpt(wdata["end"]["x"], wdata["end"]["y"])
                    start_net = point_to_net.get(sp)
                    end_net = point_to_net.get(ep)
                    wnet = start_net or end_net
                    dangling_start = sp in dangling_pts
                    dangling_end = ep in dangling_pts
                    start_pins = list(pin_at.get(sp, []))
                    end_pins = list(pin_at.get(ep, []))
                    wire_entry: dict[str, Any] = {
                        "net": wnet,
                        "start": {**wdata["start"], **({"pins": start_pins} if start_pins else {})},
                        "end": {**wdata["end"], **({"pins": end_pins} if end_pins else {})},
                    }
                    if dangling_start:
                        wire_entry["dangling_start"] = True
                    if dangling_end:
                        wire_entry["dangling_end"] = True
                    wires[str(wire_id)] = wire_entry

                # Detect redundant wires: a wire is redundant when it is NOT a
                # bridge in its net's wire graph, i.e. an alternative path
                # already connects its two endpoints — the wire can be deleted
                # without changing any net connectivity.
                from collections import defaultdict as _dd2

                _adj: dict[str, Any] = {}
                for wid, wdata in wires.items():
                    wnet = wdata.get("net")
                    if not wnet:
                        continue
                    sp2 = rpt(wdata["start"]["x"], wdata["start"]["y"])
                    ep2 = rpt(wdata["end"]["x"], wdata["end"]["y"])
                    if wnet not in _adj:
                        _adj[wnet] = _dd2(list)
                    _adj[wnet][sp2].append((ep2, wid))
                    _adj[wnet][ep2].append((sp2, wid))

                _bridge_ids: set[str] = set()
                for _wnet, _graph in _adj.items():
                    _disc: dict = {}
                    _low: dict = {}
                    _tmr = [0]
                    for _src in list(_graph.keys()):
                        if _src in _disc:
                            continue
                        _disc[_src] = _low[_src] = _tmr[0]
                        _tmr[0] += 1
                        _stk = [(_src, None, iter(_graph[_src]))]
                        while _stk:
                            _u, _peid, _nbrs = _stk[-1]
                            try:
                                _v, _eid = next(_nbrs)
                                if _v not in _disc:
                                    _disc[_v] = _low[_v] = _tmr[0]
                                    _tmr[0] += 1
                                    _stk.append((_v, _eid, iter(_graph[_v])))
                                elif _eid != _peid:
                                    _low[_u] = min(_low[_u], _disc[_v])
                            except StopIteration:
                                _stk.pop()
                                if _stk:
                                    _pu = _stk[-1][0]
                                    _low[_pu] = min(_low[_pu], _low[_u])
                                    if _low[_u] > _disc[_pu]:
                                        _bridge_ids.add(_peid)

                for wid, wdata in wires.items():
                    if wdata.get("net") is not None and wid not in _bridge_ids:
                        wdata["redundant"] = True

                analysis["wires"] = wires

            if ctx:
                await ctx.report_progress(90, 100)

            # Build result
            result = {"success": True, "schematic_path": schematic_path, "analysis": analysis}

            # Complete progress
            if ctx:
                await ctx.report_progress(100, 100)
                ctx.info("Netlist extraction complete")

            return result

        except Exception as e:
            print(f"Error extracting netlist: {str(e)}")
            if ctx:
                ctx.info(f"Error extracting netlist: {str(e)}")
            return {"success": False, "error": str(e)}

    @mcp.tool()
    async def find_component_connections(
        project_path: str, component_ref: str, ctx: Context | None
    ) -> dict[str, Any]:
        """Find all connections for a specific component in a KiCad project.

        This tool extracts information about how a specific component
        is connected to other components in the schematic.

        Args:
            project_path: Path to the KiCad project file (.kicad_pro)
            component_ref: Component reference (e.g., "R1", "U3")
            ctx: MCP context for progress reporting

        Returns:
            Dictionary with component connection information. This tool operates
            on **one reference** and does not return the whole netlist; use
            ``extract_schematic_netlist`` for the full design.  Its
            ``component_info`` is the raw parser entry for ``component_ref`` —
            ``{reference, value, units}`` plus ``lib_id`` / ``footprint`` when
            present; ``type`` appears only on sub-sheet entries.  Each
            ``units[n]`` carries ``position`` when available
            (``{x, y, rotation}``; ``{x, y}`` for sub-sheets),
            ``body_bbox`` when present, and ``pins`` in world coordinates.
            In component_info, each pin's ``direction`` is the wire-exit
            direction in screen coordinates: "right", "down", "left", or "up".
            For a ``type="sheet"`` entry there is no ``direction`` (or
            ``electrical``): its pins are the reduced sheet-pin shape
            ``{num, number, name, x, y}``, with all three name fields equal to
            the sheet-pin name.
        """
        print(f"Finding connections for component {component_ref} in project: {project_path}")

        if not os.path.exists(project_path):
            print(f"Project not found: {project_path}")
            if ctx:
                ctx.info(f"Project not found: {project_path}")
            return {"success": False, "error": f"Project not found: {project_path}"}

        # Report progress
        if ctx:
            await ctx.report_progress(10, 100)

        # Get the schematic file
        try:
            files = get_project_files(project_path)

            if "schematic" not in files:
                print("Schematic file not found in project")
                if ctx:
                    ctx.info("Schematic file not found in project")
                return {"success": False, "error": "Schematic file not found in project"}

            schematic_path = files["schematic"]
            print(f"Found schematic file: {schematic_path}")
            if ctx:
                ctx.info(f"Found schematic file: {os.path.basename(schematic_path)}")

            # Extract netlist
            if ctx:
                await ctx.report_progress(30, 100)
                ctx.info(f"Extracting netlist to find connections for {component_ref}...")

            netlist_data = extract_netlist(schematic_path)

            if "error" in netlist_data:
                print(f"Failed to extract netlist: {netlist_data['error']}")
                if ctx:
                    ctx.info(f"Failed to extract netlist: {netlist_data['error']}")
                return {"success": False, "error": netlist_data["error"]}

            # Check if component exists in the netlist
            components = netlist_data.get("components", {})
            if component_ref not in components:
                print(f"Component {component_ref} not found in schematic")
                if ctx:
                    ctx.info(f"Component {component_ref} not found in schematic")
                return {
                    "success": False,
                    "error": f"Component {component_ref} not found in schematic",
                    "available_components": list(components.keys()),
                }

            # Get component information
            component_info = components[component_ref]

            # Find connections
            if ctx:
                await ctx.report_progress(50, 100)
                ctx.info("Finding connections...")

            nets = netlist_data.get("nets", {})
            connections = []
            connected_nets = []

            for net_name, pins in nets.items():
                # Check if any pin belongs to our component
                component_pins = []
                for pin in pins:
                    if pin.get("component") == component_ref:
                        component_pins.append(pin)

                if component_pins:
                    # This net has connections to our component
                    net_connections = []

                    for pin in component_pins:
                        pin_num = pin.get("pin", "Unknown")
                        # Find other components connected to this pin
                        connected_components = []

                        for other_pin in pins:
                            other_comp = other_pin.get("component")
                            if other_comp and other_comp != component_ref:
                                connected_components.append(
                                    {
                                        "component": other_comp,
                                        "pin": other_pin.get("pin", "Unknown"),
                                    }
                                )

                        net_connections.append(
                            {"pin": pin_num, "net": net_name, "connected_to": connected_components}
                        )

                    connections.extend(net_connections)
                    connected_nets.append(net_name)

            # Analyze the connections
            if ctx:
                await ctx.report_progress(70, 100)
                ctx.info("Analyzing connections...")

            # Categorize connections by pin function (if possible)
            pin_functions = {}
            for _unit, pin in iter_component_pins(component_info):
                pin_num = pin.get("num")
                pin_name = pin.get("name", "")

                # Try to categorize based on pin name
                pin_type = "unknown"

                if any(
                    power_term in pin_name.upper()
                    for power_term in ["VCC", "VDD", "VEE", "VSS", "GND", "PWR", "POWER"]
                ):
                    pin_type = "power"
                elif any(io_term in pin_name.upper() for io_term in ["IO", "I/O", "GPIO"]):
                    pin_type = "io"
                elif any(input_term in pin_name.upper() for input_term in ["IN", "INPUT"]):
                    pin_type = "input"
                elif any(output_term in pin_name.upper() for output_term in ["OUT", "OUTPUT"]):
                    pin_type = "output"

                pin_functions[pin_num] = {"name": pin_name, "type": pin_type}

            # Build result
            result = {
                "success": True,
                "project_path": project_path,
                "schematic_path": schematic_path,
                "component": component_ref,
                "component_info": component_info,
                "connections": connections,
                "connected_nets": connected_nets,
                "pin_functions": pin_functions,
                "total_connections": len(connections),
            }

            if ctx:
                await ctx.report_progress(100, 100)
                ctx.info(f"Found {len(connections)} connections for component {component_ref}")

            return result

        except Exception as e:
            print(f"Error finding component connections: {str(e)}", exc_info=True)
            if ctx:
                ctx.info(f"Error finding component connections: {str(e)}")
            return {"success": False, "error": str(e)}
