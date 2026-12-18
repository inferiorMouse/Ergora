"""Actual fixed-resource pagination in the deterministic native CLI fixture."""

import base64
import hashlib
import json
import tempfile


async def read_all(server):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    with tempfile.TemporaryFile(mode="w", encoding="utf-8") as stderr:
        async with stdio_client(StdioServerParameters(**server), errlog=stderr) as (reader, writer), ClientSession(
            reader, writer
        ) as session:
            await session.initialize()
            tools = sorted(tool.name for tool in (await session.list_tools()).tools)
            expected_tools = {"list", "read"}
            external = {}
            offset = 0
            while offset is not None:
                result = await session.call_tool('list', {'offset': offset, 'max_entries': 2})
                assert not result.is_error and isinstance(result.content[0], TextContent)
                page = json.loads(result.content[0].text)
                for entry in page['files']:
                    content, position = bytearray(), 0
                    while position is not None:
                        result = await session.call_tool('read', {'path': entry['uri'], 'offset': position, 'max_bytes': 16384})
                        assert not result.is_error and isinstance(result.content[0], TextContent)
                        part = json.loads(result.content[0].text)
                        content.extend(part['content'].encode('utf-8') if part['encoding'] == 'utf-8'
                                       else base64.b64decode(part['content'], validate=True))
                        position = part['next_offset']
                    assert len(content) == entry['size'] and hashlib.sha256(content).hexdigest() == entry['sha256']
                    if entry.get('kind') == 'external_artifact':
                        external[entry['uri']] = bytes(content)
                        expected_tools.add("query")
                    if entry['uri'].startswith(("context/", "packet/")):
                        expected_tools.add("outline")
                offset = page['next_offset']
            assert tools == sorted(expected_tools)
            return external
