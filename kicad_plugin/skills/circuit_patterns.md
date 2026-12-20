---
name: circuit-patterns
priority: 30
description: "Identify common circuit blocks in a schematic netlist (power, amplifiers, filters, oscillators, interfaces, MCUs, sensors)"
tools: [identify_circuit_patterns]
---
# Circuit pattern identification

**identify_circuit_patterns(schematic_path)** is a read-only analysis of a
schematic — it never modifies project files.

## When to call
- After the schematic is assembled (symbols placed and wired), call it to
  see which standard circuit blocks the netlist contains: power supply
  circuits, amplifier circuits, filter circuits, oscillator circuits,
  digital interface circuits, microcontroller circuits and sensor
  interface circuits.
- Use the result to orient review/verification work (e.g. confirm a
  regulator, MCU or sensor front-end was actually built as intended), not
  as a replacement for **run_erc** or **run_drc_check**.

## Preconditions and order
1. `schematic_path` must be an existing `.kicad_sch` file.
2. Call **identify_circuit_patterns** once the schematic has symbols and
   connectivity; the tool returns `success`, `schematic_path`,
   `component_count`, `identified_patterns` (one list per category) and
   `total_patterns_found`.
3. If nothing is recognised, fall back to **extract_schematic_netlist**
   and **list_nets** to inspect components/nets directly, then fix the
   schematic and call `identify_circuit_patterns` again.
