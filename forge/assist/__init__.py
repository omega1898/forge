"""FORGE as a local coding assistant: OpenCode writes the code, FORGE checks it.

OpenCode (or any client that speaks the Model Context Protocol) is the
interface and runs the chat loop against the local model. FORGE contributes
what such tools lack: checks the model cannot read, edit or argue with.
`forge assist mcp` exposes those checks as MCP tools; `forge assist init`
writes an OpenCode configuration that wires the local model, the tools, and
deny rules for the protected evaluation paths into a project; `forge assist
doctor` reports which parts work on this machine and which do not, and why.
"""
