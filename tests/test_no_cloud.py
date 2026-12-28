"""The point of this integration: it never reaches out."""

import ast
from pathlib import Path

SOURCE = Path(__file__).parent.parent / "custom_components" / "thinq_laundry_local"
FORBIDDEN_IMPORTS = {"requests", "httpx", "urllib", "http", "subprocess", "ftplib", "paho", "aiomqtt"}
FORBIDDEN_NAMES = {
    "open_connection", "create_connection", "create_datagram_endpoint", "sock_connect", "ClientSession", "client",
    "async_get_clientsession", "async_create_clientsession", "PROTOCOL_TLS_CLIENT", "create_default_context", "mqtt",
}


def test_no_code_that_connects() -> None:
    files = list(SOURCE.rglob("*.py"))
    assert len(files) > 8
    for file in files:
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Import):
                assert not {a.name.split(".")[0] for a in node.names} & (FORBIDDEN_IMPORTS | {"aiohttp"}), file
            elif isinstance(node, ast.ImportFrom):
                names = {a.name for a in node.names}
                assert (node.module or "").split(".")[0] not in FORBIDDEN_IMPORTS, file
                if node.level == 0:
                    assert not names & FORBIDDEN_NAMES, file
                if node.module == "aiohttp":
                    assert names == {"web"}, file  # the server part only
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_NAMES, (file, node.attr)
