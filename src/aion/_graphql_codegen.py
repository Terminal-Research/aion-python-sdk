"""Connect generated operations to the SDK transport during client generation."""

import ast

from ariadne_codegen.plugins.base import Plugin


class CatalogTransportPlugin(Plugin):
    """Keep Ariadne's generated base and use the Aion subclass for operations."""

    def generate_client_import(self, import_: ast.ImportFrom) -> ast.ImportFrom:
        if import_.module == "async_base_client_open_telemetry":
            return ast.ImportFrom(
                module="aion.api.gql.transport",
                names=[ast.alias(name="AionGraphQLTransport")],
                level=0,
            )
        return import_

    def generate_client_class(self, class_def: ast.ClassDef) -> ast.ClassDef:
        class_def.bases = [ast.Name(id="AionGraphQLTransport", ctx=ast.Load())]
        return class_def
